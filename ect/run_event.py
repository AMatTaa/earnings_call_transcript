"""Orchestrator: python -m ect.run_event <event-id> [options]

Live (scheduled):  python -m ect.run_event micron-fq1-27-call
Replay test:       python -m ect.run_event micron-fq1-27-call --replay <webcast page | media URL | file> --speed 4 --no-wait
Rebuild a brief:   python -m ect.run_event --rebuild micron-fq1-27
Stop a capture:    create an empty file data/<event-id>/STOP
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import re
import sys
import time
from datetime import datetime
from pathlib import Path

from . import deliver
from .capture import (Browser, LoopbackSource, StreamInfo, concat_archives, ffmpeg_cmd, run_ffmpeg)
from .config import DATA_DIR, Event, fmt_times, get_event, load_events
from .fetch_docs import find_docs, load_saved_docs, poll_docs
from .stt_stream import TranscriptStore, stream_to_deepgram, transcribe_file
from .summarize import SessionTranscript, write_brief

log = logging.getLogger("ect")

QA_RE = re.compile(r"(open (up )?the (call|line|floor) (for|to) questions|question[- ]and[- ]answer|"
                   r"first question (comes|is) from|our first question)", re.I)
END_RE = re.compile(r"(this concludes (today'?s|the|our) (call|conference|presentation|event)|"
                    r"you may (now )?disconnect|thank you for (your participation|participating)|"
                    r"that concludes)", re.I)
MEDIA_EXT_RE = re.compile(r"\.(m3u8|mpd|mp4|m4a|mp3|aac|wav|webm|mkv|ts)(\?|$)", re.I)


def setup_logging(path: Path) -> None:
    for stream in (sys.stdout, sys.stderr):  # Korean Windows console is cp949
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in (logging.FileHandler(path, encoding="utf-8"), logging.StreamHandler(sys.stdout)):
        h.setFormatter(fmt)
        root.addHandler(h)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def brief_events(brief_id: str) -> list[Event]:
    evs = sorted((e for e in load_events() if e.brief == brief_id), key=lambda e: e.start)
    if not evs:
        raise KeyError(f"no events with brief {brief_id!r}")
    return evs


def docs_dir(brief_id: str) -> Path:
    return DATA_DIR / brief_id / "docs"


def load_transcript(ev: Event) -> SessionTranscript | None:
    for name in ("transcript_final", "transcript"):
        if (ev.data_dir / f"{name}.jsonl").exists():
            store = TranscriptStore(ev.data_dir, name)
            if store.segments:
                done = (ev.data_dir / "DONE").exists()
                return SessionTranscript(ev, store.to_text(), complete=done)
    return None


async def make_brief(brief_id: str, status: str, draft: bool = False,
                     live: tuple[Event, TranscriptStore] | None = None, post: bool = True) -> Path:
    evs = brief_events(brief_id)
    docs = load_saved_docs(docs_dir(brief_id))
    transcripts = []
    for ev in evs:
        if live and live[0].id == ev.id:
            transcripts.append(SessionTranscript(ev, live[1].to_text(), complete=False))
        elif t := load_transcript(ev):
            transcripts.append(t)
    text = await asyncio.to_thread(write_brief, evs, docs, transcripts, status, draft)
    if post:
        return await asyncio.to_thread(deliver.publish, brief_id, status, text)
    return await asyncio.to_thread(deliver.save_brief, brief_id, status, text)


class Session:
    def __init__(self, ev: Event, args):
        self.ev, self.args = ev, args
        self.dir = ev.data_dir
        self.stop = asyncio.Event()
        self.store = TranscriptStore(self.dir)
        self.pcm = asyncio.StreamReader(limit=2**24)
        self.parts: list[Path] = []
        self.interim_sent = False
        self.end_heard_at: float | None = None
        self.capture_started = asyncio.Event()

    # ---------------------------------------------------------------- triggers on transcript
    def on_segment(self, seg) -> None:
        if (self.ev.kind == "earnings_call" and not self.interim_sent and not self.args.no_interim
                and (QA_RE.search(seg.text) or seg.end > 25 * 60)):
            self.interim_sent = True
            log.info("prepared remarks done (or 25 min elapsed): sending interim draft brief")
            asyncio.get_running_loop().create_task(self._interim())
        if END_RE.search(seg.text) and seg.end > 10 * 60 and self.end_heard_at is None:
            log.info("closing remarks heard; stopping in 60 s")
            self.end_heard_at = time.time()

    async def _interim(self):
        try:
            await make_brief(self.ev.brief, "draft", draft=True, live=(self.ev, self.store),
                             post=not self.args.no_post)
        except Exception as e:
            log.error("interim brief failed: %s", e)

    async def watchdog(self):
        while not self.stop.is_set():
            if (self.dir / "STOP").exists():
                log.info("STOP file found")
                self.stop.set()
            if self.end_heard_at and time.time() - self.end_heard_at > 60:
                self.stop.set()
            await asyncio.sleep(2)

    # ---------------------------------------------------------------- capture strategies
    def _part(self) -> Path:
        p = self.dir / f"audio_part{len(self.parts) + 1}.aac"
        self.parts.append(p)
        return p

    async def _ffmpeg(self, info: StreamInfo, deadline: float, readrate=None) -> tuple[int, float]:
        cmd = ffmpeg_cmd(info.url, self._part(), info.headers, self.ev.company.audio_track, readrate)
        self.capture_started.set()
        t0 = time.time()
        rc = await run_ffmpeg(cmd, self.pcm, self.stop, deadline)
        return rc, time.time() - t0

    async def capture_replay(self, src: str, deadline: float):
        if Path(src).exists() or MEDIA_EXT_RE.search(src):
            await self._ffmpeg(StreamInfo(src), deadline, readrate=self.args.speed)
            return
        async with Browser(self.ev, headed=self.args.headed) as br:
            self.ev.webcast_url = src
            info = await br.discover(until=time.time() + 180)
            if not info:
                raise RuntimeError(f"no media stream found on {src}")
            await self._ffmpeg(info, deadline, readrate=self.args.speed)

    async def capture_live(self, deadline: float):
        ev = self.ev
        alert_at = ev.start.timestamp() + 120
        give_up_at = ev.start.timestamp() + 20 * 60
        alerted = False
        while not self.stop.is_set() and time.time() < deadline:
            async with Browser(ev, headed=self.args.headed) as br:
                try:
                    info = await br.discover(until=min(alert_at if not alerted else give_up_at,
                                                       deadline))
                except Exception as e:
                    log.error("browser discovery error: %s", e)
                    info = None
                if not info:
                    if not alerted and time.time() >= alert_at:
                        alerted = True
                        deliver.alert(f"{ev.title}: capture has NOT started yet (no stream found). "
                                      f"Still trying; join manually if you can: "
                                      f"{ev.webcast_url or ev.company.ir_events_page}")
                        continue
                    if time.time() >= give_up_at:
                        break  # -> loopback fallback
                    continue
                rc, ran = await self._ffmpeg(info, deadline)
                if self.stop.is_set() or (rc == 0 and ran > 10 * 60):
                    return  # stream ended normally
                log.warning("stream ended after %.0fs (rc=%s); re-discovering", ran, rc)
                await asyncio.sleep(3)
        if self.stop.is_set() or time.time() >= deadline:
            return
        await self.capture_loopback(deadline)

    async def capture_loopback(self, deadline: float):
        log.warning("falling back to loopback audio capture of a visible browser window")
        try:
            src = LoopbackSource()
        except Exception as e:
            deliver.alert(f"{self.ev.title}: automatic capture FAILED ({e}). Manual join needed.")
            return
        deliver.alert(f"{self.ev.title}: using loopback fallback. Keep PC volume on, don't mute.")
        async with Browser(self.ev, headed=True) as br:
            await br.open()
            await br.poke()
            cmd = ffmpeg_cmd("", self._part(), pipe_input=src.pipe_format)
            self.capture_started.set()
            await run_ffmpeg(cmd, self.pcm, self.stop, deadline, stdin_feeder=src.feed)

    # ---------------------------------------------------------------- main
    async def run(self):
        ev, args = self.ev, self.args
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "DONE").unlink(missing_ok=True)
        log.info("event %s: %s", ev.id, ev.title)
        log.info("start: %s", fmt_times(ev.start))

        if not args.replay and not args.no_wait:
            wait = ev.start.timestamp() - 10 * 60 - time.time()
            if wait > 0:
                log.info("waiting %.0f min until T-10", wait / 60)
                await asyncio.sleep(wait)
        if not args.replay:
            deliver.alert(f"{ev.title}: pipeline alive, starting at {datetime.now():%H:%M} "
                          f"(call {fmt_times(ev.start)})")

        deadline = (time.time() + args.max_minutes * 60 if args.replay
                    else ev.end_deadline.timestamp() if not args.max_minutes
                    else time.time() + args.max_minutes * 60)

        tasks = [asyncio.create_task(self.watchdog())]
        if not args.no_docs and not load_saved_docs(docs_dir(ev.brief)):
            tasks.append(asyncio.create_task(self.docs_then_precall()))

        self.store.listeners.append(self.on_segment)
        stt = asyncio.create_task(stream_to_deepgram(self.pcm, ev.company, self.store,
                                                     base_offset=self.store.elapsed))
        try:
            if args.replay:
                await self.capture_replay(args.replay, deadline)
            else:
                await self.capture_live(deadline)
        finally:
            self.pcm.feed_eof()
            self.stop.set()
            try:
                await asyncio.wait_for(stt, timeout=90)
            except Exception as e:
                log.error("STT finish error: %s", e)
        for t in tasks:
            if not t.done() and t.get_coro().__name__ == "docs_then_precall":
                try:
                    await asyncio.wait_for(t, timeout=120)
                except Exception:
                    pass
            t.cancel()

        await self.finalize()

    async def docs_then_precall(self):
        ev = self.ev
        until = (time.time() + 300) if self.args.replay else ev.start.timestamp() + 30 * 60
        docs = await poll_docs(ev, docs_dir(ev.brief), until, ev.doc_match or None)
        if docs and ev.kind == "earnings_call" and not self.store.segments and not self.args.no_interim:
            await make_brief(ev.brief, "precall-numbers", draft=True, post=not self.args.no_post)

    async def finalize(self):
        ev = self.ev
        audio = concat_archives(self.parts, self.dir / "audio.m4a")
        if audio and not self.args.no_repass:
            try:
                log.info("re-transcribing archived audio (prerecorded pass)")
                segs = await asyncio.to_thread(transcribe_file, audio, ev.company)
                if segs:
                    TranscriptStore(self.dir, "transcript_final").replace_all(segs)
            except Exception as e:
                log.error("prerecorded re-pass failed, using live transcript: %s", e)
        (self.dir / "DONE").touch()
        if not self.args.no_docs:  # prepared remarks / deck are often posted at call start
            try:
                fresh = await asyncio.wait_for(find_docs(ev, ev.doc_match or None), timeout=180)
                if len(fresh) > len(load_saved_docs(docs_dir(ev.brief))):
                    await poll_docs(ev, docs_dir(ev.brief), 0, ev.doc_match or None)
            except Exception as e:
                log.warning("document refresh failed: %s", e)
        later =[e for e in brief_events(ev.brief) if e.start > ev.start]
        status = "final" if not later else f"final-{ev.kind}"
        path = await make_brief(ev.brief, status, post=not self.args.no_post)
        log.info("DONE: %s", path)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m ect.run_event")
    ap.add_argument("event_id", nargs="?")
    ap.add_argument("--replay", help="webcast page URL, media URL or local file to use instead of live")
    ap.add_argument("--speed", type=float, default=None, help="replay read rate (e.g. 4 = 4x realtime)")
    ap.add_argument("--max-minutes", type=float, default=None)
    ap.add_argument("--no-wait", action="store_true", help="start now instead of T-10 min")
    ap.add_argument("--no-post", action="store_true", help="local file only, no webhook")
    ap.add_argument("--no-docs", action="store_true")
    ap.add_argument("--no-interim", action="store_true")
    ap.add_argument("--no-repass", action="store_true", help="skip prerecorded re-transcription")
    ap.add_argument("--headed", action="store_true", help="show the browser window")
    ap.add_argument("--rebuild", metavar="BRIEF_ID", help="re-summarize saved transcripts/docs")
    args = ap.parse_args(argv)

    if args.rebuild:
        setup_logging(DATA_DIR / args.rebuild / "rebuild.log")
        asyncio.run(make_brief(args.rebuild, "rebuilt", post=not args.no_post))
        return
    if not args.event_id:
        ap.error("event_id is required")
    ev = get_event(args.event_id)
    if args.replay and args.max_minutes is None:
        args.max_minutes = 120
    setup_logging(ev.data_dir / "run.log")
    asyncio.run(Session(ev, args).run())


if __name__ == "__main__":
    main()

"""Deepgram speech-to-text: live websocket streaming plus a prerecorded re-pass.

Audio in: 16 kHz mono signed 16-bit little-endian PCM (what capture.py's ffmpeg emits).
Transcript out: TranscriptStore -> transcript.jsonl (one segment per line) + transcript.md.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlencode

import httpx
import websockets
from websockets.exceptions import InvalidStatus

from .config import Company, env

DG_LIVE = "wss://api.deepgram.com/v1/listen"
DG_REST = "https://api.deepgram.com/v1/listen"
SAMPLE_RATE = 16000
BYTES_PER_SEC = SAMPLE_RATE * 2
CHUNK = BYTES_PER_SEC // 10  # 100 ms

log = logging.getLogger("ect.stt")


@dataclass
class Segment:
    start: float  # seconds from start of capture
    end: float
    speaker: str
    text: str


def fmt_ts(sec: float) -> str:
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


class TranscriptStore:
    def __init__(self, directory: Path, name: str = "transcript"):
        directory.mkdir(parents=True, exist_ok=True)
        self.jsonl = directory / f"{name}.jsonl"
        self.md = directory / f"{name}.md"
        self.segments: list[Segment] = []
        if self.jsonl.exists():  # resume after a crash/restart
            for line in self.jsonl.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self.segments.append(Segment(**json.loads(line)))
        self.listeners: list = []

    def add(self, seg: Segment) -> None:
        if not seg.text.strip():
            return
        self.segments.append(seg)
        with self.jsonl.open("a", encoding="utf-8") as f:
            f.write(json.dumps(asdict(seg), ensure_ascii=False) + "\n")
        with self.md.open("a", encoding="utf-8") as f:
            f.write(f"[{fmt_ts(seg.start)}] {seg.speaker}: {seg.text}\n\n")
        for cb in self.listeners:
            cb(seg)

    def replace_all(self, segments: list[Segment]) -> None:
        self.segments = [s for s in segments if s.text.strip()]
        self.jsonl.write_text("".join(json.dumps(asdict(s), ensure_ascii=False) + "\n"
                                      for s in self.segments), encoding="utf-8")
        self.md.write_text(self.to_text(), encoding="utf-8")

    @property
    def elapsed(self) -> float:
        return self.segments[-1].end if self.segments else 0.0

    def to_text(self) -> str:
        """Merge consecutive same-speaker segments into readable paragraphs."""
        out: list[str] = []
        cur_spk, cur_start, buf = None, 0.0, []
        for s in self.segments:
            if s.speaker != cur_spk and buf:
                out.append(f"[{fmt_ts(cur_start)}] {cur_spk}: {' '.join(buf)}")
                buf = []
            if not buf:
                cur_spk, cur_start = s.speaker, s.start
            buf.append(s.text.strip())
        if buf:
            out.append(f"[{fmt_ts(cur_start)}] {cur_spk}: {' '.join(buf)}")
        return "\n\n".join(out) + ("\n" if out else "")


def dg_params(company: Company, live: bool, model: str | None = None) -> list[tuple[str, str]]:
    p = [
        ("model", model or company.stt_model),
        ("language", company.language),
        ("smart_format", "true"),
        ("punctuate", "true"),
        ("diarize", "true"),
    ]
    if live:
        p += [("encoding", "linear16"), ("sample_rate", str(SAMPLE_RATE)), ("channels", "1"),
              ("interim_results", "false"), ("endpointing", "300")]
    else:
        p += [("utterances", "true"), ("paragraphs", "true")]
    if (model or company.stt_model).startswith("nova-3"):
        p += [("keyterm", k) for k in company.keyterms[:100]]
    else:
        p += [("keywords", k) for k in company.keyterms[:100]]
    return p


def _speaker(words: list[dict]) -> str:
    c = Counter(w.get("speaker") for w in words if w.get("speaker") is not None)
    return f"Speaker {c.most_common(1)[0][0]}" if c else "Speaker ?"


def parse_live_result(msg: dict, offset: float) -> Segment | None:
    if msg.get("type") != "Results" or not msg.get("is_final"):
        return None
    alt = (msg.get("channel", {}).get("alternatives") or [{}])[0]
    text = (alt.get("transcript") or "").strip()
    if not text:
        return None
    start = offset + float(msg.get("start", 0.0))
    return Segment(start=start, end=start + float(msg.get("duration", 0.0)),
                   speaker=_speaker(alt.get("words") or []), text=text)


async def stream_to_deepgram(pcm: asyncio.StreamReader, company: Company, store: TranscriptStore,
                             base_offset: float = 0.0) -> None:
    """Send PCM from `pcm` to Deepgram live until EOF; reconnect on errors without losing position."""
    key = env("DEEPGRAM_API_KEY")
    if not key:
        raise RuntimeError("DEEPGRAM_API_KEY is not set (.env)")
    headers = {"Authorization": f"Token {key}"}
    model = company.stt_model
    bytes_sent = 0
    eof = False
    failures = 0

    while not eof:
        offset = base_offset + bytes_sent / BYTES_PER_SEC
        url = f"{DG_LIVE}?{urlencode(dg_params(company, live=True, model=model))}"
        try:
            async with websockets.connect(url, additional_headers=headers, max_size=None,
                                          ping_interval=20, open_timeout=15) as ws:
                log.info("Deepgram live connected (model=%s, lang=%s, offset=%.1fs)",
                         model, company.language, offset)
                failures = 0

                async def receiver():
                    async for raw in ws:
                        try:
                            msg = json.loads(raw)
                        except (TypeError, ValueError):
                            continue
                        seg = parse_live_result(msg, offset)
                        if seg:
                            store.add(seg)
                        elif msg.get("type") == "Error" or "err_code" in msg:
                            log.error("Deepgram error: %s", msg)

                recv_task = asyncio.create_task(receiver())
                try:
                    while True:
                        try:
                            chunk = await asyncio.wait_for(pcm.read(CHUNK * 2), timeout=8)
                        except TimeoutError:  # no audio (pre-roll/hold music gap): keep alive
                            await ws.send(json.dumps({"type": "KeepAlive"}))
                            continue
                        if not chunk:
                            eof = True
                            await ws.send(json.dumps({"type": "CloseStream"}))
                            break
                        await ws.send(chunk)
                        bytes_sent += len(chunk)
                    await asyncio.wait_for(recv_task, timeout=30)  # drain final results
                finally:
                    recv_task.cancel()
        except InvalidStatus as e:
            status = e.response.status_code
            if status == 400 and model != "nova-2":
                log.warning("Deepgram rejected model %s for %s (400); retrying with nova-2",
                            model, company.language)
                model = "nova-2"
                continue
            failures += 1
            log.error("Deepgram handshake failed: HTTP %s", status)
        except (OSError, websockets.ConnectionClosed, TimeoutError) as e:
            failures += 1
            log.warning("Deepgram connection dropped (%s); reconnecting", e)
        if not eof:
            if failures > 20:
                raise RuntimeError("Deepgram live failed repeatedly")
            await asyncio.sleep(min(2 * failures, 10))


def transcribe_file(audio_path: Path, company: Company, timeout: float = 600) -> list[Segment]:
    """Prerecorded re-pass on the archived audio: cleaner diarization and punctuation."""
    key = env("DEEPGRAM_API_KEY")
    url = f"{DG_REST}?{urlencode(dg_params(company, live=False))}"
    with audio_path.open("rb") as f:
        r = httpx.post(url, content=f, timeout=timeout,
                       headers={"Authorization": f"Token {key}", "Content-Type": "audio/aac"})
    if r.status_code == 400 and company.stt_model != "nova-2":
        url = f"{DG_REST}?{urlencode(dg_params(company, live=False, model='nova-2'))}"
        with audio_path.open("rb") as f:
            r = httpx.post(url, content=f, timeout=timeout,
                           headers={"Authorization": f"Token {key}", "Content-Type": "audio/aac"})
    r.raise_for_status()
    return parse_prerecorded(r.json())


def parse_prerecorded(data: dict) -> list[Segment]:
    utts = data.get("results", {}).get("utterances") or []
    return [Segment(start=float(u["start"]), end=float(u["end"]),
                    speaker=f"Speaker {u.get('speaker', '?')}", text=u.get("transcript", "").strip())
            for u in utts]

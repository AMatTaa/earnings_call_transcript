"""Webcast audio capture.

discover_stream(): headless Chromium opens the webcast page, fills the registration form if one
is shown, presses play, and watches network traffic for the HLS/DASH/MP4 media URL.

run_ffmpeg(): pulls that media URL (or a local file / direct URL for replays) with ffmpeg,
writing an archive copy (ADTS .aac, which survives a hard stop) and feeding 16 kHz mono PCM into
an asyncio.StreamReader that stt_stream consumes.

LoopbackSource: fallback when no media URL can be found (DRM, WebRTC players): plays the webcast
in a visible browser window and records the PC's speaker output (WASAPI loopback).
"""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import Event, env

log = logging.getLogger("ect.capture")

MEDIA_RE = re.compile(r"\.(m3u8|mpd)(\?|$)|\.(mp4|m4a|mp3|aac)(\?|$)", re.I)
MEDIA_CT_RE = re.compile(r"mpegurl|dash\+xml|audio/|video/mp4", re.I)
IGNORE_RE = re.compile(r"(doubleclick|google-analytics|googletagmanager|/ads?/|preroll|bumper)", re.I)
WEBCAST_LINK_RE = re.compile(r"webcast|listen|join (the )?(live|event)|watch|audio cast", re.I)
SUBMIT_RE = re.compile(r"^\s*(submit|register|join|enter|continue|access|watch|log ?in|sign ?in|"
                       r"launch|view|start)\b", re.I)
GUEST_RE = re.compile(r"continue without|as (a )?guest|guest access|skip (sign|log)", re.I)
PLAY_SELECTORS = ["button[aria-label*='play' i]", ".vjs-big-play-button", ".jw-icon-display",
                  "button[title*='play' i]", ".play-button", "[class*='PlayButton']"]


@dataclass
class StreamInfo:
    url: str
    headers: dict[str, str] = field(default_factory=dict)


# --------------------------------------------------------------------------------------------
# Browser discovery
# --------------------------------------------------------------------------------------------

FIELD_RULES = [  # (regex over name/id/placeholder/aria-label/label, env var or literal)
    (re.compile(r"e-?mail", re.I), "REG_EMAIL"),
    (re.compile(r"first.?name|given", re.I), "REG_FIRST_NAME"),
    (re.compile(r"last.?name|surname|family", re.I), "REG_LAST_NAME"),
    (re.compile(r"company|organi[sz]ation|firm|institution|affiliation", re.I), "REG_COMPANY"),
    (re.compile(r"title|job|position|role", re.I), "REG_TITLE"),
    (re.compile(r"^(full.?)?name$|your name", re.I), "_FULL_NAME"),
]


async def _describe(el) -> str:
    js = """e => {
      const lab = e.labels && e.labels.length ? e.labels[0].innerText : '';
      return [e.name, e.id, e.placeholder, e.getAttribute('aria-label'), lab].join(' ');
    }"""
    try:
        return await el.evaluate(js)
    except Exception:
        return ""


async def fill_registration(frame) -> bool:
    """Best-effort fill of a webcast registration form. Returns True if it submitted something."""
    filled = 0
    try:
        inputs = await frame.query_selector_all("input:not([type=hidden]):not([type=checkbox])"
                                                ":not([type=radio]):not([type=submit])")
    except Exception:
        return False
    for el in inputs:
        try:
            if not await el.is_visible() or (await el.input_value()):
                continue
            desc = await _describe(el)
            for rx, key in FIELD_RULES:
                if rx.search(desc):
                    val = (f"{env('REG_FIRST_NAME')} {env('REG_LAST_NAME')}".strip()
                           if key == "_FULL_NAME" else env(key))
                    if val:
                        await el.fill(val)
                        filled += 1
                    break
        except Exception:
            continue
    if not filled:
        return False
    for sel in await frame.query_selector_all("select"):
        try:
            if await sel.is_visible():
                opts = await sel.evaluate("s => Array.from(s.options).map(o => o.value)")
                pick = next((o for o in opts if re.search(r"analyst|other|research", o, re.I)), None)
                pick = pick or next((o for o in opts if o), None)
                if pick:
                    await sel.select_option(pick)
        except Exception:
            pass
    for cb in await frame.query_selector_all("input[type=checkbox][required]"):
        try:
            if await cb.is_visible() and not await cb.is_checked():
                await cb.check()
        except Exception:
            pass
    for btn in await frame.query_selector_all("button, input[type=submit], a[role=button]"):
        try:
            label = (await btn.inner_text()) or (await btn.get_attribute("value")) or ""
            if await btn.is_visible() and SUBMIT_RE.search(label):
                await btn.click()
                log.info("registration form submitted (%d fields)", filled)
                return True
        except Exception:
            continue
    return False


async def _press_play(page) -> None:
    for frame in page.frames:
        for sel in PLAY_SELECTORS:
            try:
                el = await frame.query_selector(sel)
                if el and await el.is_visible():
                    await el.click(timeout=2000)
            except Exception:
                pass
        try:
            await frame.evaluate("() => document.querySelectorAll('video,audio')"
                                 ".forEach(m => { m.muted = false; m.play().catch(()=>{}); })")
        except Exception:
            pass


async def _find_webcast_link(page, event: Event) -> str | None:
    anchors = await page.evaluate("""() => Array.from(document.querySelectorAll('a'))
        .map(a => [a.innerText.trim(), a.href]).filter(x => x[1])""")
    best = None
    for text, href in anchors:
        blob = f"{text} {href}"
        if WEBCAST_LINK_RE.search(blob):
            want = (r"financial call|earnings call|quarter" if event.kind == "earnings_call"
                    else r"analyst")
            avoid = r"analyst" if event.kind == "earnings_call" else r"financial call"
            score = (2 * bool(re.search(want, blob, re.I)) - 2 * bool(re.search(avoid, blob, re.I))
                     + bool(re.search(r"webcast", blob, re.I)))
            if best is None or score > best[0]:
                best = (score, href)
    return best[1] if best else None


class Browser:
    """Keeps the webcast page open for the whole capture (some players expire the stream token
    when the page goes away)."""

    def __init__(self, event: Event, headed: bool = False):
        self.event, self.headed = event, headed
        self.media: list[StreamInfo] = []
        self._pw = self._browser = self.context = self.page = None

    async def __aenter__(self):
        from playwright.async_api import async_playwright
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=not self.headed, args=["--autoplay-policy=no-user-gesture-required"])
        self.context = await self._browser.new_context()
        self.context.on("request", self._on_request)
        self.context.on("response", self._on_response)
        self.page = await self.context.new_page()
        self.context.on("page", lambda p: setattr(self, "page", p))  # follow popups
        return self

    async def __aexit__(self, *exc):
        try:
            await self._browser.close()
        finally:
            await self._pw.stop()

    def _record(self, url: str, req) -> None:
        if IGNORE_RE.search(url) or any(m.url == url for m in self.media):
            return
        h = {"User-Agent": req.headers.get("user-agent", "Mozilla/5.0")}
        if req.headers.get("referer"):
            h["Referer"] = req.headers["referer"]
        self.media.append(StreamInfo(url=url, headers=h))
        log.info("media request seen: %s", url[:160])

    def _on_request(self, req):
        if MEDIA_RE.search(req.url.split("#")[0]):
            self._record(req.url, req)

    def _on_response(self, resp):
        if MEDIA_CT_RE.search(resp.headers.get("content-type", "")) and not resp.url.endswith(".ts"):
            self._record(resp.url, resp.request)

    def best(self) -> StreamInfo | None:
        # Prefer a master playlist, then any playlist, then progressive files.
        for pat in (r"\.m3u8", r"\.mpd", r"."):
            for m in self.media:
                if re.search(pat, m.url, re.I) and not re.search(r"\.ts(\?|$)", m.url):
                    return m
        return None

    async def cookie_header(self, url: str) -> str:
        cookies = await self.context.cookies(url)
        return "; ".join(f"{c['name']}={c['value']}" for c in cookies)

    async def open(self) -> None:
        ev = self.event
        target = ev.webcast_url or ev.company.ir_events_page
        log.info("opening %s", target)
        await self.page.goto(target, wait_until="domcontentloaded", timeout=60000)
        await asyncio.sleep(5)
        if not ev.webcast_url:
            link = await _find_webcast_link(self.page, ev)
            if link:
                log.info("found webcast link on IR page: %s", link)
                await self.page.goto(link, wait_until="domcontentloaded", timeout=60000)
                await asyncio.sleep(5)
            else:
                log.warning("no webcast link found on %s", target)

    async def _click_guest(self) -> bool:
        for frame in self.page.frames:
            for btn in await frame.query_selector_all("button, a, [role=button]"):
                try:
                    if await btn.is_visible() and GUEST_RE.search(await btn.inner_text() or ""):
                        await btn.click()
                        log.info("clicked guest/continue button")
                        await asyncio.sleep(3)
                        return True
                except Exception:
                    continue
        return False

    async def poke(self) -> None:
        await self._click_guest()
        for frame in self.page.frames:
            if await fill_registration(frame):
                await asyncio.sleep(5)
                break
        await _press_play(self.page)

    async def discover(self, until: float, reload_every: float = 120) -> StreamInfo | None:
        """Poll (registration, play, reload) until a media URL shows up or `until` (epoch s)."""
        await self.open()
        last_reload = time.time()
        while time.time() < until:
            await self.poke()
            for _ in range(10):
                if self.best():
                    info = self.best()
                    cookie = await self.cookie_header(info.url)
                    if cookie:
                        info.headers["Cookie"] = cookie
                    return info
                await asyncio.sleep(1)
            if time.time() - last_reload > reload_every:
                log.info("no stream yet; reloading player page")
                try:
                    await self.page.reload(wait_until="domcontentloaded", timeout=60000)
                except Exception as e:
                    log.warning("reload failed: %s", e)
                last_reload = time.time()
        return None


# --------------------------------------------------------------------------------------------
# ffmpeg
# --------------------------------------------------------------------------------------------

def ffmpeg_bin() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise RuntimeError("ffmpeg not found on PATH")
    return path


def ffmpeg_cmd(src: str, archive: Path, headers: dict[str, str] | None = None,
               audio_track: int = 0, readrate: float | None = None, pipe_input: str | None = None
               ) -> list[str]:
    cmd = [ffmpeg_bin(), "-hide_banner", "-loglevel", "warning", "-nostdin"]
    if pipe_input:  # raw PCM on stdin, e.g. "s16le:48000:2"
        fmt, rate, ch = pipe_input.split(":")
        cmd = [ffmpeg_bin(), "-hide_banner", "-loglevel", "warning",
               "-f", fmt, "-ar", rate, "-ac", ch, "-i", "pipe:0"]
        amap = "0:a:0"
    else:
        if readrate:
            cmd += ["-readrate", str(readrate)]
        if src.startswith("http"):
            cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_on_network_error", "1",
                    "-reconnect_delay_max", "5", "-rw_timeout", "30000000"]
            if headers:
                ua = headers.get("User-Agent")
                if ua:
                    cmd += ["-user_agent", ua]
                rest = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if k != "User-Agent")
                if rest:
                    cmd += ["-headers", rest]
        cmd += ["-i", src]
        amap = f"0:a:{audio_track}?"
    cmd += ["-map", amap, "-vn", "-c:a", "aac", "-b:a", "96k", "-f", "adts", "-y", str(archive),
            "-map", amap, "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"]
    return cmd


async def run_ffmpeg(cmd: list[str], pcm_out: asyncio.StreamReader, stop: asyncio.Event,
                     deadline: float, stdin_feeder=None) -> int:
    """Run ffmpeg, pump its PCM stdout into `pcm_out` (without EOF). Returns exit code."""
    log.info("ffmpeg: %s", " ".join(c if len(c) < 120 else c[:117] + "..." for c in cmd))
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.PIPE if stdin_feeder else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    feeder = asyncio.create_task(stdin_feeder(proc.stdin)) if stdin_feeder else None

    async def pump():
        while chunk := await proc.stdout.read(16000):
            pcm_out.feed_data(chunk)

    async def errlog():
        async for line in proc.stderr:
            s = line.decode(errors="replace").strip()
            if s:
                log.debug("ffmpeg: %s", s)

    pump_t, err_t = asyncio.create_task(pump()), asyncio.create_task(errlog())
    while proc.returncode is None:
        if stop.is_set() or time.time() > deadline:
            log.info("stopping ffmpeg (%s)", "stop requested" if stop.is_set() else "deadline")
            try:
                proc.stdin and proc.stdin.write(b"q")
            except Exception:
                pass
            proc.terminate()
            break
        try:
            await asyncio.wait_for(proc.wait(), timeout=1)
        except TimeoutError:
            pass
    await proc.wait()
    await asyncio.gather(pump_t, err_t, return_exceptions=True)
    if feeder:
        feeder.cancel()
    log.info("ffmpeg exited with %s", proc.returncode)
    return proc.returncode


def concat_archives(parts: list[Path], out: Path) -> Path | None:
    """Join ADTS parts (byte concat is valid for ADTS) and remux to .m4a."""
    parts = [p for p in parts if p.exists() and p.stat().st_size > 0]
    if not parts:
        return None
    joined = out.with_suffix(".aac")
    with joined.open("wb") as w:
        for p in parts:
            w.write(p.read_bytes())
    import subprocess
    subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(joined),
                    "-c", "copy", str(out)], check=False)
    return joined


# --------------------------------------------------------------------------------------------
# Loopback fallback
# --------------------------------------------------------------------------------------------

class LoopbackSource:
    """Records the default speaker output (WASAPI loopback) via pyaudiowpatch.
    The webcast must be playing audibly in a (headed) browser on this PC."""

    def __init__(self):
        try:
            import pyaudiowpatch as pyaudio  # noqa: F401
        except ImportError as e:
            raise RuntimeError("loopback fallback needs: pip install pyaudiowpatch") from e
        self.pyaudio = pyaudio
        self.pa = pyaudio.PyAudio()
        wasapi = self.pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        spk = self.pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
        dev = next((d for d in self.pa.get_loopback_device_info_generator()
                    if spk["name"] in d["name"]), None)
        if dev is None:
            raise RuntimeError("no WASAPI loopback device found")
        self.dev = dev
        self.rate = int(dev["defaultSampleRate"])
        self.channels = int(dev["maxInputChannels"])

    @property
    def pipe_format(self) -> str:
        return f"s16le:{self.rate}:{self.channels}"

    async def feed(self, stdin) -> None:
        q: asyncio.Queue[bytes] = asyncio.Queue()
        loop = asyncio.get_running_loop()
        stop = threading.Event()
        stream = self.pa.open(format=self.pyaudio.paInt16, channels=self.channels, rate=self.rate,
                              input=True, input_device_index=self.dev["index"],
                              frames_per_buffer=self.rate // 10)

        def reader():
            while not stop.is_set():
                data = stream.read(self.rate // 10, exception_on_overflow=False)
                loop.call_soon_threadsafe(q.put_nowait, data)

        t = threading.Thread(target=reader, daemon=True)
        t.start()
        try:
            while True:
                stdin.write(await q.get())
                await stdin.drain()
        finally:
            stop.set()
            stream.close()
            stdin.close()

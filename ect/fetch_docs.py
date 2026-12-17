"""Fetch the official documents (press release, prepared remarks, slides) as text.

Numbers in the brief come from these documents first, not from speech-to-text.
Sources, in order: event.docs (direct URLs) -> links found on the company's IR news/events pages
that match company.doc_link_patterns and the event's doc_match regex.
"""
from __future__ import annotations

import asyncio
import io
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
from pypdf import PdfReader

from .config import Event

log = logging.getLogger("ect.docs")
# Date announcements, risk-factor filings, and generic event pages are never the results documents.
DOC_EXCLUDE_RE = re.compile(r"to report .{0,40}results on|announces (date|conference call)|"
                            r"risk factors|conference call (date|details)|^skip to", re.I)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36"


@dataclass
class Doc:
    title: str
    url: str
    text: str


def pdf_text(data: bytes) -> str:
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((p.extract_text() or "") for p in reader.pages)


async def _page_text(context, url: str) -> str:
    page = await context.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await asyncio.sleep(4)
        for sel in ("article", "main", ".module_body", "body"):
            el = await page.query_selector(sel)
            if el:
                txt = (await el.inner_text()).strip()
                if len(txt) > 500 or sel == "body":
                    return txt
        return ""
    finally:
        await page.close()


async def fetch_one(context, url: str, title: str = "") -> Doc | None:
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=60, headers={"User-Agent": UA}) as c:
            r = await c.get(url)
        ct = r.headers.get("content-type", "")
        if r.status_code == 200 and ("pdf" in ct or url.lower().split("?")[0].endswith(".pdf")):
            text = pdf_text(r.content)
        else:
            text = await _page_text(context, url)
    except Exception as e:
        log.warning("could not fetch %s: %s", url, e)
        return None
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return Doc(title=title or url, url=url, text=text) if len(text) > 300 else None


async def _candidate_links(context, page_url: str, patterns: list[str]) -> list[tuple[str, str]]:
    page = await context.new_page()
    try:
        await page.goto(page_url, wait_until="domcontentloaded", timeout=60000)
        await asyncio.sleep(6)
        anchors = await page.evaluate("""() => Array.from(document.querySelectorAll('a'))
            .map(a => [a.innerText.trim().replace(/\\s+/g,' '), a.href]).filter(x => x[1])""")
    except Exception as e:
        log.warning("could not scan %s: %s", page_url, e)
        return []
    finally:
        await page.close()
    out, seen = [], set()
    for text, href in anchors:  # DOM order ~ newest first on IR pages
        if href in seen or href.startswith(("javascript", "mailto")):
            continue
        if any(re.search(p, f"{text} {href}") for p in patterns):
            seen.add(href)
            out.append((text, href))
    return out


async def find_docs(event: Event, doc_match: str | None = None, limit: int = 4) -> list[Doc]:
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        context = await browser.new_context(user_agent=UA)
        try:
            docs: list[Doc] = []
            for url in event.docs:
                d = await fetch_one(context, url)
                if d:
                    docs.append(d)
            if docs:
                return docs
            co = event.company
            seen: set[str] = set()
            for page_url in filter(None, (co.ir_news_page, co.ir_events_page)):
                links = [(t, h) for t, h in await _candidate_links(context, page_url, co.doc_link_patterns)
                         if h not in seen and not DOC_EXCLUDE_RE.search(t)]
                if doc_match:  # cheap pass: links whose own text/href names the right quarter
                    strong = [(t, h) for t, h in links if re.search(doc_match, f"{t} {h}")]
                    links = strong + [x for x in links if x not in strong][:6]
                for text, href in links[:12]:
                    seen.add(href)
                    d = await fetch_one(context, href, text)
                    if not d or DOC_EXCLUDE_RE.search(d.text[:300]):
                        continue
                    if doc_match and not re.search(doc_match, d.title + "\n" + d.text[:3000]):
                        log.info("skip (doc_match mismatch, likely old): %s", text[:80])
                        continue
                    docs.append(d)
                    if len(docs) >= limit:
                        return docs
            return docs
        finally:
            await browser.close()


async def poll_docs(event: Event, out_dir: Path, until: float, doc_match: str | None,
                    interval: float = 60) -> list[Doc]:
    """Retry until documents are published (press release usually ~30 min before the call)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    while True:
        docs = await find_docs(event, doc_match)
        if docs:
            for i, d in enumerate(docs):
                (out_dir / f"doc{i + 1}.txt").write_text(f"{d.title}\n{d.url}\n\n{d.text}", encoding="utf-8")
            log.info("documents found: %s", [d.title[:60] for d in docs])
            return docs
        if time.time() > until:
            log.warning("no documents found before deadline")
            return []
        log.info("documents not published yet; retrying in %ss", interval)
        await asyncio.sleep(interval)


def load_saved_docs(out_dir: Path) -> list[Doc]:
    docs = []
    for p in sorted(out_dir.glob("doc*.txt")):
        title, url, *rest = p.read_text(encoding="utf-8").split("\n", 2)
        docs.append(Doc(title=title, url=url, text=rest[-1] if rest else ""))
    return docs

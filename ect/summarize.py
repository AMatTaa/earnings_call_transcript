"""Build the key-point brief with Claude from official documents + call transcripts."""
from __future__ import annotations

import logging
from dataclasses import dataclass

import anthropic

from .config import PROMPTS_DIR, Event, fmt_times
from .fetch_docs import Doc

log = logging.getLogger("ect.summarize")

FINAL_MODEL = "claude-opus-5-5"
DRAFT_MODEL = "claude-sonnet-5-5"   # interim drafts during the call (faster)


@dataclass
class SessionTranscript:
    event: Event
    text: str        # formatted "[mm:ss] Speaker N: ..." paragraphs
    complete: bool   # False while the call is still running


def build_user_message(events: list[Event], docs: list[Doc], transcripts: list[SessionTranscript],
                       status: str) -> str:
    ev0 = events[0]
    co = ev0.company
    parts = [
        f"COMPANY: {co.name} ({co.ticker})",
        "EVENTS: " + "; ".join(f"{e.title} at {fmt_times(e.start)}" for e in events),
        f"BRIEF STATUS: {status}",
    ]
    if co.speakers:
        parts.append("KNOWN EXECUTIVES: " + "; ".join(co.speakers))
    if docs:
        for i, d in enumerate(docs, 1):
            parts.append(f'<official_document index="{i}" title="{d.title}" url="{d.url}">\n'
                         f"{d.text}\n</official_document>")
    else:
        parts.append("OFFICIAL DOCUMENTS: none available yet. All numbers must carry ⚠.")
    for t in transcripts:
        state = "complete" if t.complete else "IN PROGRESS (partial, call still running)"
        parts.append(f'<transcript event="{t.event.title}" kind="{t.event.kind}" state="{state}">\n'
                     f"{t.text or '(no speech captured yet)'}\n</transcript>")
    if not transcripts:
        parts.append("TRANSCRIPTS: none yet (pre-call). Produce only the TL;DR, Headline numbers "
                     "and Guidance sections from the documents; omit the other sections.")
    parts.append("Write the brief now, following the system instructions exactly.")
    return "\n\n".join(parts)


def write_brief(events: list[Event], docs: list[Doc], transcripts: list[SessionTranscript],
                status: str, draft: bool = False) -> str:
    system = (PROMPTS_DIR / "memory_earnings.md").read_text(encoding="utf-8")
    user = build_user_message(events, docs, transcripts, status)
    client = anthropic.Anthropic(max_retries=4)
    model = DRAFT_MODEL if draft else FINAL_MODEL
    log.info("calling %s for %s brief (%d chars of input)", model, status, len(user))
    with client.beta.messages.stream(
        model=model,
        max_tokens=32000,
        system=system,
        messages=[{"role": "user", "content": user}],
        thinking={"type": "adaptive"},
        output_config={"effort": "medium" if draft else "high"},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    ) as stream:
        msg = stream.get_final_message()
    if msg.stop_reason == "refusal":
        raise RuntimeError(f"model declined the request: {msg.stop_details}")
    text = "".join(b.text for b in msg.content if b.type == "text").strip()
    if msg.stop_reason == "max_tokens":
        text += "\n\n_(truncated: output limit reached)_"
    log.info("brief ready (%d chars, model=%s, in=%s out=%s tokens)", len(text), msg.model,
             msg.usage.input_tokens, msg.usage.output_tokens)
    return text

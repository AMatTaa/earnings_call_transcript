"""Delivery: local Markdown file (always) + Slack or Teams incoming webhook (if WEBHOOK_URL set)."""
from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path

import httpx

from .config import KST, OUT_DIR, env

log = logging.getLogger("ect.deliver")
SLACK_LIMIT = 38000   # Slack text hard limit is 40k chars
TEAMS_LIMIT = 24000   # Teams card payload limit is ~28 KB


def save_brief(brief_id: str, status: str, text: str) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(KST).strftime("%Y%m%d_%H%M")
    path = OUT_DIR / f"{brief_id}_{status}_{stamp}.md"
    path.write_text(text, encoding="utf-8")
    (OUT_DIR / f"{brief_id}_LATEST.md").write_text(text, encoding="utf-8")
    log.info("saved %s", path)
    return path


def md_to_slack(md: str) -> str:
    out = []
    in_table = False
    for line in md.splitlines():
        if line.strip().startswith("|"):
            if re.match(r"^\s*\|[\s:\-|]+\|\s*$", line):
                continue  # separator row
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if not in_table:
                out.append("```")
                in_table = True
            out.append(" | ".join(cells))
            continue
        if in_table:
            out.append("```")
            in_table = False
        m = re.match(r"^(#{1,6})\s+(.*)", line)
        if m:
            line = f"*{m.group(2).strip()}*"
        line = re.sub(r"\*\*(.+?)\*\*", r"*\1*", line)
        line = re.sub(r"^(\s*)[-*]\s+", r"\1• ", line)
        line = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"<\2|\1>", line)
        out.append(line)
    if in_table:
        out.append("```")
    return "\n".join(out)


def _truncate(text: str, limit: int, local_path: Path | None) -> str:
    if len(text) <= limit:
        return text
    note = f"\n\n…(truncated; full brief: {local_path})" if local_path else "\n\n…(truncated)"
    return text[: limit - len(note)] + note


def build_payload(url: str, text_md: str, local_path: Path | None = None) -> dict:
    if "hooks.slack.com" in url:
        return {"text": _truncate(md_to_slack(text_md), SLACK_LIMIT, local_path), "mrkdwn": True}
    # Teams (Workflows "post to channel when a webhook request is received") expects an Adaptive Card.
    body = _truncate(text_md, TEAMS_LIMIT, local_path)
    return {
        "type": "message",
        "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": {
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                "type": "AdaptiveCard", "version": "1.4",
                "body": [{"type": "TextBlock", "text": body, "wrap": True}],
            },
        }],
    }


def post(text_md: str, local_path: Path | None = None) -> bool:
    url = env("WEBHOOK_URL")
    if not url:
        log.info("WEBHOOK_URL not set; local file only")
        return False
    try:
        r = httpx.post(url, json=build_payload(url, text_md, local_path), timeout=30)
        r.raise_for_status()
        log.info("posted to webhook (%s)", r.status_code)
        return True
    except Exception as e:
        log.error("webhook post failed: %s", e)
        return False


def alert(message: str) -> None:
    """Short operational message (pipeline alive / capture failed)."""
    log.warning("ALERT: %s", message)
    post(f"⚙️ {message}")


def publish(brief_id: str, status: str, text: str) -> Path:
    path = save_brief(brief_id, status, text)
    post(text, path)
    return path

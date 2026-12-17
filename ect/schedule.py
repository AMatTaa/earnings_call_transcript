"""List upcoming events for the Windows Task Scheduler script.

python -m ect.schedule          -> human-readable table (KST / PT / ET)
python -m ect.schedule --json   -> JSON consumed by scripts/schedule_events.ps1
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta

from .config import KST, ROOT, fmt_times, load_events

LEAD_MINUTES = 35  # task fires T-35: docs polling starts, run_event waits until T-10 to join


def upcoming(now: datetime | None = None, lead: int = LEAD_MINUTES) -> list[dict]:
    now = now or datetime.now(KST)
    out = []
    for ev in load_events():
        fire = ev.start - timedelta(minutes=lead)
        if ev.end_deadline <= now:
            continue
        out.append({
            "id": ev.id,
            "title": ev.title,
            "task_name": f"ECT_{ev.id}",
            "fire_local": fire.astimezone().strftime("%Y-%m-%dT%H:%M:%S"),  # this PC's clock
            "start": fmt_times(ev.start),
            "python": str(ROOT / ".venv" / "Scripts" / "python.exe"),
            "workdir": str(ROOT),
            "args": f"-m ect.run_event {ev.id}",
        })
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    items = upcoming()
    if a.json:
        print(json.dumps(items))
        return
    for it in items:
        print(f"{it['id']:<28} task fires {it['fire_local']} (PC time) | call {it['start']}")
    if not items:
        print("no upcoming events in config/events.yaml")


if __name__ == "__main__":
    main()

"""Config loading: companies, events, paths, env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"
OUT_DIR = ROOT / "out"
PROMPTS_DIR = ROOT / "prompts"

KST = ZoneInfo("Asia/Seoul")
PT = ZoneInfo("America/Los_Angeles")
ET = ZoneInfo("America/New_York")

load_dotenv(ROOT / ".env")


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


@dataclass
class Company:
    key: str
    name: str
    ticker: str = ""
    ir_events_page: str = ""
    ir_news_page: str = ""
    language: str = "en"
    stt_model: str = "nova-3"
    audio_track: int = 0
    speakers: list[str] = field(default_factory=list)
    keyterms: list[str] = field(default_factory=list)
    doc_link_patterns: list[str] = field(default_factory=list)


@dataclass
class Event:
    id: str
    brief: str
    company: Company
    kind: str
    title: str
    start: datetime  # tz-aware
    webcast_url: str = ""
    docs: list[str] = field(default_factory=list)
    doc_match: str = ""   # regex the right press release must contain (filters out old ones)
    max_minutes: int = 90

    @property
    def data_dir(self) -> Path:
        return DATA_DIR / self.id

    @property
    def end_deadline(self) -> datetime:
        return self.start + timedelta(minutes=self.max_minutes)


def parse_start(value, tz: str | None = None) -> datetime:
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    if dt.tzinfo is None:
        if not tz:
            raise ValueError(f"start time {value!r} has no timezone; add an offset or a 'tz' key")
        dt = dt.replace(tzinfo=ZoneInfo(tz))
    return dt


def load_companies(path: Path | None = None) -> dict[str, Company]:
    raw = yaml.safe_load((path or CONFIG_DIR / "companies.yaml").read_text(encoding="utf-8")) or {}
    return {k: Company(key=k, **v) for k, v in raw.items()}


def load_events(path: Path | None = None, companies: dict[str, Company] | None = None) -> list[Event]:
    companies = companies or load_companies()
    raw = yaml.safe_load((path or CONFIG_DIR / "events.yaml").read_text(encoding="utf-8")) or []
    events = []
    for e in raw:
        e = dict(e)
        ckey = e.pop("company")
        if ckey not in companies:
            raise KeyError(f"event {e.get('id')}: unknown company {ckey!r}")
        start = parse_start(e.pop("start"), e.pop("tz", None))
        events.append(Event(company=companies[ckey], start=start, **e))
    ids = [ev.id for ev in events]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate event ids in events.yaml")
    return events


def get_event(event_id: str) -> Event:
    for ev in load_events():
        if ev.id == event_id:
            return ev
    raise KeyError(f"no event {event_id!r} in config/events.yaml")


def fmt_times(dt: datetime) -> str:
    """'06:30 KST Fri 18 Dec | 13:30 PT Thu 17 Dec | 16:30 ET'"""
    k, p, e = dt.astimezone(KST), dt.astimezone(PT), dt.astimezone(ET)
    return (f"{k:%H:%M} KST {k:%a %d %b} | {p:%H:%M} {p.tzname()} {p:%a %d %b} | "
            f"{e:%H:%M} {e.tzname()}")

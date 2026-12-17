from datetime import datetime
from pathlib import Path

import pytest

from ect import deliver
from ect.capture import ffmpeg_cmd
from ect.config import KST, PT, load_companies, load_events, parse_start, fmt_times
from ect.run_event import END_RE, QA_RE
from ect.stt_stream import (Segment, TranscriptStore, dg_params, parse_live_result,
                            parse_prerecorded)
from ect.summarize import SessionTranscript, build_user_message
from ect.fetch_docs import Doc


def test_config_loads_and_micron_times():
    evs = {e.id: e for e in load_events()}
    call = evs["micron-fq1-27-call"]
    assert call.company.key == "micron"
    assert call.start.astimezone(PT) == datetime(2026, 12, 17, 13, 30, tzinfo=PT)
    assert evs["micron-fq1-27-analyst"].start.astimezone(PT).hour == 15
    assert "06:30 KST" in fmt_times(call.start) and "13:30 PST" in fmt_times(call.start)


def test_all_companies_valid():
    cos = load_companies()
    assert {"micron", "sandisk", "skhynix", "samsung", "kioxia"} <= set(cos)


def test_naive_start_needs_tz():
    with pytest.raises(ValueError):
        parse_start("2026-12-18T06:30:00")
    assert parse_start("2026-12-18T06:30:00", "Asia/Seoul").utcoffset().total_seconds() == 9 * 3600


def test_doc_match_selects_current_quarter():
    import re
    pat = next(e for e in load_events() if e.id == "micron-fq1-27-call").doc_match
    assert re.search(pat, "Micron Technology, Inc. Reports Results for the First Quarter of Fiscal 2027")
    assert re.search(pat, "Micron Technology, Inc. Reports Record Fiscal First-Quarter 2027 Results")
    assert re.search(pat, "Q1 2027 Prepared Remarks")
    assert re.search(pat, "Q1-FY27-Prepared-Remarks.pdf")
    assert not re.search(pat, "Micron Reports Record Fiscal Fourth-Quarter and Full-Year 2026 Results")
    assert not re.search(pat, "Micron Technology to Report Fiscal First Quarter Results on December 17, 2026")
    assert not re.search(pat, "Q4 2026 Earnings Deck")


def test_live_result_parsing_and_store(tmp_path: Path):
    msg = {"type": "Results", "is_final": True, "start": 10.0, "duration": 3.0,
           "channel": {"alternatives": [{"transcript": "HBM revenue grew.",
                                         "words": [{"speaker": 1}, {"speaker": 1}, {"speaker": 0}]}]}}
    seg = parse_live_result(msg, offset=100.0)
    assert seg == Segment(110.0, 113.0, "Speaker 1", "HBM revenue grew.")
    assert parse_live_result({**msg, "is_final": False}, 0) is None
    store = TranscriptStore(tmp_path)
    store.add(seg)
    store.add(Segment(113, 115, "Speaker 1", "Strongly."))
    store.add(Segment(116, 118, "Speaker 2", "Question."))
    txt = store.to_text()
    assert "[01:50] Speaker 1: HBM revenue grew. Strongly." in txt and "Speaker 2: Question." in txt
    assert len(TranscriptStore(tmp_path).segments) == 3  # reload after restart


def test_prerecorded_parse():
    data = {"results": {"utterances": [{"start": 1, "end": 2, "speaker": 0, "transcript": "Hi"}]}}
    assert parse_prerecorded(data) == [Segment(1.0, 2.0, "Speaker 0", "Hi")]


def test_dg_params_keyterms():
    co = load_companies()["micron"]
    p = dg_params(co, live=True)
    assert ("keyterm", "HBM3E") in p and ("encoding", "linear16") in p
    assert ("keywords", "HBM3E") in dg_params(co, live=False, model="nova-2")


def test_triggers():
    assert QA_RE.search("Operator, we will now open the call for questions.")
    assert QA_RE.search("Our first question comes from Tim Arcuri with UBS.")
    assert END_RE.search("This concludes today's call. You may now disconnect.")
    assert not END_RE.search("We concluded the quarter strongly.")


def test_slack_and_teams_payloads():
    md = "# Title\n**TL;DR**\n- one\n| a | b |\n|---|---|\n| 1 | 2 |\n[x](https://e.com)"
    s = deliver.build_payload("https://hooks.slack.com/services/X", md)["text"]
    assert "*Title*" in s and "• one" in s and "1 | 2" in s and "<https://e.com|x>" in s
    t = deliver.build_payload("https://prod.westus.logic.azure.com/workflows/x", md)
    assert t["attachments"][0]["content"]["body"][0]["text"].startswith("# Title")
    long = deliver.build_payload("https://hooks.slack.com/x", "a" * 50000, Path("out/x.md"))["text"]
    assert len(long) <= deliver.SLACK_LIMIT and "truncated" in long


def test_ffmpeg_cmd_headers(tmp_path):
    cmd = ffmpeg_cmd("https://x/master.m3u8", tmp_path / "a.aac",
                     {"User-Agent": "UA", "Referer": "https://ir"}, audio_track=1, readrate=4)
    assert cmd[cmd.index("-readrate") + 1] == "4"
    assert "Referer: https://ir\r\n" in cmd and "0:a:1?" in cmd and cmd[-1] == "pipe:1"


def test_user_message_marks_missing_docs():
    ev = load_events()[0]
    msg = build_user_message([ev], [], [SessionTranscript(ev, "[00:01] Speaker 0: hi", False)], "draft")
    assert "none available yet" in msg and "IN PROGRESS" in msg
    msg2 = build_user_message([ev], [Doc("PR", "u", "Revenue $10B")], [], "precall")
    assert "<official_document" in msg2 and "pre-call" in msg2

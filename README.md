# Earnings-call capture → transcript → key-point brief

Unattended pipeline for memory-maker earnings calls (Micron, Sandisk, SK hynix, Samsung, Kioxia).
It joins the public IR webcast, transcribes it live (Deepgram), pulls the official press release,
prepared remarks and deck, and has Claude write an expert brief. The brief goes to Slack/Teams and to `out/`.

Timeline for a call at T:
| When | What |
|---|---|
| T-35 min | Scheduled task wakes the PC, posts "pipeline alive", starts polling the IR site for documents |
| docs published (~T-30) | **precall-numbers** brief built from the press release only |
| T-10 | Joins the webcast (Q4 player: "Continue without account" → guest registration → play) |
| Q&A starts / T+25 | **draft** brief (prepared remarks + docs) |
| "this concludes the call" +60 s | Stops capture; prerecorded re-transcription (~1 min); re-checks docs (deck, prepared remarks) |
| ~T+65 | **final** brief. The analyst webcast later produces a combined brief with an "Analyst call additions" section |

## One-time setup
```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m playwright install chromium
copy .env.example .env     # then fill it in (Deepgram key, Claude key, webhook, registration name/email/company)
.venv\Scripts\python -m pytest -q
```
`jiter` is pinned to 0.19.0 because Windows Smart App Control blocks the 0.20.x DLL on this PC.

## Each quarter
1. Add the events to `config/events.yaml`. Copy the webcast links from the IR events page and set a `doc_match`
   regex that only the new quarter's documents match.
2. `python -m ect.schedule` shows the call times in KST, PT and ET. Then register the tasks:
   `powershell -ExecutionPolicy Bypass -File scripts\schedule_events.ps1`
3. Leave the PC on, or asleep but **not shut down**, and stay logged in (a locked screen is fine).

## Commands
```powershell
.venv\Scripts\python -m ect.run_event micron-fq1-27-call                 # live (what the task runs)
.venv\Scripts\python -m ect.run_event micron-fq1-27-call --replay https://events.q4inc.com/attendee/563781180 --speed 4 --no-wait --no-post
.venv\Scripts\python -m ect.run_event --rebuild micron-fq1-27            # re-summarize saved data
New-Item data\micron-fq1-27-call\STOP                                     # stop a capture early
powershell -File scripts\schedule_events.ps1 -TestInMinutes 5            # test wake-from-sleep
```
Outputs are written to `data/<event>/`: `transcript.md` (live), `transcript_final.md` (re-pass), `audio.m4a`, `run.log`, and docs.
Briefs are written to `out/<brief>_<status>_<time>.md`, plus `out/<brief>_LATEST.md`.

## Accuracy safeguards
- Numbers come from the official documents. A figure heard only on the call gets a ⚠ in the brief
  and is listed under "Watch / verify".
- Old-quarter documents are filtered out by `doc_match`, and date announcements and risk factors are excluded.
- The live transcript is replaced by a prerecorded re-pass on the archived audio before the final brief.

## Adding a company
Add a block to `config/companies.yaml` with the IR pages, language, keyterms and exec names. CXMT has no public
earnings webcast, so it is out of scope.

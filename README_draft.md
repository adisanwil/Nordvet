# Nordvet: a first slice of the no-show view

Built for the Heyra case interview, 9 December 2026.

*Client information*
Nordvet runs 38 veterinary clinics in Denmark and Sweden on one practice system, VetOne. 

The company have stated some requirements. Mette, Head of Operations, wants to start every morning knowing how each clinic did yesterday on no-shows. Anders, Head of Digital, want real-time data. Karin, the CEO, is interest of the cost and Emil, from IT, request a solution that is easy for him and his co-worker to maintain. This repo is my demo to present for Mette. It pulls data from the VetOne API, cleans it, builds a daily no-show report per clinic, and delivers it as a digest for Mette. IT gets an alert only when something is wrong. I treated the API as a client's production system and kept the build deliberately small. 

## Run it

Needs Python 3.12 and your own VetOne credentials in an .env (not included in the repo).

example .env:
VETONE_CLIENT_ID=
VETONE_CLIENT_SECRET=

```
cd your/path/to/Nordvet
python -m venv .venv #
.venv\Scripts\python.exe -m pip install -r requirements.txt

.venv\Scripts\python.exe run_daily.py
.venv\Scripts\python.exe -m pytest
```

(Mac/Linux: `.venv/bin/python` and `cp .env.example .env`.)

The first run fetches the full history (about 70,000 appointments). Later runs fetch only what changed. No real emails are sent: "sending" means writing files to `output/`. Thresholds and cost parameters are in `config.toml`.

## What Mette gets

| File | What it is |
|---|---|
| `output/mette/YYYY-MM-DD_digest.html` / `.eml` | Daily digest (Monday to Saturday; Monday covers Saturday). Open the `.html` in a browser. |
| `output/mette/YYYY-MM-DD_clinics.csv` | Every active clinic with its no-show and cost columns |
| `output/mette/YYYY-MM-DD_notice.*` | "Data not updated today", sent instead of the digest if the run failed |
| `output/it/YYYY-MM-DD_alert_*.eml` | Alert for IT. Written only when something is wrong. |
| `output/index.csv` | One line per day: status, digest written, alert, reason |

**What the data shows** 

I investigated the data in a Jupyter notebook (kept locally, not in the repo). I found duplicate bookings and definitions that needed a decision. From my first coding session I also got notified about all the behaviour in the data that the API docs don't describe, which I verified. I wrote each finding down as a decision before building the cleaning rules:

* Duplicates and multiple versions: The same appointment can appear several times as its status changes, and some bookings are duplicated for the same clinic, time, service and patient. I keep the latest version, and keep the completed one when a cancelled or no-show copy exists.
* What counts as a no-show. Some bookings are cancelled after the appointment time. I treat these as presumed no-shows and label them as an assumption to confirm with Nordvet.
* Status timing: a clinic has one full fetch cycle to update a passed appointment. If it is still "booked" by the next fetch, it counts as a no-show (presumed, `no_show_source = booked_not_updated`). The follow-up list for Mette now only holds patients double-booked at two clinics at once.
* A closed clinic. One clinic's last appointment was in October, so I exclude it from the reporting and list it as excluded. This is aligned with the information given; 38 clinics.
* An outlier patient. One patient has about 70 bookings. I excluded them from the no-show figures and flagged it as an open item. I had no time to decide this. 
* Overlapping bookings. I noticed overlaps but chose not to dig into them in this slice due to time constraints.

## How I worked

1. **Probed the API before building.** The docs don't tell the whole story, so `verify.py` re-checks the behaviours the extractor relies on: `updated_since` is inclusive, ordering and de-duplication hold, soft deletes carry `deleted_at`, and a full paginated run is not throttled. This part, my coding assistant gave me all the clues before I dug into it myself. 
2. **Profiled the data** for duplicates, nulls, status values, date ranges and differences between clinics, then wrote down each decision below.
3. **Built a small daily pipeline:** ingest, land raw data untouched, transform, validate, aggregate, deliver. A failed run publishes nothing and only writes a run-log row. Analysed the behaviour by running some incidents cases. 
4. **Designed delivery like the real thing.** `deliver.py` only reads today's digest and the latest run-log row, checks a condition, and "sends". That is exactly what a Logic App would do.

## Decisions and assumptions

| Decision | Why |
|---|---|
| Daily batch, not real-time | Mette needs a morning view, and clinics update statuses late anyway. Real-time adds cost and complexity for no extra value. |
| Incremental fetch with a watermark and a short lookback | Pulls only changes, and catches rows that become visible late. Raw files are never edited. |
| Latest version of each appointment wins | Status changes over time, so one appointment can appear several times. |
| Same clinic, time, service and patient: keep the completed one | A cancelled or no-show duplicate of a completed visit is removed. Different services are kept. |
| Cancelled after the visit time counts as a no-show | **Assumption.** Labelled as presumed |
| Inactive clinics excluded | A clinic with no recent appointments is treated as closed. Excluded clinics are listed, not hidden. |
| One patient with about 70 bookings is excluded from the no-show figures | Flagged as an open item. It should become a rule (many bookings in a short period goes to a review list). |
| No-show cost is an estimate | Minutes times a cost per minute, higher at weekends. **The prices are placeholders** in `config.toml`. |

## Left out on purpose

- **Real-time updates.** See the first decision above.
- **Empty slots.** As Karin mentioned, every open slot where they do not have patients is a loss in cost. We should also account for all empty slots per clinic. This would be of interest to include if extending the demo. 
- **Overlapping bookings and per-vet analysis.** Overlapping bookings were hard to classify; some might be on purpose. I focused on no-shows, but I would have brought it up to the client for decision.
- **A dashboard.** Email is the push Mette asked for. If she already uses Power BI, it can sit on the same report tables later.
- **Cloud deployment.** Described below, not built.

## Where it would run for Nordvet

Nordvet is on Microsoft 365 and Azure. I do not know what is already deployed, so the storage choice is an assumption to confirm with Emil. 

- **Pipeline:** a daily timer-triggered Azure Function at about 04:00 UTC. The Function needs no image maintenance, and its schedule is an app setting.
- **Storage:** Azure SQL in Blob Storage. Store raw files and the watermark for historical data.
- **Delivery:** a Logic App on its own schedule (07:30 Copenhagen time) that reads today's digest and sends it from a shared mailbox.
- **Alerts:** a failure alert, a freshness check at about 06:00 that catches a job that never started, and the "data not updated" notice so old numbers are never shown as new. A Logic App failure branch must end with Terminate (Failed), otherwise the failure is reported as a success.
- **Hand-over:** a short runbook for Emil (where failures show up and how to rerun), infrastructure as code, secrets in Key Vault, and alerts to a shared mailbox.

## How I used AI

I built the code with Claude Code and used Claude in chat to work through design choices. The decisions and trade-offs above are mine, and I can walk through any of them.

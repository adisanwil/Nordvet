# Nordvet

Repo for demo to Heyra case interview 2026-12-09. This README cover the path of my work flow, following with the demo details and how to run it. The scrips for data exploration, tests, outputs, raw data and incidencts simulations are set as .gitignore. With this repo, you can run the daily run. 

## BACKGROUND


**Client details**
Company name: Nordvet
Countries: Sweden and Denmark
Company size: 38 clinics.
Cloud system: Microsoft 365 and Azure
Practice management system: VetOne. Booking system and patient records

**Wishes**
* Efficient time booking system, minimize cost from empty time slots.
* Real-time update from clinics.
* Daily updates
* Diagnose money eaters. 

**Requirements**
* Platform should cost less than the no-shows
* Easy monitored and maintenance

**TASK**
Build a first working version of the no-show, on data from the VetOne API.


** NOTED WORKFLOW **
* Download API. We know some parameters, but not values etc. Coding assistant task.
--> Vetone_extract.py
--> Curious about the validity of the get: verify.py

* Investigate data. Questions that arise in my head:
- Date intervals?
- What information about the clinic?
- How does the booking data look like? How much is it?
- How much does it change? Live data
- What is the differences between clinics?
- Do we have duplicates?
- Do we have sensitive patient information?
- Do we have null, missing data or invalid data?
- What are the different datatypes?
- What are the different variables? What classes can they take?
- How do data look before vs after extraction?
- What are the distribution of the data? 
- Is there any abnormalities I can detect? 

* I set scope of what the ingestion of data should do. I decide the downstream setups Nordvet would use and try to prioritize to all of the members: Head of op, CEO and the IT. 
- Normal procedure cleaning
- Actions on duplicated data
- Actions of inactive clinics
- Actions on appointments statues since latest fetch --> identify wrongly labelled no-shows
- No-show costs 
- I choose to not dig deeper in overlapping appointments, and details per vet, per clinic or per patient. Focus on no-show. 
- Future perspective, adapt so it can be expanded to more parameters in the future.

* I decide on daily delivery method to Mette through email. Balance cost with the simple data analysis
- Azure is used by NordVet. What do Emil actually work with and what are they familiar with? I here assume that they are familiar with Azure Sql and use that. This is do-able for Emil to maintain. The data is simple and not complex. Cheap option, that could be scaled later with their already used platforms: Azure SQL + Logic Apps. 
- I ask about opening hours. Mette comes in at 8h. Set daily fetch in good time before that, for the chance to have alerts to it in case something has to be reviewed.
- I assume cost to be able to set up a prototype of cost

I set up a demo with a coding assistant (Claude Code).   

## Demo on my server

`run_daily.py` runs one day of the no-show pipeline against the real VetOne API: fetch, clean, validate, build the report, then deliver. Run it once a day. "Sending an email" means writing a file to `output/`; no real emails are sent.

**Setup** (Windows, Python 3.12, from a terminal via Visual studio code):

```
cd C:\Users\adina\Nordvet
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Create a `.env` file in the project folder with your own API credentials.

```
VETONE_CLIENT_ID=...
VETONE_CLIENT_SECRET=...
```

**Run**

```
.venv\Scripts\python.exe run_daily.py     # today's run; the first run fetches all history (about 70k appointments)
.venv\Scripts\python.exe -m pytest        # cleaning tests

```

Each run executes `pipeline.py` (extract -> clean -> validate -> report -> publish, plus one `ops.run_log` row), then `deliver.py`, which mirrors a Logic App: it only reads today's digest row and the latest run_log row, checks a condition and sends. Thresholds are in `config.toml`.

**Where outputs land**

| Path | What |
|---|---|
| `output/mette/YYYY-MM-DD_digest.eml` / `.html` | Mette's daily digest (Monday to Saturday; Monday covers Saturday). The `.html` file is a preview you can open in a browser. |
| `output/mette/YYYY-MM-DD_clinics.csv` | Every active clinic with its cost columns (also attached to the digest email) |
| `output/mette/YYYY-MM-DD_notice.eml` / `.html` | "Data not updated today", sent instead of the digest when the run failed or the data is stale |
| `output/it/YYYY-MM-DD_alert_critical.eml` / `_warning` | IT alerts. Written only when something is wrong. |
| `output/index.csv` | One line per day: pipeline status, digest written, IT alert, reason |
| `data/raw/`, `data/nordvet.duckdb` | Raw API files and the database |

`output/`, `data/` and database files are gitignored.

## Known limitations

- Clinics mark no-shows about 25 hours after the visit (as in the real data), so at 04:00 most of yesterday's no-shows are still "booked": the review day's no-show rate may be too low and those visits show up as "status not updated".

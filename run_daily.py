"""Run today's job for real: fetch from the live VetOne API, clean, validate, report, then deliver to output/.

From a Windows terminal, once a day (needs VETONE_CLIENT_ID / VETONE_CLIENT_SECRET in .env):
    cd C:\\Users\\adina\\Nordvet
    .venv\\Scripts\\python.exe run_daily.py

Raw files: data/raw/. Database: data/nordvet.duckdb. Outputs: output/mette, output/it, output/index.csv.
Running it again on the same day replaces that day's outputs (the earlier fetch's raw file is kept).
"""
import csv
from pathlib import Path

import pandas as pd

from clean import CONFIG
from deliver import deliver
from pipeline import run_day
from vetone_extract import download, get_token

HERE = Path(__file__).parent
INDEX_COLUMNS = ["date", "pipeline_status", "digest_written", "it_alert", "reason"]


def write_index(path, rows):
    """Upsert by date, so re-running a day replaces its line in output/index.csv."""
    existing = {}
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            existing = {r["date"]: r for r in csv.DictReader(f)}
    existing.update({r["date"]: r for r in rows})
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=INDEX_COLUMNS)
        writer.writeheader()
        writer.writerows(existing[d] for d in sorted(existing))


def main():
    now = pd.Timestamp.now(tz="UTC").floor("s")  # the only place the real clock is read
    out_dir = HERE / "output"
    db_path = HERE / CONFIG["database"]
    today = now.tz_convert(CONFIG["timezone"]).date()
    for old in out_dir.glob(f"*/{today}_*"):  # a re-run replaces today's outputs
        old.unlink()

    def fetch(path, params):
        return download(path, params, token)

    try:
        token = get_token()
        status = run_day(now, HERE / CONFIG["raw_dir"], db_path, fetch)["status"]
    except Exception as e:  # e.g. no token: the run_log row is missing, so delivery reports stale data
        print(f"Pipeline could not start: {e}")
        status = "failed"
    result = deliver(now, db_path, out_dir)
    write_index(out_dir / "index.csv", [{"date": str(today), "pipeline_status": status, **result}])
    print(f"{today}  pipeline {status}  digest {'yes' if result['digest_written'] else 'no'}  "
          f"IT {result['it_alert'] or '-'}  {result['reason'][:100]}")


if __name__ == "__main__":
    main()

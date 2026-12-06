"""Download all VetOne clinics and appointments to data/raw/ as JSON.

Needs VETONE_CLIENT_ID and VETONE_CLIENT_SECRET in the environment.
"""
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from dotenv import load_dotenv

from verify import verify
from clean import main as clean_all

load_dotenv(Path(__file__).parent / ".env")

BASE = "https://vetone-api.kinddesert-e2c4fbdc.westeurope.azurecontainerapps.io"
OUT = Path(__file__).parent / "data" / "raw"

session = requests.Session()
session.mount("https://", HTTPAdapter(max_retries=Retry(
    total=5, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504), allowed_methods=None)))


def get_token():
    r = session.post(f"{BASE}/auth/token", timeout=60, json={
        "client_id": os.environ["VETONE_CLIENT_ID"],
        "client_secret": os.environ["VETONE_CLIENT_SECRET"]})
    r.raise_for_status()
    return r.json()["access_token"]


def download(path, params, token):
    """Follow next_cursor until the last page. Later pages send only the cursor.
    Returns (rows, page_sizes)."""
    rows, pages = [], []
    while True:
        r = session.get(BASE + path, params=params, timeout=60,
                        headers={"Authorization": f"Bearer {token}"})
        r.raise_for_status()
        page = r.json()
        rows += page["data"]
        pages.append(len(page["data"]))
        print(f"  {path} page {len(pages)}: {pages[-1]} rows, next_cursor={'yes' if page.get('next_cursor') else 'no'}")
        if not page.get("next_cursor"):
            return rows, pages
        params = {"cursor": page["next_cursor"]}


def extract(fetch, now, out_dir=OUT, updated_since="2000-01-01T00:00:00Z"):
    """Fetch clinics and appointments into raw files named by fetch time, verify them, return the files.

    fetch(path, params) -> (rows, page_sizes), e.g. the live API (download) or a test double.
    now: the fetch time (injected, so callers and tests control the clock).
    updated_since: only appointments changed after this. Far in the past turns off the API's 7-day window.
    If this fetch's files already exist they are reused, never overwritten (raw data is read-only).
    """
    extracted_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    out_dir.mkdir(parents=True, exist_ok=True)
    files = []
    for name, path, params in [
        ("clinics", "/v1/clinics", {}),
        ("appointments", "/v1/appointments",
         {"updated_since": updated_since, "include_deleted": "true", "limit": 500}),
    ]:
        file = out_dir / f"{name}_{extracted_at.replace(':', '')}.json"
        if not file.exists():
            rows, pages = fetch(path, params)
            rows = [{**row, "_extracted_at": extracted_at} for row in rows]
            file.with_suffix(".pages.json").write_text(json.dumps(pages), encoding="utf-8")
            file.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        verify(file)
        files.append(file)
    return files


if __name__ == "__main__":
    # shortcut: one token for the whole run (expires after ~1h, a full download takes ~15s).
    token = get_token()
    extract(lambda path, params: download(path, params, token), datetime.now(timezone.utc))
    clean_all()

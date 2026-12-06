"""Sanity-check an extract file. Exits non-zero on the first failure.

Usage: python verify.py data/raw/appointments_<ts>.json [...]
Needs the matching <file>.pages.json written by vetone_extract.py.
"""
import json
import sys
from datetime import datetime
from pathlib import Path


def fail(file, msg):
    raise SystemExit(f"VERIFY FAILED {file.name}: {msg}")


def verify(file):
    file = Path(file)
    rows = json.loads(file.read_text(encoding="utf-8"))
    pages = json.loads(file.with_suffix(".pages.json").read_text(encoding="utf-8"))

    if len(rows) != sum(pages):
        fail(file, f"{len(rows)} rows but pages sum to {sum(pages)}")
    if not rows:
        fail(file, "no rows")

    if "updated_at" in rows[0]:  # clinics have no updated_at
        # Parse rather than compare strings: the API may mix Z and +02:00 offsets.
        ts = [datetime.fromisoformat(r["updated_at"]) for r in rows]
        for i in range(1, len(ts)):
            if ts[i] < ts[i - 1]:
                fail(file, f"updated_at goes backwards at row {i}: "
                           f"{rows[i - 1]['updated_at']} -> {rows[i]['updated_at']} (id {rows[i]['id']})")
        pairs = {(r["id"], r["updated_at"]) for r in rows}
        if len(pairs) != len(rows):
            fail(file, f"{len(rows) - len(pairs)} duplicate (id, updated_at) pairs")

    print(f"verify ok {file.name}: {len(rows)} rows in {len(pages)} pages")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    for f in sys.argv[1:]:
        verify(f)

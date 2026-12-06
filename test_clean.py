"""Tests for clean.py: steps 3 (duplicates) and 4 (status logic), and incremental = full rebuild.
Uses small made-up raw files in a temporary folder. Run: python -m pytest
"""
import json
from itertools import groupby

import duckdb
import pandas as pd
import pytest

from clean import CONFIG, run as clean_run

FETCH_1 = "2026-11-10T06:00:00Z"
FETCH_2 = "2026-11-11T06:00:00Z"
FETCH_3 = "2026-11-12T06:00:00Z"
CLINICS = [{"id": "CL-1", "active": True}, {"id": "CL-2", "active": False}]

_tmp = None


@pytest.fixture(autouse=True)
def tmp(tmp_path):
    global _tmp
    _tmp = tmp_path


def write_raw(raw_dir, rows):
    """Write rows as raw files like vetone_extract.py does: one file per fetch."""
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "clinics_2026-11-01T000000Z.json").write_text(json.dumps(CLINICS))
    rows = sorted(rows, key=lambda r: r["_extracted_at"])
    for fetched, group in groupby(rows, key=lambda r: r["_extracted_at"]):
        (raw_dir / f"appointments_{fetched.replace(':', '')}.json").write_text(json.dumps(list(group)))


def appt(id, status="completed", start="2026-11-02T10:00+01:00", updated="2026-11-03T00:00:00Z",
         fetched=FETCH_2, **extra):
    return {"id": id, "clinic_id": "CL-1", "vet_id": "V1", "patient_ref": "P1", "service": "consultation",
            "scheduled_at": start, "duration_minutes": 20, "status": status,
            "created_at": "2026-10-01T00:00:00Z", "updated_at": updated, "_extracted_at": fetched, **extra}


def run(*rows):
    write_raw(_tmp / "raw", rows)
    tables, _ = clean_run(_tmp / "raw", _tmp / "test.duckdb")
    return tables


def clean_ids(tables):
    return sorted(tables["appointments_clean"]["id"])


def removed(tables):
    return dict(zip(tables["appointments_removed"]["id"], tables["appointments_removed"]["reason"]))


def flags(tables):
    return dict(zip(tables["flags"]["appointment_id"], tables["flags"]["type"]))


def row(tables, id):
    return tables["appointments_clean"].set_index("id").loc[id]


# --- Step 3: duplicates ---

def test_both_completed_keeps_latest_updated():
    t = run(appt("a", updated="2026-11-03T00:00:00Z"), appt("b", updated="2026-11-04T00:00:00Z"))
    assert clean_ids(t) == ["b"]
    assert removed(t) == {"a": "duplicate_both_completed"}


def test_completed_and_cancelled_removes_cancelled():
    t = run(appt("a"), appt("b", status="cancelled", cancelled_at="2026-11-01T00:00:00Z"))
    assert clean_ids(t) == ["a"]
    assert removed(t) == {"b": "duplicate_cancelled_vs_completed"}


def test_completed_and_no_show_removes_no_show():
    t = run(appt("a"), appt("b", status="no_show"))
    assert clean_ids(t) == ["a"]
    assert removed(t) == {"b": "duplicate_no_show_vs_completed"}


def test_different_service_is_not_a_duplicate():
    t = run(appt("a"), appt("b", service="dental"))
    assert clean_ids(t) == ["a", "b"]
    assert removed(t) == {} and flags(t) == {}


def test_other_combination_keeps_all_and_flags_conflict():
    t = run(appt("a", status="no_show"), appt("b", status="cancelled", cancelled_at="2026-11-01T00:00:00Z"))
    assert clean_ids(t) == ["a", "b"]
    assert flags(t) == {"a": "duplicate_conflict", "b": "duplicate_conflict"}


# --- Step 4: status logic ---

def test_booked_ended_before_previous_fetch_needs_review():
    old = appt("a", status="booked", start="2026-11-09T10:00+01:00")
    t = run({**old, "_extracted_at": FETCH_1}, old)
    assert row(t, "a")["status_note"] == "needs_status_review"
    assert flags(t) == {"a": "needs_status_review"}
    assert t["flags"]["first_flagged_at"][0] == pd.Timestamp(FETCH_2)  # first fetch with a full cycle behind it


def test_booked_ended_between_fetches_is_pending_without_flag():
    t = run(appt("other", start="2026-11-01T10:00+01:00", fetched=FETCH_1),
            appt("a", status="booked", start="2026-11-10T12:00+01:00"))
    assert row(t, "a")["status_note"] == "pending_update"
    assert flags(t) == {}


def test_cancelled_after_start_is_no_show():
    t = run(appt("a", status="cancelled", cancelled_at="2026-11-02T09:30:00Z"))  # start is 09:00 UTC
    assert row(t, "a")["is_no_show"]
    assert row(t, "a")["no_show_source"] == "cancelled_after_start"


def test_cancelled_without_timestamp_uses_first_cancelled_version():
    first = appt("a", status="cancelled", updated="2026-11-02T09:30:00Z", fetched=FETCH_1)
    later = appt("a", status="cancelled", updated="2026-11-05T00:00:00Z")
    t = run(first, later)
    assert row(t, "a")["cancelled_at"] == pd.Timestamp("2026-11-02T09:30:00Z")
    assert row(t, "a")["no_show_source"] == "cancelled_after_start"


def test_status_no_show_is_no_show():
    t = run(appt("a", status="no_show"))
    assert row(t, "a")["no_show_source"] == "status"


def test_cancelled_before_start_is_not_no_show():
    t = run(appt("a", status="cancelled", cancelled_at="2026-11-01T00:00:00Z"))
    assert not row(t, "a")["is_no_show"]
    assert pd.isna(row(t, "a")["est_cost"])


def test_est_cost_uses_weekend_multiplier():
    t = run(appt("weekday", status="no_show", start="2026-11-02T10:00+01:00"),  # Monday
            appt("weekend", status="no_show", start="2026-11-07T10:00+01:00", patient_ref="P2"))  # Saturday
    cost = CONFIG["cost"]
    assert row(t, "weekday")["est_cost"] == 20 * cost["cost_per_minute"]
    assert row(t, "weekend")["est_cost"] == 20 * cost["cost_per_minute"] * cost["weekend_multiplier"]


# --- Incremental runs give the same result as a full rebuild ---

def read_db(path):
    with duckdb.connect(str(path), read_only=True) as con:
        names = [r[0] for r in con.execute(
            "SELECT table_schema || '.' || table_name FROM information_schema.tables ORDER BY 1").fetchall()]
        return {n: con.sql(f"SELECT * FROM {n}").df() for n in names}


def test_incremental_equals_full_rebuild():
    start = "2026-11-09T10:00+01:00"
    history = [
        appt("a", status="booked", start=start, fetched=FETCH_1),
        appt("a", status="booked", start=start, fetched=FETCH_2),
        appt("a", status="booked", start=start, fetched=FETCH_3),
        appt("b", status="booked", start=start, patient_ref="P2", fetched=FETCH_1),
        appt("b", status="no_show", start=start, patient_ref="P2", updated="2026-11-10T12:00:00Z", fetched=FETCH_2),
        appt("c", status="cancelled", patient_ref="P3", updated="2026-11-02T09:30:00Z", fetched=FETCH_2),
        appt("c", status="cancelled", patient_ref="P3", updated="2026-11-05T00:00:00Z", fetched=FETCH_3),
        appt("d", patient_ref="P4", fetched=FETCH_1),
        appt("d", patient_ref="P4", deleted_at="2026-11-11T08:00:00Z", fetched=FETCH_3),
        appt("e", patient_ref="P5", fetched=FETCH_3),
        appt("f", patient_ref="P5", updated="2026-11-04T00:00:00Z", fetched=FETCH_3),
        appt("g", clinic_id="CL-2", patient_ref="P6", fetched=FETCH_1),
        appt(None, patient_ref="P7", fetched=FETCH_1),
        appt("h", status="Lost", patient_ref="P8", fetched=FETCH_2),
    ]
    # Incremental: first fetch alone, then the other two, then a rerun with nothing new.
    write_raw(_tmp / "inc", [r for r in history if r["_extracted_at"] == FETCH_1])
    clean_run(_tmp / "inc", _tmp / "inc.duckdb")
    write_raw(_tmp / "inc", history)
    clean_run(_tmp / "inc", _tmp / "inc.duckdb")
    clean_run(_tmp / "inc", _tmp / "inc.duckdb")

    write_raw(_tmp / "full", history)
    clean_run(_tmp / "full", _tmp / "full.duckdb", full_rebuild=True)

    incremental, full = read_db(_tmp / "inc.duckdb"), read_db(_tmp / "full.duckdb")
    assert incremental.keys() == full.keys()
    for name in full:
        pd.testing.assert_frame_equal(incremental[name], full[name], obj=name)

    # And the scenario really exercised the rules.
    flagged = full["main.flags"].set_index("appointment_id")
    assert flagged.loc["a", "first_flagged_at"] == pd.Timestamp(FETCH_2)
    assert set(full["main.appointments_removed"]["reason"]) == {
        "deleted_in_source", "inactive_clinic", "duplicate_both_completed"}
    assert len(full["main.appointments_quarantine"]) == 2
    assert full["ops.processed_files"]["rows"].sum() == len(history)


def test_older_file_after_newer_needs_full_rebuild():
    write_raw(_tmp / "raw", [appt("a", fetched=FETCH_2)])
    clean_run(_tmp / "raw", _tmp / "t.duckdb")
    write_raw(_tmp / "raw", [appt("a", fetched=FETCH_1)])
    with pytest.raises(SystemExit, match="full-rebuild"):
        clean_run(_tmp / "raw", _tmp / "t.duckdb")

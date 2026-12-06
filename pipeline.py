"""The daily 04:00 UTC job: extract -> clean -> validate -> report -> publish, and one ops.run_log row.

Nothing is published unless every step passes: clean tables, report tables and today's digest are
saved in one transaction. A failed run only writes its ops.run_log row, and today's raw file is put in
ops.rejected_files so later runs skip it (the next fetch asks for everything since the last success).
`now` is injected by the caller (run_daily.py); this module never reads the system clock.
"""
import contextlib
import io

import duckdb
import pandas as pd

import clean
import report
from clean import CONFIG
from vetone_extract import extract

RUN_LOG = """CREATE TABLE IF NOT EXISTS ops.run_log (
    run_id VARCHAR, run_date DATE, started_at TIMESTAMPTZ, status VARCHAR, step VARCHAR, message VARCHAR,
    warnings VARCHAR, rows_fetched BIGINT, rows_quarantined BIGINT, data_as_of TIMESTAMPTZ, last_success_at TIMESTAMPTZ)"""


class ValidationFailed(Exception):
    pass


def validate(tables, clinics, now, rows_fetched, cfg):
    """Return (error or None, warnings). Thresholds are in config.toml [validation]."""
    v = cfg["validation"]
    unknown = clinics.loc[~clinics["country"].isin(clean.COUNTRY_LABELS) if "country" in clinics else clinics.index, "id"]
    if len(unknown):
        return f"Clinic country missing or unknown for: {', '.join(unknown)}", [], 0
    quarantine = tables["appointments_quarantine"]
    quarantined_today = int((quarantine["_extracted_at"] == now).sum())
    if rows_fetched and quarantined_today / rows_fetched > v["quarantine_fail_rate"]:
        reasons = quarantine.loc[quarantine["_extracted_at"] == now, "reason"].value_counts().to_dict()
        return (f"{quarantined_today} of {rows_fetched} fetched rows quarantined "
                f"(limit {v['quarantine_fail_rate']:.0%}): {reasons}"), [], quarantined_today

    warnings = []
    state = tables["ops.appointments_state"]
    last_update = state.groupby("clinic_id")["updated_at"].max()
    active = clinics.loc[clinics["active"].eq(True), "id"]
    silent = [c for c in active if now - last_update.get(c, pd.NaT) > pd.Timedelta(days=v["silent_clinic_days"])]
    if silent:
        labels = clean.clinic_labels(clinics)
        warnings.append(f"No updates for {v['silent_clinic_days']}+ days from: {', '.join(labels[c] for c in silent)}")
    flags = tables["flags"]
    new_conflicts = int(((flags["type"] == "duplicate_conflict") & (flags["first_flagged_at"] == now)).sum())
    if new_conflicts > v["duplicate_conflict_warn"]:
        warnings.append(f"{new_conflicts} new duplicate conflicts today (warn above {v['duplicate_conflict_warn']})")
    return None, warnings, quarantined_today


def run_day(now, raw_dir, db_path, fetch, rebuild=False, cfg=CONFIG):
    """Run the pipeline for the fetch at `now`. rebuild=True rebuilds the state from raw files up to `now`
    (used when re-running a past day). Returns the ops.run_log row as a dict."""
    stamp = f"{now:%Y-%m-%dT%H%M%S}Z.json"
    today_files = {f"clinics_{stamp}", f"appointments_{stamp}"}
    log = {"run_id": f"run_{now:%Y-%m-%d}", "run_date": now.date(), "started_at": now, "status": "failed",
           "step": "start", "message": "", "warnings": "", "rows_fetched": None, "rows_quarantined": None,
           "data_as_of": pd.NaT, "last_success_at": pd.NaT}
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(db_path)) as con:
        con.execute("SET TimeZone = 'UTC'")
        con.execute("CREATE SCHEMA IF NOT EXISTS ops")
        con.execute(RUN_LOG)
        con.execute("CREATE TABLE IF NOT EXISTS ops.rejected_files (file VARCHAR, run_id VARCHAR)")
        last_success = con.execute(
            "SELECT max(data_as_of) FROM ops.run_log WHERE status IN ('success', 'warning') AND run_date < ?",
            [log["run_date"]]).fetchall()[0][0]
        log["last_success_at"] = last_success
        rejected = {f for (f,) in con.execute("SELECT file FROM ops.rejected_files").fetchall()} - today_files
        try:
            log["step"] = "extract"
            since = pd.Timestamp(last_success).strftime("%Y-%m-%dT%H:%M:%SZ") if last_success else "2000-01-01T00:00:00Z"
            with contextlib.redirect_stdout(io.StringIO()):  # keep verify's per-file lines out of the run summary
                clinic_file, appointment_file = extract(fetch, now, raw_dir, updated_since=since)
            clinics = clean.read_json(clinic_file)

            log["step"] = "clean"
            tables, counts = clean.update(con, raw_dir, full_rebuild=rebuild, until=now, skip=rejected, cfg=cfg)
            processed = tables["ops.processed_files"]
            log["rows_fetched"] = int(processed.loc[processed["file"] == appointment_file.name, "rows"].sum())

            log["step"] = "validate"
            error, warnings, log["rows_quarantined"] = validate(tables, clinics, now, log["rows_fetched"], cfg)
            if error:
                raise ValidationFailed(error)

            log["step"] = "report"
            tables["flags"]["clinic_label"] = tables["flags"]["clinic_id"].map(clean.clinic_labels(clinics))
            report_tables, digest = report.build(tables, clinics, now, cfg)
            has_digests = con.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema = 'report' "
                                      "AND table_name = 'daily_digest'").fetchall()[0][0]
            digests = con.sql("SELECT * FROM report.daily_digest").df() if has_digests else pd.DataFrame()
            if len(digests):  # rerunning a day replaces its digest
                digests = digests[pd.to_datetime(digests["delivery_date"]).dt.date != now.tz_convert(cfg["timezone"]).date()]
            if digest:
                digest = {"run_id": log["run_id"], **digest}
                digests = pd.concat([digests, pd.DataFrame([digest])], ignore_index=True) if len(digests) else pd.DataFrame([digest])

            log["step"] = "publish"
            con.execute("BEGIN")
            clean.save(con, {**tables, **report_tables, **({"report.daily_digest": digests} if len(digests) else {})})
            con.execute("DELETE FROM ops.rejected_files WHERE run_id = ?", [log["run_id"]])
            con.execute("COMMIT")
            log.update(status="warning" if warnings else "success", step="done", warnings="; ".join(warnings),
                       data_as_of=now, last_success_at=now)
        except (Exception, SystemExit) as e:  # verify() stops with SystemExit
            with contextlib.suppress(Exception):
                con.execute("ROLLBACK")
            if str(e).startswith("VERIFY FAILED"):
                log["step"] = "verify"
            log["message"] = str(e)[:500]
            con.execute("DELETE FROM ops.rejected_files WHERE run_id = ?", [log["run_id"]])
            for name in sorted(today_files):
                if (raw_dir / name).exists():
                    con.execute("INSERT INTO ops.rejected_files VALUES (?, ?)", [name, log["run_id"]])

        # One row per run_id: rerunning a day replaces it.
        con.execute("DELETE FROM ops.run_log WHERE run_id = ?", [log["run_id"]])
        con.execute("INSERT INTO ops.run_log BY NAME SELECT * FROM (SELECT ?::VARCHAR run_id, ?::DATE run_date, "
                    "?::TIMESTAMPTZ started_at, ?::VARCHAR status, ?::VARCHAR step, ?::VARCHAR message, "
                    "?::VARCHAR warnings, ?::BIGINT rows_fetched, ?::BIGINT rows_quarantined, "
                    "?::TIMESTAMPTZ data_as_of, ?::TIMESTAMPTZ last_success_at)",
                    [log[k] if not pd.isna(log[k]) else None for k in
                     ["run_id", "run_date", "started_at", "status", "step", "message", "warnings", "rows_fetched",
                      "rows_quarantined", "data_as_of", "last_success_at"]])
    return log

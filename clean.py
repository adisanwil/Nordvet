"""Clean VetOne raw data into a local DuckDB file.

Each run reads only raw files it has not seen before (list in ops.processed_files) and merges them into
ops.appointments_state: one row per appointment (latest version) plus a little history. All rules then
run on that state table. Raw files are only read, never changed.

Run:  python clean.py                  (vetone_extract.py also runs it after every fetch)
      python clean.py --full-rebuild   (after changing a rule: rebuild everything from all raw files)
Rules and parameters live in config.toml.

Output tables: appointments_clean, appointments_removed, appointments_quarantine, flags, clinics_excluded.
"""
import json
import sys
import tomllib
from pathlib import Path

import duckdb
import pandas as pd

HERE = Path(__file__).parent
CONFIG = tomllib.loads((HERE / "config.toml").read_text(encoding="utf-8"))

TEXT_COLUMNS = ["id", "clinic_id", "vet_id", "patient_ref", "service", "status"]
TIME_COLUMNS = ["scheduled_at", "created_at", "updated_at", "cancelled_at", "deleted_at", "_extracted_at"]

# Step 3: which duplicate is removed, and why. The kept row is always the latest completed one.
DUPLICATE_REASON = {
    "completed": "duplicate_both_completed",
    "cancelled": "duplicate_cancelled_vs_completed",
    "no_show": "duplicate_no_show_vs_completed",
}


COUNTRY_LABELS = {"DK": "DEN", "SE": "SWE"}


def clinic_label(name, country):
    """ "Nordvet Malmö Centrum", "SE" -> "Malmö Centrum (SWE)". Unknown country raises ValueError."""
    if country not in COUNTRY_LABELS:
        raise ValueError(f"unknown clinic country {country!r} for {name!r}")
    return f"{name.removeprefix('Nordvet ')} ({COUNTRY_LABELS[country]})"


def clinic_labels(clinics):
    """clinic id -> label, for every clinic in the clinics table."""
    return pd.Series([clinic_label(n, c) for n, c in zip(clinics["name"], clinics["country"])], index=clinics["id"])


def read_json(file):
    return pd.DataFrame(json.loads(file.read_text(encoding="utf-8")))


def parse(raw, source):
    """Tidy one raw file: trim text, normalise status, times to UTC, add end_at."""
    raw = raw.copy().reset_index(drop=True)
    for col in TEXT_COLUMNS + TIME_COLUMNS + ["duration_minutes"]:
        if col not in raw:
            raw[col] = pd.NA  # the API leaves out empty fields such as cancelled_at
    for col in TEXT_COLUMNS:
        raw[col] = raw[col].astype("string").str.strip().replace("", pd.NA)
    raw["status"] = raw["status"].str.lower().str.replace(r"[\s-]+", "_", regex=True)
    # Values that cannot be read become empty and are quarantined later.
    for col in TIME_COLUMNS:
        raw[col] = pd.to_datetime(raw[col], utc=True, errors="coerce", format="ISO8601").dt.as_unit("us")
    raw["duration_minutes"] = pd.to_numeric(raw["duration_minutes"], errors="coerce")
    raw["end_at"] = raw["scheduled_at"] + pd.to_timedelta(raw["duration_minutes"], unit="min")
    # Rows without id cannot be matched across fetches: give each its own key so it is kept (and quarantined).
    raw["_key"] = raw["id"].fillna(source + "#" + raw.index.to_series().astype("string"))
    return raw


def merge(state, batch, previous_fetch):
    """Merge one fetched file into the state table. The latest version (by updated_at) wins.

    History columns keep the earliest value ever seen:
      first_seen_at       first fetch of the current version
      status_since        first fetch with the current status
      first_cancelled_at  updated_at of the first version that was cancelled (fallback for missing cancelled_at)
      first_review_at     first fetch where it was booked and had ended before the fetch before
    """
    fetched_at = batch["_extracted_at"].max()
    batch = batch.assign(
        first_seen_at=fetched_at,
        status_since=fetched_at,
        first_cancelled_at=batch["updated_at"].where(batch["status"] == "cancelled"),
        first_review_at=pd.Series(fetched_at, index=batch.index).where(
            (batch["status"] == "booked") & (batch["end_at"] < previous_fetch)),
    )
    rows = batch if state is None else pd.concat([state, batch], ignore_index=True)
    rows["first_cancelled_at"] = rows.groupby("_key")["first_cancelled_at"].transform("min")
    rows["first_review_at"] = rows.groupby("_key")["first_review_at"].transform("min")
    rows["first_seen_at"] = rows.groupby(["_key", "updated_at"], dropna=False)["first_seen_at"].transform("min")
    rows["status_since"] = rows.groupby(["_key", "status"], dropna=False)["status_since"].transform("min")
    return (rows.sort_values(["_key", "updated_at", "_extracted_at"], na_position="first")
            .drop_duplicates("_key", keep="last").reset_index(drop=True))


def move(df, mask, reason, bucket):
    """Put the rows where mask is True in bucket (with a reason) and return the rest."""
    bucket.append(df[mask].assign(reason=reason))
    return df[~mask]


def apply_rules(state, clinics, processed, cfg=CONFIG):
    """Run cleaning steps on the state table. Returns (tables, counts)."""
    # Fetch times: the latest fetch is this run, the one before it is the previous fetch.
    fetches = sorted(processed["extracted_at"])
    current = fetches[-1]
    previous = fetches[-2] if len(fetches) > 1 else pd.NaT  # first ever fetch: nothing is "before previous"

    counts = {"raw (all fetches)": int(processed["rows"].sum()), "latest version": len(state)}
    removed, quarantine = [], []
    df = state

    # --- 1. Technical cleaning (latest version per id is already done by merge) ---
    df = move(df, df["deleted_at"].notna(), "deleted_in_source", removed)
    counts["not deleted"] = len(df)

    checks = [(f"missing_or_invalid_{col}", df[col].isna()) for col in cfg["required_fields"]]
    checks += [
        ("unknown_status", ~df["status"].isin(cfg["valid_statuses"])),
        ("end_before_start", df["duration_minutes"] < 0),
        ("unknown_clinic", ~df["clinic_id"].isin(clinics["id"])),
    ]
    df = df.assign(reason=pd.NA)
    for reason, bad in checks:  # the first failed check is the reason
        df.loc[bad & df["reason"].isna(), "reason"] = reason
    quarantine.append(df[df["reason"].notna()])
    df = df[df["reason"].isna()].drop(columns="reason")
    counts["valid"] = len(df)

    # --- 2. Inactive clinics ---
    inactive = clinics[~clinics["active"].eq(True)]
    df = move(df, df["clinic_id"].isin(inactive["id"]), "inactive_clinic", removed)
    counts["active clinics"] = len(df)

    # --- 3. Duplicates ---
    key = cfg["duplicate_key"]
    remove_reason = {}  # row -> reason
    conflicts = []
    for _, group in df[df.duplicated(key, keep=False)].groupby(key, dropna=False):
        statuses = set(group["status"])
        if "completed" in statuses and statuses <= set(DUPLICATE_REASON):
            keep = group[group["status"] == "completed"].sort_values(["updated_at", "id"]).index[-1]
            for row, status in group.drop(keep)["status"].items():
                remove_reason[row] = DUPLICATE_REASON[status]
        else:  # any other mix: keep all rows, flag for review from when the last of them appeared
            conflicts.append(group.assign(type="duplicate_conflict", first_flagged_at=group["first_seen_at"].max()))
    df = move(df, df.index.isin(list(remove_reason)), pd.Series(remove_reason, dtype="string"), removed)
    counts["deduplicated"] = len(df)

    # --- 4. Status logic ---
    df = df.copy()
    booked = df["status"] == "booked"
    needs_review = booked & (df["end_at"] < previous)  # clinic had a full fetch cycle to update it
    pending = booked & ~needs_review & (df["end_at"] < current)
    df["status_note"] = pd.Series(pd.NA, index=df.index, dtype="string")
    df.loc[needs_review, "status_note"] = "needs_status_review"
    df.loc[pending, "status_note"] = "pending_update"

    df["cancelled_at"] = df["cancelled_at"].fillna(df["first_cancelled_at"])
    df["no_show_source"] = pd.Series(pd.NA, index=df.index, dtype="string")
    df.loc[df["status"] == "no_show", "no_show_source"] = "status"
    df.loc[(df["status"] == "cancelled") & (df["cancelled_at"] > df["scheduled_at"]),
           "no_show_source"] = "cancelled_after_start"
    df["is_no_show"] = df["no_show_source"].notna()

    review_flags = (df[needs_review].assign(type="needs_status_review")
                    .rename(columns={"first_review_at": "first_flagged_at"}))

    # --- 5. Local time and cost (cost only for no-shows) ---
    local = df["scheduled_at"].dt.tz_convert(cfg["timezone"])
    df["local_weekday"] = local.dt.day_name()
    df["local_hour"] = local.dt.hour
    df["is_weekend"] = local.dt.day_of_week.isin(cfg["weekend_days"])
    cost = cfg["cost"]
    multiplier = df["is_weekend"].map({True: cost["weekend_multiplier"], False: 1.0})
    df["est_cost"] = (df["duration_minutes"] * cost["cost_per_minute"] * multiplier).where(df["is_no_show"])
    counts["final"] = len(df)

    flags = (pd.concat([*conflicts, review_flags])[["type", "id", "clinic_id", "first_flagged_at"]]
             .rename(columns={"id": "appointment_id"}))
    tables = {
        "appointments_clean": df.drop(columns="_key").sort_values("id"),
        "appointments_removed": pd.concat(removed).drop(columns="_key").sort_values(["id", "reason"]),
        "appointments_quarantine": pd.concat(quarantine).sort_values(["id", "reason", "_key"]).drop(columns="_key"),
        "flags": flags.sort_values(["type", "appointment_id"]),
        "clinics_excluded": inactive.assign(reason="inactive").sort_values("id"),
    }
    tables = {name: t.reset_index(drop=True) for name, t in tables.items()}
    check(tables, counts, cfg)
    return tables, counts


def check(tables, counts, cfg):
    """Stop the run if the result breaks a basic rule."""
    clean_df = tables["appointments_clean"]
    assert clean_df["id"].is_unique, "appointment id is not unique in appointments_clean"
    assert clean_df[cfg["required_fields"]].notna().all().all(), "empty required field in appointments_clean"
    total = len(clean_df) + len(tables["appointments_removed"]) + len(tables["appointments_quarantine"])
    assert total == counts["latest version"], f"clean + removed + quarantine = {total}, expected {counts['latest version']}"


def update(con, raw_dir, full_rebuild=False, until=None, skip=(), cfg=CONFIG):
    """Merge new raw files into the state and apply the rules. Saves nothing (see save()).

    until: ignore raw files fetched after this time.  skip: raw file names to ignore (rejected fetches).
    Returns (tables, counts); tables include ops.appointments_state and ops.processed_files.
    """
    cutoff = f"{until:%Y-%m-%dT%H%M%S}Z.json" if until is not None else "~"  # "~" sorts after any name
    files = [f for f in sorted(raw_dir.glob("appointments_*Z.json"))  # names sort by fetch time
             if f.name not in skip and f.name.removeprefix("appointments_") <= cutoff]
    clinic_files = [f for f in sorted(raw_dir.glob("clinics_*Z.json"))
                    if f.name not in skip and f.name.removeprefix("clinics_") <= cutoff]
    if not files or not clinic_files:
        raise SystemExit(f"No raw files in {raw_dir}. Run vetone_extract.py first.")
    clinics = read_json(clinic_files[-1])

    con.execute("SET TimeZone = 'UTC'")
    has_state = not full_rebuild and con.execute(
        "SELECT count(*) FROM information_schema.tables "
        "WHERE table_schema = 'ops' AND table_name = 'processed_files'").fetchall()[0][0] > 0
    state = con.sql("SELECT * FROM ops.appointments_state").df() if has_state else None
    processed = con.sql("SELECT * FROM ops.processed_files").df() if has_state else None

    done = set(processed["file"]) if has_state else set()
    new_files = [f for f in files if f.name not in done]
    if has_state and new_files and new_files[0].name < max(done):
        raise SystemExit(f"{new_files[0].name} is older than files already processed. "
                         "Run: python clean.py --full-rebuild")

    last_fetch = processed["extracted_at"].max() if has_state else pd.NaT
    new_rows = []
    for f in new_files:
        batch = parse(read_json(f), source=f.name)
        state = merge(state, batch, previous_fetch=last_fetch)
        last_fetch = batch["_extracted_at"].max()
        new_rows.append({"file": f.name, "extracted_at": last_fetch, "rows": len(batch)})
    if new_rows:
        processed = pd.concat([processed, pd.DataFrame(new_rows)]) if has_state else pd.DataFrame(new_rows)
    processed = processed.reset_index(drop=True)

    tables, counts = apply_rules(state, clinics, processed, cfg)
    counts["new raw files"] = len(new_files)
    return {"ops.appointments_state": state, "ops.processed_files": processed, **tables}, counts


def save(con, tables):
    """Replace each table. Call inside one transaction so a crash leaves the previous version untouched."""
    con.execute("CREATE SCHEMA IF NOT EXISTS ops")
    con.execute("CREATE SCHEMA IF NOT EXISTS report")
    for name, table in tables.items():
        con.register("incoming", table)
        con.execute(f"CREATE OR REPLACE TABLE {name} AS SELECT * FROM incoming")
        con.unregister("incoming")


def run(raw_dir, db_path, full_rebuild=False, cfg=CONFIG):
    """Process new raw files (or all of them with full_rebuild), apply the rules, save everything."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(db_path)) as con:
        tables, counts = update(con, raw_dir, full_rebuild, cfg=cfg)
        print(f"Read {counts['new raw files']} new raw file(s){' (full rebuild)' if full_rebuild else ''}.")
        con.execute("BEGIN")
        save(con, tables)
        con.execute("COMMIT")
    return tables, counts


def print_summary(tables, counts):
    print("\nCleaning summary (rows)")
    for step, n in counts.items():
        print(f"  {step:<20}{n:>8}")
    for name in ["appointments_removed", "appointments_quarantine", "flags"]:
        column = "type" if name == "flags" else "reason"
        print(f"\n  {name}")
        for value, n in tables[name][column].value_counts().items():
            print(f"    {value:<38}{n:>6}")
    clean_df = tables["appointments_clean"]
    print(f"\n  no-shows: {clean_df['is_no_show'].sum()}  "
          f"({clean_df['no_show_source'].value_counts().to_dict()}), "
          f"estimated no-show cost (index, not money): {clean_df["est_cost"].sum():,.0f}")


def main():
    tables, counts = run(HERE / CONFIG["raw_dir"], HERE / CONFIG["database"],
                         full_rebuild="--full-rebuild" in sys.argv[1:])
    print_summary(tables, counts)
    print(f"\nSaved to {CONFIG['database']}")


if __name__ == "__main__":
    main()

"""Morning delivery at 07:30 Europe/Copenhagen, written to mirror an Azure Logic App.

It only does what a Logic App does: read today's digest row and the latest ops.run_log row, check a
condition, send. No metrics or formatting: the pipeline already rendered the digest. The notice and
IT alert are fixed templates filled with run_log fields (a Logic App "Compose" action).
"Sending" writes an .eml file plus an .html preview (see send()); no real email is sent.
"""
import base64
import html
from email.message import EmailMessage

import duckdb
import pandas as pd

from clean import CONFIG


def send(out_dir, name, to, subject, body, images=None, attachments=None):
    """Stand-in for the Office 365 Outlook "Send an email" action: writes name.eml and name.html,
    and each attachment next to them as <date>_<file name>."""
    images = images or {}
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = CONFIG["delivery"]["from"], to, subject
    msg.set_content("This email needs an HTML-capable mail client.")
    msg.add_alternative(body, subtype="html")
    for cid, png in images.items():  # inline images, referenced as cid:<name> in the HTML
        msg.get_payload()[1].add_related(png, "image", "png", cid=f"<{cid}>")
    for filename, text in (attachments or {}).items():
        msg.add_attachment(text.encode("utf-8"), "text", "csv", filename=filename)
    for i, part in enumerate(p for p in msg.walk() if p.is_multipart()):
        part.set_boundary(f"nordvet-{name}-{i}")  # fixed, so re-running a day gives identical files
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{name}.eml").write_bytes(bytes(msg))
    preview = body
    for cid, png in images.items():
        preview = preview.replace(f"cid:{cid}", "data:image/png;base64," + base64.b64encode(png).decode())
    (out_dir / f"{name}.html").write_text(preview, encoding="utf-8")
    for filename, text in (attachments or {}).items():
        (out_dir / f"{name.split('_')[0]}_{filename}").write_text(text, encoding="utf-8", newline="")


NOTICE = """<!doctype html><html lang="en"><body style="font-family:Segoe UI,Arial,sans-serif;max-width:680px;margin:auto">
<div style="background:#fff4e5;border-left:4px solid #dc3c3d;padding:12px 16px">
<b>The no-show report was not updated today.</b><br>
The latest data is from {data_as_of}. IT has been notified. No numbers are shown so old data is not taken for new.
</div></body></html>"""

IT_ALERT = """<!doctype html><html lang="en"><body style="font-family:Segoe UI,Arial,sans-serif;max-width:680px;margin:auto">
<h1 style="font-size:18px">{severity}: {headline}</h1>
<table style="border-collapse:collapse;font-size:14px">
<tr><td style="padding:4px 12px 4px 0;color:#666">What happened</td><td>{what}</td></tr>
<tr><td style="padding:4px 12px 4px 0;color:#666">Failed step</td><td>{step}</td></tr>
<tr><td style="padding:4px 12px 4px 0;color:#666">Run id</td><td>{run_id}</td></tr>
<tr><td style="padding:4px 12px 4px 0;color:#666">Last successful run</td><td>{last_success}</td></tr>
<tr><td style="padding:4px 12px 4px 0;color:#666">Data freshness</td><td>data as of {data_as_of}</td></tr>
<tr><td style="padding:4px 12px 4px 0;color:#666">Rows</td><td>fetched {rows_fetched}, quarantined {rows_quarantined}</td></tr>
</table>
<p><b>First action:</b> start the job again for {today} (demo: <code>python run_daily.py</code>).
If it fails again, check the failed step above.</p></body></html>"""


def deliver(now, db_path, out_dir, cfg=CONFIG):
    """Returns {"digest_written", "it_alert", "reason"} for output/index.csv."""
    dcfg = cfg["delivery"]
    today = now.tz_convert(cfg["timezone"]).date()
    is_sunday = today.weekday() == 6  # Mette gets nothing on Sundays
    mette, it = out_dir / "mette", out_dir / "it"
    result = {"digest_written": False, "it_alert": "", "reason": ""}
    try:
        # LOGIC APP STEP 1: Recurrence trigger, 07:30 Europe/Copenhagen (the caller passes `now`).

        # LOGIC APP STEP 2: SQL "Execute a query" - latest ops.run_log row.
        # LOGIC APP STEP 3: SQL "Execute a query" - today's report.daily_digest row.
        with duckdb.connect(str(db_path), read_only=True) as con:
            con.execute("SET TimeZone = 'UTC'")
            run = con.sql("SELECT * FROM ops.run_log WHERE run_date <= ? ORDER BY run_date DESC LIMIT 1",
                          params=[today]).df()
            has_digests = con.execute("SELECT count(*) FROM information_schema.tables "
                                      "WHERE table_schema = 'report' AND table_name = 'daily_digest'").fetchall()[0][0]
            digest = con.sql("SELECT * FROM report.daily_digest WHERE delivery_date = ?", params=[today]).df() \
                if has_digests else pd.DataFrame()
        run = run.iloc[0] if len(run) else None

        # LOGIC APP STEP 4: Condition - is there a fresh, successful run (and a digest unless it is Sunday)?
        fresh = (run is not None and run["status"] in ("success", "warning")
                 and now - run["data_as_of"] <= pd.Timedelta(hours=dcfg["max_data_age_hours"])
                 and (is_sunday or len(digest) > 0))

        if fresh:
            # LOGIC APP STEP 5a (true branch): send the digest to Mette.
            if not is_sunday:
                d = digest.iloc[0]
                send(mette, f"{today}_digest", dcfg["mette"], d["subject"], d["html"],
                     {cid: bytes(d[f"{cid}_png"]) for cid in ["chart_dk", "chart_se", "trend_chart"]},
                     {"clinics.csv": d["clinics_csv"]})
                result["digest_written"] = True
            # LOGIC APP STEP 6: Condition - did the run finish with warnings? Then a warning to IT.
            if run["status"] == "warning":
                _alert(it, today, "warning", "Run finished with warnings", run["warnings"], "validate", run, dcfg)
                result.update(it_alert="warning", reason=run["warnings"])
        else:
            # LOGIC APP STEP 5b (false branch): stale notice to Mette, critical alert to IT.
            if run is None or pd.Timestamp(run["run_date"]).date() != today:
                what, step = "No run today: the 04:00 job did not start.", "not started"
            elif run["status"] == "failed":
                what, step = run["message"], run["step"]
            else:
                what, step = f"Data older than {dcfg['max_data_age_hours']} hours.", "freshness check"
            if not is_sunday:
                as_of = run["last_success_at"] if run is not None else None
                send(mette, f"{today}_notice", dcfg["mette"], "Nordvet no-show report: data not updated today",
                     NOTICE.format(data_as_of=_when(as_of, cfg)))
            _alert(it, today, "critical", "Data not updated today", what, step, run, dcfg)
            result.update(it_alert="critical", reason=what)
    except Exception as e:
        # LOGIC APP: "Catch" scope, run after = has failed / has timed out / is skipped.
        # LOGIC APP STEP 7: fallback alert to IT (fixed text, needs no database), and the notice to Mette.
        if not is_sunday:
            send(mette, f"{today}_notice", dcfg["mette"], "Nordvet no-show report: data not updated today",
                 NOTICE.format(data_as_of="unknown (the report database could not be reached)"))
        body = IT_ALERT.format(severity="CRITICAL", headline="Delivery failed", what=html.escape(str(e)[:500]),
                               step="deliver (reading the database)", run_id="unknown", last_success="unknown",
                               data_as_of="unknown", rows_fetched="unknown", rows_quarantined="unknown", today=today)
        send(it, f"{today}_alert_critical", dcfg["it"], f"CRITICAL Nordvet delivery failed {today}", body)
        result.update(it_alert="critical", reason=f"delivery failed: {str(e)[:120]}")
        # LOGIC APP STEP 8: Terminate with status Failed, so the run still counts as failed in Azure Monitor.
    return result


def _when(ts, cfg):
    return pd.Timestamp(ts).tz_convert(cfg["timezone"]).strftime("%a %d %b %Y %H:%M") if ts is not None and not pd.isna(ts) else "unknown"


def _alert(it, today, severity, headline, what, step, run, dcfg):
    """LOGIC APP: Compose the IT alert from the run_log row, then "Send an email"."""
    field = (lambda k: "unknown" if run is None or pd.isna(run[k]) else run[k])
    body = IT_ALERT.format(severity=severity.upper(), headline=headline, what=html.escape(str(what)),
                           step=step, run_id=field("run_id"),
                           last_success=_when(None if run is None else run["last_success_at"], CONFIG),
                           data_as_of=_when(None if run is None else run["data_as_of"], CONFIG),
                           rows_fetched=field("rows_fetched"), rows_quarantined=field("rows_quarantined"), today=today)
    send(it, f"{today}_alert_{severity}", dcfg["it"], f"{severity.upper()} Nordvet pipeline {today}: {headline}", body)

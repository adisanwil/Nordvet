"""Report tables and Mette's daily digest, built by the pipeline.

The digest row holds the finished subject, HTML, chart images and the clinics CSV, so delivery
(a Logic App later) only has to send it. Rates: no-shows / (completed + no-shows); no-shows include
cancellations after the start time (see clean.py). Estimated cost: est_cost from clean.py.
"""
import html
import io
from datetime import timedelta

import matplotlib
import numpy as np
import pandas as pd

from clean import clinic_labels

matplotlib.use("Agg")  # draw to files, no screen
import matplotlib.pyplot as plt  # noqa: E402

INK, INK_2, GRID, BLUE, BLUE_LIGHT = "#191919", "#666666", "#e6e6e6", "#257de0", "#9dc8f7"
GREY_BAR, RED = "#c8c8c8", "#dc3c3d"
COUNTRIES = [("DK", "Denmark"), ("SE", "Sweden")]
CSV_COLUMNS = ["clinic_id", "clinic_label", "country", "appointments", "no_shows", "rate", "est_cost", "cost_per_appt",
               "cost_index", "rate_index", "change_vs_own", "driver", "hot_spot"]


def review_date(day):
    """The clinic day covered by the digest delivered on `day`: yesterday; Monday covers Saturday
    (clinics are closed on Sundays); no digest on Sundays (None)."""
    if day.weekday() == 6:
        return None
    return day - timedelta(days=2 if day.weekday() == 0 else 1)


def rate(no_shows, completed):
    return no_shows / (no_shows + completed)


def local_date(clean, cfg):
    return clean["scheduled_at"].dt.tz_convert(cfg["timezone"]).dt.date


def daily_clinic(clean, cfg):
    """One row per local date and clinic. Bookings = appointments not cancelled before the start."""
    a = clean.assign(date=local_date(clean, cfg), completed=clean["status"] == "completed",
                     booking=(clean["status"] != "cancelled") | clean["is_no_show"])
    out = (a.groupby(["date", "clinic_id"])
           .agg(bookings=("booking", "sum"), completed=("completed", "sum"), no_shows=("is_no_show", "sum"),
                est_cost=("est_cost", "sum"))
           .reset_index())
    out["rate"] = rate(out["no_shows"], out["completed"]).where(
        out["completed"] + out["no_shows"] >= cfg["report"]["min_appointments"])
    return out


def followups(clean, flags, labels, now):
    """Things a clinic should fix: statuses not updated, and future bookings of the same patient at two
    clinics at once. Vet double-bookings are left out until that data issue is resolved."""
    stale = flags[flags["type"] == "needs_status_review"]
    s = clean[(clean["status"] == "booked") & (clean["scheduled_at"] > now)].sort_values(["patient_ref", "scheduled_at"])
    prev = s.shift()
    clash = (s["patient_ref"] == prev["patient_ref"]) & (s["scheduled_at"] < prev["end_at"]) & (s["clinic_id"] != prev["clinic_id"])
    out = pd.concat([
        pd.DataFrame({"clinic_id": stale["clinic_id"], "type": "status not updated", "appointment_id": stale["appointment_id"]}),
        pd.DataFrame({"clinic_id": s.loc[clash, "clinic_id"], "type": "two clinics at once", "appointment_id": s.loc[clash, "id"]}),
    ], ignore_index=True)
    out.insert(1, "clinic_label", out["clinic_id"].map(labels))
    return out


def cost_hotspots(clean, clinics, review, cfg):
    """Per active clinic over the trailing window ending at `review`: where no-show cost is highest
    relative to the clinic's size. Appointments = completed + no-shows."""
    rcfg = cfg["report"]
    window = timedelta(days=rcfg["cost_window_days"])
    active = clinics[clinics["active"].eq(True)]
    a = clean[clean["clinic_id"].isin(active["id"])]
    date = local_date(a, cfg)
    counted = (a["status"] == "completed") | a["is_no_show"]

    def totals(end):
        rows = a[counted & (date > end - window) & (date <= end)]
        return (rows.groupby("clinic_id").agg(appointments=("id", "size"), no_shows=("is_no_show", "sum"),
                                              est_cost=("est_cost", "sum"))
                .reindex(active["id"], fill_value=0))

    t, before = totals(review), totals(review - window)
    t["rate"] = t["no_shows"] / t["appointments"]
    t["cost_per_appt"] = t["est_cost"] / t["appointments"]
    t["cost_index"] = t["cost_per_appt"] / (t["est_cost"].sum() / t["appointments"].sum())
    t["rate_index"] = t["rate"] / (t["no_shows"].sum() / t["appointments"].sum())
    enough = (t["appointments"] >= rcfg["change_min_appointments"]) & (before["appointments"] >= rcfg["change_min_appointments"])
    t["change_vs_own"] = (t["cost_per_appt"] / (before["est_cost"] / before["appointments"]) - 1).where(enough)
    t["driver"] = np.where(t["rate_index"] >= t["cost_index"], "frequency", "duration/weekend")
    t["driver"] = t["driver"].where(t["cost_index"].notna())
    t["hot_spot"] = (t["cost_index"] >= rcfg["hot_spot_index"]) & (t["appointments"] >= rcfg["hot_spot_min_appointments"])
    t = t.reset_index().rename(columns={"id": "clinic_id"})
    t["clinic_label"] = t["clinic_id"].map(clinic_labels(active))
    t["country"] = t["clinic_id"].map(active.set_index("id")["country"])
    return t[CSV_COLUMNS].sort_values(["cost_index", "clinic_id"], ascending=[False, True], na_position="last")


def _png(fig):
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, bbox_inches="tight", facecolor="white", metadata={"Software": None})
    plt.close(fig)
    return buf.getvalue()


def _style(ax):
    for side in ["top", "right", "left"]:
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(colors=INK_2, labelsize=8, length=0)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def country_chart(rows, ymax, limit):
    """Every clinic of one country: grey bar = bookings, red bar over it = no-shows. Sorted by rate, highest
    first; clinics over the limit get red, bold labels."""
    fig, ax = plt.subplots(figsize=(6.4, 3.0))
    x = np.arange(len(rows))
    ax.bar(x, rows["bookings"], width=0.7, color=GREY_BAR, label="Bookings")
    ax.bar(x, rows["no_shows"], width=0.7, color=RED, label="No-shows")
    ax.set_xticks(x, rows["label"], rotation=60, ha="right", fontsize=7)
    for tick, over in zip(ax.get_xticklabels(), rows["rate"] > limit):
        if over:
            tick.set_color(RED)
            tick.set_fontweight("bold")
    ax.set_ylim(0, ymax)
    ax.set_xlim(-0.6, len(rows) - 0.4)
    ax.legend(frameon=False, fontsize=8, labelcolor=INK_2, loc="lower left", bbox_to_anchor=(0, 1), ncols=2)
    _style(ax)
    return _png(fig)


def trend_chart(daily, rolling, limit):
    """Daily overall rate (thin, light) with its rolling average (blue) and the limit line."""
    fig, ax = plt.subplots(figsize=(6.4, 2.6))
    ax.plot(daily.index, daily, color=BLUE_LIGHT, linewidth=1, label="Daily")
    ax.plot(rolling.index, rolling, color=BLUE, linewidth=2, label="7-day average")
    ax.axhline(limit, color=INK_2, linestyle="--", linewidth=1, label=f"Limit {limit:.0%}")
    ax.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1, decimals=0))
    ax.set_ylim(bottom=0)
    ax.xaxis.set_major_formatter(matplotlib.dates.DateFormatter("%d %b"))
    ax.legend(frameon=False, fontsize=8, labelcolor=INK_2, loc="lower left", bbox_to_anchor=(0, 1), ncols=3)
    _style(ax)
    return _png(fig)


def build(tables, clinics, now, cfg):
    """Report tables plus today's digest row (None on Sundays)."""
    rcfg = cfg["report"]
    clean, flags = tables["appointments_clean"], tables["flags"]
    labels = clinic_labels(clinics)
    days = daily_clinic(clean, cfg)
    follow = followups(clean, flags, labels, now)
    out = {"report.daily_clinic": days, "report.followups": follow}

    today = now.tz_convert(cfg["timezone"]).date()
    review = review_date(today)
    if review is None:
        return out, None
    limit = rcfg["no_show_limit"]

    # Tiles and "over the limit" (review day)
    day = days[days["date"] == review]
    day_rate = rate(day["no_shows"].sum(), day["completed"].sum()) if len(day) else float("nan")
    over = day[day["rate"] > limit].sort_values(["rate", "clinic_id"], ascending=[False, True])
    follow_by_clinic = follow.groupby(["clinic_label", "type"]).size().unstack(fill_value=0)

    # Country charts: every active clinic, review day, same y-scale
    active = clinics[clinics["active"].eq(True)]
    per_clinic = (active[["id", "country"]].rename(columns={"id": "clinic_id"})
                  .merge(day, on="clinic_id", how="left").fillna({"bookings": 0, "no_shows": 0}))
    per_clinic["rate"] = per_clinic["rate"].astype(float)  # clinics without a rate: NaN, never "over"
    per_clinic["label"] = per_clinic["clinic_id"].map(labels)
    per_clinic = per_clinic.sort_values(["rate", "label"], ascending=[False, True], na_position="last")
    ymax = max(per_clinic["bookings"].max(), 1) * 1.1
    charts, alts = {}, {}
    for code, country in COUNTRIES:
        rows = per_clinic[per_clinic["country"] == code]
        charts[f"chart_{code.lower()}"] = country_chart(rows, ymax, limit)
        over_here = ", ".join(f"{lab} {r:.0%}" for lab, r in zip(rows["label"], rows["rate"]) if r > limit)
        alts[code] = (f"Bar chart for {country}, {review:%d %B}: bookings (grey) and no-shows (red) for each clinic, "
                      f"sorted by no-show rate. Over the {limit:.0%} limit: {over_here or 'none'}.")

    # Trend: overall daily rate and rolling average
    recent = days[(days["date"] > review - timedelta(days=rcfg["trend_days"])) & (days["date"] <= review)]
    per_day = recent.groupby("date")[["no_shows", "completed"]].sum()
    per_day.index = pd.to_datetime(per_day.index)
    rolled = per_day.rolling(f"{rcfg['rolling_days']}D").sum()
    charts["trend_chart"] = trend_chart(rate(per_day["no_shows"], per_day["completed"]),
                                        rate(rolled["no_shows"], rolled["completed"]), limit)

    # Costs
    past = days[days["date"] <= review]
    costs = [
        (f"{review:%A}", past.loc[past["date"] == review, "est_cost"].sum()),
        ("Month to date", past.loc[past["date"] >= review.replace(day=1), "est_cost"].sum()),
        ("Last 90 days", past.loc[past["date"] > review - timedelta(days=90), "est_cost"].sum()),
        (f"Since {past['date'].min():%d %b %Y}" if len(past) else "Since start", past["est_cost"].sum()),
    ]
    hotspots = cost_hotspots(clean, clinics, review, cfg)

    digest = {
        "delivery_date": today, "review_date": review, "data_as_of": now,
        "subject": f"Nordvet no-shows {review:%a %d %b}: {day_rate:.1%}, {len(over)} clinics over the limit",
        "no_show_rate": day_rate, "clinics_over_limit": len(over), "clinics_to_follow_up": len(follow_by_clinic),
        "html": _html(now.tz_convert(cfg["timezone"]), review, day_rate, over, labels, follow_by_clinic, alts,
                      costs, hotspots, cfg),
        "clinics_csv": hotspots.to_csv(index=False, float_format="%.4f", lineterminator="\n"),
        **{f"{name}_png": png for name, png in charts.items()},
    }
    return out, digest


def _tile(label, value):
    return (f'<td style="padding:12px;border:1px solid {GRID};border-radius:6px;width:33%">'
            f'<div style="font-size:12px;color:{INK_2}">{label}</div>'
            f'<div style="font-size:26px;color:{INK};font-weight:600">{value}</div></td>')


def _cost_rows(hotspots, n):
    top = hotspots.head(n)
    widest = top["cost_index"].max()
    rows = []
    for r in top.itertuples():
        change = "n/a" if pd.isna(r.change_vs_own) else f"{r.change_vs_own:+.0%}"
        tag = f' <span style="font-size:11px;color:{RED};font-weight:600">hot spot</span>' if r.hot_spot else ""
        width = int(100 * r.cost_index / widest) if widest else 0
        rows.append(
            f'<tr><td style="padding:4px 12px 4px 0">{html.escape(r.clinic_label)}{tag}</td>'
            f'<td style="padding:4px 12px 4px 0;text-align:right">{r.cost_per_appt:.2f}</td>'
            f'<td style="padding:4px 6px 4px 0"><div style="background:{BLUE};height:10px;width:{width}px"></div></td>'
            f'<td style="padding:4px 12px 4px 0">{r.cost_index:.2f}</td>'
            f'<td style="padding:4px 12px 4px 0">{change}</td><td style="padding:4px 0">{r.driver}</td></tr>')
    return "".join(rows)


def _html(as_of, review, day_rate, over, labels, follow, alts, costs, hotspots, cfg):
    rcfg = cfg["report"]
    esc = html.escape
    limit = rcfg["no_show_limit"]
    worst = ", ".join(f"{esc(labels.get(c, c))} {r:.0%}" for c, r in
                      zip(over["clinic_id"][:rcfg["worst_clinics_listed"]], over["rate"]))
    follow_lines = []
    for clinic, counts in follow.sum(axis=1).sort_values(ascending=False).head(rcfg["followup_lines"]).items():
        parts = ", ".join(f"{n} {t}" for t, n in follow.loc[clinic].items() if n)
        follow_lines.append(f"<li><b>{esc(clinic)}</b>: {esc(parts)}</li>")
    more = len(follow) - len(follow_lines)
    if more > 0:
        follow_lines.append(f"<li>and {more} more clinics</li>")
    cost_cells = "".join(f'<td style="padding:6px 12px 6px 0"><div style="font-size:12px;color:{INK_2}">{esc(k)}</div>'
                         f'<div style="font-size:18px;color:{INK}">{v:,.0f}</div></td>' for k, v in costs)
    th = f'style="text-align:left;font-weight:400;color:{INK_2};padding:4px 12px 4px 0"'
    h2 = f'style="font-size:16px;color:{INK};margin:24px 0 8px"'
    country_charts = "".join(
        f'<h2 {h2}>{country}: bookings and no-shows, {review:%A %d %B}</h2>'
        f'<img src="cid:chart_{code.lower()}" alt="{esc(alts[code])}" style="width:100%;max-width:640px">'
        for code, country in COUNTRIES)
    return f"""<!doctype html><html lang="en"><body style="font-family:Segoe UI,Arial,sans-serif;color:{INK};max-width:680px;margin:auto">
<h1 style="font-size:20px;margin-bottom:2px">Nordvet no-shows, {review:%A %d %B %Y}</h1>
<div style="color:{INK_2};font-size:13px">Data as of {as_of:%a %d %b %Y %H:%M} (Copenhagen time)</div>
<table role="presentation" style="width:100%;border-collapse:separate;border-spacing:8px 0;margin:16px -8px"><tr>
{_tile("No-show rate", f"{day_rate:.1%}")}{_tile(f"Clinics over the {limit:.0%} limit", len(over))}{_tile("Clinics to follow up", len(follow))}
</tr></table>
<p style="margin:8px 0"><b>Over the limit:</b> {worst or "none"}{" ..." if len(over) > rcfg["worst_clinics_listed"] else ""}</p>
<h2 {h2}>Please follow up with these clinics</h2>
{"<ul style='margin:0;padding-left:20px'>" + "".join(follow_lines) + "</ul>" if follow_lines else "<p>Nothing to follow up.</p>"}
<p style="font-size:12px;color:{INK_2}">Status not updated: the visit is over but still marked booked.
Two clinics at once: the same patient is booked at two clinics at the same time.</p>
{country_charts}
<p style="font-size:12px;color:{INK_2}">Clinics sorted by no-show rate, highest first. Red names are over the {limit:.0%} limit.</p>
<h2 {h2}>No-show rate, last {rcfg["trend_days"]} days</h2>
<img src="cid:trend_chart" alt="Line chart of the daily no-show rate and its {rcfg["rolling_days"]}-day average" style="width:100%;max-width:640px">
<h2 {h2}>What it costs (estimated cost)</h2>
<table role="presentation"><tr>{cost_cells}</tr></table>
<h3 style="font-size:14px;margin:16px 0 4px">Where cost is highest relative to size (last {rcfg["cost_window_days"]} days)</h3>
<table style="border-collapse:collapse;font-size:13px">
<tr><th {th}>Clinic</th><th {th}>Cost per appointment</th><th {th} colspan="2">Cost index</th><th {th}>Change vs own previous {rcfg["cost_window_days"]} days</th><th {th}>Driver</th></tr>
{_cost_rows(hotspots, rcfg["cost_clinics_listed"])}
</table>
<p style="font-size:12px;color:{INK_2}">All clinics and columns are in the attached file clinics.csv.
Driver "frequency": more no-shows than average; "duration/weekend": the no-shows are long or on weekends.</p>
<p style="font-size:12px;color:{INK_2};border-top:1px solid {GRID};padding-top:8px;margin-top:24px">{esc(rcfg["cost_note"])}
Cost per minute {cfg["cost"]["cost_per_minute"]}, weekend multiplier {cfg["cost"]["weekend_multiplier"]} (assumptions, see config.toml).</p>
</body></html>"""

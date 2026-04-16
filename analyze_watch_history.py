#!/usr/bin/env python3
"""
Analyze a parsed YouTube watch history JSON (produced by parse_watch_history.py).

Usage:
    python analyze_watch_history.py <history.json> [--tz LOCAL_TZ_HOURS] [--out report.html]

Optional args:
    --tz        Local timezone offset in hours for time-of-day buckets.
                Defaults to -7 (PDT). Accepts floats like 5.5 for IST.
    --out       If given, writes a self-contained HTML report with charts.
    --top N     Number of items to show in "top" lists (default 15).

What it reports (printed to stdout, also written to HTML if --out used):

    1. Overview: total entries, date range, unique videos/channels
    2. Three duration estimates side-by-side:
        A) gap-capped-10min   (conservative)
        B) gap-capped-30min   (moderate)
        C) fixed-5min-per-video (simple)
    3. Daily watch time (table + ascii bar chart)
    4. Day-of-week aggregate
    5. Hour-of-day aggregate
    6. Heatmap: day-of-week x hour-of-day (counts & minutes)
    7. Monthly totals
    8. Top channels, top videos (by watch count)
    9. Session analysis (runs of activity with <30min gaps)
   10. Streaks: longest consecutive days watched
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean, median
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# Duration estimation methods
# ---------------------------------------------------------------------------

METHODS = {
    "gap_capped_10min": {
        "label": "Gap between videos, capped at 10 min",
        "cap_seconds": 10 * 60,
        "fixed": None,
    },
    "gap_capped_30min": {
        "label": "Gap between videos, capped at 30 min",
        "cap_seconds": 30 * 60,
        "fixed": None,
    },
    "fixed_5min": {
        "label": "Fixed 5 min per video",
        "cap_seconds": None,
        "fixed": 5 * 60,
    },
}


def estimate_durations(
    timestamps_utc: list[datetime],
    method: str,
) -> list[float]:
    """
    Return a list of estimated durations (seconds) aligned with `timestamps_utc`
    (sorted ascending).
    """
    cfg = METHODS[method]
    n = len(timestamps_utc)
    if n == 0:
        return []

    if cfg["fixed"] is not None:
        return [float(cfg["fixed"])] * n

    cap = cfg["cap_seconds"]
    durations: list[float] = []
    for i in range(n):
        if i < n - 1:
            gap = (timestamps_utc[i + 1] - timestamps_utc[i]).total_seconds()
            durations.append(min(max(gap, 0.0), cap))
        else:
            # last video: we don't know when they stopped; give it the cap
            # (or rather, the median of previous to be gentle). Use cap/2.
            durations.append(cap / 2.0)
    return durations


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def parse_iso(s: str) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fmt_hms(seconds: float) -> str:
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def ascii_bar(value: float, max_value: float, width: int = 40) -> str:
    if max_value <= 0:
        return ""
    filled = int(round(width * value / max_value))
    return "█" * filled + "·" * (width - filled)


# ---------------------------------------------------------------------------
# Core analytics
# ---------------------------------------------------------------------------

DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def analyze(
    entries: list[dict[str, Any]],
    local_offset_hours: float,
    top_n: int,
) -> dict[str, Any]:
    local_tz = timezone(timedelta(hours=local_offset_hours))

    # Keep only entries we can time-order
    rows = []
    for e in entries:
        dt = parse_iso(e.get("timestamp_iso") or "")
        if dt is None:
            continue
        rows.append((dt, e))
    rows.sort(key=lambda x: x[0])

    if not rows:
        return {"error": "No entries with parseable timestamps."}

    ts_utc = [r[0] for r in rows]
    local_dts = [dt.astimezone(local_tz) for dt in ts_utc]

    # --- Overview ---
    first_dt, last_dt = local_dts[0], local_dts[-1]
    unique_videos = {r[1].get("video_id") for r in rows if r[1].get("video_id")}
    unique_channels = {r[1].get("channel") for r in rows if r[1].get("channel")}
    overview = {
        "total_entries": len(rows),
        "first": first_dt.isoformat(),
        "last": last_dt.isoformat(),
        "span_days": (last_dt.date() - first_dt.date()).days + 1,
        "unique_videos": len(unique_videos),
        "unique_channels": len(unique_channels),
        "ads": sum(1 for r in rows
                   if (r[1].get("details") or "").lower().find("ads") >= 0),
        "removed": sum(1 for r in rows if r[1].get("removed")),
    }

    # --- Durations by method ---
    duration_sets = {
        m: estimate_durations(ts_utc, m) for m in METHODS
    }

    # --- Per-method aggregates ---
    by_method: dict[str, dict[str, Any]] = {}
    for m, durs in duration_sets.items():
        total = sum(durs)
        per_day: dict[str, float] = defaultdict(float)
        per_dow: dict[int, float] = defaultdict(float)
        per_hour: dict[int, float] = defaultdict(float)
        per_month: dict[str, float] = defaultdict(float)
        heatmap: dict[tuple[int, int], float] = defaultdict(float)
        heatmap_counts: dict[tuple[int, int], int] = defaultdict(int)
        for ldt, dur in zip(local_dts, durs):
            day_key = ldt.date().isoformat()
            per_day[day_key] += dur
            per_dow[ldt.weekday()] += dur
            per_hour[ldt.hour] += dur
            per_month[ldt.strftime("%Y-%m")] += dur
            heatmap[(ldt.weekday(), ldt.hour)] += dur
            heatmap_counts[(ldt.weekday(), ldt.hour)] += 1

        active_days = len(per_day)
        by_method[m] = {
            "label": METHODS[m]["label"],
            "total_seconds": total,
            "active_days": active_days,
            "avg_per_active_day": total / active_days if active_days else 0,
            "avg_per_calendar_day": total / overview["span_days"],
            "median_per_active_day": median(per_day.values()) if per_day else 0,
            "max_day": max(per_day.items(), key=lambda x: x[1])
                if per_day else None,
            "per_day": dict(per_day),
            "per_dow": dict(per_dow),
            "per_hour": dict(per_hour),
            "per_month": dict(per_month),
            "heatmap": {f"{d},{h}": v for (d, h), v in heatmap.items()},
            "heatmap_counts": {
                f"{d},{h}": v for (d, h), v in heatmap_counts.items()
            },
        }

    # --- Counts (independent of duration method) ---
    counts_per_day: dict[str, int] = defaultdict(int)
    counts_per_dow: dict[int, int] = defaultdict(int)
    counts_per_hour: dict[int, int] = defaultdict(int)
    for ldt in local_dts:
        counts_per_day[ldt.date().isoformat()] += 1
        counts_per_dow[ldt.weekday()] += 1
        counts_per_hour[ldt.hour] += 1

    # --- Top channels / videos ---
    ch_counter: Counter[str] = Counter()
    vid_counter: Counter[tuple[str, str]] = Counter()
    for _, e in rows:
        ch = e.get("channel")
        if ch:
            ch_counter[ch] += 1
        vid = e.get("video_id")
        if vid:
            vid_counter[(vid, e.get("title") or vid)] += 1

    # --- Sessions: runs where consecutive gaps < 30 min ---
    SESSION_GAP = 30 * 60
    sessions: list[dict[str, Any]] = []
    s_start = ts_utc[0]
    s_end = ts_utc[0]
    s_count = 1
    for i in range(1, len(ts_utc)):
        gap = (ts_utc[i] - ts_utc[i - 1]).total_seconds()
        if gap <= SESSION_GAP:
            s_end = ts_utc[i]
            s_count += 1
        else:
            sessions.append({
                "start": s_start.astimezone(local_tz).isoformat(),
                "end": s_end.astimezone(local_tz).isoformat(),
                "length_seconds": (s_end - s_start).total_seconds(),
                "videos": s_count,
            })
            s_start = ts_utc[i]
            s_end = ts_utc[i]
            s_count = 1
    sessions.append({
        "start": s_start.astimezone(local_tz).isoformat(),
        "end": s_end.astimezone(local_tz).isoformat(),
        "length_seconds": (s_end - s_start).total_seconds(),
        "videos": s_count,
    })

    # --- Streaks: longest run of consecutive calendar days with activity ---
    day_set = sorted({ldt.date() for ldt in local_dts})
    longest = current = 1
    longest_end = current_end = day_set[0]
    for i in range(1, len(day_set)):
        if (day_set[i] - day_set[i - 1]).days == 1:
            current += 1
            current_end = day_set[i]
            if current > longest:
                longest = current
                longest_end = current_end
        else:
            current = 1
            current_end = day_set[i]
    streak = {
        "longest_days": longest,
        "ending_on": longest_end.isoformat(),
    }

    return {
        "overview": overview,
        "by_method": by_method,
        "counts": {
            "per_day": dict(counts_per_day),
            "per_dow": dict(counts_per_dow),
            "per_hour": dict(counts_per_hour),
        },
        "top_channels": ch_counter.most_common(top_n),
        "top_videos": [
            {"video_id": vid, "title": title, "count": n}
            for (vid, title), n in vid_counter.most_common(top_n)
        ],
        "sessions_summary": {
            "total_sessions": len(sessions),
            "avg_videos_per_session":
                mean(s["videos"] for s in sessions) if sessions else 0,
            "avg_length_seconds":
                mean(s["length_seconds"] for s in sessions) if sessions else 0,
            "longest_session":
                max(sessions, key=lambda s: s["length_seconds"])
                if sessions else None,
        },
        "sessions": sessions,
        "streak": streak,
    }


# ---------------------------------------------------------------------------
# Pretty-printing for terminal
# ---------------------------------------------------------------------------

def print_report(report: dict[str, Any], top_n: int) -> None:
    if "error" in report:
        print("ERROR:", report["error"])
        return

    ov = report["overview"]
    print("=" * 72)
    print("YOUTUBE WATCH HISTORY REPORT")
    print("=" * 72)
    print(f"Entries        : {ov['total_entries']:,}")
    print(f"Date range     : {ov['first']}  →  {ov['last']}")
    print(f"Span (days)    : {ov['span_days']:,}")
    print(f"Unique videos  : {ov['unique_videos']:,}")
    print(f"Unique channels: {ov['unique_channels']:,}")
    print(f"Ads entries    : {ov['ads']:,}")
    print(f"Removed videos : {ov['removed']:,}")
    print()

    print("-" * 72)
    print("WATCH-TIME ESTIMATES (3 methods side-by-side)")
    print("-" * 72)
    print(f"{'Method':38} {'Total':>12} {'/active day':>14} {'/cal day':>12}")
    for m, data in report["by_method"].items():
        print(f"{data['label'][:38]:38} "
              f"{fmt_hms(data['total_seconds']):>12} "
              f"{fmt_hms(data['avg_per_active_day']):>14} "
              f"{fmt_hms(data['avg_per_calendar_day']):>12}")
    print()

    # Use the 30min-capped method as the primary for the remaining sections
    primary = "gap_capped_30min"
    p = report["by_method"][primary]
    print(f"(Remaining sections use: {p['label']})")
    print()

    # Day-of-week
    print("-" * 72)
    print("BY DAY OF WEEK")
    print("-" * 72)
    max_v = max(p["per_dow"].values()) if p["per_dow"] else 0
    for d in range(7):
        v = p["per_dow"].get(d, 0)
        print(f"  {DAY_NAMES[d]}  {fmt_hms(v):>10}  {ascii_bar(v, max_v)}")
    print()

    # Hour-of-day
    print("-" * 72)
    print("BY HOUR OF DAY (local)")
    print("-" * 72)
    max_v = max(p["per_hour"].values()) if p["per_hour"] else 0
    for h in range(24):
        v = p["per_hour"].get(h, 0)
        print(f"  {h:02d}:00  {fmt_hms(v):>10}  {ascii_bar(v, max_v, 30)}")
    print()

    # Top days
    print("-" * 72)
    print(f"TOP {top_n} DAYS BY WATCH TIME")
    print("-" * 72)
    top_days = sorted(p["per_day"].items(), key=lambda x: x[1], reverse=True)[:top_n]
    max_v = top_days[0][1] if top_days else 0
    for day, v in top_days:
        print(f"  {day}  {fmt_hms(v):>10}  {ascii_bar(v, max_v, 30)}")
    print()

    # Monthly
    print("-" * 72)
    print("BY MONTH")
    print("-" * 72)
    max_v = max(p["per_month"].values()) if p["per_month"] else 0
    for month, v in sorted(p["per_month"].items()):
        print(f"  {month}  {fmt_hms(v):>10}  {ascii_bar(v, max_v, 30)}")
    print()

    # Heatmap
    print("-" * 72)
    print("HEATMAP (rows=day of week, cols=hour 0–23, units=minutes)")
    print("-" * 72)
    hm = p["heatmap"]
    # Build 7x24 minutes matrix
    matrix = [[0.0] * 24 for _ in range(7)]
    for key, secs in hm.items():
        d, h = key.split(",")
        matrix[int(d)][int(h)] = secs / 60.0
    flat_max = max((v for row in matrix for v in row), default=0)
    print("       " + "".join(f"{h:>3}" for h in range(24)))
    shades = " .:-=+*#%@"
    for d in range(7):
        row_cells = ""
        for h in range(24):
            if flat_max <= 0:
                idx = 0
            else:
                idx = min(len(shades) - 1,
                          int(matrix[d][h] / flat_max * (len(shades) - 1)))
            row_cells += f"  {shades[idx]}"
        print(f"  {DAY_NAMES[d]}  {row_cells}")
    print()

    # Top channels
    print("-" * 72)
    print(f"TOP {top_n} CHANNELS (by video count)")
    print("-" * 72)
    for ch, n in report["top_channels"]:
        print(f"  {n:>5}  {ch}")
    print()

    # Top videos
    print("-" * 72)
    print(f"TOP {top_n} VIDEOS (by rewatch count)")
    print("-" * 72)
    for v in report["top_videos"]:
        if v["count"] > 1:
            print(f"  {v['count']:>3}×  {v['title'][:60]}")
    print()

    # Sessions
    s = report["sessions_summary"]
    print("-" * 72)
    print("SESSIONS (runs with <30 min gaps)")
    print("-" * 72)
    print(f"  Total sessions        : {s['total_sessions']:,}")
    print(f"  Avg videos / session  : {s['avg_videos_per_session']:.1f}")
    print(f"  Avg session length    : {fmt_hms(s['avg_length_seconds'])}")
    if s["longest_session"]:
        ls = s["longest_session"]
        print(f"  Longest session       : {fmt_hms(ls['length_seconds'])} "
              f"({ls['videos']} videos, starting {ls['start']})")
    print()

    # Streak
    st = report["streak"]
    print("-" * 72)
    print("LONGEST DAILY STREAK")
    print("-" * 72)
    print(f"  {st['longest_days']} consecutive days, ending {st['ending_on']}")
    print()


# ---------------------------------------------------------------------------
# Optional HTML report
# ---------------------------------------------------------------------------

HTML_TEMPLATE = """<!doctype html>
<html><head><meta charset="utf-8">
<title>YouTube Watch History Report</title>
<style>
 body{font-family:system-ui,sans-serif;max-width:960px;margin:24px auto;padding:0 16px;color:#222}
 h1,h2{border-bottom:1px solid #ddd;padding-bottom:4px}
 table{border-collapse:collapse;width:100%;margin:12px 0}
 th,td{border:1px solid #e0e0e0;padding:6px 10px;text-align:left;font-size:14px}
 th{background:#f5f5f5}
 .bar{background:#4a90e2;height:14px;display:inline-block;vertical-align:middle}
 .num{text-align:right;font-variant-numeric:tabular-nums}
 .heatmap td{padding:2px 4px;font-size:11px;text-align:center}
 .muted{color:#888;font-size:12px}
</style></head><body>
__BODY__
</body></html>
"""


def render_html(report: dict[str, Any], top_n: int) -> str:
    if "error" in report:
        return HTML_TEMPLATE.replace(
            "__BODY__", f"<h1>Error</h1><p>{report['error']}</p>")

    ov = report["overview"]
    parts: list[str] = ["<h1>YouTube Watch History Report</h1>"]

    parts.append("<h2>Overview</h2><table>")
    for k, v in ov.items():
        parts.append(f"<tr><th>{k}</th><td class='num'>{v}</td></tr>")
    parts.append("</table>")

    parts.append("<h2>Watch-time estimates</h2><table>")
    parts.append("<tr><th>Method</th><th>Total</th><th>Per active day</th>"
                 "<th>Per calendar day</th></tr>")
    for _, d in report["by_method"].items():
        parts.append(
            f"<tr><td>{d['label']}</td>"
            f"<td class='num'>{fmt_hms(d['total_seconds'])}</td>"
            f"<td class='num'>{fmt_hms(d['avg_per_active_day'])}</td>"
            f"<td class='num'>{fmt_hms(d['avg_per_calendar_day'])}</td></tr>")
    parts.append("</table><p class='muted'>Remaining sections use the "
                 "30-min-capped gap method.</p>")

    primary = report["by_method"]["gap_capped_30min"]

    def bar_row(label: str, value: float, max_v: float) -> str:
        pct = (value / max_v * 100) if max_v else 0
        return (f"<tr><td>{label}</td>"
                f"<td class='num'>{fmt_hms(value)}</td>"
                f"<td><span class='bar' style='width:{pct:.1f}%'></span></td></tr>")

    parts.append("<h2>By day of week</h2><table>")
    mx = max(primary["per_dow"].values()) if primary["per_dow"] else 0
    for d in range(7):
        parts.append(bar_row(DAY_NAMES[d], primary["per_dow"].get(d, 0), mx))
    parts.append("</table>")

    parts.append("<h2>By hour of day (local)</h2><table>")
    mx = max(primary["per_hour"].values()) if primary["per_hour"] else 0
    for h in range(24):
        parts.append(bar_row(f"{h:02d}:00", primary["per_hour"].get(h, 0), mx))
    parts.append("</table>")

    parts.append("<h2>By month</h2><table>")
    mx = max(primary["per_month"].values()) if primary["per_month"] else 0
    for m, v in sorted(primary["per_month"].items()):
        parts.append(bar_row(m, v, mx))
    parts.append("</table>")

    parts.append("<h2>Heatmap (day of week × hour, minutes)</h2>")
    matrix = [[0.0] * 24 for _ in range(7)]
    for key, secs in primary["heatmap"].items():
        d, h = key.split(",")
        matrix[int(d)][int(h)] = secs / 60.0
    flat_max = max((v for row in matrix for v in row), default=0)
    parts.append("<table class='heatmap'><tr><th></th>" +
                 "".join(f"<th>{h}</th>" for h in range(24)) + "</tr>")
    for d in range(7):
        cells = []
        for h in range(24):
            v = matrix[d][h]
            intensity = int((v / flat_max) * 200) if flat_max else 0
            bg = f"rgb({255 - intensity},{255 - intensity // 2},255)"
            cells.append(f"<td style='background:{bg}' "
                         f"title='{v:.1f} min'>{int(v) if v >= 1 else ''}</td>")
        parts.append(f"<tr><th>{DAY_NAMES[d]}</th>" + "".join(cells) + "</tr>")
    parts.append("</table>")

    parts.append(f"<h2>Top {top_n} days</h2><table>")
    top_days = sorted(primary["per_day"].items(),
                      key=lambda x: x[1], reverse=True)[:top_n]
    mx = top_days[0][1] if top_days else 0
    for day, v in top_days:
        parts.append(bar_row(day, v, mx))
    parts.append("</table>")

    parts.append(f"<h2>Top {top_n} channels</h2><table>")
    parts.append("<tr><th>Channel</th><th>Videos</th></tr>")
    for ch, n in report["top_channels"]:
        parts.append(f"<tr><td>{ch}</td><td class='num'>{n}</td></tr>")
    parts.append("</table>")

    parts.append(f"<h2>Most rewatched videos</h2><table>")
    parts.append("<tr><th>Title</th><th>Count</th></tr>")
    for v in report["top_videos"]:
        if v["count"] > 1:
            parts.append(f"<tr><td>{v['title']}</td>"
                         f"<td class='num'>{v['count']}</td></tr>")
    parts.append("</table>")

    s = report["sessions_summary"]
    parts.append("<h2>Sessions (&lt;30 min gaps)</h2><table>")
    parts.append(f"<tr><th>Total sessions</th><td class='num'>{s['total_sessions']}</td></tr>")
    parts.append(f"<tr><th>Avg videos / session</th><td class='num'>{s['avg_videos_per_session']:.1f}</td></tr>")
    parts.append(f"<tr><th>Avg session length</th><td class='num'>{fmt_hms(s['avg_length_seconds'])}</td></tr>")
    if s["longest_session"]:
        ls = s["longest_session"]
        parts.append(f"<tr><th>Longest session</th><td>{fmt_hms(ls['length_seconds'])} "
                     f"({ls['videos']} videos, starting {ls['start']})</td></tr>")
    parts.append("</table>")

    st = report["streak"]
    parts.append(f"<h2>Longest daily streak</h2>"
                 f"<p>{st['longest_days']} consecutive days, ending "
                 f"{st['ending_on']}.</p>")

    return HTML_TEMPLATE.replace("__BODY__", "\n".join(parts))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("json_path", type=Path)
    ap.add_argument("--tz", type=float, default=-7.0,
                    help="Local timezone offset hours (default -7 PDT)")
    ap.add_argument("--out", type=Path, default=None,
                    help="Optional HTML report output path")
    ap.add_argument("--top", type=int, default=15,
                    help="Top N items in top-lists (default 15)")
    ap.add_argument("--dump-json", type=Path, default=None,
                    help="Optional path to dump the full report JSON")
    args = ap.parse_args()

    if not args.json_path.exists():
        print(f"File not found: {args.json_path}", file=sys.stderr)
        return 1

    entries = json.loads(args.json_path.read_text(encoding="utf-8"))
    report = analyze(entries, args.tz, args.top)
    print_report(report, args.top)

    if args.out:
        args.out.write_text(render_html(report, args.top), encoding="utf-8")
        print(f"HTML report written to: {args.out}")

    if args.dump_json:
        args.dump_json.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"Report JSON dumped to: {args.dump_json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

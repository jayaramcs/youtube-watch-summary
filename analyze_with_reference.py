#!/usr/bin/env python3
"""
Analyze YouTube watch history using real durations from the video reference
file produced by build_video_reference.py. Generates:

    1. A stdout text summary
    2. A self-contained, interactive HTML report (single file, no server)

The HTML report includes:
    - Overview cards (total watch time, span, unique videos, etc.)
    - Shorts vs regular videos comparison (<= 60s classified as Short)
    - Three duration-estimation methods side-by-side for transparency
    - By day-of-week and by-hour charts
    - Day x hour heatmap
    - Daily timeline
    - Category breakdown (from YouTube's category IDs)
    - Top channels
    - Full searchable/sortable video table: link, title, channel, duration,
      watch count, first watched, last watched, total time spent, has_transcript

Usage:
    python analyze_with_reference.py watch-history.json video_reference.json \
        [--tz -7] [--out report.html] [--top 25]

Accuracy notes:
    - "Real clipped" method: for each watch event, credit
        min(video_duration, gap_to_next_click_in_seconds)
      So a 55-second Short can never count as more than 55 seconds, even if
      you didn't open another video for an hour. This is the most accurate
      estimate we can produce from this data.
    - Where real duration is missing (video deleted/private/uncached), we fall
      back to the 30-min-gap method for that event only.
"""

from __future__ import annotations

import argparse
import html
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean, median
from typing import Any

# YouTube category IDs -> human-readable names
# https://developers.google.com/youtube/v3/docs/videoCategories/list
YT_CATEGORIES = {
    "1": "Film & Animation", "2": "Autos & Vehicles", "10": "Music",
    "15": "Pets & Animals", "17": "Sports", "18": "Short Movies",
    "19": "Travel & Events", "20": "Gaming", "21": "Videoblogging",
    "22": "People & Blogs", "23": "Comedy", "24": "Entertainment",
    "25": "News & Politics", "26": "Howto & Style", "27": "Education",
    "28": "Science & Technology", "29": "Nonprofits & Activism",
    "30": "Movies", "31": "Anime/Animation", "32": "Action/Adventure",
    "33": "Classics", "34": "Comedy", "35": "Documentary", "36": "Drama",
    "37": "Family", "38": "Foreign", "39": "Horror", "40": "Sci-Fi/Fantasy",
    "41": "Thriller", "42": "Shorts", "43": "Shows", "44": "Trailers",
}

DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
SHORTS_THRESHOLD_SECONDS = 60

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def parse_iso(s: str | None) -> datetime | None:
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
    if seconds < 0:
        seconds = 0
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def is_short(ref_entry: dict[str, Any]) -> bool:
    """A video is considered a Short if duration <= 60s."""
    d = ref_entry.get("duration_seconds") if ref_entry else None
    if d is None:
        return False
    return d <= SHORTS_THRESHOLD_SECONDS


# ---------------------------------------------------------------------------
# Duration estimation methods (for transparency/comparison)
# ---------------------------------------------------------------------------

def gap_to_next(ts_utc: list[datetime], i: int, fallback: float) -> float:
    """Seconds from event i to event i+1, or `fallback` for the last event."""
    if i >= len(ts_utc) - 1:
        return fallback
    gap = (ts_utc[i + 1] - ts_utc[i]).total_seconds()
    return max(gap, 0.0)


def compute_durations(
    ts_utc: list[datetime],
    refs: list[dict[str, Any] | None],
) -> dict[str, list[float]]:
    """Return {method_name: [seconds_per_event]} for all estimation methods."""
    n = len(ts_utc)
    durations: dict[str, list[float]] = {
        "gap_capped_10min": [],
        "gap_capped_30min": [],
        "fixed_5min": [],
        "real_clipped": [],
    }
    for i in range(n):
        gap = gap_to_next(ts_utc, i, fallback=30 * 60 / 2)

        durations["gap_capped_10min"].append(min(gap, 10 * 60))
        durations["gap_capped_30min"].append(min(gap, 30 * 60))
        durations["fixed_5min"].append(5 * 60.0)

        real = None
        if refs[i]:
            real = refs[i].get("duration_seconds")
        if real and real > 0:
            # clip real duration by gap so skipped videos aren't overcounted
            if i < n - 1:
                durations["real_clipped"].append(min(float(real), gap))
            else:
                durations["real_clipped"].append(float(real))
        else:
            # no real duration -> fall back to 30-min-capped gap
            durations["real_clipped"].append(min(gap, 30 * 60))
    return durations


# ---------------------------------------------------------------------------
# Core analysis
# ---------------------------------------------------------------------------

def analyze(
    entries: list[dict[str, Any]],
    reference: dict[str, dict[str, Any]],
    local_offset_hours: float,
    top_n: int,
) -> dict[str, Any]:
    local_tz = timezone(timedelta(hours=local_offset_hours))

    # Keep time-orderable events only
    events = []
    for e in entries:
        dt = parse_iso(e.get("timestamp_iso"))
        if dt is None:
            continue
        vid = e.get("video_id")
        ref = reference.get(vid) if vid else None
        events.append({"dt_utc": dt, "dt_local": dt.astimezone(local_tz),
                       "vid": vid, "ref": ref, "raw": e})
    events.sort(key=lambda x: x["dt_utc"])

    if not events:
        return {"error": "No events with parseable timestamps."}

    ts_utc = [ev["dt_utc"] for ev in events]
    refs = [ev["ref"] for ev in events]
    durations_all = compute_durations(ts_utc, refs)

    # --- Overview ---
    first = events[0]["dt_local"]
    last = events[-1]["dt_local"]
    unique_vids = {ev["vid"] for ev in events if ev["vid"]}
    unique_channels = {
        (ev["ref"] or {}).get("channel_title") or ev["raw"].get("channel")
        for ev in events
    }
    unique_channels.discard(None)

    with_real = sum(
        1 for ev in events
        if ev["ref"] and ev["ref"].get("duration_seconds")
    )
    shorts_count = sum(1 for ev in events if is_short(ev["ref"]))

    overview = {
        "total_events": len(events),
        "first": first.isoformat(),
        "last": last.isoformat(),
        "span_days": (last.date() - first.date()).days + 1,
        "unique_videos": len(unique_vids),
        "unique_channels": len(unique_channels),
        "with_real_duration": with_real,
        "real_duration_pct": 100 * with_real / len(events) if events else 0,
        "shorts_events": shorts_count,
        "shorts_pct": 100 * shorts_count / len(events) if events else 0,
    }

    # --- Per-method totals + per-day for the primary method ---
    by_method: dict[str, dict[str, Any]] = {}
    labels = {
        "gap_capped_10min": "Gap capped 10 min",
        "gap_capped_30min": "Gap capped 30 min",
        "fixed_5min": "Fixed 5 min/video",
        "real_clipped": "Real duration (clipped)",
    }
    for m, durs in durations_all.items():
        per_day: dict[str, float] = defaultdict(float)
        for ev, d in zip(events, durs):
            per_day[ev["dt_local"].date().isoformat()] += d
        total = sum(durs)
        active = len(per_day)
        by_method[m] = {
            "label": labels[m],
            "total_seconds": total,
            "active_days": active,
            "avg_per_active_day": total / active if active else 0,
            "avg_per_calendar_day": total / overview["span_days"],
            "per_day": dict(per_day),
        }

    # --- Primary method is real_clipped; build all drilldowns from it ---
    primary = durations_all["real_clipped"]

    def bucket_sum(key_fn) -> dict[Any, float]:
        out: dict[Any, float] = defaultdict(float)
        for ev, d in zip(events, primary):
            out[key_fn(ev)] += d
        return dict(out)

    def bucket_count(key_fn) -> dict[Any, int]:
        out: dict[Any, int] = defaultdict(int)
        for ev in events:
            out[key_fn(ev)] += 1
        return dict(out)

    # Split Shorts vs Regular vs Unknown (unknown = no duration in reference)
    def classify(ev) -> str:
        d = (ev["ref"] or {}).get("duration_seconds") if ev["ref"] else None
        if d is None:
            return "unknown"
        return "short" if d <= SHORTS_THRESHOLD_SECONDS else "regular"

    def bucket_sum_by_class(key_fn) -> dict[tuple[Any, str], float]:
        out: dict[tuple[Any, str], float] = defaultdict(float)
        for ev, d in zip(events, primary):
            out[(key_fn(ev), classify(ev))] += d
        return dict(out)

    per_day = bucket_sum(lambda ev: ev["dt_local"].date().isoformat())
    per_dow = bucket_sum(lambda ev: ev["dt_local"].weekday())
    per_hour = bucket_sum(lambda ev: ev["dt_local"].hour)
    per_month = bucket_sum(lambda ev: ev["dt_local"].strftime("%Y-%m"))

    counts_per_day = bucket_count(lambda ev: ev["dt_local"].date().isoformat())

    per_day_split = bucket_sum_by_class(
        lambda ev: ev["dt_local"].date().isoformat())
    per_dow_split = bucket_sum_by_class(lambda ev: ev["dt_local"].weekday())
    per_hour_split = bucket_sum_by_class(lambda ev: ev["dt_local"].hour)

    # Heatmap: dow x hour, in seconds
    heatmap: dict[tuple[int, int], float] = defaultdict(float)
    for ev, d in zip(events, primary):
        heatmap[(ev["dt_local"].weekday(), ev["dt_local"].hour)] += d

    # --- Category breakdown ---
    per_category: dict[str, float] = defaultdict(float)
    cat_counts: dict[str, int] = defaultdict(int)
    for ev, d in zip(events, primary):
        cat_id = (ev["ref"] or {}).get("category_id")
        cat_name = YT_CATEGORIES.get(cat_id or "", "Unknown")
        per_category[cat_name] += d
        cat_counts[cat_name] += 1

    # --- Top channels (by watch count and by time) ---
    ch_time: dict[str, float] = defaultdict(float)
    ch_count: dict[str, int] = defaultdict(int)
    for ev, d in zip(events, primary):
        ch = ((ev["ref"] or {}).get("channel_title")
              or ev["raw"].get("channel")
              or "Unknown")
        ch_time[ch] += d
        ch_count[ch] += 1

    top_channels = sorted(ch_time.items(), key=lambda x: -x[1])[:top_n]
    top_channels_by_count = sorted(ch_count.items(), key=lambda x: -x[1])[:top_n]

    # --- Per-video aggregates for the table ---
    vid_agg: dict[str, dict[str, Any]] = {}
    for ev, d in zip(events, primary):
        vid = ev["vid"]
        if not vid:
            continue
        if vid not in vid_agg:
            ref = ev["ref"] or {}
            vid_agg[vid] = {
                "video_id": vid,
                "video_url": f"https://www.youtube.com/watch?v={vid}",
                "title": ref.get("title") or ev["raw"].get("title") or vid,
                "channel": (ref.get("channel_title")
                            or ev["raw"].get("channel") or ""),
                "duration_seconds": ref.get("duration_seconds"),
                "is_short": is_short(ref),
                "category": YT_CATEGORIES.get(ref.get("category_id") or "", "Unknown"),
                "has_transcript":
                    bool(ev["ref"] and ev["ref"].get("transcript")),
                "watch_count": 0,
                "total_watch_seconds": 0.0,
                "first_watched": ev["dt_local"].isoformat(),
                "last_watched": ev["dt_local"].isoformat(),
                "view_count": ref.get("view_count"),
                "like_count": ref.get("like_count"),
                "published_at": ref.get("published_at"),
            }
        row = vid_agg[vid]
        row["watch_count"] += 1
        row["total_watch_seconds"] += d
        iso = ev["dt_local"].isoformat()
        if iso < row["first_watched"]:
            row["first_watched"] = iso
        if iso > row["last_watched"]:
            row["last_watched"] = iso

    videos_table = sorted(vid_agg.values(),
                          key=lambda r: -r["total_watch_seconds"])

    # --- Sessions (<30min gap) ---
    SESSION_GAP = 30 * 60
    sessions: list[dict[str, Any]] = []
    s_start = events[0]; s_end = events[0]; s_videos = 1; s_secs = primary[0]
    for i in range(1, len(events)):
        gap = (events[i]["dt_utc"] - events[i - 1]["dt_utc"]).total_seconds()
        if gap <= SESSION_GAP:
            s_end = events[i]; s_videos += 1; s_secs += primary[i]
        else:
            sessions.append({
                "start": s_start["dt_local"].isoformat(),
                "end": s_end["dt_local"].isoformat(),
                "videos": s_videos,
                "watch_seconds": s_secs,
            })
            s_start = events[i]; s_end = events[i]
            s_videos = 1; s_secs = primary[i]
    sessions.append({
        "start": s_start["dt_local"].isoformat(),
        "end": s_end["dt_local"].isoformat(),
        "videos": s_videos,
        "watch_seconds": s_secs,
    })

    # --- Streak ---
    day_set = sorted({ev["dt_local"].date() for ev in events})
    longest = current = 1
    longest_end = current_end = day_set[0]
    for i in range(1, len(day_set)):
        if (day_set[i] - day_set[i - 1]).days == 1:
            current += 1
            current_end = day_set[i]
            if current > longest:
                longest = current; longest_end = current_end
        else:
            current = 1; current_end = day_set[i]

    return {
        "overview": overview,
        "by_method": by_method,
        "per_day": per_day,
        "per_dow": per_dow,
        "per_hour": per_hour,
        "per_month": per_month,
        "counts_per_day": counts_per_day,
        "per_day_split": {f"{k[0]}|{k[1]}": v for k, v in per_day_split.items()},
        "per_dow_split": {f"{k[0]}|{k[1]}": v for k, v in per_dow_split.items()},
        "per_hour_split": {f"{k[0]}|{k[1]}": v for k, v in per_hour_split.items()},
        "heatmap": {f"{k[0]},{k[1]}": v for k, v in heatmap.items()},
        "per_category": dict(per_category),
        "cat_counts": dict(cat_counts),
        "top_channels_by_time": top_channels,
        "top_channels_by_count": top_channels_by_count,
        "videos_table": videos_table,
        "sessions_summary": {
            "total": len(sessions),
            "avg_videos": mean(s["videos"] for s in sessions) if sessions else 0,
            "avg_seconds": mean(s["watch_seconds"] for s in sessions) if sessions else 0,
            "longest": max(sessions, key=lambda s: s["watch_seconds"])
                       if sessions else None,
        },
        "streak": {"longest_days": longest, "ending_on": longest_end.isoformat()},
    }


# ---------------------------------------------------------------------------
# Stdout summary
# ---------------------------------------------------------------------------

def print_summary(report: dict[str, Any]) -> None:
    if "error" in report:
        print("ERROR:", report["error"]); return
    ov = report["overview"]
    print("=" * 70)
    print("YOUTUBE WATCH HISTORY — ANALYSIS")
    print("=" * 70)
    print(f"Events              : {ov['total_events']:,}")
    print(f"Date range          : {ov['first'][:10]}  →  {ov['last'][:10]}")
    print(f"Span                : {ov['span_days']:,} days")
    print(f"Unique videos       : {ov['unique_videos']:,}")
    print(f"Unique channels     : {ov['unique_channels']:,}")
    print(f"With real duration  : {ov['with_real_duration']:,}  "
          f"({ov['real_duration_pct']:.1f}%)")
    print(f"Shorts (≤60s)       : {ov['shorts_events']:,}  "
          f"({ov['shorts_pct']:.1f}%)")
    print()
    print("-" * 70)
    print("TOTAL WATCH TIME — all methods")
    print("-" * 70)
    for m, d in report["by_method"].items():
        print(f"  {d['label']:<30}  {fmt_hms(d['total_seconds']):>12}  "
              f"(avg/day {fmt_hms(d['avg_per_calendar_day'])})")
    print()
    print("  ** Primary method for the rest of the report is Real (clipped) **")
    print()
    primary = report["by_method"]["real_clipped"]
    print(f"Total (real)        : {fmt_hms(primary['total_seconds'])}")
    print(f"Active days         : {primary['active_days']:,}")
    print(f"Avg per active day  : {fmt_hms(primary['avg_per_active_day'])}")
    print(f"Avg per calendar day: {fmt_hms(primary['avg_per_calendar_day'])}")
    print()
    print("-" * 70)
    print("BY DAY OF WEEK (real method)")
    print("-" * 70)
    mx = max(report["per_dow"].values()) if report["per_dow"] else 0
    for d in range(7):
        v = report["per_dow"].get(d, 0)
        bar = "█" * int(round(30 * v / mx)) if mx else ""
        print(f"  {DAY_NAMES[d]}  {fmt_hms(v):>10}  {bar}")
    print()
    print("-" * 70)
    print("BY HOUR (real method)")
    print("-" * 70)
    mx = max(report["per_hour"].values()) if report["per_hour"] else 0
    for h in range(24):
        v = report["per_hour"].get(h, 0)
        bar = "█" * int(round(30 * v / mx)) if mx else ""
        print(f"  {h:02d}:00  {fmt_hms(v):>10}  {bar}")
    print()
    print("-" * 70)
    print("TOP CATEGORIES")
    print("-" * 70)
    for cat, secs in sorted(report["per_category"].items(),
                            key=lambda x: -x[1])[:15]:
        n = report["cat_counts"].get(cat, 0)
        print(f"  {cat:<26}  {fmt_hms(secs):>10}  ({n:,} videos)")
    print()
    print("-" * 70)
    print("TOP CHANNELS BY TIME")
    print("-" * 70)
    for ch, secs in report["top_channels_by_time"][:15]:
        print(f"  {ch[:40]:<40}  {fmt_hms(secs):>10}")
    print()
    s = report["sessions_summary"]
    print(f"Sessions (<30min gap): {s['total']:,}  "
          f"avg {s['avg_videos']:.1f} vids / {fmt_hms(s['avg_seconds'])}")
    if s["longest"]:
        L = s["longest"]
        print(f"Longest session      : {fmt_hms(L['watch_seconds'])} "
              f"({L['videos']} vids, {L['start'][:16]})")
    st = report["streak"]
    print(f"Longest daily streak : {st['longest_days']} days "
          f"(ending {st['ending_on']})")
    print()


# ---------------------------------------------------------------------------
# Interactive HTML report (self-contained, Chart.js via CDN)
# ---------------------------------------------------------------------------

HTML_TEMPLATE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>YouTube Watch History Report</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
<style>
 :root{
   --bg:#f8f9fb; --fg:#1f2937; --muted:#6b7280; --border:#e5e7eb;
   --card:#fff; --accent:#3b82f6; --short:#f59e0b; --regular:#10b981;
   --unknown:#9ca3af;
 }
 *{box-sizing:border-box}
 body{margin:0;padding:24px;font-family:-apple-system,system-ui,Segoe UI,Roboto,sans-serif;
      background:var(--bg);color:var(--fg);line-height:1.45}
 h1,h2{margin:0 0 12px}
 h1{font-size:24px} h2{font-size:18px;border-bottom:1px solid var(--border);padding-bottom:6px;margin-top:28px}
 .wrap{max-width:1200px;margin:0 auto}
 .muted{color:var(--muted);font-size:13px}
 .cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin:16px 0}
 .card{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:14px}
 .card .k{font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:0.5px}
 .card .v{font-size:22px;font-weight:600;margin-top:4px}
 .panel{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:16px;margin:12px 0}
 .chartbox{position:relative;height:320px}
 .chartbox.tall{height:420px}
 table{width:100%;border-collapse:collapse;font-size:13px}
 th,td{padding:8px 10px;border-bottom:1px solid var(--border);text-align:left;vertical-align:top}
 th{background:#f3f4f6;cursor:pointer;user-select:none;position:sticky;top:0}
 th:hover{background:#e5e7eb}
 th .arr{color:var(--muted);margin-left:4px;font-size:10px}
 tr:hover td{background:#f9fafb}
 td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
 .tablewrap{max-height:600px;overflow:auto;border:1px solid var(--border);border-radius:10px}
 .badge{display:inline-block;padding:1px 6px;border-radius:10px;font-size:11px;font-weight:500}
 .b-short{background:#fef3c7;color:#92400e}
 .b-regular{background:#d1fae5;color:#065f46}
 .b-unknown{background:#e5e7eb;color:#374151}
 .b-yes{background:#dbeafe;color:#1e40af}
 .filterrow{display:flex;gap:8px;margin-bottom:10px;flex-wrap:wrap;align-items:center}
 .filterrow input,.filterrow select{padding:6px 10px;border:1px solid var(--border);border-radius:6px;font-size:13px}
 .filterrow input[type="search"]{flex:1;min-width:200px}
 .heatmap{border-collapse:collapse;font-size:11px}
 .heatmap th,.heatmap td{padding:3px 5px;border:1px solid var(--border);text-align:center;font-weight:normal}
 .heatmap .rowlbl{font-weight:600;background:#f3f4f6}
 a{color:var(--accent);text-decoration:none}
 a:hover{text-decoration:underline}
 .methods-table td:first-child{font-weight:500}
 .splitnote{font-size:12px;color:var(--muted);margin-bottom:8px}
 .truncate{max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;display:inline-block}
</style></head><body>
<div class="wrap">
__BODY__
</div>
<script>
const DATA = __DATA__;

function fmtHMS(sec){
  sec = Math.max(0, Math.round(sec));
  const h = Math.floor(sec/3600), m = Math.floor((sec%3600)/60), s = sec%60;
  if(h) return h+"h "+String(m).padStart(2,"0")+"m";
  if(m) return m+"m "+String(s).padStart(2,"0")+"s";
  return s+"s";
}
function fmtShort(sec){
  const m = sec/60;
  if(m < 1) return Math.round(sec)+"s";
  if(m < 60) return m.toFixed(0)+"m";
  return (m/60).toFixed(1)+"h";
}

// ---- Charts ----
const DAY_NAMES = ["Mon","Tue","Wed","Thu","Fri","Sat","Sun"];

function splitSeries(bucketObj, keys){
  const short = [], regular = [], unknown = [];
  for(const k of keys){
    short.push((bucketObj[k+"|short"]||0)/60);
    regular.push((bucketObj[k+"|regular"]||0)/60);
    unknown.push((bucketObj[k+"|unknown"]||0)/60);
  }
  return {short, regular, unknown};
}

function stackedBar(canvasId, labels, datasets, yLabel){
  new Chart(document.getElementById(canvasId), {
    type:"bar",
    data:{labels, datasets},
    options:{
      responsive:true, maintainAspectRatio:false,
      plugins:{
        tooltip:{callbacks:{label:ctx=>ctx.dataset.label+": "+fmtHMS(ctx.parsed.y*60)}}
      },
      scales:{
        x:{stacked:true}, y:{stacked:true, title:{display:true,text:yLabel},
           ticks:{callback:v=>fmtShort(v*60)}}
      }
    }
  });
}

// Day of week (stacked)
{
  const keys = [0,1,2,3,4,5,6];
  const s = splitSeries(DATA.per_dow_split, keys);
  stackedBar("chart-dow", DAY_NAMES, [
    {label:"Regular", data:s.regular, backgroundColor:"#10b981"},
    {label:"Shorts",  data:s.short,   backgroundColor:"#f59e0b"},
    {label:"Unknown", data:s.unknown, backgroundColor:"#9ca3af"}
  ], "Minutes");
}

// Hour of day (stacked)
{
  const keys = [];
  for(let h=0;h<24;h++) keys.push(h);
  const s = splitSeries(DATA.per_hour_split, keys);
  stackedBar("chart-hour",
    keys.map(h=>String(h).padStart(2,"0")+":00"),
    [
      {label:"Regular", data:s.regular, backgroundColor:"#10b981"},
      {label:"Shorts",  data:s.short,   backgroundColor:"#f59e0b"},
      {label:"Unknown", data:s.unknown, backgroundColor:"#9ca3af"}
    ], "Minutes");
}

// Daily timeline (line)
{
  const days = Object.keys(DATA.per_day).sort();
  const shortsByDay = [], regByDay = [], unkByDay = [];
  for(const d of days){
    shortsByDay.push((DATA.per_day_split[d+"|short"]||0)/60);
    regByDay.push((DATA.per_day_split[d+"|regular"]||0)/60);
    unkByDay.push((DATA.per_day_split[d+"|unknown"]||0)/60);
  }
  new Chart(document.getElementById("chart-daily"),{
    type:"bar",
    data:{labels:days, datasets:[
      {label:"Regular", data:regByDay, backgroundColor:"#10b981"},
      {label:"Shorts",  data:shortsByDay, backgroundColor:"#f59e0b"},
      {label:"Unknown", data:unkByDay, backgroundColor:"#9ca3af"}
    ]},
    options:{
      responsive:true, maintainAspectRatio:false,
      plugins:{tooltip:{callbacks:{label:ctx=>ctx.dataset.label+": "+fmtHMS(ctx.parsed.y*60)}}},
      scales:{x:{stacked:true,ticks:{maxTicksLimit:20}},
              y:{stacked:true,title:{display:true,text:"Minutes"},
                 ticks:{callback:v=>fmtShort(v*60)}}}
    }
  });
}

// Category (horizontal bar)
{
  const cats = Object.entries(DATA.per_category).sort((a,b)=>b[1]-a[1]).slice(0,12);
  new Chart(document.getElementById("chart-category"),{
    type:"bar",
    data:{
      labels:cats.map(c=>c[0]),
      datasets:[{label:"Watch time", data:cats.map(c=>c[1]/60),
                 backgroundColor:"#3b82f6"}]
    },
    options:{indexAxis:"y",responsive:true,maintainAspectRatio:false,
      plugins:{legend:{display:false},
               tooltip:{callbacks:{label:ctx=>fmtHMS(ctx.parsed.x*60)}}},
      scales:{x:{title:{display:true,text:"Minutes"},
                 ticks:{callback:v=>fmtShort(v*60)}}}}
  });
}

// Top channels (horizontal bar)
{
  const chs = DATA.top_channels_by_time.slice(0,15);
  new Chart(document.getElementById("chart-channels"),{
    type:"bar",
    data:{labels:chs.map(c=>c[0].length>30?c[0].slice(0,30)+"…":c[0]),
          datasets:[{label:"Watch time", data:chs.map(c=>c[1]/60),
                     backgroundColor:"#8b5cf6"}]},
    options:{indexAxis:"y",responsive:true,maintainAspectRatio:false,
      plugins:{legend:{display:false},
               tooltip:{callbacks:{label:ctx=>fmtHMS(ctx.parsed.x*60)}}},
      scales:{x:{title:{display:true,text:"Minutes"},
                 ticks:{callback:v=>fmtShort(v*60)}}}}
  });
}

// ---- Video table filter + sort ----
const tbl = document.getElementById("video-table");
const tbody = tbl.querySelector("tbody");
const rows = Array.from(tbody.querySelectorAll("tr"));
const allData = rows.map(tr=>({
  el:tr,
  search:(tr.dataset.search||"").toLowerCase(),
  type:tr.dataset.type,
  watch:parseFloat(tr.dataset.watch||"0"),
  count:parseInt(tr.dataset.count||"0"),
  duration:parseFloat(tr.dataset.duration||"0"),
  first:tr.dataset.first||"",
  last:tr.dataset.last||""
}));

const searchInp = document.getElementById("filter-search");
const typeSel = document.getElementById("filter-type");

function applyFilters(){
  const q = searchInp.value.toLowerCase().trim();
  const t = typeSel.value;
  for(const r of allData){
    let ok = true;
    if(q && !r.search.includes(q)) ok = false;
    if(t && r.type !== t) ok = false;
    r.el.style.display = ok ? "" : "none";
  }
}
searchInp.addEventListener("input", applyFilters);
typeSel.addEventListener("change", applyFilters);

// Sortable headers
let sortKey = "watch", sortDir = -1;
tbl.querySelectorAll("th[data-sort]").forEach(th=>{
  th.addEventListener("click", ()=>{
    const k = th.dataset.sort;
    if(k === sortKey){ sortDir *= -1; } else { sortKey = k; sortDir = -1; }
    updateSortIndicators();
    const sorted = [...allData].sort((a,b)=>{
      let va = a[k], vb = b[k];
      if(typeof va === "string"){ return sortDir * va.localeCompare(vb); }
      return sortDir * (va - vb);
    });
    for(const r of sorted) tbody.appendChild(r.el);
  });
});
function updateSortIndicators(){
  tbl.querySelectorAll("th[data-sort]").forEach(th=>{
    const arr = th.querySelector(".arr");
    if(th.dataset.sort === sortKey){
      arr.textContent = sortDir > 0 ? "▲" : "▼";
    } else {
      arr.textContent = "";
    }
  });
}
updateSortIndicators();
</script>
</body></html>"""


def render_html(report: dict[str, Any]) -> str:
    if "error" in report:
        return HTML_TEMPLATE.replace("__BODY__", f"<h1>Error</h1><p>{report['error']}</p>")\
                            .replace("__DATA__", "{}")

    ov = report["overview"]
    primary = report["by_method"]["real_clipped"]

    parts: list[str] = []
    parts.append("<h1>YouTube Watch History Report</h1>")
    range_str = f"{html.escape(ov['first'][:10])} → {html.escape(ov['last'][:10])}"
    parts.append(f"<p class='muted'><strong>Period:</strong> {range_str} "
                 f"&middot; {ov['span_days']:,} days &middot; "
                 f"{ov['total_events']:,} watch events &middot; "
                 f"real duration coverage {ov['real_duration_pct']:.1f}%</p>")

    # Overview cards
    cards = [
        ("Total watch time", fmt_hms(primary["total_seconds"])),
        ("Avg per active day", fmt_hms(primary["avg_per_active_day"])),
        ("Avg per calendar day", fmt_hms(primary["avg_per_calendar_day"])),
        ("Active days", f"{primary['active_days']:,} / {ov['span_days']:,}"),
        ("Unique videos", f"{ov['unique_videos']:,}"),
        ("Unique channels", f"{ov['unique_channels']:,}"),
        ("Shorts", f"{ov['shorts_events']:,} ({ov['shorts_pct']:.0f}%)"),
        ("Longest streak", f"{report['streak']['longest_days']} days"),
    ]
    parts.append("<div class='cards'>")
    for k, v in cards:
        parts.append(f"<div class='card'><div class='k'>{k}</div>"
                     f"<div class='v'>{v}</div></div>")
    parts.append("</div>")

    # Methods comparison table
    parts.append("<h2>Total watch time — all methods</h2>")
    parts.append("<p class='muted'>The <strong>Real (clipped)</strong> method "
                 "is used for all other charts. It credits each event with "
                 "<code>min(video_duration, gap_to_next_click)</code>, so a "
                 "55-second Short can never count as more than 55 seconds.</p>")
    parts.append("<div class='panel'><table class='methods-table'>")
    parts.append("<tr><th>Method</th><th class='num'>Total</th>"
                 "<th class='num'>Avg / active day</th>"
                 "<th class='num'>Avg / calendar day</th></tr>")
    for m, d in report["by_method"].items():
        parts.append(
            f"<tr><td>{html.escape(d['label'])}</td>"
            f"<td class='num'>{fmt_hms(d['total_seconds'])}</td>"
            f"<td class='num'>{fmt_hms(d['avg_per_active_day'])}</td>"
            f"<td class='num'>{fmt_hms(d['avg_per_calendar_day'])}</td></tr>")
    parts.append("</table></div>")

    # Daily timeline
    parts.append("<h2>Daily watch time</h2>")
    parts.append("<p class='splitnote'>Stacked: green = regular videos, "
                 "orange = Shorts (≤60s), grey = unknown duration.</p>")
    parts.append("<div class='panel'><div class='chartbox tall'>"
                 "<canvas id='chart-daily'></canvas></div></div>")

    # Day of week + hour
    parts.append("<h2>By day of week</h2>")
    parts.append("<div class='panel'><div class='chartbox'>"
                 "<canvas id='chart-dow'></canvas></div></div>")
    parts.append("<h2>By hour of day (local)</h2>")
    parts.append("<div class='panel'><div class='chartbox'>"
                 "<canvas id='chart-hour'></canvas></div></div>")

    # Heatmap
    parts.append("<h2>Day × hour heatmap</h2>")
    parts.append("<p class='splitnote'>Minutes watched per (day-of-week, hour) "
                 "bucket across the whole period. Darker = more time.</p>")
    hm = report["heatmap"]
    matrix = [[0.0] * 24 for _ in range(7)]
    for key, secs in hm.items():
        d, h = key.split(",")
        matrix[int(d)][int(h)] = secs / 60.0
    flat_max = max((v for row in matrix for v in row), default=0)
    parts.append("<div class='panel' style='overflow-x:auto'>")
    parts.append("<table class='heatmap'><tr><th></th>" +
                 "".join(f"<th>{h}</th>" for h in range(24)) + "</tr>")
    for d in range(7):
        cells = []
        for h in range(24):
            v = matrix[d][h]
            intensity = v / flat_max if flat_max else 0
            r = int(255 - intensity * 155)
            g = int(255 - intensity * 75)
            b = 255
            disp = str(int(v)) if v >= 1 else ""
            title = f"{DAY_NAMES[d]} {h}:00 — {fmt_hms(v * 60)}"
            cells.append(f"<td style='background:rgb({r},{g},{b})' "
                         f"title='{html.escape(title)}'>{disp}</td>")
        parts.append(f"<tr><th class='rowlbl'>{DAY_NAMES[d]}</th>"
                     + "".join(cells) + "</tr>")
    parts.append("</table></div>")

    # Category
    parts.append("<h2>By category</h2>")
    parts.append("<div class='panel'><div class='chartbox'>"
                 "<canvas id='chart-category'></canvas></div></div>")

    # Top channels chart
    parts.append("<h2>Top channels by watch time</h2>")
    parts.append("<div class='panel'><div class='chartbox tall'>"
                 "<canvas id='chart-channels'></canvas></div></div>")

    # Top channels table (by count, secondary view)
    parts.append("<h2>Top channels by video count</h2>")
    parts.append("<div class='panel'><table>")
    parts.append("<tr><th>Channel</th><th class='num'>Videos watched</th></tr>")
    for ch, n in report["top_channels_by_count"]:
        parts.append(f"<tr><td>{html.escape(str(ch))}</td>"
                     f"<td class='num'>{n:,}</td></tr>")
    parts.append("</table></div>")

    # Video table
    parts.append("<h2>All videos</h2>")
    parts.append("<p class='muted'>Click any column header to sort. "
                 "Type to filter by title or channel.</p>")
    parts.append("<div class='filterrow'>")
    parts.append("<input type='search' id='filter-search' "
                 "placeholder='Filter by title or channel…'>")
    parts.append("<select id='filter-type'>"
                 "<option value=''>All types</option>"
                 "<option value='short'>Shorts only</option>"
                 "<option value='regular'>Regular only</option>"
                 "<option value='unknown'>Unknown duration</option>"
                 "</select>")
    parts.append("</div>")
    parts.append("<div class='tablewrap'><table id='video-table'>")
    parts.append(
        "<thead><tr>"
        "<th data-sort='search'>Title / Channel<span class='arr'></span></th>"
        "<th data-sort='type'>Type<span class='arr'></span></th>"
        "<th data-sort='duration' class='num'>Duration<span class='arr'></span></th>"
        "<th data-sort='count' class='num'>Watches<span class='arr'></span></th>"
        "<th data-sort='watch' class='num'>Time spent<span class='arr'>▼</span></th>"
        "<th data-sort='first'>First watched<span class='arr'></span></th>"
        "<th data-sort='last'>Last watched<span class='arr'></span></th>"
        "</tr></thead><tbody>"
    )
    for row in report["videos_table"]:
        type_class = ("short" if row["is_short"]
                      else "regular" if row["duration_seconds"]
                      else "unknown")
        badge_class = {"short": "b-short", "regular": "b-regular",
                       "unknown": "b-unknown"}[type_class]
        badge_text = {"short": "Short", "regular": "Video",
                      "unknown": "—"}[type_class]
        dur_text = (fmt_hms(row["duration_seconds"])
                    if row["duration_seconds"] else "—")
        search = f"{row['title']} {row['channel']}"
        parts.append(
            f"<tr data-search=\"{html.escape(search, quote=True)}\" "
            f"data-type=\"{type_class}\" "
            f"data-watch=\"{row['total_watch_seconds']:.2f}\" "
            f"data-count=\"{row['watch_count']}\" "
            f"data-duration=\"{row['duration_seconds'] or 0}\" "
            f"data-first=\"{html.escape(row['first_watched'])}\" "
            f"data-last=\"{html.escape(row['last_watched'])}\">"
            f"<td><a href=\"{html.escape(row['video_url'])}\" "
            f"target=\"_blank\" rel=\"noopener\">"
            f"<span class='truncate' title=\"{html.escape(row['title'])}\">"
            f"{html.escape(row['title'])}</span></a>"
            f"<div class='muted'>{html.escape(str(row['channel']))}</div></td>"
            f"<td><span class='badge {badge_class}'>{badge_text}</span>"
            + (f" <span class='badge b-yes' title='Transcript downloaded'>T</span>"
               if row['has_transcript'] else "")
            + f"</td>"
            f"<td class='num'>{dur_text}</td>"
            f"<td class='num'>{row['watch_count']}</td>"
            f"<td class='num'>{fmt_hms(row['total_watch_seconds'])}</td>"
            f"<td class='num'>{html.escape(row['first_watched'][:16])}</td>"
            f"<td class='num'>{html.escape(row['last_watched'][:16])}</td>"
            f"</tr>"
        )
    parts.append("</tbody></table></div>")

    # Only embed the JSON the client actually needs for charts (not full table)
    client_data = {
        "per_day": report["per_day"],
        "per_day_split": report["per_day_split"],
        "per_dow_split": report["per_dow_split"],
        "per_hour_split": report["per_hour_split"],
        "per_category": report["per_category"],
        "top_channels_by_time": report["top_channels_by_time"],
    }
    return (HTML_TEMPLATE
            .replace("__BODY__", "\n".join(parts))
            .replace("__DATA__", json.dumps(client_data)))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("history_json", type=Path,
                    help="Parsed watch history (from parse_watch_history.py)")
    ap.add_argument("reference_json", type=Path,
                    help="Video reference (from build_video_reference.py)")
    ap.add_argument("--tz", type=float, default=-7.0,
                    help="Local timezone offset hours (default -7 PDT)")
    ap.add_argument("--start", type=str, default=None,
                    help="Earliest date to include (YYYY-MM-DD, local time). "
                         "Shortcut: pass '2026' for 2026-01-01.")
    ap.add_argument("--end", type=str, default=None,
                    help="Latest date to include, inclusive (YYYY-MM-DD, "
                         "local time). Shortcut: pass '2026' for 2026-12-31.")
    ap.add_argument("--out", type=Path, default=Path("report.html"),
                    help="HTML report output path (default report.html)")
    ap.add_argument("--top", type=int, default=25,
                    help="Top N for channel/video lists (default 25)")
    ap.add_argument("--dump-json", type=Path, default=None,
                    help="Optional: also dump full report as JSON")
    ap.add_argument("--no-html", action="store_true",
                    help="Skip HTML generation (text summary only)")
    args = ap.parse_args()

    if not args.history_json.exists():
        print(f"History not found: {args.history_json}", file=sys.stderr)
        return 1
    if not args.reference_json.exists():
        print(f"Reference not found: {args.reference_json}", file=sys.stderr)
        return 1

    # Parse date filters. Accept:
    #   YYYY                -> Jan 1 (for start) or Dec 31 (for end) of that year
    #   YYYY-MM             -> 1st (start) or last day (end) of month
    #   YYYY-MM-DD          -> exact date
    def parse_date_arg(s: str | None, is_end: bool) -> datetime | None:
        if not s:
            return None
        s = s.strip()
        local_tz = timezone(timedelta(hours=args.tz))
        try:
            if len(s) == 4:  # YYYY
                y = int(s)
                if is_end:
                    return datetime(y, 12, 31, 23, 59, 59, tzinfo=local_tz)
                return datetime(y, 1, 1, 0, 0, 0, tzinfo=local_tz)
            if len(s) == 7:  # YYYY-MM
                y, m = map(int, s.split("-"))
                if is_end:
                    # last second of last day of month
                    if m == 12:
                        nxt = datetime(y + 1, 1, 1, tzinfo=local_tz)
                    else:
                        nxt = datetime(y, m + 1, 1, tzinfo=local_tz)
                    return nxt - timedelta(seconds=1)
                return datetime(y, m, 1, 0, 0, 0, tzinfo=local_tz)
            # YYYY-MM-DD
            y, m, d = map(int, s.split("-"))
            if is_end:
                return datetime(y, m, d, 23, 59, 59, tzinfo=local_tz)
            return datetime(y, m, d, 0, 0, 0, tzinfo=local_tz)
        except (ValueError, IndexError):
            print(f"Invalid date: {s!r}. Use YYYY, YYYY-MM, or YYYY-MM-DD.",
                  file=sys.stderr)
            sys.exit(2)

    start_dt = parse_date_arg(args.start, is_end=False)
    end_dt = parse_date_arg(args.end, is_end=True)

    entries = json.loads(args.history_json.read_text(encoding="utf-8"))
    reference = json.loads(args.reference_json.read_text(encoding="utf-8"))
    total_loaded = len(entries)

    # Apply date filter. Convert each entry's timestamp to UTC-aware and compare.
    if start_dt or end_dt:
        filtered = []
        for e in entries:
            ts_str = e.get("timestamp_iso")
            if not ts_str:
                continue
            try:
                dt = datetime.fromisoformat(ts_str)
            except ValueError:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if start_dt and dt < start_dt:
                continue
            if end_dt and dt > end_dt:
                continue
            filtered.append(e)
        entries = filtered
        range_desc = (f"{args.start or '(beginning)'}"
                      f" to {args.end or '(end)'}")
        print(f"Loaded {total_loaded:,} events, "
              f"{len(entries):,} in range {range_desc}.")
    else:
        print(f"Loaded {total_loaded:,} history events.")

    print(f"Reference records: {len(reference):,}")

    if not entries:
        print("\nNo events in the selected date range.", file=sys.stderr)
        return 1

    report = analyze(entries, reference, args.tz, args.top)
    print_summary(report)

    if not args.no_html:
        args.out.write_text(render_html(report), encoding="utf-8")
        print(f"HTML report written to: {args.out}")

    if args.dump_json:
        args.dump_json.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8")
        print(f"Full report JSON: {args.dump_json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

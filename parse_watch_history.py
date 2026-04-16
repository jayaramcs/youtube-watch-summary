#!/usr/bin/env python3
"""
Parse Google Takeout's YouTube watch-history.html into a clean JSON file.

Usage:
    python parse_watch_history.py <input.html> [output.json]

If output path is omitted, writes to <input>.json next to the input file.

What it extracts per entry:
    - action         : "Watched" | "Viewed" | "Searched for" | other
    - video_url      : YouTube URL (or None if missing / removed video)
    - video_id       : parsed from the URL (or None)
    - title          : link text if it's not just the URL, else None
    - channel        : channel name if present, else None
    - channel_url    : channel URL if present, else None
    - timestamp_raw  : the date string as it appears in the HTML
    - timestamp_iso  : parsed ISO-8601 UTC timestamp (or None if unparseable)
    - timezone       : the original tz abbreviation from the file (e.g. "PDT")
    - products       : list of products (usually ["YouTube"])
    - removed        : True if the entry appears to reference a removed/private video
    - details        : "From Google Ads" etc., if present
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Timezone handling
# ---------------------------------------------------------------------------
# Google Takeout uses US-style abbreviations most commonly. We map the ones
# we're likely to see; anything unknown falls back to UTC with a warning flag.
TZ_OFFSETS = {
    "PST": -8, "PDT": -7,
    "MST": -7, "MDT": -6,
    "CST": -6, "CDT": -5,
    "EST": -5, "EDT": -4,
    "AKST": -9, "AKDT": -8,
    "HST": -10,
    "UTC": 0, "GMT": 0,
    "BST": 1,
    "CET": 1, "CEST": 2,
    "EET": 2, "EEST": 3,
    "IST": 5.5,
    "JST": 9, "KST": 9,
    "AEST": 10, "AEDT": 11,
    "NZST": 12, "NZDT": 13,
}

# Matches "Apr 16, 2026, 1:51:12 PM PDT" and similar
TIMESTAMP_RE = re.compile(
    r"""^
    (?P<mon>[A-Za-z]{3})\s+
    (?P<day>\d{1,2}),\s+
    (?P<year>\d{4}),\s+
    (?P<hour>\d{1,2}):(?P<min>\d{2}):(?P<sec>\d{2})\s*
    (?P<ampm>AM|PM)\s+
    (?P<tz>[A-Z]{2,5})
    $""",
    re.VERBOSE,
)

MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}

VIDEO_ID_RE = re.compile(r"[?&]v=([A-Za-z0-9_-]{6,})")


def parse_timestamp(raw: str) -> tuple[str | None, str | None]:
    """Return (iso_utc, tz_abbrev) or (None, tz_abbrev_if_found)."""
    raw = raw.strip().replace("\u202f", " ").replace("\xa0", " ")
    raw = re.sub(r"\s+", " ", raw)
    m = TIMESTAMP_RE.match(raw)
    if not m:
        return None, None
    tz = m.group("tz")
    offset_hours = TZ_OFFSETS.get(tz)
    hour = int(m.group("hour")) % 12
    if m.group("ampm") == "PM":
        hour += 12
    try:
        local_dt = datetime(
            int(m.group("year")),
            MONTHS[m.group("mon")],
            int(m.group("day")),
            hour,
            int(m.group("min")),
            int(m.group("sec")),
        )
    except (KeyError, ValueError):
        return None, tz
    if offset_hours is None:
        # Unknown tz -> treat as naive, leave iso without offset
        return local_dt.isoformat(), tz
    tzinfo = timezone(timedelta(hours=offset_hours))
    aware = local_dt.replace(tzinfo=tzinfo)
    return aware.astimezone(timezone.utc).isoformat(), tz


def extract_entry(cell) -> dict[str, Any] | None:
    """Extract a single entry from one `.outer-cell` div."""
    # The main content lives in a `.content-cell` with body-1 typography
    body_cells = cell.select(".content-cell.mdl-typography--body-1")
    if not body_cells:
        return None
    main = body_cells[0]

    text = main.get_text("\n", strip=True)
    if not text:
        return None

    # First line typically: "Watched <a>URL or title</a>" or "Watched <title>"
    # Links in the main cell:
    links = main.find_all("a")

    action = None
    # Grab the verb at the start: "Watched", "Viewed", "Searched for", ...
    verb_match = re.match(r"^(Watched|Viewed|Searched for|Answered|Voted on)",
                          text)
    if verb_match:
        action = verb_match.group(1)

    video_url = None
    video_id = None
    title = None
    channel = None
    channel_url = None
    removed = False

    # Heuristics:
    #  - If there's a youtube.com/watch link -> video
    #  - If there are 2+ links, second one is usually the channel
    for a in links:
        href = a.get("href", "")
        txt = a.get_text(strip=True)
        if "youtube.com/watch" in href or "youtu.be/" in href:
            video_url = href
            if txt and txt != href:
                title = txt
        elif "youtube.com/channel/" in href or "youtube.com/@" in href or \
             "youtube.com/user/" in href or "youtube.com/c/" in href:
            channel = txt or None
            channel_url = href

    if video_url:
        m = VIDEO_ID_RE.search(video_url)
        if m:
            video_id = m.group(1)

    # Detect removed / private videos: Google writes a literal string
    if re.search(r"a video that has been removed", text, re.I) or \
       re.search(r"Watched a video", text, re.I) and not video_url:
        removed = True

    # Timestamp: last non-empty line of the main cell, typically
    # Strategy: the cell has <br> separators; pull all text nodes and
    # find the one that parses as a date.
    timestamp_raw = None
    timestamp_iso = None
    tz_abbrev = None
    for line in reversed(text.split("\n")):
        line = line.strip()
        if not line:
            continue
        iso, tz = parse_timestamp(line)
        if iso is not None or tz is not None:
            timestamp_raw = line
            timestamp_iso = iso
            tz_abbrev = tz
            break

    # Products & details from the caption cell
    products: list[str] = []
    details = None
    caption = cell.select_one(".content-cell.mdl-typography--caption")
    if caption:
        ctext = caption.get_text("\n", strip=True)
        # "Products:\n  YouTube"
        prod_m = re.search(r"Products:\s*\n?\s*(.+?)(?:\n[A-Z]|$)",
                           ctext, re.S)
        if prod_m:
            prods = re.split(r"[,\n]+", prod_m.group(1))
            products = [p.strip() for p in prods if p.strip()]
        # "Details:\n  From Google Ads"
        det_m = re.search(r"Details:\s*\n?\s*(.+?)(?:\n[A-Z]|$)",
                          ctext, re.S)
        if det_m:
            details = det_m.group(1).strip()

    return {
        "action": action,
        "video_url": video_url,
        "video_id": video_id,
        "title": title,
        "channel": channel,
        "channel_url": channel_url,
        "timestamp_raw": timestamp_raw,
        "timestamp_iso": timestamp_iso,
        "timezone": tz_abbrev,
        "products": products,
        "removed": removed,
        "details": details,
    }


def parse_html(html: str) -> list[dict[str, Any]]:
    # lxml is fast and lenient; fall back to html.parser if unavailable
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")

    entries = []
    for cell in soup.select(".outer-cell"):
        entry = extract_entry(cell)
        if entry:
            entries.append(entry)
    return entries


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    in_path = Path(sys.argv[1])
    if not in_path.exists():
        print(f"Input file not found: {in_path}", file=sys.stderr)
        return 1
    out_path = Path(sys.argv[2]) if len(sys.argv) >= 3 \
        else in_path.with_suffix(".json")

    html = in_path.read_text(encoding="utf-8", errors="replace")
    print(f"Parsing {in_path} ({len(html):,} chars)...")
    entries = parse_html(html)
    print(f"Extracted {len(entries):,} entries")

    # Tiny quality report
    parsed_ts = sum(1 for e in entries if e["timestamp_iso"])
    with_url = sum(1 for e in entries if e["video_url"])
    with_title = sum(1 for e in entries if e["title"])
    with_channel = sum(1 for e in entries if e["channel"])
    print(f"  - with timestamp parsed : {parsed_ts:,}")
    print(f"  - with video URL        : {with_url:,}")
    print(f"  - with title            : {with_title:,}")
    print(f"  - with channel          : {with_channel:,}")

    out_path.write_text(
        json.dumps(entries, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"Wrote {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

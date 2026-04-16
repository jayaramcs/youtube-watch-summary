#!/usr/bin/env python3
"""
Build a video reference file from a parsed watch-history JSON.

Takes the output of parse_watch_history.py and produces a reference JSON keyed
by video_id, containing everything we can learn about each unique video:

    - title, description, channel_title, channel_id
    - duration_seconds, duration_iso
    - published_at, category_id, tags, default_language
    - view_count, like_count, comment_count
    - privacy_status (public / unlisted / private / unavailable)
    - thumbnail_url (highest available)
    - transcript: list of {text, start, duration} segments (or null)
    - transcript_language, transcript_is_generated
    - transcript_status: "ok" | "disabled" | "unavailable" | "blocked" | "not_tried"

Two independent phases, each cached separately so failures in one don't affect
the other:

    Phase 1: metadata via YouTube Data API v3
        Requires: export YOUTUBE_API_KEY=...
        Cost: 1 quota unit per 50 videos (free tier = 10k/day = 500k videos)
        Reliable.

    Phase 2: transcripts via the unofficial youtube-transcript-api library
        No API key needed.
        UNRELIABLE from cloud IPs — YouTube blocks AWS/GCP/Azure etc.
        Run this from your laptop, not a server.
        Throttled by default to avoid getting your home IP temp-banned.

Usage:
    # Both phases
    python build_video_reference.py watch-history.json

    # Just metadata
    python build_video_reference.py watch-history.json --no-transcripts

    # Just transcripts (metadata already cached from a previous run)
    python build_video_reference.py watch-history.json --no-metadata

    # Limit how many NEW videos to process this run (for staying under quota
    # or testing on a subset)
    python build_video_reference.py watch-history.json --limit 100

    # Custom output paths
    python build_video_reference.py watch-history.json \
        --reference video_reference.json \
        --meta-cache metadata_cache.json \
        --transcript-cache transcript_cache.json

The reference file can be safely deleted and rebuilt from the two caches at any
time; the caches are the source of truth. Deleting a cache forces re-fetching.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Metadata fetching (YouTube Data API v3)
# ---------------------------------------------------------------------------

API_URL = "https://www.googleapis.com/youtube/v3/videos"

ISO_DUR_RE = re.compile(
    r"^PT(?:(?P<h>\d+)H)?(?:(?P<m>\d+)M)?(?:(?P<s>\d+)S)?$"
)


def parse_iso_duration(s: str | None) -> int | None:
    if not s:
        return None
    m = ISO_DUR_RE.match(s)
    if not m:
        return None
    return (int(m.group("h") or 0) * 3600
            + int(m.group("m") or 0) * 60
            + int(m.group("s") or 0))


def pick_best_thumbnail(thumbnails: dict[str, Any]) -> str | None:
    """Pick the highest-resolution thumbnail URL."""
    preference = ["maxres", "standard", "high", "medium", "default"]
    for key in preference:
        if key in thumbnails and thumbnails[key].get("url"):
            return thumbnails[key]["url"]
    return None


def fetch_metadata_batch(
    ids: list[str], api_key: str, timeout: float = 30.0
) -> dict[str, dict[str, Any]]:
    """Fetch up to 50 video IDs via videos.list. Returns {id: metadata_dict}."""
    if not ids:
        return {}
    if len(ids) > 50:
        raise ValueError("max 50 ids per call")

    params = {
        "part": "snippet,contentDetails,statistics,status",
        "id": ",".join(ids),
        "key": api_key,
        "maxResults": 50,
    }
    url = API_URL + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code}: {body}") from e

    results: dict[str, dict[str, Any]] = {}
    for item in data.get("items", []):
        vid = item.get("id")
        if not vid:
            continue
        sn = item.get("snippet") or {}
        cd = item.get("contentDetails") or {}
        stt = item.get("statistics") or {}
        stat = item.get("status") or {}
        results[vid] = {
            "title": sn.get("title"),
            "description": sn.get("description"),
            "channel_id": sn.get("channelId"),
            "channel_title": sn.get("channelTitle"),
            "published_at": sn.get("publishedAt"),
            "category_id": sn.get("categoryId"),
            "tags": sn.get("tags") or [],
            "default_language":
                sn.get("defaultAudioLanguage") or sn.get("defaultLanguage"),
            "duration_iso": cd.get("duration"),
            "duration_seconds": parse_iso_duration(cd.get("duration")),
            "definition": cd.get("definition"),
            "caption_available": cd.get("caption") == "true",
            "view_count": int(stt["viewCount"]) if "viewCount" in stt else None,
            "like_count": int(stt["likeCount"]) if "likeCount" in stt else None,
            "comment_count":
                int(stt["commentCount"]) if "commentCount" in stt else None,
            "privacy_status": stat.get("privacyStatus"),
            "thumbnail_url": pick_best_thumbnail(sn.get("thumbnails") or {}),
            "metadata_ok": True,
        }
    return results


MISSING_META = {
    "title": None, "description": None, "channel_id": None,
    "channel_title": None, "published_at": None, "category_id": None,
    "tags": [], "default_language": None, "duration_iso": None,
    "duration_seconds": None, "definition": None, "caption_available": False,
    "view_count": None, "like_count": None, "comment_count": None,
    "privacy_status": "unavailable", "thumbnail_url": None,
    "metadata_ok": False,
}


# ---------------------------------------------------------------------------
# Transcript fetching (youtube-transcript-api)
# ---------------------------------------------------------------------------

def fetch_transcript(video_id: str) -> dict[str, Any]:
    """
    Return a dict with transcript_status plus (if available) the transcript.

    Status values:
        ok           - transcript fetched successfully
        disabled     - captions disabled for this video
        unavailable  - video not available (deleted / private / age-gated)
        blocked      - our IP is being blocked by YouTube
        no_captions  - no captions exist in any language
        error        - other unexpected failure (msg in transcript_error)
    """
    try:
        # Import lazily so people who pass --no-transcripts don't need the lib
        from youtube_transcript_api import YouTubeTranscriptApi
        from youtube_transcript_api._errors import (
            TranscriptsDisabled, NoTranscriptFound, VideoUnavailable,
        )
    except ImportError:
        return {
            "transcript": None,
            "transcript_status": "error",
            "transcript_error": "youtube-transcript-api not installed",
        }

    # The library changed its API between v0.6 (class methods) and v1.x
    # (instance methods). Support both.
    try:
        api = YouTubeTranscriptApi()
        # v1.x style
        if hasattr(api, "fetch"):
            fetched = api.fetch(video_id)
            # fetched has .snippets (list of FetchedTranscriptSnippet)
            # and .language_code, .is_generated
            segments = [
                {"text": s.text, "start": s.start, "duration": s.duration}
                for s in fetched.snippets
            ]
            return {
                "transcript": segments,
                "transcript_status": "ok",
                "transcript_language": fetched.language_code,
                "transcript_is_generated": fetched.is_generated,
            }
        # v0.6 style fallback
        segments = YouTubeTranscriptApi.get_transcript(video_id)
        return {
            "transcript": segments,
            "transcript_status": "ok",
            "transcript_language": None,
            "transcript_is_generated": None,
        }
    except TranscriptsDisabled:
        return {"transcript": None, "transcript_status": "disabled"}
    except NoTranscriptFound:
        return {"transcript": None, "transcript_status": "no_captions"}
    except VideoUnavailable:
        return {"transcript": None, "transcript_status": "unavailable"}
    except Exception as e:
        msg = str(e)
        low = msg.lower()
        if ("ipblocked" in low or "requestblocked" in low
                or "blocking requests from your ip" in low):
            return {
                "transcript": None,
                "transcript_status": "blocked",
                "transcript_error": msg[:300],
            }
        return {
            "transcript": None,
            "transcript_status": "error",
            "transcript_error": msg[:300],
        }


# ---------------------------------------------------------------------------
# Cache helpers
# ---------------------------------------------------------------------------

def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        print(f"Warning: {path} is corrupt, ignoring", file=sys.stderr)
        return default


def save_json(path: Path, obj: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(path)


def collect_unique_ids(entries: list[dict[str, Any]]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for e in entries:
        vid = e.get("video_id")
        if vid and vid not in seen:
            seen.add(vid)
            out.append(vid)
    return out


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def phase_metadata(
    ids: list[str],
    cache: dict[str, dict[str, Any]],
    api_key: str,
    cache_path: Path,
    limit: int | None,
    sleep: float,
) -> None:
    to_fetch = [v for v in ids if v not in cache]
    if limit is not None:
        to_fetch = to_fetch[:limit]

    print(f"\n[Metadata] {len(cache):,} cached, {len(to_fetch):,} to fetch")
    if not to_fetch:
        return

    batches = (len(to_fetch) + 49) // 50
    print(f"[Metadata] {batches} API calls (~{batches} quota units)")

    try:
        for i in range(0, len(to_fetch), 50):
            chunk = to_fetch[i:i + 50]
            results = fetch_metadata_batch(chunk, api_key)
            for vid in chunk:
                cache[vid] = results.get(vid, dict(MISSING_META))
            if (i // 50) % 10 == 0:
                save_json(cache_path, cache)
            print(f"  [meta] batch {i // 50 + 1}/{batches} "
                  f"({i + len(chunk):,}/{len(to_fetch):,})")
            if sleep > 0:
                time.sleep(sleep)
    except KeyboardInterrupt:
        print("\n[Metadata] Interrupted, saving cache...")
    finally:
        save_json(cache_path, cache)


# Statuses that are FINAL — we cache them and never retry
TERMINAL_STATUSES = {"ok", "disabled", "no_captions", "unavailable"}

# Statuses that are TRANSIENT — we do NOT cache them so next run retries
TRANSIENT_STATUSES = {"blocked", "error"}


def phase_transcripts(
    ids: list[str],
    cache: dict[str, dict[str, Any]],
    meta_cache: dict[str, dict[str, Any]],
    cache_path: Path,
    limit: int | None,
    sleep: float,
    jitter: float,
    skip_on_block: bool,
    block_threshold: int,
) -> None:
    import random

    # Skip videos we already know are unavailable from metadata
    to_fetch = []
    for v in ids:
        # Only skip if we have a TERMINAL cached result
        if v in cache and cache[v].get("transcript_status") in TERMINAL_STATUSES:
            continue
        meta = meta_cache.get(v) or {}
        # If metadata said the video is unavailable, don't bother
        if meta.get("privacy_status") == "unavailable":
            cache[v] = {"transcript": None,
                        "transcript_status": "unavailable"}
            continue
        # If metadata said captions aren't available, skip the network call
        if meta.get("metadata_ok") and not meta.get("caption_available"):
            cache[v] = {"transcript": None, "transcript_status": "disabled"}
            continue
        to_fetch.append(v)

    if limit is not None:
        to_fetch = to_fetch[:limit]

    terminal_cached = sum(
        1 for v in cache.values()
        if v.get("transcript_status") in TERMINAL_STATUSES
    )
    print(f"\n[Transcripts] {terminal_cached:,} cached (terminal), "
          f"{len(to_fetch):,} to fetch")
    print(f"[Transcripts] sleep={sleep}s ± {jitter}s jitter. "
          f"Abort after {block_threshold} consecutive blocks.")
    if not to_fetch:
        return

    # Check library is available up front
    try:
        import youtube_transcript_api  # noqa: F401
    except ImportError:
        print("[Transcripts] youtube-transcript-api not installed. "
              "Skipping. Install with:  pip install youtube-transcript-api")
        return

    consecutive_blocks = 0
    # Local backoff on blocks so we give the server room to breathe.
    # Starts at `sleep` seconds and doubles on each consecutive block.
    current_backoff = sleep
    try:
        for i, vid in enumerate(to_fetch):
            result = fetch_transcript(vid)
            status = result["transcript_status"]

            # Only write to cache if this is a terminal result, so blocked/
            # error entries will be retried on a future run.
            if status in TERMINAL_STATUSES:
                cache[vid] = result

            marker = {"ok": "✓", "disabled": "-", "no_captions": "-",
                      "unavailable": "x", "blocked": "!", "error": "?"
                      }.get(status, "?")
            print(f"  [trans] {i + 1:>5}/{len(to_fetch):<5} {marker} "
                  f"{vid}  {status}")

            if status == "blocked":
                consecutive_blocks += 1
                if skip_on_block and consecutive_blocks >= block_threshold:
                    print(f"\n[Transcripts] {block_threshold} consecutive IP "
                          "blocks — aborting to avoid making it worse.")
                    print("  Your IP is likely rate-limited. Community "
                          "reports suggest waiting a few hours.")
                    print("  Re-run the same command when you're ready; "
                          "blocked entries are NOT cached, so they'll retry.")
                    break
                # Exponential backoff on blocks: wait longer before next try
                current_backoff = min(current_backoff * 2, 120.0)
                wait_s = current_backoff + random.uniform(0, jitter)
                print(f"       backing off {wait_s:.1f}s before next request")
                time.sleep(wait_s)
                continue
            else:
                consecutive_blocks = 0
                current_backoff = sleep  # reset backoff on any success

            if (i + 1) % 10 == 0:
                save_json(cache_path, cache)

            # Polite sleep with jitter between requests (only on non-block path)
            if sleep > 0 or jitter > 0:
                time.sleep(sleep + random.uniform(0, jitter))
    except KeyboardInterrupt:
        print("\n[Transcripts] Interrupted, saving cache...")
    finally:
        save_json(cache_path, cache)


def build_reference(
    ids: list[str],
    meta_cache: dict[str, dict[str, Any]],
    trans_cache: dict[str, dict[str, Any]],
    entries: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Merge metadata + transcripts + watch-history info per video_id."""

    # Count watches per video from original history
    watch_counts: dict[str, int] = {}
    first_watched: dict[str, str] = {}
    last_watched: dict[str, str] = {}
    for e in entries:
        vid = e.get("video_id")
        if not vid:
            continue
        ts = e.get("timestamp_iso")
        watch_counts[vid] = watch_counts.get(vid, 0) + 1
        if ts:
            if vid not in first_watched or ts < first_watched[vid]:
                first_watched[vid] = ts
            if vid not in last_watched or ts > last_watched[vid]:
                last_watched[vid] = ts

    ref: dict[str, dict[str, Any]] = {}
    for vid in ids:
        meta = meta_cache.get(vid) or dict(MISSING_META)
        trans = trans_cache.get(vid) or {
            "transcript": None,
            "transcript_status": "not_tried",
        }
        ref[vid] = {
            "video_id": vid,
            "video_url": f"https://www.youtube.com/watch?v={vid}",
            "watch_count": watch_counts.get(vid, 0),
            "first_watched": first_watched.get(vid),
            "last_watched": last_watched.get(vid),
            **meta,
            **trans,
        }
    return ref


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("history_json", type=Path,
                    help="Output of parse_watch_history.py")
    ap.add_argument("--reference", type=Path, default=None,
                    help="Output reference JSON (default: video_reference.json "
                         "next to input)")
    ap.add_argument("--meta-cache", type=Path, default=None,
                    help="Metadata cache file (default: metadata_cache.json)")
    ap.add_argument("--transcript-cache", type=Path, default=None,
                    help="Transcript cache file "
                         "(default: transcript_cache.json)")
    ap.add_argument("--no-metadata", action="store_true",
                    help="Skip metadata phase")
    ap.add_argument("--no-transcripts", action="store_true",
                    help="Skip transcript phase")
    ap.add_argument("--limit", type=int, default=None,
                    help="Max NEW videos to fetch per phase this run")
    ap.add_argument("--sleep", type=float, default=3.0,
                    help="Base sleep between transcript requests in seconds "
                         "(default 3.0; lower = higher block risk)")
    ap.add_argument("--jitter", type=float, default=2.0,
                    help="Random additional sleep 0..JITTER seconds "
                         "(default 2.0, makes traffic look less robotic)")
    ap.add_argument("--block-threshold", type=int, default=3,
                    help="Abort transcript phase after this many consecutive "
                         "blocks (default 3)")
    ap.add_argument("--api-key", type=str, default=None,
                    help="YouTube Data API key; else uses YOUTUBE_API_KEY env")
    ap.add_argument("--no-abort-on-blocks", action="store_true",
                    help="Don't stop transcript phase on consecutive blocks")
    args = ap.parse_args()

    if not args.history_json.exists():
        print(f"Input not found: {args.history_json}", file=sys.stderr)
        return 1

    base = args.history_json.parent
    ref_path = args.reference or (base / "video_reference.json")
    meta_path = args.meta_cache or (base / "metadata_cache.json")
    trans_path = args.transcript_cache or (base / "transcript_cache.json")

    entries = json.loads(args.history_json.read_text(encoding="utf-8"))
    ids = collect_unique_ids(entries)
    print(f"Found {len(ids):,} unique video IDs in {args.history_json}")

    meta_cache = load_json(meta_path, {})
    trans_cache = load_json(trans_path, {})

    # Phase 1: metadata
    if not args.no_metadata:
        api_key = args.api_key or os.environ.get("YOUTUBE_API_KEY")
        if not api_key:
            print("\nNo API key for metadata phase. Set YOUTUBE_API_KEY env "
                  "var, pass --api-key, or use --no-metadata.",
                  file=sys.stderr)
            return 2
        phase_metadata(ids, meta_cache, api_key, meta_path,
                       args.limit, sleep=0.05)

    # Phase 2: transcripts
    if not args.no_transcripts:
        phase_transcripts(
            ids, trans_cache, meta_cache, trans_path,
            args.limit, args.sleep, args.jitter,
            skip_on_block=not args.no_abort_on_blocks,
            block_threshold=args.block_threshold,
        )

    # Build final reference
    ref = build_reference(ids, meta_cache, trans_cache, entries)
    save_json(ref_path, ref)

    # Summary
    print("\n" + "=" * 60)
    print("SUMMARY")
    print("=" * 60)
    print(f"Reference file : {ref_path}")
    print(f"Total videos   : {len(ref):,}")
    print(f"With metadata  : {sum(1 for v in ref.values() if v['metadata_ok']):,}")
    statuses: dict[str, int] = {}
    for v in ref.values():
        s = v.get("transcript_status", "not_tried")
        statuses[s] = statuses.get(s, 0) + 1
    print("Transcript status breakdown:")
    for s, n in sorted(statuses.items(), key=lambda x: -x[1]):
        print(f"  {s:<14} {n:>6,}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

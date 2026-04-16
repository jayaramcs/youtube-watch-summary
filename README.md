# YouTube Watch History Analyzer

Turn Google Takeout's `watch-history.html` into a searchable, shareable report with real video durations, transcripts, and honest estimates of how much time you've actually spent on YouTube.

<p align="center">
  <em>Parse → Enrich → Analyze → Interactive HTML report</em>
</p>

---

## What it does

Google lets you export your YouTube watch history through [Takeout](https://takeout.google.com/), but the file it gives you is an HTML blob that's hard to do anything useful with. This project turns that file into answers:

- **How much time do I actually spend on YouTube?** (with four estimation methods side-by-side so you can see the uncertainty)
- **Which days, which hours, which days of the week?**
- **Which channels and categories dominate?**
- **Shorts vs regular videos — how does my time actually split?**
- **What are my binge sessions and streaks?**
- **Give me a searchable, sortable table of every video I've ever watched, with links.**

It enriches each video with real metadata (title, duration, channel, category, view count, published date) from the YouTube Data API, and optionally pulls transcripts too.

<img width="1222" height="553" alt="image" src="https://github.com/user-attachments/assets/69c30f98-7de7-408b-a4cc-eb41a025e8f0" />

<img width="1221" height="424" alt="image" src="https://github.com/user-attachments/assets/ced2363c-00c1-4919-a39f-52d73d42f892" />

<img width="1239" height="419" alt="image" src="https://github.com/user-attachments/assets/eee60543-0e30-47c0-8d72-a2d7c8a4d0cb" />

<img width="1242" height="332" alt="image" src="https://github.com/user-attachments/assets/6c24d77e-5bd6-446b-a390-9eaf740cf394" />

<img width="1217" height="375" alt="image" src="https://github.com/user-attachments/assets/abdddd48-ade1-4744-9ef5-bb815d82d2ca" />

## Why not just run one script?

Because the hard part isn't analysis — it's data quality. The pipeline is split into four steps so each one can be rerun independently when the one before it changes:

```
watch-history.html
       │
       │  (1) parse_watch_history.py
       ▼
watch-history.json              ← raw timeline of click events
       │
       │  (2) build_video_reference.py
       ▼
video_reference.json            ← metadata + transcripts per unique video
       │
       │  (3) analyze_with_reference.py
       ▼
report.html                     ← interactive report
```

Step 2 is expensive (API quota, sometimes IP rate limits) and the output is reusable — you only need to build the reference file once. Step 3 is instant, so you can regenerate reports for different date ranges or timezones without touching the network.

---

## Quickstart

### Prerequisites

- Python 3.9+
- A [Google Takeout](https://takeout.google.com/) export with YouTube history selected (HTML format)
- A free [YouTube Data API v3 key](https://console.cloud.google.com/) — see [Getting an API key](#getting-an-api-key)

### Install

```bash
git clone [https://github.com/YOURNAME/yt-watch-history-analyzer.git](https://github.com/jayaramcs/youtube-watch-summary)
cd youtube-watch-summary
pip install -r requirements.txt
```

### Run the full pipeline

```bash
# 1. Parse the Takeout HTML
python parse_watch_history.py watch-history.html
# -> writes watch-history.json

# 2. Build the video reference file (metadata + transcripts)
export YOUTUBE_API_KEY="AIza..."
python build_video_reference.py watch-history.json
# -> writes metadata_cache.json, transcript_cache.json, video_reference.json

# 3. Generate the report
python analyze_with_reference.py watch-history.json video_reference.json \
    --tz -7 --out report.html
# -> writes report.html; open it in any browser
```

That's it. `report.html` is self-contained (one file, uses Chart.js via CDN).

---

## The four scripts

### 1. `parse_watch_history.py`

Takes the Takeout HTML file and emits a clean JSON list of watch events.

```bash
python parse_watch_history.py watch-history.html [output.json]
```

Handles the quirks of real Takeout exports: URL-only entries, titled entries, channel links, ads (flagged in `details`), removed/private videos, and timezone conversion for common abbreviations (PST/PDT, EST/EDT, GMT, CET, IST, JST, AEST, etc.).

Each event in the output JSON has fields like:

```json
{
  "video_id": "dQw4w9WgXcQ",
  "video_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
  "title": "Never Gonna Give You Up",
  "channel": "Rick Astley",
  "timestamp_iso": "2026-04-16T20:51:12+00:00",
  "timezone": "PDT",
  "products": ["YouTube"],
  "removed": false,
  "details": null
}
```

### 2. `build_video_reference.py`

Given the parsed history, builds a keyed-by-`video_id` reference file with everything we can learn about each unique video. Two independent phases, each cached to disk:

**Phase 1 — Metadata** (YouTube Data API v3)

Fetches title, description, duration, channel, category, published date, view/like/comment counts, privacy status, thumbnail, and whether captions exist. Batches 50 video IDs per call. 1 quota unit per call. The default free quota is 10,000 units/day, so you can process up to 500,000 videos/day — more than any realistic personal history.

**Phase 2 — Transcripts** (via [`youtube-transcript-api`](https://github.com/jdepoix/youtube-transcript-api))

Fetches caption data when available. This is best-effort; see [Transcripts — the honest pitch](#transcripts--the-honest-pitch) below.

```bash
# Full run (both phases)
python build_video_reference.py watch-history.json

# Metadata only — fast, reliable, no IP risk
python build_video_reference.py watch-history.json --no-transcripts

# Transcripts only (metadata already cached)
python build_video_reference.py watch-history.json --no-metadata

# Test on a subset first
python build_video_reference.py watch-history.json --limit 50

# Be extra polite (higher sleep/jitter reduces block risk)
python build_video_reference.py watch-history.json --sleep 5 --jitter 3
```

**Caching:** both metadata and transcript results are saved incrementally to disk. Re-running only fetches what's missing. Blocked/errored transcript fetches are deliberately *not* cached so they retry on your next run.

### 3. `analyze_with_reference.py`

The analytics engine. Produces a text summary on stdout and a self-contained interactive HTML report.

```bash
# Full history
python analyze_with_reference.py watch-history.json video_reference.json --tz -7

# Just 2026
python analyze_with_reference.py watch-history.json video_reference.json \
    --tz -7 --start 2026 --out report_2026.html

# A specific month
python analyze_with_reference.py watch-history.json video_reference.json \
    --tz -7 --start 2026-03 --end 2026-03

# Exact date range
python analyze_with_reference.py watch-history.json video_reference.json \
    --tz -7 --start 2026-01-15 --end 2026-04-01
```

Date inputs accept `YYYY`, `YYYY-MM`, or `YYYY-MM-DD` and are interpreted in your local timezone. `--tz` takes a decimal offset in hours (e.g. `-7` for PDT, `5.5` for IST, `0` for UTC).

**What's in the HTML report:**

- Overview cards: total watch time, averages, active days, streak, Shorts %
- Side-by-side comparison of four duration estimation methods (see [How watch time is estimated](#how-watch-time-is-estimated))
- Daily timeline, stacked by content type (Shorts / regular / unknown)
- Day-of-week and hour-of-day charts
- 7×24 heatmap
- Category breakdown (Music, Gaming, Education, etc. — from YouTube's official category IDs)
- Top channels by watch time and by video count
- **Full searchable, sortable video table**: click headers to sort, type to filter, drop-down to isolate Shorts or regular videos

### 4. (Optional) `analyze_watch_history.py`

An older, simpler analyzer that works from just the parsed history without needing the reference file. Useful if you want a quick look before committing to the metadata fetch. Use `analyze_with_reference.py` for anything serious — it's much more accurate.

---

## How watch time is estimated

**This is the most important section to read.** Google Takeout only gives you *click timestamps*. It does not tell you how long you watched each video. Everything else is inference.

The tool reports four estimation methods side-by-side so you can see the uncertainty rather than hiding behind a single number:

| Method | What it assumes | When it's wrong |
|---|---|---|
| **Fixed 5 min/video** | Every click = 5 minutes | Wildly inaccurate in both directions; most useful as an event-count sanity check |
| **Gap capped 10 min** | Watched from click to next click, max 10 min | Overcounts the last video before any break |
| **Gap capped 30 min** | Same, max 30 min | Badly inflates Shorts totals |
| **Real (clipped)** ⭐ | `min(actual_video_duration, gap_to_next_click)` | The best we can do; still can't distinguish "watched the whole video" from "left it playing in a background tab" |

**Real (clipped) is the primary method** in all drilldowns. It requires metadata from Phase 1 — without it, the tool falls back to the 30-min-gap method on a per-event basis.

### Why "Real clipped" can be *lower* than "Gap capped"

Counterintuitive but important. If you swiped through 20 Shorts and then walked away from your phone for 2 hours, the gap-capped method credits the *last Short* with up to 30 minutes of watch time — even though the video was only 40 seconds long. Real-clipped correctly caps it at 40 seconds.

On histories with lots of Shorts, the real number can be half or less of what the naive gap methods suggest. That's a feature, not a bug.

### What the tool still can't tell you

- Whether you watched a video or just had it playing in a background tab
- Whether you watched to the end or clicked away at minute 1 of a 40-minute video *without* opening something else
- Ad-skip timing
- Whether the same YouTube session had you actively watching or cooking dinner

If you want true watch-time precision, you'd need a browser extension that records play-duration in real time. That's a different project.

---

## Getting an API key

1. Go to [console.cloud.google.com](https://console.cloud.google.com/)
2. Create a new project (or pick an existing one)
3. In the sidebar: **APIs & Services** → **Library** → search for "YouTube Data API v3" → **Enable**
4. Sidebar: **APIs & Services** → **Credentials** → **Create credentials** → **API key**
5. Copy the key

Then:

```bash
export YOUTUBE_API_KEY="AIza..."
# or pass it explicitly:
python build_video_reference.py watch-history.json --api-key "AIza..."
```

No billing setup, no credit card required. The free 10,000 unit/day quota is more than enough for any personal watch history.

---

## Transcripts — the honest pitch

Transcripts come from the unofficial [`youtube-transcript-api`](https://github.com/jdepoix/youtube-transcript-api) library. You should know:

- **YouTube actively blocks cloud-provider IPs** (AWS, GCP, Azure, DigitalOcean, etc.) for transcript requests. **Run this from your laptop, not a server.**
- Home/residential IPs can get temporarily rate-limited if you fetch too fast. Default throttle is 3s + up to 2s jitter between requests; if you're getting blocked, bump `--sleep` higher.
- The tool auto-aborts after 3 consecutive blocks. It does *not* cache blocked results, so a simple rerun later will retry them.
- Many videos have no transcripts — music videos, very new uploads, creators who disabled captions. Expect ~60–80% coverage on a typical personal history.
- Known limits per the upstream library: [age-restricted videos can't be accessed](https://github.com/jdepoix/youtube-transcript-api) (cookie auth is currently broken upstream).

If you only need durations and metadata, use `--no-transcripts` and you'll get a clean, fast run with no IP-block risk.

### If you're blocked

- **Wait 4–6 hours.** There's no official ban duration; community reports put rate-limit blocks in the "few hours" range.
- **Increase throttling:** `--sleep 10 --jitter 5` puts ~10–15 seconds between requests.
- **Use a different network** (phone hotspot, coffee shop, different home).
- **Last resort:** use a residential proxy via the upstream library's Webshare integration. Not supported by this tool out of the box; you'd need to patch `fetch_transcript()` in `build_video_reference.py`.

---

## Privacy

**Your watch history is sensitive data.** This tool is designed to run entirely on your own machine:

- All data stays local. The only network calls are to Google's YouTube Data API (for metadata) and YouTube's public transcript endpoints. No analytics, no telemetry, no third-party services.
- The HTML report embeds your data directly. Before sharing it with anyone, skim it — the full video table includes titles that may be revealing.
- The `watch-history.json` and `video_reference.json` files are plaintext. If your machine is shared, protect them accordingly.
- Transcripts, when fetched, are stored verbatim. They can be large; a year of active viewing can produce 50–200MB of transcript data.

No files are uploaded anywhere by this tool.

---

## Full command reference

<details>
<summary><code>parse_watch_history.py</code></summary>

```
python parse_watch_history.py <input.html> [output.json]
```
If `output.json` is omitted, writes next to the input as `<input>.json`.
</details>

<details>
<summary><code>build_video_reference.py</code></summary>

```
python build_video_reference.py HISTORY_JSON [flags]

  --reference PATH         Output reference JSON (default: video_reference.json)
  --meta-cache PATH        Metadata cache file (default: metadata_cache.json)
  --transcript-cache PATH  Transcript cache file (default: transcript_cache.json)
  --no-metadata            Skip metadata phase
  --no-transcripts         Skip transcript phase
  --limit N                Max NEW videos to fetch per phase this run
  --sleep SECONDS          Base delay between transcript requests (default 3.0)
  --jitter SECONDS         Additional random delay 0..N (default 2.0)
  --block-threshold N      Abort after N consecutive blocks (default 3)
  --api-key KEY            Override YOUTUBE_API_KEY env var
  --no-abort-on-blocks     Don't stop on consecutive blocks
```
</details>

<details>
<summary><code>analyze_with_reference.py</code></summary>

```
python analyze_with_reference.py HISTORY_JSON REFERENCE_JSON [flags]

  --tz HOURS        Local timezone offset, e.g. -7 (PDT), 5.5 (IST) (default -7)
  --start DATE      Earliest date; accepts YYYY, YYYY-MM, or YYYY-MM-DD
  --end DATE        Latest date (inclusive); same formats
  --out PATH        HTML report output (default report.html)
  --top N           Top N for channel/video lists (default 25)
  --dump-json PATH  Also write full report as JSON
  --no-html         Text summary only, skip HTML
```
</details>

---

## Troubleshooting

**"No entries with parseable timestamps"**
Your Takeout export is probably in a format this tool doesn't recognize. Check that the file is the HTML format, not JSON (which Takeout also offers). Share a small sanitized snippet in an issue.

**Metadata phase returns no data for a video**
The video has been deleted, made private, or is region-locked. This is recorded in the cache with `privacy_status: "unavailable"` so the tool won't retry it. The video still appears in reports with its title/channel from the original history.

**Most of my transcripts are `"disabled"`**
That's a valid outcome — it means those videos don't have captions on YouTube. Music videos and Shorts especially tend to lack transcripts.

**HTML report won't open / charts are blank**
The report uses Chart.js from a CDN. You need internet access the first time you open it. If you want a fully offline version, swap the `<script src="https://cdn...">` tag for a local path to a downloaded `chart.umd.min.js`.

**"YouTube is blocking requests from your IP"**
See [If you're blocked](#if-youre-blocked).

---

## FAQ

**Is this official or affiliated with Google/YouTube?**
No. It uses Google's public YouTube Data API (officially supported) and an unofficial community library for transcripts.

**Do I need a paid Google account?**
No. The YouTube Data API's free tier (10k units/day) is enough for any personal-scale history.

**Can I run this on the JSON export from Takeout instead of HTML?**
Not currently — the parser expects the HTML format. A JSON parser would be a welcome PR.

**Does it handle YouTube Music history?**
Partially. Music listens appear in the history if you have them enabled in Takeout. They get classified as category "Music" and tend to show up as background-play noise in the data. Consider excluding them with a filter if that skews your picture.

**Can I fetch transcripts in languages other than English?**
The default fetches the video's primary transcript. To filter by language, edit `fetch_transcript()` in `build_video_reference.py` — the upstream library supports a `languages` parameter.

---

## Contributing

Issues and PRs welcome. Particularly interesting directions:

- Takeout JSON-format input
- Charts for video age at watch time ("I watched this video 3 years after it was uploaded")
- Per-channel drilldown page
- Transcript-based topic clustering (given that transcripts are an expensive-but-available signal)
- Proxy integration for transcript fetching at scale

Before opening an issue, please:

1. Check that you're on Python 3.9+
2. Reproduce with `--limit 10` so the issue is small
3. Never paste your API key or real `watch-history.json` — share the minimal snippet needed

---

## Acknowledgments

- [`youtube-transcript-api`](https://github.com/jdepoix/youtube-transcript-api) by Jonas Depoix (MIT), which makes transcript fetching possible
- [`beautifulsoup4`](https://www.crummy.com/software/BeautifulSoup/) for resilient HTML parsing
- [Chart.js](https://www.chartjs.org/) for the interactive charts in the HTML report
- Google's [YouTube Data API v3](https://developers.google.com/youtube/v3) for metadata

---

## License

MIT. See [LICENSE](./LICENSE).

## Disclaimer

This is a personal-use tool, not affiliated with or endorsed by Google or YouTube. Use responsibly and in compliance with the [YouTube API Services Terms of Service](https://developers.google.com/youtube/terms/api-services-terms-of-service) and applicable laws in your jurisdiction.

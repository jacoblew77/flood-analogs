"""
Pulls 15-minute USGS stage (00065) and discharge (00060) data via the
USGS Water Data OGC API for Northern AZ proof-of-concept basins, detects
notable stream rises (>= 2.0 ft), and writes a lightweight event catalog
to docs/data/usgs_events.json for GitHub Pages.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# --- Configuration -----------------------------------------------------------

START_DATE = "2020-10-01"
END_DATE = "2026-10-01"

# Event detection thresholds
MIN_STAGE_RISE_FT = 2.0      # Minimum rise above pre-storm baseline to flag
BASELINE_LOOKBACK_HRS = 12   # Lookback window (catches both monsoon & multi-day rises)
BASEFLOW_TOLERANCE_FT = 0.10 # Anchor base_time to latest point within this margin of low
MERGE_WINDOW_HRS = 18        # Merge separate pulses within this window into 1 event
POST_PEAK_WINDOW_HRS = 24    # Hours of hydrograph to keep after the peak

BASINS = [
    {
        "site_id": "USGS-09504500",
        "name": "Oak Creek near Cornville",
        "short_name": "oak_creek",
    },
    {
        "site_id": "USGS-09505200",
        "name": "Wet Beaver Creek near Rimrock",
        "short_name": "wet_beaver",
    },
    {
        "site_id": "USGS-09497800",
        "name": "Cibecue Creek near Chrysotile",
        "short_name": "cibecue_creek",
    },
]

OGC_BASE_URL = "https://api.waterdata.usgs.gov/ogcapi/v1/collections/continuous/items"

# Optional: set USGS_API_KEY in your environment for higher rate limits
API_KEY = os.environ.get("USGS_API_KEY", "").strip()


# --- Workspace & Path Helpers ------------------------------------------------

def resolve_repo_root() -> Path:
    """Find the active 'flood-analogs' project folder."""
    script_path = Path(__file__).resolve()
    for candidate in [script_path.parent, *script_path.parents]:
        if candidate.name == "flood-analogs":
            return candidate

    cwd = Path.cwd().resolve()
    for candidate in [cwd, *cwd.parents]:
        if candidate.name == "flood-analogs":
            return candidate

    return cwd


REPO_ROOT = resolve_repo_root()
OUTPUT_PATH = REPO_ROOT / "docs" / "data" / "usgs_events.json"


# --- Date & API Helpers ------------------------------------------------------

def parse_iso(ts: str) -> datetime:
    """Parse RFC 3339 / ISO-8601 timestamps into UTC-aware datetimes."""
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


def fmt_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def classify_season(dt: datetime) -> str:
    """Split Northern AZ storms into Monsoon (Jun-Sep) vs Cool Season (Oct-May)."""
    return "monsoon" if dt.month in (6, 7, 8, 9) else "cool_season"


def build_yearly_chunks(start_date: str, end_date: str) -> list[tuple[str, str]]:
    """Split a multi-year range into ~1-year chunks for reliable API pulls."""
    start_dt = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end_dt = datetime.strptime(end_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)

    chunks: list[tuple[str, str]] = []
    curr = start_dt
    while curr < end_dt:
        nxt = min(curr + timedelta(days=365), end_dt)
        chunks.append((curr.strftime("%Y-%m-%d"), nxt.strftime("%Y-%m-%d")))
        curr = nxt
    return chunks


def fetch_json_with_retry(url: str, headers: dict[str, str], max_retries: int = 3) -> dict | None:
    """Fetch JSON with backoff for transient rate limits (429) or server errors."""
    for attempt in range(1, max_retries + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt < max_retries:
                wait_sec = 2 * attempt
                print(f"    [RETRY {attempt}/{max_retries}] HTTP {exc.code}, waiting {wait_sec}s...")
                time.sleep(wait_sec)
                continue
            print(f"    [WARN] HTTP {exc.code}: {exc.reason}")
            return None
        except urllib.error.URLError as exc:
            if attempt < max_retries:
                wait_sec = 2 * attempt
                print(f"    [RETRY {attempt}/{max_retries}] Network error, waiting {wait_sec}s...")
                time.sleep(wait_sec)
                continue
            print(f"    [WARN] Network error: {exc.reason}")
            return None
    return None


def fetch_ogc_series(site_id: str, param_code: str, start_date: str, end_date: str) -> list[tuple[datetime, float]]:
    """Fetch 15-minute observations across yearly chunks with pagination."""
    headers = {"User-Agent": "flood-analogs-prototype/0.2"}
    if API_KEY:
        headers["X-Api-Key"] = API_KEY

    # Use a dict keyed by timestamp to deduplicate chunk boundaries
    records_by_time: dict[datetime, float] = {}
    chunks = build_yearly_chunks(start_date, end_date)

    for chunk_start, chunk_end in chunks:
        params = {
            "monitoring_location_id": site_id,
            "parameter_code": param_code,
            "time": f"{chunk_start}T00:00:00Z/{chunk_end}T23:59:59Z",
            "limit": "10000",
            "f": "json",
        }
        url: str | None = f"{OGC_BASE_URL}?{urllib.parse.urlencode(params)}"
        chunk_count = 0

        while url:
            payload = fetch_json_with_retry(url, headers)
            if payload is None:
                break

            for feat in payload.get("features", []):
                props = feat.get("properties", {})
                ts = props.get("time")
                val = props.get("value")
                if ts is None or val is None:
                    continue
                try:
                    records_by_time[parse_iso(ts)] = float(val)
                    chunk_count += 1
                except (ValueError, TypeError):
                    continue

            next_url = None
            for link in payload.get("links", []):
                if link.get("rel") == "next" and link.get("href"):
                    next_url = link["href"]
                    break

            url = next_url
            if url:
                time.sleep(0.25)

        print(f"    [{param_code}] {chunk_start} -> {chunk_end}: {chunk_count} pts")
        time.sleep(0.2)

    return sorted(records_by_time.items(), key=lambda item: item[0])


# --- Event Detection ---------------------------------------------------------

def detect_events(
    basin: dict,
    stage_series: list[tuple[datetime, float]],
    cfs_series: list[tuple[datetime, float]],
) -> list[dict]:
    """Identify distinct stream rises >= MIN_STAGE_RISE_FT above pre-storm baseflow."""
    if not stage_series:
        return []

    cfs_lookup = {fmt_iso(t): v for t, v in cfs_series}
    lookback = timedelta(hours=BASELINE_LOOKBACK_HRS)
    merge_gap = timedelta(hours=MERGE_WINDOW_HRS)

    # 1. Flag every timestamp where stage exceeds the rolling lookback minimum by threshold
    triggered_indices: list[int] = []
    left = 0
    for i, (t_i, stage_i) in enumerate(stage_series):
        while stage_series[left][0] < t_i - lookback:
            left += 1
        rolling_min = min(val for _, val in stage_series[left : i + 1])
        if (stage_i - rolling_min) >= MIN_STAGE_RISE_FT:
            triggered_indices.append(i)

    if not triggered_indices:
        return []

    # 2. Cluster triggered timestamps into distinct storm events
    clusters: list[list[int]] = [[triggered_indices[0]]]
    for idx in triggered_indices[1:]:
        prev_time = stage_series[clusters[-1][-1]][0]
        curr_time = stage_series[idx][0]
        if (curr_time - prev_time) <= merge_gap:
            clusters[-1].append(idx)
        else:
            clusters.append([idx])

    # 3. Summarize each event and extract a compact hydrograph for plotting
    events: list[dict] = []
    for cluster in clusters:
        onset_idx = cluster[0]
        end_trigger_idx = cluster[-1]
        onset_time = stage_series[onset_idx][0]
        end_trigger_time = stage_series[end_trigger_idx][0]

        # Pre-storm baseline (strictly before onset_time)
        pre_window = [
            (t, v) for t, v in stage_series
            if (onset_time - lookback) <= t < onset_time
        ]
        if not pre_window:
            continue

        base_stage = min(v for _, v in pre_window)
        # Tie-breaker fix: anchor base_time to the LATEST observation still near baseflow
        near_base = [(t, v) for t, v in pre_window if v <= base_stage + BASEFLOW_TOLERANCE_FT]
        base_time = near_base[-1][0]

        # Peak stage within cluster (plus 6-hr buffer in case crest arrives slightly later)
        peak_search_end = end_trigger_time + timedelta(hours=6)
        peak_window = [
            (t, v) for t, v in stage_series
            if onset_time <= t <= peak_search_end
        ]
        peak_time, peak_stage = max(peak_window, key=lambda x: x[1])

        stage_rise = round(peak_stage - base_stage, 2)
        if stage_rise < MIN_STAGE_RISE_FT:
            continue

        # Build compact hydrograph slice: [timestamp, stage_ft, discharge_cfs]
        hydro_start = base_time - timedelta(hours=6)
        hydro_end = peak_time + timedelta(hours=POST_PEAK_WINDOW_HRS)
        hydrograph = []
        peak_cfs = None
        for t, stg in stage_series:
            if hydro_start <= t <= hydro_end:
                ts_str = fmt_iso(t)
                cfs_val = cfs_lookup.get(ts_str)
                hydrograph.append([
                    ts_str,
                    round(stg, 2),
                    round(cfs_val, 1) if cfs_val is not None else None,
                ])
                if cfs_val is not None and (peak_cfs is None or cfs_val > peak_cfs):
                    peak_cfs = cfs_val

        base_cfs = cfs_lookup.get(fmt_iso(base_time))
        time_to_peak_hrs = round((peak_time - base_time).total_seconds() / 3600.0, 2)
        event_id = f"{basin['short_name']}_{peak_time.strftime('%Y%m%d_%H%M')}"

        events.append({
            "event_id": event_id,
            "site_id": basin["site_id"],
            "basin_name": basin["name"],
            "short_name": basin["short_name"],
            "season": classify_season(peak_time),
            "base_time": fmt_iso(base_time),
            "onset_time": fmt_iso(onset_time),
            "peak_time": fmt_iso(peak_time),
            "base_stage_ft": round(base_stage, 2),
            "peak_stage_ft": round(peak_stage, 2),
            "stage_rise_ft": stage_rise,
            "base_cfs": round(base_cfs, 1) if base_cfs is not None else None,
            "peak_cfs": round(peak_cfs, 1) if peak_cfs is not None else None,
            "time_to_peak_hours": time_to_peak_hrs,
            # Modular slots: MRMS populates first; KFSX dual-pol plugs in later
            "qpe_features": {
                "mrms": None,
                "kfsx_l3": None,
            },
            "hydrograph": hydrograph,
        })

    return events


def main() -> None:
    print(f"Repository root: {REPO_ROOT}")
    print(f"Output file:     {OUTPUT_PATH}\n")

    all_events: list[dict] = []

    for basin in BASINS:
        print(f"Fetching {basin['name']} ({basin['site_id']}) [{START_DATE} to {END_DATE}]...")
        stage_data = fetch_ogc_series(basin["site_id"], "00065", START_DATE, END_DATE)
        cfs_data = fetch_ogc_series(basin["site_id"], "00060", START_DATE, END_DATE)
        print(f"  Total unique points -> stage: {len(stage_data)}, discharge: {len(cfs_data)}")

        basin_events = detect_events(basin, stage_data, cfs_data)
        print(f"  Detected {len(basin_events)} rise events (>= {MIN_STAGE_RISE_FT} ft).\n")
        all_events.extend(basin_events)

    all_events.sort(key=lambda e: e["peak_time"], reverse=True)

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    catalog = {
        "generated_at": fmt_iso(datetime.now(timezone.utc)),
        "date_range": {"start": START_DATE, "end": END_DATE},
        "thresholds": {
            "min_stage_rise_ft": MIN_STAGE_RISE_FT,
            "baseline_lookback_hrs": BASELINE_LOOKBACK_HRS,
            "baseflow_tolerance_ft": BASEFLOW_TOLERANCE_FT,
            "merge_window_hrs": MERGE_WINDOW_HRS,
        },
        "basins": BASINS,
        "event_count": len(all_events),
        "events": all_events,
    }

    with OUTPUT_PATH.open("w", encoding="utf-8") as f:
        json.dump(catalog, f, indent=2)

    print(f"Saved {len(all_events)} total events to {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
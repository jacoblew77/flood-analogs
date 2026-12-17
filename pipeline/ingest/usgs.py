"""
Pulls 15-minute USGS stage (00065) and discharge (00060) data via the
USGS Water Data OGC API for Northern AZ proof-of-concept basins, detects
notable stream rises, and writes a lightweight event catalog to
docs/data/usgs_events.json for GitHub Pages.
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

# Start with one monsoon season to test quickly (~10-20 seconds).
# Once verified, expand START_DATE to "2020-10-01" to match the AWS MRMS archive.
START_DATE = "2024-06-01"
END_DATE = "2024-10-01"

# Event detection thresholds (tune per basin later if needed)
MIN_STAGE_RISE_FT = 0.75   # Minimum rise above 6-hr pre-storm baseline to flag
BASELINE_LOOKBACK_HRS = 6  # Hours before rise to establish pre-storm baseflow
MERGE_WINDOW_HRS = 18      # Merge separate pulses within this window into 1 event
POST_PEAK_WINDOW_HRS = 24  # Hours of hydrograph to keep after the peak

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
OUTPUT_PATH = Path(__file__).resolve().parents[2] / "docs" / "data" / "usgs_events.json"

# Optional: set USGS_API_KEY in your environment if you pull many years at once
API_KEY = os.environ.get("USGS_API_KEY", "").strip()


# --- Helpers -----------------------------------------------------------------

def parse_iso(ts: str) -> datetime:
    """Parse RFC 3339 / ISO-8601 timestamps into UTC-aware datetimes."""
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


def fmt_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def classify_season(dt: datetime) -> str:
    """Split Northern AZ storms into Monsoon (Jun-Sep) vs Cool Season (Oct-May)."""
    return "monsoon" if dt.month in (6, 7, 8, 9) else "cool_season"


def fetch_ogc_series(site_id: str, param_code: str, start_date: str, end_date: str) -> list[tuple[datetime, float]]:
    """Fetch 15-minute observations from the USGS OGC API with pagination."""
    params = {
        "monitoring_location_id": site_id,
        "parameter_code": param_code,
        "time": f"{start_date}T00:00:00Z/{end_date}T23:59:59Z",
        "limit": "10000",
        "f": "json",
    }
    url = f"{OGC_BASE_URL}?{urllib.parse.urlencode(params)}"
    headers = {"User-Agent": "flood-analogs-prototype/0.1"}
    if API_KEY:
        headers["X-Api-Key"] = API_KEY

    records: list[tuple[datetime, float]] = []
    page = 1

    while url:
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            print(f"  [WARN] HTTP {exc.code} fetching {site_id} ({param_code}) page {page}: {exc.reason}")
            break
        except urllib.error.URLError as exc:
            print(f"  [WARN] Network error fetching {site_id} ({param_code}): {exc.reason}")
            break

        for feat in payload.get("features", []):
            props = feat.get("properties", {})
            ts = props.get("time")
            val = props.get("value")
            if ts is None or val is None:
                continue
            try:
                records.append((parse_iso(ts), float(val)))
            except (ValueError, TypeError):
                continue

        # Follow OGC pagination link if more than 10,000 points exist
        next_url = None
        for link in payload.get("links", []):
            if link.get("rel") == "next" and link.get("href"):
                next_url = link["href"]
                break

        url = next_url
        page += 1
        if url:
            time.sleep(0.3)  # Polite pause between pages

    records.sort(key=lambda item: item[0])
    return records


def detect_events(
    basin: dict,
    stage_series: list[tuple[datetime, float]],
    cfs_series: list[tuple[datetime, float]],
) -> list[dict]:
    """Identify distinct stream rises above a rolling pre-storm baseline."""
    if not stage_series:
        return []

    cfs_lookup = {fmt_iso(t): v for t, v in cfs_series}
    lookback = timedelta(hours=BASELINE_LOOKBACK_HRS)
    merge_gap = timedelta(hours=MERGE_WINDOW_HRS)

    # 1. Flag every timestamp where stage exceeds the rolling 6-hr minimum by threshold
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

        # Pre-storm baseline (lowest stage in the 6 hours before onset)
        pre_window = [
            (t, v) for t, v in stage_series
            if (onset_time - lookback) <= t <= onset_time
        ]
        base_time, base_stage = min(pre_window, key=lambda x: x[1])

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
        hydro_start = onset_time - lookback
        hydro_end = peak_time + timedelta(hours=POST_PEAK_WINDOW_HRS)
        hydrograph = []
        peak_cfs = None
        for t, stg in stage_series:
            if hydro_start <= t <= hydro_end:
                ts_str = fmt_iso(t)
                cfs_val = cfs_lookup.get(ts_str)
                hydrograph.append([ts_str, round(stg, 2), round(cfs_val, 1) if cfs_val is not None else None])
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
            # Modular slots: MRMS will populate first; KFSX dual-pol plugs in later
            "qpe_features": {
                "mrms": None,
                "kfsx_l3": None,
            },
            "hydrograph": hydrograph,
        })

    return events


def main() -> None:
    all_events: list[dict] = []

    for basin in BASINS:
        print(f"Fetching {basin['name']} ({basin['site_id']}) from {START_DATE} to {END_DATE}...")
        stage_data = fetch_ogc_series(basin["site_id"], "00065", START_DATE, END_DATE)
        cfs_data = fetch_ogc_series(basin["site_id"], "00060", START_DATE, END_DATE)
        print(f"  Retrieved {len(stage_data)} stage points and {len(cfs_data)} discharge points.")

        basin_events = detect_events(basin, stage_data, cfs_data)
        print(f"  Detected {len(basin_events)} rise events (>= {MIN_STAGE_RISE_FT} ft).")
        all_events.extend(basin_events)

    all_events.sort(key=lambda e: e["peak_time"], reverse=True)

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    catalog = {
        "generated_at": fmt_iso(datetime.now(timezone.utc)),
        "date_range": {"start": START_DATE, "end": END_DATE},
        "thresholds": {
            "min_stage_rise_ft": MIN_STAGE_RISE_FT,
            "baseline_lookback_hrs": BASELINE_LOOKBACK_HRS,
            "merge_window_hrs": MERGE_WINDOW_HRS,
        },
        "basins": BASINS,
        "event_count": len(all_events),
        "events": all_events,
    }

    with OUTPUT_PATH.open("w", encoding="utf-8") as f:
        json.dump(catalog, f, indent=2)

    print(f"\nSaved {len(all_events)} total events to {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
"""
Backfills missing USGS discharge (00060, cfs) values in docs/data/usgs_events.json
by querying only the tight time windows of events missing peak_cfs or base_cfs.

Outputs a structured diagnostic log to:
  - logs/backfill_cfs_<UTC_TIMESTAMP>.log (archived per run)
  - logs/latest_run.log (always overwritten with the most recent run)
"""

from __future__ import annotations

import json
import logging
import os
import platform
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# --- Configuration -----------------------------------------------------------

OGC_BASE_URL = "https://api.waterdata.usgs.gov/ogcapi/v1/collections/continuous/items"
API_KEY = os.environ.get("USGS_API_KEY", "").strip()

REQUEST_PAUSE_SEC = 1.0      # Polite delay between API calls to avoid HTTP 429
MAX_RETRIES = 4              # Retries on HTTP 429 / 5xx
WINDOW_PAD_MINS = 30         # Pad start/end of each event window for safe matching
NEAREST_MATCH_MINS = 15      # Fallback tolerance for base_cfs timestamp lookup


# --- Workspace & Logging Setup -----------------------------------------------

def resolve_repo_root() -> Path:
    """Locate the local 'flood-analogs' project folder."""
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
CATALOG_PATH = REPO_ROOT / "docs" / "data" / "usgs_events.json"
LOGS_DIR = REPO_ROOT / "logs"


def setup_logger() -> tuple[logging.Logger, Path, Path]:
    """Configure console + timestamped + latest diagnostic log files."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    run_stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%SZ")
    archive_log = LOGS_DIR / f"backfill_cfs_{run_stamp}.log"
    latest_log = LOGS_DIR / "latest_run.log"

    logger = logging.getLogger("backfill_cfs")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
    )
    fmt.converter = time.gmtime

    # Console output (INFO+)
    console_h = logging.StreamHandler(sys.stdout)
    console_h.setLevel(logging.INFO)
    console_h.setFormatter(fmt)

    # Timestamped archive file (DEBUG+)
    archive_h = logging.FileHandler(archive_log, mode="w", encoding="utf-8")
    archive_h.setLevel(logging.DEBUG)
    archive_h.setFormatter(fmt)

    # Always-current latest_run.log (DEBUG+)
    latest_h = logging.FileHandler(latest_log, mode="w", encoding="utf-8")
    latest_h.setLevel(logging.DEBUG)
    latest_h.setFormatter(fmt)

    logger.addHandler(console_h)
    logger.addHandler(archive_h)
    logger.addHandler(latest_h)

    return logger, archive_log, latest_log


# --- Helpers -----------------------------------------------------------------

def parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


def fmt_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_cfs_window(
    site_id: str,
    start_dt: datetime,
    end_dt: datetime,
    logger: logging.Logger,
    stats: dict,
) -> tuple[dict[str, float], int | None]:
    """
    Fetch 15-min discharge (00060) for a single event window.
    Returns (lookup_by_iso_timestamp, last_http_status).
    """
    params = {
        "monitoring_location_id": site_id,
        "parameter_code": "00060",
        "time": f"{fmt_iso(start_dt)}/{fmt_iso(end_dt)}",
        "limit": "10000",
        "f": "json",
    }
    url: str | None = f"{OGC_BASE_URL}?{urllib.parse.urlencode(params)}"
    headers = {"User-Agent": "flood-analogs-prototype/0.3"}
    if API_KEY:
        headers["X-Api-Key"] = API_KEY

    cfs_by_iso: dict[str, float] = {}
    last_status: int | None = None

    while url:
        payload = None
        for attempt in range(1, MAX_RETRIES + 1):
            stats["api_calls"] += 1
            t0 = time.monotonic()
            req = urllib.request.Request(url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    last_status = resp.status
                    elapsed_ms = int((time.monotonic() - t0) * 1000)
                    raw = resp.read().decode("utf-8")
                    payload = json.loads(raw)
                    logger.debug(
                        "HTTP %s (%d ms) | %s | features=%d",
                        last_status,
                        elapsed_ms,
                        site_id,
                        len(payload.get("features", [])),
                    )
                    break
            except urllib.error.HTTPError as exc:
                last_status = exc.code
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                if exc.code == 429:
                    stats["http_429_count"] += 1
                if exc.code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    if retry_after and retry_after.isdigit():
                        wait_sec = min(int(retry_after), 60)
                    else:
                        wait_sec = 5 * (2 ** (attempt - 1))  # 5s, 10s, 20s
                    logger.warning(
                        "HTTP %s (%d ms) on %s (attempt %d/%d) — waiting %ds",
                        exc.code,
                        elapsed_ms,
                        site_id,
                        attempt,
                        MAX_RETRIES,
                        wait_sec,
                    )
                    time.sleep(wait_sec)
                    continue
                logger.error(
                    "HTTP %s (%d ms) on %s — giving up: %s",
                    exc.code,
                    elapsed_ms,
                    site_id,
                    exc.reason,
                )
                return cfs_by_iso, last_status
            except urllib.error.URLError as exc:
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                if attempt < MAX_RETRIES:
                    wait_sec = 5 * attempt
                    logger.warning(
                        "Network error (%d ms) on %s (attempt %d/%d): %s — waiting %ds",
                        elapsed_ms,
                        site_id,
                        attempt,
                        MAX_RETRIES,
                        exc.reason,
                        wait_sec,
                    )
                    time.sleep(wait_sec)
                    continue
                logger.error("Network error on %s — giving up: %s", site_id, exc.reason)
                return cfs_by_iso, last_status

        if payload is None:
            break

        for feat in payload.get("features", []):
            props = feat.get("properties", {})
            ts = props.get("time")
            val = props.get("value")
            if ts is None or val is None:
                continue
            try:
                cfs_by_iso[fmt_iso(parse_iso(ts))] = round(float(val), 1)
            except (ValueError, TypeError):
                continue

        next_url = None
        for link in payload.get("links", []):
            if link.get("rel") == "next" and link.get("href"):
                next_url = link["href"]
                break
        url = next_url
        if url:
            time.sleep(REQUEST_PAUSE_SEC)

    return cfs_by_iso, last_status


def find_nearest_cfs(target_iso: str, cfs_by_iso: dict[str, float], max_mins: int) -> float | None:
    """Return exact match or closest discharge observation within max_mins."""
    if target_iso in cfs_by_iso:
        return cfs_by_iso[target_iso]
    if not cfs_by_iso:
        return None
    target_dt = parse_iso(target_iso)
    best_val = None
    best_delta = timedelta(minutes=max_mins + 1)
    for ts_str, val in cfs_by_iso.items():
        delta = abs(parse_iso(ts_str) - target_dt)
        if delta <= timedelta(minutes=max_mins) and delta < best_delta:
            best_delta = delta
            best_val = val
    return best_val


def save_catalog(catalog: dict) -> None:
    catalog["last_cfs_backfill_at"] = fmt_iso(datetime.now(timezone.utc))
    with CATALOG_PATH.open("w", encoding="utf-8") as f:
        json.dump(catalog, f, indent=2)


# --- Main --------------------------------------------------------------------

def main() -> None:
    logger, archive_log, latest_log = setup_logger()
    run_start = time.monotonic()

    logger.info("=== START backfill_cfs.py ===")
    logger.info("Python: %s | OS: %s %s", sys.version.split()[0], platform.system(), platform.release())
    logger.info("Repo root:    %s", REPO_ROOT)
    logger.info("Catalog path: %s", CATALOG_PATH)
    logger.info("API key set:  %s", "YES" if API_KEY else "NO (anonymous rate limit)")
    logger.info("Archive log:  %s", archive_log)

    if not CATALOG_PATH.exists():
        logger.error("Catalog file not found at %s. Run pipeline/ingest/usgs.py first.", CATALOG_PATH)
        return

    with CATALOG_PATH.open("r", encoding="utf-8") as f:
        catalog = json.load(f)

    events = catalog.get("events", [])
    targets = [e for e in events if e.get("peak_cfs") is None or e.get("base_cfs") is None]

    logger.info("Total events in catalog: %d | Events missing cfs: %d", len(events), len(targets))

    stats = {
        "total_events": len(events),
        "target_events": len(targets),
        "updated_events": 0,
        "no_data_events": 0,
        "rate_limited_aborts": 0,
        "api_calls": 0,
        "http_429_count": 0,
    }

    if not targets:
        logger.info("All events already have base_cfs and peak_cfs. Nothing to backfill.")
        return

    for idx, ev in enumerate(targets, start=1):
        event_id = ev.get("event_id", "unknown")
        site_id = ev.get("site_id", "unknown")
        hydro = ev.get("hydrograph", [])

        if hydro:
            start_dt = parse_iso(hydro[0][0]) - timedelta(minutes=WINDOW_PAD_MINS)
            end_dt = parse_iso(hydro[-1][0]) + timedelta(minutes=WINDOW_PAD_MINS)
        else:
            start_dt = parse_iso(ev["base_time"]) - timedelta(hours=6)
            end_dt = parse_iso(ev["peak_time"]) + timedelta(hours=24)

        logger.info(
            "[%d/%d] Backfilling %s (%s) | window %s -> %s",
            idx,
            len(targets),
            event_id,
            site_id,
            fmt_iso(start_dt),
            fmt_iso(end_dt),
        )

        cfs_by_iso, http_status = fetch_cfs_window(site_id, start_dt, end_dt, logger, stats)

        if http_status == 429 and not cfs_by_iso:
            stats["rate_limited_aborts"] += 1
            logger.error(
                "Stopping early due to persistent HTTP 429 on %s. "
                "Progress up to this point is saved; wait for the hourly limit to reset and re-run.",
                event_id,
            )
            break

        if not cfs_by_iso:
            stats["no_data_events"] += 1
            logger.warning("  No discharge observations returned by USGS for %s (sensor gap or unrated).", event_id)
            time.sleep(REQUEST_PAUSE_SEC)
            continue

        # Update hydrograph rows
        matched_rows = 0
        for row in hydro:
            ts_str = row[0]
            if ts_str in cfs_by_iso:
                row[2] = cfs_by_iso[ts_str]
                matched_rows += 1

        # Compute base_cfs and peak_cfs
        base_cfs = find_nearest_cfs(ev["base_time"], cfs_by_iso, NEAREST_MATCH_MINS)
        peak_cfs = max(cfs_by_iso.values()) if cfs_by_iso else None

        ev["base_cfs"] = base_cfs
        ev["peak_cfs"] = peak_cfs
        stats["updated_events"] += 1

        # Save incrementally so progress is never lost
        save_catalog(catalog)

        logger.info(
            "  Updated %s | fetched=%d pts | matched=%d/%d rows | base_cfs=%s | peak_cfs=%s",
            event_id,
            len(cfs_by_iso),
            matched_rows,
            len(hydro),
            base_cfs,
            peak_cfs,
        )

        time.sleep(REQUEST_PAUSE_SEC)

    remaining_null = sum(1 for e in events if e.get("peak_cfs") is None)
    elapsed_sec = round(time.monotonic() - run_start, 2)

    logger.info("=== SUMMARY ===")
    logger.info("Elapsed time:        %.2fs", elapsed_sec)
    logger.info("Events targeted:     %d", stats["target_events"])
    logger.info("Events updated:      %d", stats["updated_events"])
    logger.info("No USGS cfs data:    %d", stats["no_data_events"])
    logger.info("Still missing peak:  %d", remaining_null)
    logger.info("Total API calls:     %d (HTTP 429s: %d)", stats["api_calls"], stats["http_429_count"])
    logger.info("Latest log saved to: %s", latest_log)
    logger.info("=== END backfill_cfs.py ===")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logging.getLogger("backfill_cfs").error("Unhandled exception:\n%s", traceback.format_exc())
        raise
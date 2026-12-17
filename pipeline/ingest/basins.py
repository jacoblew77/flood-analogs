"""
Fetches exact upstream drainage basin polygons and gauge outlet coordinates
from the USGS NLDI (Network Linked Data Index) API for the Northern AZ
proof-of-concept basins, computes bounding boxes and Lower/Middle/Upper
distance-from-outlet zone cutoffs, and writes docs/data/basins.geojson.

Outputs a structured diagnostic log to:
  - logs/basins_<UTC_TIMESTAMP>.log
  - logs/latest_run.log
"""

from __future__ import annotations

import json
import logging
import math
import platform
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# --- Configuration -----------------------------------------------------------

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

# Primary production NLDI endpoint + fallback mirror
NLDI_BASES = [
    "https://api.water.usgs.gov/nldi/linked-data/nwissite",
    "https://labs.waterdata.usgs.gov/api/nldi/linked-data/nwissite",
]

MAX_RETRIES = 3
REQUEST_PAUSE_SEC = 0.5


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
OUTPUT_PATH = REPO_ROOT / "docs" / "data" / "basins.geojson"
LOGS_DIR = REPO_ROOT / "logs"


def setup_logger() -> tuple[logging.Logger, Path, Path]:
    """Configure console + timestamped + latest diagnostic log files."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    run_stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%SZ")
    archive_log = LOGS_DIR / f"basins_{run_stamp}.log"
    latest_log = LOGS_DIR / "latest_run.log"

    logger = logging.getLogger("basins")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
    )
    fmt.converter = time.gmtime

    console_h = logging.StreamHandler(sys.stdout)
    console_h.setLevel(logging.INFO)
    console_h.setFormatter(fmt)

    archive_h = logging.FileHandler(archive_log, mode="w", encoding="utf-8")
    archive_h.setLevel(logging.DEBUG)
    archive_h.setFormatter(fmt)

    latest_h = logging.FileHandler(latest_log, mode="w", encoding="utf-8")
    latest_h.setLevel(logging.DEBUG)
    latest_h.setFormatter(fmt)

    logger.addHandler(console_h)
    logger.addHandler(archive_h)
    logger.addHandler(latest_h)

    return logger, archive_log, latest_log


# --- Network & Geometry Helpers ----------------------------------------------

def fetch_nldi_json(relative_path: str, logger: logging.Logger, stats: dict) -> dict | None:
    """Fetch JSON from NLDI, trying primary endpoint then fallback with retries."""
    headers = {
        "User-Agent": "flood-analogs-prototype/0.4",
        "Accept": "application/geo+json, application/json",
    }

    for base_url in NLDI_BASES:
        url = f"{base_url}/{relative_path}?f=json"
        for attempt in range(1, MAX_RETRIES + 1):
            stats["api_calls"] += 1
            t0 = time.monotonic()
            req = urllib.request.Request(url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    elapsed_ms = int((time.monotonic() - t0) * 1000)
                    raw = resp.read().decode("utf-8")
                    payload = json.loads(raw)
                    logger.debug(
                        "HTTP %s (%d ms) | %s | bytes=%d",
                        resp.status,
                        elapsed_ms,
                        url,
                        len(raw),
                    )
                    return payload
            except urllib.error.HTTPError as exc:
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                logger.warning(
                    "HTTP %s (%d ms) on %s (attempt %d/%d): %s",
                    exc.code,
                    elapsed_ms,
                    url,
                    attempt,
                    MAX_RETRIES,
                    exc.reason,
                )
                if exc.code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                    time.sleep(2 * attempt)
                    continue
                break  # Try next base URL
            except urllib.error.URLError as exc:
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                logger.warning(
                    "Network error (%d ms) on %s (attempt %d/%d): %s",
                    elapsed_ms,
                    url,
                    attempt,
                    MAX_RETRIES,
                    exc.reason,
                )
                if attempt < MAX_RETRIES:
                    time.sleep(2 * attempt)
                    continue
                break

    return None


def haversine_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Great-circle distance in kilometers between two lon/lat points."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def extract_outer_rings(geometry: dict) -> list[list[list[float]]]:
    """Return list of exterior coordinate rings for Polygon or MultiPolygon."""
    gtype = geometry.get("type")
    coords = geometry.get("coordinates", [])
    if gtype == "Polygon" and coords:
        return [coords[0]]
    if gtype == "MultiPolygon" and coords:
        return [poly[0] for poly in coords if poly]
    return []


def approx_area_km2(rings: list[list[list[float]]]) -> float:
    """Approximate polygon area in km^2 using equirectangular projection."""
    total_km2 = 0.0
    for ring in rings:
        if len(ring) < 3:
            continue
        mean_lat = sum(pt[1] for pt in ring) / len(ring)
        km_per_deg_lat = 111.32
        km_per_deg_lon = 111.32 * math.cos(math.radians(mean_lat))
        area = 0.0
        for i in range(len(ring) - 1):
            x1, y1 = ring[i][0] * km_per_deg_lon, ring[i][1] * km_per_deg_lat
            x2, y2 = ring[i + 1][0] * km_per_deg_lon, ring[i + 1][1] * km_per_deg_lat
            area += (x1 * y2) - (x2 * y1)
        total_km2 += abs(area) * 0.5
    return total_km2


def compute_spatial_metadata(geometry: dict, gauge_lon: float, gauge_lat: float) -> dict:
    """Compute bbox, vertex count, area, and Lower/Middle/Upper distance bands."""
    rings = extract_outer_rings(geometry)
    all_pts = [pt for ring in rings for pt in ring]

    lons = [pt[0] for pt in all_pts]
    lats = [pt[1] for pt in all_pts]
    bbox = [round(min(lons), 5), round(min(lats), 5), round(max(lons), 5), round(max(lats), 5)]

    # Distance from gauge outlet to boundary vertices -> rough thirds for sub-zoning
    dists = sorted(haversine_km(gauge_lon, gauge_lat, pt[0], pt[1]) for pt in all_pts)
    max_dist_km = dists[-1] if dists else 0.0
    area_km2 = approx_area_km2(rings)

    return {
        "bbox": bbox,
        "vertex_count": len(all_pts),
        "area_km2": round(area_km2, 1),
        "area_sq_mi": round(area_km2 * 0.386102, 1),
        "max_dist_from_gauge_km": round(max_dist_km, 2),
        # Lower: <= 1/3 max dist | Middle: 1/3..2/3 | Upper: > 2/3
        "subzone_cutoffs_km": [round(max_dist_km / 3.0, 2), round((2.0 * max_dist_km) / 3.0, 2)],
    }


# --- Main --------------------------------------------------------------------

def main() -> None:
    logger, archive_log, latest_log = setup_logger()
    run_start = time.monotonic()

    logger.info("=== START basins.py ===")
    logger.info("Python: %s | OS: %s %s", sys.version.split()[0], platform.system(), platform.release())
    logger.info("Repo root:   %s", REPO_ROOT)
    logger.info("Output path: %s", OUTPUT_PATH)
    logger.info("Archive log: %s", archive_log)

    stats = {"api_calls": 0, "basins_ok": 0, "basins_failed": 0}
    features: list[dict] = []

    for idx, basin in enumerate(BASINS, start=1):
        site_id = basin["site_id"]
        logger.info("[%d/%d] Fetching NLDI metadata & basin polygon for %s (%s)...", idx, len(BASINS), basin["name"], site_id)

        # 1. Gauge location (outlet coordinates)
        site_payload = fetch_nldi_json(site_id, logger, stats)
        gauge_lon, gauge_lat = None, None
        if site_payload and site_payload.get("features"):
            geom = site_payload["features"][0].get("geometry", {})
            coords = geom.get("coordinates")
            if isinstance(coords, list) and len(coords) >= 2:
                gauge_lon, gauge_lat = round(float(coords[0]), 5), round(float(coords[1]), 5)
                logger.info("  Gauge outlet: lon=%.5f, lat=%.5f", gauge_lon, gauge_lat)
            else:
                logger.warning("  Unexpected gauge geometry for %s: %s", site_id, geom)
        else:
            logger.error("  Failed to retrieve gauge coordinates for %s", site_id)

        time.sleep(REQUEST_PAUSE_SEC)

        # 2. Upstream drainage basin polygon
        basin_payload = fetch_nldi_json(f"{site_id}/basin", logger, stats)
        if not basin_payload or not basin_payload.get("features"):
            stats["basins_failed"] += 1
            logger.error("  Failed to retrieve basin polygon for %s", site_id)
            continue

        basin_geom = basin_payload["features"][0].get("geometry")
        if not basin_geom:
            stats["basins_failed"] += 1
            logger.error("  Empty basin geometry for %s", site_id)
            continue

        if gauge_lon is None or gauge_lat is None:
            # Fallback to southern/western bbox corner only if gauge point failed
            rings = extract_outer_rings(basin_geom)
            first_pt = rings[0][0]
            gauge_lon, gauge_lat = round(first_pt[0], 5), round(first_pt[1], 5)
            logger.warning("  Using fallback reference point for %s: %.5f, %.5f", site_id, gauge_lon, gauge_lat)

        meta = compute_spatial_metadata(basin_geom, gauge_lon, gauge_lat)

        features.append({
            "type": "Feature",
            "properties": {
                "site_id": site_id,
                "name": basin["name"],
                "short_name": basin["short_name"],
                "gauge_lon": gauge_lon,
                "gauge_lat": gauge_lat,
                **meta,
            },
            "geometry": basin_geom,
        })

        stats["basins_ok"] += 1
        logger.info(
            "  Polygon OK | type=%s | vertices=%d | area=%.1f sq mi (%.1f km^2) | max_dist=%.1f km | bbox=%s",
            basin_geom.get("type"),
            meta["vertex_count"],
            meta["area_sq_mi"],
            meta["area_km2"],
            meta["max_dist_from_gauge_km"],
            meta["bbox"],
        )

        time.sleep(REQUEST_PAUSE_SEC)

    geojson = {
        "type": "FeatureCollection",
        "metadata": {
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "USGS NLDI (Network Linked Data Index)",
            "basin_count": len(features),
        },
        "features": features,
    }

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT_PATH.open("w", encoding="utf-8") as f:
        json.dump(geojson, f)

    file_kb = round(OUTPUT_PATH.stat().st_size / 1024.0, 1)
    elapsed_sec = round(time.monotonic() - run_start, 2)

    logger.info("=== SUMMARY ===")
    logger.info("Elapsed time:     %.2fs", elapsed_sec)
    logger.info("Basins succeeded: %d / %d", stats["basins_ok"], len(BASINS))
    logger.info("Basins failed:    %d", stats["basins_failed"])
    logger.info("Total API calls:  %d", stats["api_calls"])
    logger.info("Output file size: %.1f KB -> %s", file_kb, OUTPUT_PATH)
    logger.info("Latest log saved: %s", latest_log)
    logger.info("=== END basins.py ===")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logging.getLogger("basins").error("Unhandled exception:\n%s", traceback.format_exc())
        raise
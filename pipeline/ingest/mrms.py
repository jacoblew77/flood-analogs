"""
Ingests NOAA MRMS RadarOnly QPE from AWS S3 (s3://noaa-mrms-pds) for each
USGS flood event in docs/data/usgs_events.json, clips pixels to exact drainage
polygons (and Lower/Middle/Upper distance zones) from docs/data/basins.geojson,
and populates each event's qpe_features.mrms slot (leaving kfsx_l3 intact for
future KFSX dual-pol integration).

Outputs a structured diagnostic log to:
  - logs/mrms_<UTC_TIMESTAMP>.log
  - logs/latest_run.log
"""

from __future__ import annotations

import gzip
import json
import logging
import math
import platform
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import rasterio
from rasterio.features import geometry_mask
from rasterio.io import MemoryFile
from rasterio.transform import xy as transform_xy
from rasterio.windows import from_bounds
import s3fs
from shapely.geometry import mapping, shape
from shapely.ops import transform as shapely_transform

# --- Configuration -----------------------------------------------------------

# Start with 5 events to verify speed & output (~30-60s).
# Once verified in logs/latest_run.log, change to None to process all 61 events.
MAX_EVENTS: int | None = None

# Storm rainfall lookback bounds (captures both fast monsoon & multi-day storms)
MIN_LOOKBACK_HRS = 24
MAX_LOOKBACK_HRS = 72
PRE_BASE_BUFFER_HRS = 12
ANTECEDENT_DAYS = 7

# MRMS AWS S3 products (RadarOnly keeps live vs. archive sensor bias consistent)
S3_BUCKET = "noaa-mrms-pds"
HOURLY_PRODUCT = "RadarOnly_QPE_01H_00.00"
DAILY_PRODUCT = "RadarOnly_QPE_24H_00.00"

# Tight Northern AZ bounding box (lon_min, lat_min, lon_max, lat_max) covering all 3 basins
AZ_BBOX_180 = (-112.4, 33.6, -110.1, 35.5)

MM_TO_IN = 1.0 / 25.4


# --- Workspace & Logging Setup -----------------------------------------------

def resolve_repo_root() -> Path:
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
BASINS_PATH = REPO_ROOT / "docs" / "data" / "basins.geojson"
DATA_RAW_DIR = REPO_ROOT / "data_raw"
TMP_GRIB_PATH = DATA_RAW_DIR / "_mrms_tmp.grib2"
LOGS_DIR = REPO_ROOT / "logs"


def setup_logger() -> tuple[logging.Logger, Path, Path]:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    run_stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%SZ")
    archive_log = LOGS_DIR / f"mrms_{run_stamp}.log"
    latest_log = LOGS_DIR / "latest_run.log"

    logger = logging.getLogger("mrms")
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


# --- Date & Geometry Helpers -------------------------------------------------

def parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


def fmt_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ceil_hour(dt: datetime) -> datetime:
    if dt.minute == 0 and dt.second == 0 and dt.microsecond == 0:
        return dt
    return (dt + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)


def floor_hour(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


def haversine_km_vec(lon0: float, lat0: float, lons: np.ndarray, lats: np.ndarray) -> np.ndarray:
    """Vectorized great-circle distance (km) from gauge outlet to pixel centers."""
    r = 6371.0
    p0 = math.radians(lat0)
    l0 = math.radians(lon0)
    p = np.radians(lats)
    l = np.radians(lons)
    dp = p - p0
    dl = l - l0
    a = np.sin(dp / 2.0) ** 2 + math.cos(p0) * np.cos(p) * np.sin(dl / 2.0) ** 2
    return 2.0 * r * np.arcsin(np.sqrt(np.clip(a, 0.0, 1.0)))


def shift_geom_to_360(geojson_geom: dict) -> dict:
    """Shift a -180..180 GeoJSON geometry to 0..360 longitude for MRMS CONUS grids."""
    geom = shape(geojson_geom)
    shifted = shapely_transform(lambda x, y, z=None: (x + 360.0 if x < 0 else x, y), geom)
    return mapping(shifted)


# --- S3 & GRIB2 Reader -------------------------------------------------------

class MrmsReader:
    """Fetches and crops MRMS GRIB2.gz files to the Northern AZ window."""

    def __init__(self, logger: logging.Logger):
        self.logger = logger
        self.fs = s3fs.S3FileSystem(anon=True)
        self._dir_cache: dict[tuple[str, str], list[str]] = {}
        self._grid_cache: dict[str, np.ndarray] = {}
        self.az_transform = None
        self.az_shape = None
        self.uses_360 = None
        self.s3_reads = 0
        self.s3_misses = 0
        self.cache_hits = 0

    def _list_day(self, product: str, yyyymmdd: str) -> list[str]:
        key = (product, yyyymmdd)
        if key in self._dir_cache:
            return self._dir_cache[key]
        prefix = f"{S3_BUCKET}/CONUS/{product}/{yyyymmdd}"
        try:
            files = sorted(self.fs.ls(prefix))
        except FileNotFoundError:
            files = []
        except Exception as exc:
            self.logger.warning("S3 ls failed for %s: %s", prefix, exc)
            files = []
        self._dir_cache[key] = files
        return files

    def find_key_near(self, product: str, target_dt: datetime, tol_mins: int = 4) -> str | None:
        """Find the MRMS file closest to target_dt (preferring exact HH0000)."""
        yyyymmdd = target_dt.strftime("%Y%m%d")
        files = self._list_day(product, yyyymmdd)
        if not files:
            return None

        exact_tag = target_dt.strftime("%Y%m%d-%H%M%S")
        for f in files:
            if exact_tag in f and f.endswith(".grib2.gz"):
                return f

        # Fallback: nearest file within +/- tol_mins
        best_file = None
        best_delta = timedelta(minutes=tol_mins + 1)
        for f in files:
            if not f.endswith(".grib2.gz"):
                continue
            name = f.rsplit("/", 1)[-1]
            # Format: MRMS_<product>_YYYYMMDD-HHMMSS.grib2.gz
            stamp = name.rsplit("_", 1)[-1].replace(".grib2.gz", "")
            try:
                f_dt = datetime.strptime(stamp, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            delta = abs(f_dt - target_dt)
            if delta <= timedelta(minutes=tol_mins) and delta < best_delta:
                best_delta = delta
                best_file = f
        return best_file

    def _open_and_crop(self, grib_bytes: bytes) -> np.ndarray:
        """Read only the Northern AZ window from decompressed GRIB2 bytes."""
        try:
            with MemoryFile(grib_bytes) as mem:
                with mem.open() as src:
                    return self._read_az_window(src)
        except Exception:
            # Windows GDAL GRIB fallback via local temp file
            DATA_RAW_DIR.mkdir(parents=True, exist_ok=True)
            TMP_GRIB_PATH.write_bytes(grib_bytes)
            with rasterio.open(TMP_GRIB_PATH) as src:
                return self._read_az_window(src)

    def _read_az_window(self, src: rasterio.DatasetReader) -> np.ndarray:
        uses_360 = src.bounds.right > 180.0
        minx, miny, maxx, maxy = AZ_BBOX_180
        if uses_360:
            minx, maxx = minx + 360.0, maxx + 360.0

        win = from_bounds(minx, miny, maxx, maxy, transform=src.transform)
        win = win.round_offsets().round_lengths()
        arr = src.read(1, window=win).astype(np.float32)

        if self.az_transform is None:
            self.uses_360 = uses_360
            self.az_transform = src.window_transform(win)
            self.az_shape = arr.shape
            self.logger.info(
                "MRMS grid initialized | uses_360=%s | az_shape=%s | bounds=%s",
                uses_360,
                self.az_shape,
                tuple(round(v, 3) for v in src.bounds),
            )

        # Clean MRMS nodata (-3.0 / -999.0 / NaN) and convert mm -> inches
        nodata = src.nodata
        if nodata is not None and not np.isnan(nodata):
            arr[arr == nodata] = np.nan
        arr[arr < 0.0] = np.nan
        return arr * MM_TO_IN

    def read_az_inches(self, product: str, target_dt: datetime) -> np.ndarray | None:
        s3_key = self.find_key_near(product, target_dt)
        if not s3_key:
            self.s3_misses += 1
            return None

        if s3_key in self._grid_cache:
            self.cache_hits += 1
            return self._grid_cache[s3_key]

        try:
            with self.fs.open(s3_key, "rb") as f:
                gz_bytes = f.read()
            grib_bytes = gzip.decompress(gz_bytes)
            arr_in = self._open_and_crop(grib_bytes)
            self.s3_reads += 1

            # Keep cache modest (~300 cropped grids ~= 30 MB RAM)
            if len(self._grid_cache) > 300:
                self._grid_cache.clear()
            self._grid_cache[s3_key] = arr_in
            return arr_in
        except Exception as exc:
            self.s3_misses += 1
            self.logger.warning("Failed reading %s: %s", s3_key, exc)
            return None


# --- Basin Masks & Feature Extraction ----------------------------------------

def build_basin_masks(
    basins_geojson: dict,
    az_shape: tuple[int, int],
    az_transform,
    uses_360: bool,
    logger: logging.Logger,
) -> dict[str, dict]:
    """Precompute boolean masks for full basin + Lower/Middle/Upper distance zones."""
    masks: dict[str, dict] = {}

    for feat in basins_geojson.get("features", []):
        props = feat["properties"]
        short_name = props["short_name"]
        geom = shift_geom_to_360(feat["geometry"]) if uses_360 else feat["geometry"]

        full_mask = geometry_mask(
            [geom],
            out_shape=az_shape,
            transform=az_transform,
            invert=True,
        )
        rows, cols = np.where(full_mask)
        if len(rows) == 0:
            logger.error("Basin mask for %s has 0 pixels! Check bbox/projection.", short_name)
            continue

        xs, ys = transform_xy(az_transform, rows, cols, offset="center")
        lons = np.array(xs, dtype=np.float64)
        lats = np.array(ys, dtype=np.float64)
        if uses_360:
            lons = np.where(lons > 180.0, lons - 360.0, lons)

        dists = haversine_km_vec(props["gauge_lon"], props["gauge_lat"], lons, lats)
        c1, c2 = props["subzone_cutoffs_km"]

        lower_mask = np.zeros(az_shape, dtype=bool)
        middle_mask = np.zeros(az_shape, dtype=bool)
        upper_mask = np.zeros(az_shape, dtype=bool)

        lower_mask[rows[dists <= c1], cols[dists <= c1]] = True
        middle_mask[rows[(dists > c1) & (dists <= c2)], cols[(dists > c1) & (dists <= c2)]] = True
        upper_mask[rows[dists > c2], cols[dists > c2]] = True

        masks[short_name] = {
            "full": full_mask,
            "lower": lower_mask,
            "middle": middle_mask,
            "upper": upper_mask,
            "pixel_count": int(full_mask.sum()),
        }
        logger.info(
            "Mask ready: %-14s | total=%d px (lower=%d, mid=%d, upper=%d)",
            short_name,
            int(full_mask.sum()),
            int(lower_mask.sum()),
            int(middle_mask.sum()),
            int(upper_mask.sum()),
        )

    return masks


def max_rolling_sum(values: list[float], window: int) -> float:
    if not values:
        return 0.0
    if len(values) <= window:
        return float(sum(values))
    best = 0.0
    curr = sum(values[:window])
    best = curr
    for i in range(window, len(values)):
        curr += values[i] - values[i - window]
        if curr > best:
            best = curr
    return float(best)


def safe_nanmean(arr: np.ndarray) -> float:
    valid = arr[~np.isnan(arr)]
    return float(np.mean(valid)) if valid.size else 0.0


def safe_nanmax(arr: np.ndarray) -> float:
    valid = arr[~np.isnan(arr)]
    return float(np.max(valid)) if valid.size else 0.0


def save_catalog(catalog: dict) -> None:
    catalog["last_mrms_ingest_at"] = fmt_iso(datetime.now(timezone.utc))
    with CATALOG_PATH.open("w", encoding="utf-8") as f:
        json.dump(catalog, f, indent=2)


# --- Main --------------------------------------------------------------------

def main() -> None:
    logger, archive_log, latest_log = setup_logger()
    run_start = time.monotonic()

    logger.info("=== START mrms.py ===")
    logger.info("Python: %s | OS: %s %s", sys.version.split()[0], platform.system(), platform.release())
    logger.info("Repo root:    %s", REPO_ROOT)
    logger.info("Catalog path: %s", CATALOG_PATH)
    logger.info("Basins path:  %s", BASINS_PATH)
    logger.info("MAX_EVENTS:   %s", MAX_EVENTS if MAX_EVENTS is not None else "ALL")
    logger.info("Archive log:  %s", archive_log)

    if not CATALOG_PATH.exists():
        logger.error("Missing %s — run pipeline/ingest/usgs.py first.", CATALOG_PATH)
        return
    if not BASINS_PATH.exists():
        logger.error("Missing %s — run pipeline/ingest/basins.py first.", BASINS_PATH)
        return

    with CATALOG_PATH.open("r", encoding="utf-8") as f:
        catalog = json.load(f)
    with BASINS_PATH.open("r", encoding="utf-8") as f:
        basins_geojson = json.load(f)

    events = catalog.get("events", [])
    pending = [e for e in events if not (e.get("qpe_features") or {}).get("mrms")]
    if MAX_EVENTS is not None:
        pending = pending[:MAX_EVENTS]

    logger.info("Total events: %d | Pending MRMS in this run: %d", len(events), len(pending))
    if not pending:
        logger.info("All events already have qpe_features.mrms populated. Nothing to do.")
        return

    reader = MrmsReader(logger)
    basin_masks: dict[str, dict] | None = None

    updated = 0
    failed = 0

    for idx, ev in enumerate(pending, start=1):
        event_id = ev["event_id"]
        short_name = ev["short_name"]
        base_dt = parse_iso(ev["base_time"])
        peak_dt = parse_iso(ev["peak_time"])

        # Build hourly storm window covering base_time - 12h through peak_time (24h..72h)
        win_end = ceil_hour(peak_dt)
        desired_start = floor_hour(base_dt - timedelta(hours=PRE_BASE_BUFFER_HRS))
        total_hrs = int((win_end - desired_start).total_seconds() // 3600)
        total_hrs = max(MIN_LOOKBACK_HRS, min(MAX_LOOKBACK_HRS, total_hrs))
        win_start = win_end - timedelta(hours=total_hrs)

        hours = [win_start + timedelta(hours=h) for h in range(1, total_hrs + 1)]
        logger.info(
            "[%d/%d] %s | %s | window %s -> %s (%d hrs)",
            idx,
            len(pending),
            event_id,
            short_name,
            fmt_iso(win_start),
            fmt_iso(win_end),
            len(hours),
        )

        # Fetch hourly MRMS grids
        hourly_grids: list[tuple[datetime, np.ndarray]] = []
        for h_dt in hours:
            arr = reader.read_az_inches(HOURLY_PRODUCT, h_dt)
            if arr is not None:
                hourly_grids.append((h_dt, arr))

        if not hourly_grids:
            failed += 1
            logger.warning("  No MRMS hourly files found for %s — skipping.", event_id)
            continue

        # Build exact basin masks once the first MRMS grid reveals grid transform & 0..360 convention
        if basin_masks is None:
            basin_masks = build_basin_masks(
                basins_geojson,
                reader.az_shape,
                reader.az_transform,
                reader.uses_360,
                logger,
            )

        bmask = basin_masks.get(short_name)
        if not bmask:
            failed += 1
            logger.error("  No polygon mask found for basin '%s' — skipping.", short_name)
            continue

        full_m = bmask["full"]

        # Accumulate storm total grid & compute hourly basin stats
        storm_sum_grid = np.zeros(reader.az_shape, dtype=np.float64)
        valid_counts = np.zeros(reader.az_shape, dtype=np.int32)
        hourly_means: list[float] = []
        hourly_maxes: list[float] = []
        hourly_series: list[list] = []

        for h_dt, arr in hourly_grids:
            basin_vals = arr[full_m]
            h_mean = safe_nanmean(basin_vals)
            h_max = safe_nanmax(basin_vals)
            hourly_means.append(h_mean)
            hourly_maxes.append(h_max)
            hourly_series.append([fmt_iso(h_dt), round(h_mean, 3), round(h_max, 3)])

            ok = ~np.isnan(arr)
            storm_sum_grid[ok] += arr[ok]
            valid_counts[ok] += 1

        storm_sum_grid[valid_counts == 0] = np.nan

        basin_mean_in = safe_nanmean(storm_sum_grid[full_m])
        basin_max_in = safe_nanmax(storm_sum_grid[full_m])
        subzones_in = {
            "lower": round(safe_nanmean(storm_sum_grid[bmask["lower"]]), 3),
            "middle": round(safe_nanmean(storm_sum_grid[bmask["middle"]]), 3),
            "upper": round(safe_nanmean(storm_sum_grid[bmask["upper"]]), 3),
        }

        # 7-day antecedent rainfall using 24H product prior to win_start
        ant_total = 0.0
        ant_days_found = 0
        for d in range(ANTECEDENT_DAYS):
            day_dt = win_start - timedelta(days=d)
            d_arr = reader.read_az_inches(DAILY_PRODUCT, day_dt)
            if d_arr is not None:
                ant_total += safe_nanmean(d_arr[full_m])
                ant_days_found += 1

        mrms_features = {
            "product": HOURLY_PRODUCT,
            "window_start": fmt_iso(win_start),
            "window_end": fmt_iso(win_end),
            "hours_expected": len(hours),
            "hours_found": len(hourly_grids),
            "pixel_count": bmask["pixel_count"],
            "basin_mean_in": round(basin_mean_in, 3),
            "basin_max_in": round(basin_max_in, 3),
            "peak_1hr_in": round(max(hourly_means), 3),
            "peak_1hr_max_pixel_in": round(max(hourly_maxes), 3),
            "peak_3hr_in": round(max_rolling_sum(hourly_means, 3), 3),
            "peak_6hr_in": round(max_rolling_sum(hourly_means, 6), 3),
            "peak_24hr_in": round(max_rolling_sum(hourly_means, 24), 3),
            "subzones_in": subzones_in,
            "antecedent_7d_in": round(ant_total, 3),
            "antecedent_days_found": ant_days_found,
            "hourly_series": hourly_series,
        }

        ev.setdefault("qpe_features", {"mrms": None, "kfsx_l3": None})
        ev["qpe_features"]["mrms"] = mrms_features
        save_catalog(catalog)
        updated += 1

        logger.info(
            "  OK | mean=%.2f\" max=%.2f\" | 1h=%.2f\" 3h=%.2f\" 6h=%.2f\" | zones(L/M/U)=%.2f/%.2f/%.2f\" | 7d_ant=%.2f\" (%d/%d hrs)",
            mrms_features["basin_mean_in"],
            mrms_features["basin_max_in"],
            mrms_features["peak_1hr_in"],
            mrms_features["peak_3hr_in"],
            mrms_features["peak_6hr_in"],
            subzones_in["lower"],
            subzones_in["middle"],
            subzones_in["upper"],
            mrms_features["antecedent_7d_in"],
            len(hourly_grids),
            len(hours),
        )

    # Clean up temp file if fallback was used
    if TMP_GRIB_PATH.exists():
        try:
            TMP_GRIB_PATH.unlink()
        except OSError:
            pass

    remaining = sum(1 for e in events if not (e.get("qpe_features") or {}).get("mrms"))
    elapsed = round(time.monotonic() - run_start, 2)

    logger.info("=== SUMMARY ===")
    logger.info("Elapsed time:      %.2fs", elapsed)
    logger.info("Events updated:    %d / %d", updated, len(pending))
    logger.info("Events failed:     %d", failed)
    logger.info("Remaining pending: %d", remaining)
    logger.info("S3 reads: %d | Cache hits: %d | Misses: %d", reader.s3_reads, reader.cache_hits, reader.s3_misses)
    logger.info("Latest log saved:  %s", latest_log)
    logger.info("=== END mrms.py ===")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        logging.getLogger("mrms").error("Unhandled exception:\n%s", traceback.format_exc())
        raise
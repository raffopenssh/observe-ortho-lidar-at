"""Windowed reading of remote BEV ALS rasters via /vsicurl/.

Reads only the pixels needed for a given geometry, avoiding downloading
entire 12 GB tiles.  Supports reading from multiple tiles when a geometry
spans tile boundaries.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Optional

import numpy as np
import rasterio
from rasterio.mask import mask as rio_mask
from rasterio.windows import from_bounds, Window
from rasterio.transform import from_bounds as transform_from_bounds
from shapely.geometry import box, mapping
import shapely

import hashlib
from pathlib import Path

import tile_index as ti

log = logging.getLogger(__name__)

# === SECTION: Disk cache + BEV windowed reads ===
# Avoids repeated HTTP range requests to BEV for the same (layer, tile, window).
# Especially useful for the processor where retries/restarts would re-fetch everything.

BEV_CACHE_DIR = Path("data/austria_processor/bev_tile_cache")
BEV_CACHE_DIR.mkdir(parents=True, exist_ok=True)


def _cache_key(layer: str, tile: tuple, min_e: float, min_n: float,
               max_e: float, max_n: float, dataset: str) -> str:
    """Deterministic cache key for a windowed tile read."""
    raw = f"{layer}|N{tile[0]}E{tile[1]}|{dataset}|{min_e:.0f},{min_n:.0f},{max_e:.0f},{max_n:.0f}"
    return hashlib.md5(raw.encode()).hexdigest()


def snap_bbox(min_e: float, min_n: float, max_e: float, max_n: float) -> tuple[float, float, float, float]:
    """Snap an EPSG:3035 bbox outwards to the integer-metre BEV grid."""
    return (float(np.floor(min_e)), float(np.floor(min_n)),
            float(np.ceil(max_e)), float(np.ceil(max_n)))


def reanchor_transform(tf) -> tuple["rasterio.transform.Affine", bool]:
    """Snap a 1 m EPSG:3035 transform onto the integer-metre BEV grid.

    Pre-2.2 windows (and tile checkpoints / v1 GPKGs written by them) carry a
    *fractional* origin while their pixel DATA sit on the integer grid
    (rasterio floors the window offset — see ``read_window_bbox``).  The
    correct re-anchor is therefore ``floor(c)`` / ``ceil(f)`` — the pixel
    row/col the floored window actually started at.  Returns
    ``(transform, changed)``; non-1 m grids are returned untouched.
    """
    if abs(abs(tf.a) - 1.0) > 0.01 or abs(abs(tf.e) - 1.0) > 0.01:
        return tf, False
    if abs(tf.c - round(tf.c)) < 1e-6 and abs(tf.f - round(tf.f)) < 1e-6 \
            and abs(tf.a - 1.0) < 1e-9 and abs(tf.e + 1.0) < 1e-9:
        return tf, False
    return rasterio.transform.Affine(1.0, 0.0, float(np.floor(tf.c + 1e-6)),
                                     0.0, -1.0, float(np.ceil(tf.f - 1e-6))), True


def full_grid_from_bounds(bounds_list) -> tuple[float, float, float, float, int, int,
                                                 "rasterio.transform.Affine"]:
    """Union of tile ``bounds_3035`` → integer-metre full-KG grid.

    Returns ``(left, bottom, right, top, width, height, transform)`` with the
    origin snapped outwards to whole metres and an exact 1 m pixel, so the
    stitched rasters — and every apex / ``tree_id`` derived from them — sit on
    the BEV grid even when some tiles arrived with a fractional origin.
    """
    left = min(b[0] for b in bounds_list)
    bottom = min(b[1] for b in bounds_list)
    right = max(b[2] for b in bounds_list)
    top = max(b[3] for b in bounds_list)
    left, bottom, right, top = snap_bbox(left + 1e-6, bottom + 1e-6, right - 1e-6, top - 1e-6)
    w = int(round(right - left))
    h = int(round(top - bottom))
    tf = rasterio.transform.from_origin(left, top, 1.0, 1.0)
    return left, bottom, right, top, w, h, tf


GRID_ANCHOR = {
    "crs": "EPSG:3035", "res_m": 1.0, "origin": "integer metre (BEV ALS grid)",
    "apex_anchor": "pixel_center",
    "tree_id": "t_<E_dm>_<N_dm> of the source-pixel centre (E, N in decimetres, always ending in 5)",
}


def _cache_path(key: str) -> Path:
    return BEV_CACHE_DIR / f"{key}.npz"


# Self-bounding: the processor's disk-pressure LRU never runs on the primary, where
# the weekly grid25 / ne_pos_fix verify scans added 4 GB in two days (2026-11-21).
BEV_CACHE_MAX_BYTES = int(float(os.environ.get("BEV_CACHE_MAX_GB", "2")) * 1e9)
_BEV_PRUNE_EVERY = 400
_bev_writes = 0


def prune_bev_cache(max_bytes: int | None = None) -> tuple[int, int]:
    """Oldest-first (mtime) delete down to 80 % of the cap → (files, bytes) removed."""
    cap = BEV_CACHE_MAX_BYTES if max_bytes is None else max_bytes
    files = []; total = 0
    try:
        for e in os.scandir(BEV_CACHE_DIR):
            try:
                st = e.stat()
            except OSError:
                continue
            if e.name.endswith(".tmp.npz") and st.st_mtime > time.time() - 3600:
                continue
            files.append((st.st_mtime, st.st_size, e.path)); total += st.st_size
    except OSError:
        return 0, 0
    if total <= cap:
        return 0, 0
    files.sort(); n = 0; freed = 0
    for _, sz, path in files:
        if total - freed <= cap * 0.8:
            break
        try:
            os.unlink(path); n += 1; freed += sz
        except OSError:
            pass
    log.info("bev_tile_cache: pruned %d files, %.0f MB (cap %.1f GB)", n, freed / 1e6, cap / 1e9)
    return n, freed


def _bev_cache_wrote() -> None:
    global _bev_writes
    _bev_writes += 1
    if _bev_writes % _BEV_PRUNE_EVERY == 0:
        try:
            prune_bev_cache()
        except Exception as e:  # noqa: BLE001
            log.debug("bev_tile_cache prune: %s", e)

# GDAL env settings for efficient remote reads
GDAL_ENV = {
    "GDAL_HTTP_MERGE_CONSECUTIVE_RANGES": "YES",
    "GDAL_HTTP_MULTIPLEX": "YES",
    "GDAL_HTTP_VERSION": "2",
    # 2026-05-28: bumped from 30/10 → 60/30. Post-mortem showed BEV's
    # response under contention was hitting the 10s connect ceiling
    # while the server eventually returned 206 — we were declaring
    # timeout before it had a chance to answer. Wider ceiling raises
    # success rate; the bev_retry layer above still caps total wall.
    "GDAL_HTTP_TIMEOUT": "60",
    "GDAL_HTTP_CONNECTTIMEOUT": "30",
    "GDAL_HTTP_MAX_RETRY": "3",        # don't let GDAL retry forever internally
    "GDAL_HTTP_RETRY_DELAY": "2",       # 2s between GDAL-level retries
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif,.tiff",
    "VSI_CACHE": "TRUE",
    "VSI_CACHE_SIZE": str(128 * 1024 * 1024),  # 128 MB cache
    "GDAL_CACHEMAX": "512",
}


def _apply_gdal_env():
    for k, v in GDAL_ENV.items():
        os.environ.setdefault(k, v)

_apply_gdal_env()


def read_window_bbox(
    layer: str,
    min_e: float, min_n: float, max_e: float, max_n: float,
    dataset: str = ti.DEFAULT_DATASET,
    pad: float = 5.0,
) -> tuple[np.ndarray, rasterio.transform.Affine, rasterio.crs.CRS]:
    """Read raster data for a bbox in EPSG:3035.

    Returns (data_2d, transform, crs).  Data is float32, nodata replaced with NaN.
    If bbox spans multiple tiles, they are mosaicked.

    **Grid anchor (2026-09-20).** The bbox is snapped outwards to whole
    metres so the returned grid is the BEV ALS grid itself (integer-metre
    origin, pixel centres at ``x.5``).  Before this, rasterio floored the
    fractional window offset but the returned transform kept the fractional
    origin, so every pixel — and every location-derived ``tree_id`` — was
    shifted by ``frac(min_e)`` / ``ceil(max_n) - max_n`` depending on the
    caller's AOI (FEEDBACK-5 §1).  Snapping makes product and live grids
    identical and the disk-cache key (rounded to metres) exact.
    """
    min_e, min_n, max_e, max_n = snap_bbox(min_e - pad, min_n - pad, max_e + pad, max_n + pad)

    tiles = ti.find_tiles_for_bbox(min_e, min_n, max_e, max_n)
    if not tiles:
        raise ValueError(f"No tiles cover bbox E[{min_e},{max_e}] N[{min_n},{max_n}]")

    if len(tiles) == 1:
        return _read_single_tile(layer, tiles[0], min_e, min_n, max_e, max_n, dataset)
    else:
        return _read_multi_tile(layer, tiles, min_e, min_n, max_e, max_n, dataset)


def _read_single_tile(
    layer: str, tile: tuple[int, int],
    min_e: float, min_n: float, max_e: float, max_n: float,
    dataset: str,
) -> tuple[np.ndarray, rasterio.transform.Affine, rasterio.crs.CRS]:
    # --- Check disk cache first ---
    ck = _cache_key(layer, tile, min_e, min_n, max_e, max_n, dataset)
    cp = _cache_path(ck)
    if cp.exists():
        try:
            cached = np.load(str(cp), allow_pickle=False)
            tf_arr = cached["transform"]
            tf = rasterio.transform.Affine(*tf_arr[:6])
            log.info("%s N%dE%d window [%.0f,%.0f]-[%.0f,%.0f] → cache hit",
                     layer, tile[0], tile[1], min_e, min_n, max_e, max_n)
            return cached["data"], tf, rasterio.crs.CRS.from_epsg(3035)
        except Exception as e:
            log.warning("Corrupt BEV cache %s: %s", cp.name, e)
            cp.unlink(missing_ok=True)

    from bev_retry import open_with_retry
    url = ti.get_tile_url(layer, tile[0], tile[1], dataset)
    label = f"{layer} N{tile[0]}E{tile[1]}"
    log.info(f"Reading {label} window [{min_e:.0f},{min_n:.0f}]-[{max_e:.0f},{max_n:.0f}]")

    with open_with_retry(url, caller=label) as ds:
        window = from_bounds(min_e, min_n, max_e, max_n, ds.transform)
        # Clamp window to dataset bounds
        window = window.intersection(Window(0, 0, ds.width, ds.height))
        data = ds.read(1, window=window).astype(np.float32)
        transform = ds.window_transform(window)
        nodata = ds.nodata
        if nodata is not None:
            data[data == nodata] = np.nan

        # --- Save to disk cache (atomic: write to tmp + rename) ---
        # Direct np.savez_compressed to the final path is not atomic — a
        # SIGKILL/OOM/restart mid-write leaves a truncated .npz that
        # surfaces later as "Corrupt BEV cache: No data left in file".
        try:
            tf_arr = np.array([transform.a, transform.b, transform.c,
                               transform.d, transform.e, transform.f])
            import os as _os, tempfile as _tf
            fd, tmp_path = _tf.mkstemp(
                prefix=cp.stem + ".", suffix=".tmp.npz", dir=str(cp.parent))
            _os.close(fd)
            try:
                np.savez_compressed(tmp_path, data=data, transform=tf_arr)
                _os.replace(tmp_path, str(cp))
                _bev_cache_wrote()
            finally:
                if _os.path.exists(tmp_path):
                    try: _os.unlink(tmp_path)
                    except Exception: pass
        except Exception as e:
            log.warning("Failed to cache %s: %s", label, e)

        return data, transform, ds.crs


def _read_multi_tile(
    layer: str, tiles: list[tuple[int, int]],
    min_e: float, min_n: float, max_e: float, max_n: float,
    dataset: str,
) -> tuple[np.ndarray, rasterio.transform.Affine, rasterio.crs.CRS]:
    """Mosaic multiple tiles into one array for the given bbox."""
    width = int(np.ceil(max_e - min_e))
    height = int(np.ceil(max_n - min_n))
    out = np.full((height, width), np.nan, dtype=np.float32)
    out_transform = rasterio.transform.from_origin(min_e, max_n, ti.TILE_RES, ti.TILE_RES)
    crs = None

    for tile in tiles:
        try:
            data, tf, tile_crs = _read_single_tile(
                layer, tile, min_e, min_n, max_e, max_n, dataset
            )
            crs = tile_crs
            # Calculate offset in output array
            # The tile data transform tells us where it sits
            col_off = int(round((tf.c - out_transform.c) / ti.TILE_RES))
            row_off = int(round((out_transform.f - tf.f) / ti.TILE_RES))
            h, w = data.shape
            # Clamp to output bounds
            src_row = max(0, -row_off)
            src_col = max(0, -col_off)
            dst_row = max(0, row_off)
            dst_col = max(0, col_off)
            copy_h = min(h - src_row, height - dst_row)
            copy_w = min(w - src_col, width - dst_col)
            if copy_h > 0 and copy_w > 0:
                patch = data[src_row:src_row+copy_h, src_col:src_col+copy_w]
                target = out[dst_row:dst_row+copy_h, dst_col:dst_col+copy_w]
                mask = ~np.isnan(patch)
                target[mask] = patch[mask]
        except Exception as e:
            log.warning(f"Failed to read tile N{tile[0]}E{tile[1]}: {e}")

    return out, out_transform, crs or rasterio.crs.CRS.from_epsg(3035)


def read_masked(
    layer: str,
    geom_3035: shapely.geometry.base.BaseGeometry,
    dataset: str = ti.DEFAULT_DATASET,
    pad: float = 5.0,
) -> tuple[np.ndarray, np.ndarray, rasterio.transform.Affine, rasterio.crs.CRS]:
    """Read raster data clipped to a geometry in EPSG:3035.

    Returns (data, mask, transform, crs) where mask is True for valid pixels
    inside the geometry.
    """
    bounds = geom_3035.bounds  # (minx, miny, maxx, maxy) = (min_e, min_n, max_e, max_n)
    data, transform, crs = read_window_bbox(
        layer, bounds[0], bounds[1], bounds[2], bounds[3], dataset, pad
    )

    # Create mask from geometry
    rows, cols = data.shape
    from rasterio.features import geometry_mask
    gmask = geometry_mask(
        [mapping(geom_3035)],
        out_shape=(rows, cols),
        transform=transform,
        invert=True,  # True = inside geometry
    )
    valid = gmask & ~np.isnan(data)
    return data, valid, transform, crs


# === SECTION: provenance + national clip (docs/qc-lessons.md → guards) ===
#
# OUTLINE_CLIP_M: when set (the KG processor sets it, the interactive tier and
# the read-time detectors do not), ``read_dtm_dsm`` blanks every pixel farther
# than this many metres outside the national outline (``austria_mask``).  BEV
# served elevation beyond the border during the 2026 run and withdrew it
# later — those pixels froze into products (``grid25_stale``).
OUTLINE_CLIP_M: float | None = None
RECORD_SOURCES = False          # processor: attach ``sources`` (BEV file identity) to every read
SOURCE_IDENTITY = True          # one HEAD per BEV file per process (memoised)
_SRC_ID: dict = {}
_SRC_LOCK = threading.Lock()


def clip_national(d: dict, buffer_m: float | None = None) -> int:
    """Blank (NaN / mask False) the pixels of a ``read_dtm_dsm``-shaped dict
    that lie farther than *buffer_m* outside Austria.  In place (arrays are
    replaced, never written through — sidecars are mmap'd read-only).  Returns
    the number of pixels that held data and lost it; 0 when the mask file is
    missing, the transform is unknown or the tile is inland.  Never raises."""
    try:
        buffer_m = OUTLINE_CLIP_M if buffer_m is None else buffer_m
        tf = d.get("transform")
        if buffer_m is None or tf is None or abs(tf.b) > 1e-9 or abs(tf.d) > 1e-9:
            return 0
        import austria_mask
        rows, cols = d["dtm"].shape[:2]
        keep = austria_mask.grid_mask(float(tf.c), float(tf.f), rows, cols, float(tf.a), float(buffer_m))
        if keep is None or keep.all():
            return 0
        out = ~keep
        had = out & np.isfinite(d["dtm"])
        for k in ("dtm", "dsm", "ndsm"):
            a = d.get(k)
            if a is not None and a.shape[:2] == out.shape:
                a = np.array(a, np.float32, copy=True)
                a[out] = np.nan
                d[k] = a
        m = d.get("mask")
        if m is not None and m.shape == out.shape:
            d["mask"] = np.asarray(m, bool) & keep
        n = int(had.sum())
        d["outline_clip_px"] = int(d.get("outline_clip_px") or 0) + n
        return n
    except Exception as e:  # noqa: BLE001 — a broken mask must never fail a read
        log.warning("clip_national failed (%s) — raster left as read", e)
        return 0


def source_identity(layer: str, tile: tuple, dataset: str = ti.DEFAULT_DATASET) -> dict:
    """``{layer, dataset, file, etag, last_modified, size}`` of the BEV file a
    window comes from.  One HEAD per file per process; a failed HEAD yields the
    file name only (and is retried after 10 min).  "Upstream changed" is then a
    metadata comparison instead of a re-read."""
    key = (layer, tile, dataset)
    now = time.time()
    hit = _SRC_ID.get(key)
    if hit and (hit[1].get("etag") or now - hit[0] < 600):
        return dict(hit[1])
    url = ti.get_tile_url(layer, tile[0], tile[1], dataset).replace("/vsicurl/", "")
    ident = {"layer": layer, "dataset": dataset, "file": url.rsplit("/", 1)[-1]}
    if SOURCE_IDENTITY:
        try:
            import requests
            r = requests.head(url, timeout=10, allow_redirects=True)
            if r.status_code == 200:
                if r.headers.get("ETag"):
                    ident["etag"] = r.headers["ETag"].strip('"')
                if r.headers.get("Last-Modified"):
                    ident["last_modified"] = r.headers["Last-Modified"]
                if r.headers.get("Content-Length"):
                    ident["size"] = int(r.headers["Content-Length"])
            else:
                ident["http"] = r.status_code
        except Exception as e:  # noqa: BLE001
            log.info("source identity HEAD %s failed: %s", ident["file"], str(e)[:80])
    with _SRC_LOCK:
        _SRC_ID[key] = (now, ident)
    return dict(ident)


def sources_for_bounds(bounds, dataset: str = ti.DEFAULT_DATASET, pad: float = 5.0) -> list:
    """Source identities (DTM + DSM) of every BEV file a bbox read touches."""
    try:
        b = snap_bbox(bounds[0] - pad, bounds[1] - pad, bounds[2] + pad, bounds[3] + pad)
        return [source_identity(lay, t, dataset)
                for t in ti.find_tiles_for_bbox(*b) for lay in ("DTM", "DSM")]
    except Exception:  # noqa: BLE001
        return []


def sources_changed(then: list, now: list) -> list:
    """File names whose identity differs between two ``sources`` lists (only
    files with an ETag / Last-Modified on both sides can differ)."""
    cur = {s.get("file"): s for s in (now or []) if isinstance(s, dict)}    # file names carry layer + date
    out = []
    for s in then or []:
        if not isinstance(s, dict):
            continue
        c = cur.get(s.get("file"))
        if not c:
            continue
        for k in ("etag", "last_modified", "size"):
            if s.get(k) and c.get(k) and s[k] != c[k]:
                out.append(s.get("file"))
                break
    return sorted(set(out))


def read_dtm_dsm(
    geom_3035: shapely.geometry.base.BaseGeometry,
    dataset: str = ti.DEFAULT_DATASET,
    pad: float = 5.0,
) -> dict:
    """Read both DTM and DSM for a geometry, compute nDSM (normalised heights).

    Returns dict with dtm, dsm, ndsm arrays, mask, transform, crs.
    """
    bounds = geom_3035.bounds
    dtm, tf, crs = read_window_bbox("DTM", bounds[0], bounds[1], bounds[2], bounds[3], dataset, pad)
    dsm, _, _ = read_window_bbox("DSM", bounds[0], bounds[1], bounds[2], bounds[3], dataset, pad)

    # Ensure same shape
    min_h = min(dtm.shape[0], dsm.shape[0])
    min_w = min(dtm.shape[1], dsm.shape[1])
    dtm = dtm[:min_h, :min_w]
    dsm = dsm[:min_h, :min_w]

    # Geometry mask
    from rasterio.features import geometry_mask
    gmask = geometry_mask(
        [mapping(geom_3035)],
        out_shape=(min_h, min_w),
        transform=tf,
        invert=True,
    )
    valid = gmask & ~np.isnan(dtm) & ~np.isnan(dsm)

    # Normalised DSM = DSM - DTM (object heights above ground)
    ndsm = np.where(valid, dsm - dtm, np.nan)
    # Clamp small negative values to 0 (noise)
    ndsm = np.where((ndsm < 0) & valid, 0.0, ndsm)

    out = {
        "dtm": dtm, "dsm": dsm, "ndsm": ndsm,
        "mask": valid, "transform": tf, "crs": crs,
        "shape": (min_h, min_w),
    }
    if OUTLINE_CLIP_M is not None:
        clip_national(out)
    try:        # source void: DSM == DTM on sloping ground (water is level and never counts) — dsm_void.py
        import dsm_void as _dv
        _n = _dv.block_stats(out["dtm"], out["dsm"])["void_px"]
        if _n:
            out["dsm_void_px"] = int(_n)
    except Exception as e:  # noqa: BLE001 — a counter must never fail a read
        log.debug("dsm_void count failed: %s", e)
    if RECORD_SOURCES:
        out["sources"] = sources_for_bounds(bounds, dataset, pad)
    return out


def read_multi_date_ndsm(
    geom_3035: shapely.geometry.base.BaseGeometry,
    dates: list[str] | None = None,
    pad: float = 5.0,
) -> dict:
    """Read nDSM for multiple ALS dates, aligned to a common grid.

    Loads DTM+DSM for each date, computes nDSM, and aligns all arrays
    to the smallest common extent.  This enables multi-temporal stability
    analysis: pixels that maintain the same height across 2-3 years are
    almost certainly built structures, while changing pixels are vegetation.

    Parameters
    ----------
    geom_3035 : shapely geometry (EPSG:3035)
        Area of interest.
    dates : list of str, optional
        Dataset date keys to load.  Default: all 3 available dates.
    pad : float
        Padding in metres around the geometry.

    Returns
    -------
    dict with keys:
        ndsm_by_date  – {date_str: 2D float32 array}
        dtm           – DTM from the latest date (reference)
        dsm           – DSM from the latest date (reference)
        mask          – boolean valid-data mask (intersection of all dates)
        transform     – rasterio Affine
        crs           – rasterio CRS
        shape         – (rows, cols)
        temporal_std  – 2D float32: per-pixel std of nDSM across dates
        temporal_range – 2D float32: per-pixel max-min of nDSM across dates
        dates_loaded  – list of date strings actually loaded
    """
    if dates is None:
        dates = sorted(ti.DATASETS.keys())
    for d in dates:
        if d not in ti.DATASETS:
            raise ValueError(f"Unknown dataset {d!r}. Available: {sorted(ti.DATASETS)}")

    # Load all dates
    all_data = {}
    for d in dates:
        log.info("Reading DTM+DSM for temporal analysis, date %s", d)
        try:
            all_data[d] = read_dtm_dsm(geom_3035, dataset=d, pad=pad)
        except Exception as e:
            log.warning("Failed to load date %s: %s", d, e)

    if not all_data:
        raise ValueError("Could not load any LIDAR dates")
    if len(all_data) < 2:
        log.warning("Only %d date(s) loaded — temporal analysis needs ≥2", len(all_data))

    # Find common shape (smallest extent)
    loaded_dates = sorted(all_data.keys())
    shapes = [all_data[d]["shape"] for d in loaded_dates]
    min_h = min(s[0] for s in shapes)
    min_w = min(s[1] for s in shapes)

    # Use latest date as reference
    ref_date = loaded_dates[-1]
    ref = all_data[ref_date]

    # Align and extract nDSM
    ndsm_by_date = {}
    combined_mask = np.ones((min_h, min_w), dtype=bool)
    for d in loaded_dates:
        dd = all_data[d]
        ndsm_d = dd["ndsm"][:min_h, :min_w].copy()
        mask_d = dd["mask"][:min_h, :min_w]
        ndsm_d[~mask_d] = np.nan
        ndsm_by_date[d] = ndsm_d
        combined_mask &= mask_d

    # Stack for temporal statistics
    ndsm_stack = np.stack([ndsm_by_date[d] for d in loaded_dates], axis=0)  # (N, H, W)

    with np.errstate(all='ignore'):
        temporal_std = np.where(
            combined_mask,
            np.nanstd(ndsm_stack, axis=0),
            np.nan
        )
        temporal_range = np.where(
            combined_mask,
            np.nanmax(ndsm_stack, axis=0) - np.nanmin(ndsm_stack, axis=0),
            np.nan
        )

    return {
        "ndsm_by_date": ndsm_by_date,
        "dtm": ref["dtm"][:min_h, :min_w],
        "dsm": ref["dsm"][:min_h, :min_w],
        "ndsm": ref["ndsm"][:min_h, :min_w],
        "mask": combined_mask,
        "transform": ref["transform"],
        "crs": ref["crs"],
        "shape": (min_h, min_w),
        "temporal_std": temporal_std,
        "temporal_range": temporal_range,
        "dates_loaded": loaded_dates,
    }

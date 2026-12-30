"""tree_slope — tree QC: is an apex height trustworthy on this terrain?  (docs/tree-slope-risk.md)

A stored apex height is ``DSM - DTM`` at ONE pixel, the apex.  Where a crown overhangs a cliff or a
gully the ground under that pixel is the cliff foot, not the stem foot, and the height contains rock.
The apex finder makes it worse: it looks for maxima of the *difference*, so on an edge it prefers the
crown pixel over the lowest ground.  Heights are never changed and no tree is dropped; every apex gets
``h_risk`` (low | medium | high) and ``h_up`` from two stages:

1. TERRAIN (every apex, no store, no raster, derived on read).  The res-12 cell row that holds the
   apex already carries ``slope_p90`` of the 5 m DTM: high >= T_HIGH, medium >= T_MED, else low;
   h_up = h - the median loss measured at that slope.  source ``cell_slope``.
2. 1 m DTM (few apices, optional, wins over stage 1).  Only trees >= MIN_H whose cell slope lies in the
   uncertain BAND are measured, source ``dtm_1m``:
    loss    = max(DTM closer than 4 m) - DTM(apex)     h_up = h - loss   (conservative, NOT the true height)
    range4  = max - min of the DTM closer than 4 m
    slope15 = slope of the least-squares plane through the DTM within 15 m (deg)
    high    : loss > 8 or range4 >= 14 or slope15 >= 65
    medium  : else loss > 5 or slope15 >= 52           low : else

The stage-2 rule is a heuristic, not calibrated on trees measured on the ground; stage 1 is calibrated
against stage 2 (docs/tree-slope-risk.md).  The 25 m hillshade heightfield was tested and adds nothing.

Store (like ne_linear): ``data/tree_slope.sqlite``, one row per KG = the QC run record (rule, digest,
counts, cost) + one small blob with the 1 m metrics keyed by SERVED apex position (EPSG:3035 metres).
Metrics are stored, classes derived on read: new thresholds need no raster.  A missing or broken store
only means stage 1 for every tree.

Flags: one machine report per res-12 cell with a high-risk apex >= FLAG_MIN_H in the public flag store
(layer ``trees``, claim ``wrong_height``, source ``auto-slope``).  Set to ``rejected`` by a human, the
apices of that cell count as ``low`` again.  The QC ledger carries one ``height_slope`` row per KG.

    python3 tree_slope.py --sync [--budget-s 3000]                     # run records + flags; local data only
    python3 tree_slope.py --topup --budget-s 900                       # hourly timer: moved / new trees, <= 40 MB
    python3 tree_slope.py --plan                                       # what --measure would read; no network
    python3 tree_slope.py --measure --max-mb 100                       # stage 2, tallest KGs first, resumable
    python3 tree_slope.py --install peer.sqlite                        # take over measurements made on a peer
    python3 tree_slope.py --tree 14.62525,47.54519                     # trace one tree
    python3 tree_slope.py --kg 67404 [--measure] [--bbox w,s,e,n] | --status
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import zlib
from collections import OrderedDict
from pathlib import Path

import numpy as np

log = logging.getLogger('tree_slope')

# === SECTION: rule ===

RULE_ID = 'ts-2'                # thresholds; bump on any change of the class -> every ETag / generation follows
METRIC_ID = 'tm-1'              # what is stored; bump on any change of the metrics -> sidecars are rated again
R_NEAR, R_PLANE = 4.0, 15.0     # m; "within 4 m" = pixel centres CLOSER than 4 m (45 px)
HIGH_LOSS, HIGH_RANGE, HIGH_SLOPE = 8.0, 14.0, 65.0
MED_LOSS, MED_SLOPE = 5.0, 52.0
T_MED, T_HIGH = 58, 64          # deg: stage-1 classes on the cell slope_p90 (255 = unknown -> not rated)
BAND = (52, 76)                 # deg: stage 1 is uncertain here -> stage 2 (outside it both agree)
WIDE = (46, 255)                # deg: the national run (tree_slope_build); holds 99.8 % of all 1 m-high trees, any height
LOW_H = 3.0                     # m: smallest tree of the national run and of the hourly top-up
EXC_MIN_H = 45.0                # m: measured trees listed one by one for consumers of the bins (lower ones: millions)
LOSS_AT = ((5, 15, 25, 35, 45, 55, 65, 75, 85), (0.5, 1.0, 1.5, 2.2, 3.0, 4.5, 6.5, 13.8, 29.0))    # median loss (m) per cell slope
SOURCES = ('cell_slope', 'dtm_1m')
RISKS = ('low', 'medium', 'high')
LOW, MEDIUM, HIGH, UNRATED = 0, 1, 2, 255
Q_M, Q_DEG = 0.25, 0.5          # stored steps
NODATA = 255


def classify(loss, range4, slope15) -> np.ndarray:
    """u8 class per apex: 0 low, 1 medium, 2 high, 255 not rated (any metric NaN)."""
    l, r, s = (np.asarray(v, np.float64) for v in (loss, range4, slope15))
    out = np.where((l > HIGH_LOSS) | (r >= HIGH_RANGE) | (s >= HIGH_SLOPE), HIGH,
                   np.where((l > MED_LOSS) | (s >= MED_SLOPE), MEDIUM, LOW)).astype(np.uint8)
    return np.where(np.isnan(l) | np.isnan(r) | np.isnan(s), UNRATED, out).astype(np.uint8)


def quantise(loss, range4, slope15) -> tuple:
    """Metrics -> u8 columns.  loss is rounded UP (compared with >), range4 / slope15 DOWN (compared
    with >=); the thresholds are multiples of the steps, so the class survives exactly."""
    eps = 1e-4                  # float32 DTM noise, far below the BEV grid's own centimetres
    def q(v, step, f, e):
        v = np.asarray(v, np.float64)
        return np.where(np.isnan(v), NODATA, np.clip(f(np.nan_to_num(v) / step + e), 0, 254)).astype(np.uint8)
    return q(loss, Q_M, np.ceil, -eps), q(range4, Q_M, np.floor, eps), q(slope15, Q_DEG, np.floor, eps)


def dequantise(ql, qr, qs) -> tuple:
    f = lambda q, step: np.where(q == NODATA, np.nan, q.astype(np.float32) * step)      # noqa: E731
    return f(ql, Q_M), f(qr, Q_M), f(qs, Q_DEG)


# === SECTION: metrics (raster side) ===

def _disc(r: float, strict: bool):
    k = int(np.ceil(r))
    dy, dx = np.mgrid[-k:k + 1, -k:k + 1]
    d2 = dy ** 2 + dx ** 2
    m = d2 < r * r if strict else d2 <= r * r
    return dy[m], dx[m]


_NEAR = _disc(R_NEAR, True)
_PLANE = _disc(R_PLANE, False)
PAD = int(R_PLANE) + 1          # DTM margin (px) an apex needs on every side


def metrics(dtm: np.ndarray, rows, cols) -> tuple:
    """(loss, range4, slope15) at pixels of a 1 m DTM; NaN where the DTM has gaps under the near
    disc or under more than half of the plane disc.  Pixels nearer than PAD to the edge see less."""
    rows = np.asarray(rows, np.int64); cols = np.asarray(cols, np.int64)
    n = rows.size
    loss = np.full(n, np.nan); rng = np.full(n, np.nan); slope = np.full(n, np.nan)
    if not n:
        return loss, rng, slope
    g = np.pad(np.asarray(dtm, np.float32), PAD, constant_values=np.nan)
    ny, nx = _NEAR; py, px = _PLANE
    sxx = float((px.astype(np.float64) ** 2).sum())     # = syy; disc is symmetric, so x, y, 1 are orthogonal
    for a in range(0, n, 20_000):
        r = rows[a:a + 20_000] + PAD; c = cols[a:a + 20_000] + PAD
        z0 = g[r, c].astype(np.float64)
        near = g[r[:, None] + ny, c[:, None] + nx]
        hi = near.max(1); lo = near.min(1)              # NaN propagates: a gap = not rated
        loss[a:a + r.size] = hi - z0; rng[a:a + r.size] = hi - lo
        z = g[r[:, None] + py, c[:, None] + px].astype(np.float64) - z0[:, None]
        gx = z @ px / sxx; gy = z @ py / sxx
        for i in np.flatnonzero(np.isnan(gx) & ~np.isnan(z0)):       # gaps: a real fit on what is there
            ok = ~np.isnan(z[i])
            if ok.sum() * 2 < ok.size:
                continue
            A = np.column_stack([px[ok], py[ok], np.ones(int(ok.sum()))])
            gx[i], gy[i] = np.linalg.lstsq(A, z[i][ok], rcond=None)[0][:2]
        slope[a:a + r.size] = np.degrees(np.arctan(np.hypot(gx, gy)))
    return loss, rng, slope


# --- which pixel was the apex? ---------------------------------------------------------------
# A served position is a whole metre, the apex a pixel CENTRE (x.5): 4 pixels qualify, and on a cliff
# they differ by metres.  Products written before the grid anchor fix are off by one more pixel, in
# patches (one patch = one processing tile).  The stored height decides: it is the nDSM of the apex
# pixel in 0.25 m steps.  The patch shift is voted by the nearest apices.

SHIFT_MAX = 6                   # px, searched each way (ne_pos_fix moves 5 m)
VOTERS = 25                     # nearest apices that vote on the patch shift
VOTE_ALT = 0.7                  # share that backs a second frame at a patch border
VOTE_SURE, VOTE_WEAK = 0.6, 0.4  # share that makes a frame sure / no better than chance
LOOK, LOOK_DH = 4, 4.0           # px / m, second look where tiles of the product overlap
TOL = 0.13                      # m: half a stored step
EXACT, PLACED = 1, 3               # 2 / 0 = nearby / not found, written by the matcher before 30 Dec 2026


def locate(ndsm: np.ndarray, r0, c0, h) -> tuple:
    """(rows, cols, how) of the apex pixels.  r0 / c0 = pixel right-below the served corner.
    how: 1 = height reproduced, 3 = placed by the frame of its neighbours (:func:`_settle`)."""
    from scipy.spatial import cKDTree
    r0 = np.asarray(r0, np.int64); c0 = np.asarray(c0, np.int64); h = np.asarray(h, np.float64)
    n = r0.size; S = SHIFT_MAX; pad = S + 3
    if not n:
        return r0.copy(), c0.copy(), np.zeros(0, np.uint8)
    P = np.pad(np.nan_to_num(np.asarray(ndsm, np.float32), nan=-99.0), pad, constant_values=-99.0)
    # smoothed surface: the apex is a local maximum of it -> breaks ties among equal heights
    M = np.full(P.shape, -99.0, np.float32)
    M[1:-1, 1:-1] = sum(P[1 + i:P.shape[0] - 1 + i, 1 + j:P.shape[1] - 1 + j] for i in (-1, 0, 1) for j in (-1, 0, 1)) / 9.0
    rp = r0 + pad; cp = c0 + pad
    span = range(-S - 1, S + 1)
    ok = {(a, b): np.abs(P[rp + a, cp + b] - h) <= TOL for a in span for b in span}
    shifts = np.array(sorted(((a, b) for a in range(-S, S + 1) for b in range(-S, S + 1)), key=lambda s: (s[0] ** 2 + s[1] ** 2, s)))
    hit = np.array([ok[a, b] | ok[a - 1, b] | ok[a, b - 1] | ok[a - 1, b - 1] for a, b in shifts.tolist()])    # shifts x n
    k = min(VOTERS, n)
    nb = cKDTree(np.column_stack([r0, c0])).query(np.column_stack([r0, c0]), k=k)[1].reshape(n, k)
    # a frame seen by few apices of the raster is a chance pattern; the nearest shift wins ties
    use = np.flatnonzero(hit.mean(1) >= min(0.05, 8 / n)) if n >= 8 else np.array([0])
    if not use.size:
        use = np.array([0])
    vote = np.stack([hit[s][nb].mean(1) for s in use.tolist()])      # used shifts x n
    s = use[vote.argmax(0)]
    own = hit[s, np.arange(n)]
    # at a patch border the majority can be the other frame: take the apex's own one if it is well backed
    alt = np.where(hit[use], vote, -1.0); a2 = alt.argmax(0)
    swap = ~own & (alt[a2, np.arange(n)] >= VOTE_ALT)
    s = np.where(swap, use[a2], s); own |= swap
    # mid-overlap no frame has a majority and a chance one can win: take the frame of the nearest sure apex
    v = vote[np.searchsorted(use, s), np.arange(n)]; sure = own & (v >= VOTE_SURE); weak = ~own | (v < VOTE_WEAK)
    if sure.any() and weak.any():
        j = cKDTree(np.column_stack([r0, c0])[sure]).query(np.column_stack([r0, c0])[weak])[1]
        s[weak] = s[sure][j]; own[weak] = hit[s[weak], np.flatnonzero(weak)]
    sr, sc = shifts[s, 0], shifts[s, 1]
    off = np.array([(i, j) for i in range(-2, 2) for j in range(-2, 2)])
    d = np.array([np.abs(P[rp + sr + i, cp + sc + j] - h) for i, j in off.tolist()])
    corner = np.array([i in (-1, 0) and j in (-1, 0) for i, j in off.tolist()])
    m = np.array([M[rp + sr + i, cp + sc + j] for i, j in off.tolist()])
    w = np.where(own, np.where((d <= TOL) & corner[:, None], m, -np.inf).argmax(0), d.argmin(0))
    r, c = r0 + sr + off[w, 0], c0 + sc + off[w, 1]
    return _settle(P, pad, r, c, h, own)


def _settle(P, pad: int, r, c, h, own) -> tuple:
    """Second look at the apexes the voted frame does not explain.  They sit where processing tiles of the
    product overlap: frames 1-2 px apart alternate there, and heights are feather-blended from two tiles, so
    the exact height may exist on no pixel.  Within ``LOOK`` px of the voted place: the nearest crown top (3 x 3
    maximum) with the exact height, else the crown top closest in height and distance, else the voted pixel."""
    from scipy.ndimage import maximum_filter
    how = np.where(own, EXACT, PLACED).astype(np.uint8); k = np.flatnonzero(~own)
    if k.size:
        W = LOOK; off = np.array([(i, j) for i in range(-W, W + 1) for j in range(-W, W + 1) if i * i + j * j <= W * W]); dist = np.hypot(*off.T)
        a = (r[k] + pad)[:, None] + off[:, 0]; b = (c[k] + pad)[:, None] + off[:, 1]
        a = a.clip(0, P.shape[0] - 1); b = b.clip(0, P.shape[1] - 1)
        d = np.abs(P[a, b] - h[k][:, None]); top = (P >= maximum_filter(P, 3))[a, b]; ex = top & (d <= TOL)
        cost = np.where(ex, dist, np.where(top & (d <= LOOK_DH), 100 + d + dist / 2, 1e9)); q = cost.argmin(1); best = cost[np.arange(k.size), q]
        m = best < 1e9; r[k[m]] += off[q[m], 0]; c[k[m]] += off[q[m], 1]; how[k[best < 100]] = EXACT
    return r, c, how


def rate(dtm, dsm, left: float, top: float, x, y, h) -> dict:
    """Metrics of apices at served positions x / y (EPSG:3035 m) on 1 m rasters whose upper left
    corner is (left, top) -> {loss, range4, slope15 (NaN = not rated), how, row, col}."""
    x = np.asarray(x, np.int64); y = np.asarray(y, np.int64)
    c0 = x - int(round(left)); r0 = int(round(top)) - y
    r, c, how = locate(np.maximum(np.asarray(dsm) - np.asarray(dtm), 0), r0, c0, h)
    inside = (r >= 0) & (c >= 0) & (r < dtm.shape[0]) & (c < dtm.shape[1])
    how = np.where(inside, how, 0).astype(np.uint8)
    l = np.full(x.size, np.nan); g = l.copy(); s = l.copy()
    k = np.flatnonzero(how)
    l[k], g[k], s[k] = metrics(dtm, r[k], c[k])
    return {'loss': l, 'range4': g, 'slope15': s, 'how': how, 'row': r, 'col': c}


# === SECTION: rating run ===

TILE_M = 1000
DENSE = 150                     # apices per 1 km tile from which one window is cheaper than single ones
MARGIN = PAD + SHIFT_MAX + 3
MIN_H = 45.0                    # trees that make "tallest" and the top bands
BLOCKS = {'DTM': (256, 0.250), 'DSM': (64, 0.016)}     # COG block edge (px), MB per block (LZW float32)


def terrain_class(s90) -> np.ndarray:
    """Stage 1: class from the cell slope alone (u8 deg, 255 = unknown)."""
    s = np.asarray(s90)
    return np.where(s == 255, UNRATED, np.where(s >= T_HIGH, HIGH, np.where(s >= T_MED, MEDIUM, LOW))).astype(np.uint8)


def terrain_loss(s90) -> np.ndarray:
    s = np.asarray(s90)
    return np.where(s == 255, np.nan, np.round(np.interp(s, *LOSS_AT), 1)).astype(np.float32)


SRC = None                      # tree_slope_build.Public on a VM without the corpus: apices(kg, min_h), digest(kg)


def apices(kg: str, min_h: float = 0.0) -> tuple:
    """Apices of a KG file as served, hidden ones included: x, y (i32), h_m, cell slope_p90 (255 = null).
    ``min_h`` > 0 opens only the chunks whose tallest object (chunk index) reaches it, or that touch such a
    chunk (an apex can move to the neighbour cell), and returns only the apices >= min_h."""
    if SRC is not None:
        return SRC.apices(kg, min_h)
    import cells_api as ca
    import ne_trees as nt
    hdr = ca.header(kg, with_chunks=True)
    if hdr is None:
        raise FileNotFoundError(f'no corpus file for KG {kg}')
    out = ([], [], [], []); chunks = hdr['chunks']
    if min_h > 0 and all(c.get('hmax') is not None for c in chunks):
        import h3
        near = {n for c in chunks if float(c['hmax']) >= min_h for n in h3.grid_disk(c['r10'], 1)}
        chunks = [c for c in chunks if c['r10'] in near]
    for c in chunks:
        # a chunk without stored trees can carry some once re-binned: load every one
        ch = ca._load_chunk(kg, dict(c, r10=int(c['r10'], 16), trees=int(c.get('trees') or 0), bld=int(c.get('bld') or 0)), hdr, qa=False)
        hs, ci, d = nt._decode('trees', ch)
        if hs.size:
            cen = ch.centres()
            for o, v in zip(out, ((cen[ci, 0] + d['dx']).astype(np.int32), (cen[ci, 1] + d['dy']).astype(np.int32), hs, ch.obs['s90'][ci])):
                o.append(v)
    out = tuple([np.concatenate(v)] if v else v for v in out)
    if min_h > 0 and out[2]:
        m = out[2][0] >= min_h; out = tuple([v[0][m]] for v in out)
    return tuple(np.concatenate(v) if v else np.zeros(0, t) for v, t in zip(out, (np.int32, np.int32, np.float32, np.uint8)))


def windows(x, y, i) -> list:
    """Read windows for the apices ``i``: [(box, members)], box = EPSG:3035 x0, y0, x1, y1 incl. margin.
    A dense km2 is one window, scattered apices get one per 64 m cell."""
    out = []
    x = x.astype(np.int64); y = y.astype(np.int64)
    km = (x[i] // TILE_M) * 100_000 + y[i] // TILE_M
    for t in np.unique(km).tolist():
        j = i[km == t]
        groups = [j]
        if j.size < DENSE:
            c = (x[j] // 64) * 1_000_000 + y[j] // 64
            groups = [j[c == g] for g in np.unique(c).tolist()]
        for g in groups:
            out.append(((int(x[g].min()) - MARGIN, int(y[g].min()) - MARGIN, int(x[g].max()) + MARGIN, int(y[g].max()) + MARGIN), g))
    return out


def cost_mb(boxes) -> float:
    """MB behind these windows: the distinct COG blocks they touch."""
    mb = 0.0
    for e, size in BLOCKS.values():
        seen = set()
        for x0, y0, x1, y1 in boxes:
            # block grid of a 50 km sheet: columns from its west edge, rows from its north edge
            seen.update((a // 50_000, b // 50_000, a % 50_000 // e, (49_999 - b % 50_000) // e)
                        for a in {*range(x0, x1, e), x1 - 1} for b in {*range(y0, y1, e), y1 - 1})
        mb += len(seen) * size
    return mb


MAX_FAILS = 5                    # unreadable windows in a row = the source is down


class Rasters:
    """Window reads straight from the BEV COGs: sheets stay open, blocks stay in GDAL's RAM cache and
    nothing is written to the raster disk cache."""

    def __init__(self):
        import raster_io                # sets the GDAL HTTP environment
        import tile_index
        self.ti = tile_index; self.ds = {}

    def _open(self, layer: str, t):
        from bev_retry import open_with_retry
        if (layer, t) not in self.ds:
            cm = open_with_retry(self.ti.get_tile_url(layer, t[0], t[1], self.ti.DEFAULT_DATASET), caller=f'tree_slope {layer}')
            self.ds[layer, t] = (cm, cm.__enter__())
        return self.ds[layer, t][1]

    def _drop(self, k) -> None:
        cm, _ = self.ds.pop(k, (None, None))
        try:
            if cm is not None:
                cm.__exit__(None, None, None)
        except Exception as e:  # noqa: BLE001
            log.debug('close %s: %s', k, e)

    def read(self, layer: str, box, tries: int = 3) -> np.ndarray:
        for a in range(tries):
            try:
                return self._read(layer, box)
            except OSError as e:                 # rasterio I/O error: a kept handle can go bad, open it again
                for k in [k for k in self.ds if k[0] == layer]:
                    self._drop(k)
                if a == tries - 1:
                    raise
                log.info('tree_slope %s %s: %s, again', layer, box, e); time.sleep(2.0 * (a + 1))

    def _read(self, layer: str, box) -> np.ndarray:
        from rasterio.windows import Window, from_bounds
        x0, y0, x1, y1 = box
        sheets = self.ti.find_tiles_for_bbox(*box)
        if not sheets:
            raise ValueError(f'no sheet covers {box}')
        out = np.full((y1 - y0, x1 - x0), np.nan, np.float32)
        for t in sheets:
            ds = self._open(layer, t)
            w = from_bounds(x0, y0, x1, y1, ds.transform)
            co, ro = int(np.floor(w.col_off)), int(np.floor(w.row_off))     # same pixels as raster_io
            c0, r0 = max(co, 0), max(ro, 0); c1, r1 = min(co + out.shape[1], ds.width), min(ro + out.shape[0], ds.height)
            if c1 <= c0 or r1 <= r0:
                continue
            a = ds.read(1, window=Window(c0, r0, c1 - c0, r1 - r0)).astype(np.float32)
            a[(a == np.float32(ds.nodata)) | (np.abs(a) > 9000)] = np.nan
            v = out[r0 - ro:r1 - ro, c0 - co:c1 - co]
            v[...] = np.where(np.isnan(a), v, a)
        return out

    def close(self):
        for k in list(self.ds):
            self._drop(k)


def _todo(kg: str, min_h: float, bbox=None, every: bool = False, full: bool = True, band=BAND, redo: bool = False) -> dict:
    """What a run has to do for one KG, from local data only.  ``full`` = all apices (needed to locate)."""
    x, y, h, s90 = apices(kg, 0.0 if full else min_h)
    k = keys_of(x, y); old = load(kg, raw=True); have = np.zeros(k.size, bool)
    if old is not None and old['key'].size:
        have = np.isin(k, old['key'][np.isin(old['how'], (EXACT, PLACED))] if redo else old['key'])
    want = ~have & (h >= min_h)
    if not every:
        want &= (s90 >= band[0]) & (s90 < band[1])
    if bbox is not None:
        want &= (x >= bbox[0]) & (y >= bbox[1]) & (x <= bbox[2]) & (y <= bbox[3])
    return {'x': x, 'y': y, 'h': h, 's90': s90, 'key': k, 'old': old, 'read': np.flatnonzero(want)}


def sync_kg(kg: str, min_h: float = MIN_H, flags: bool = True) -> dict:
    """Run record + flags of one KG from local data (stage 1 + the measurements already stored)."""
    t0 = time.time(); kg = str(kg).zfill(5); t = _todo(kg, min_h, full=False)
    return write(kg, t, _kept(t), {'min_h': float(min_h), 'windows': 0, 'mb': 0.0}, t0, flags)


def _kept(t: dict) -> dict:
    """Stored measurements whose apex is still there (the ground did not move)."""
    o = t['old']
    if o is None:
        return {c: np.zeros(0, np.uint64 if c == 'key' else np.uint8) for c in ('key', *_METRICS)}
    k = np.isin(o['key'], t['key']) if t.get('all_keys', False) else np.ones(o['key'].size, bool)
    return {c: o[c][k] for c in ('key', *_METRICS)}


def rate_kg(kg: str, min_h: float = MIN_H, bbox=None, rasters: Rasters | None = None, flags: bool = True, every: bool = False, band=BAND, redo: bool = False) -> dict:
    """Measure the apices >= ``min_h`` in cells of slope ``band`` of one KG on the 1 m DTM and store the run."""
    t0 = time.time(); kg = str(kg).zfill(5)
    t = _todo(kg, min_h, bbox, every, band=band, redo=redo); x, y, h = t['x'], t['y'], t['h']; t['all_keys'] = True
    if not t['read'].size:
        return write(kg, t, _kept(t), {'min_h': float(min_h), 'windows': 0, 'mb': 0.0}, t0, flags)
    ql = np.full(x.size, NODATA, np.uint8); qr = ql.copy(); qs = ql.copy(); how = np.zeros(x.size, np.uint8); done = np.zeros(x.size, bool)
    wins = windows(x, y, t['read']); row = 0; own = rasters is None
    R = Rasters() if own else rasters
    if hasattr(R, 'plan'):                  # bev_blocks: downloads run ahead
        wins.sort(key=lambda w: (-(w[0][1] // TILE_M), w[0][0]))          # along the rows of the sheets: neighbours in one request
        R.plan([(c, box) for box, _ in wins for c in ('DTM', 'DSM')])
    try:
        for box, g in wins:
            try:
                dtm, dsm = R.read('DTM', box), R.read('DSM', box)
            except Exception as e:  # noqa: BLE001 — not measured, stays open
                log.warning('tree_slope %s %s: %s', kg, box, e); row += 1
                if row >= MAX_FAILS:                # source down: store nothing
                    raise RuntimeError(f'{row} windows in a row unreadable: {e}') from e
                continue
            row = 0
            # every apex of the window votes on the patch shift; only the members are kept
            m = SHIFT_MAX + 3
            p = np.flatnonzero((x >= box[0] + m) & (x <= box[2] - m) & (y >= box[1] + m) & (y <= box[3] - m))
            r = rate(dtm, dsm, box[0], box[3], x[p], y[p], h[p])
            j = np.isin(p, g); p = p[j]
            ql[p], qr[p], qs[p] = quantise(r['loss'][j], r['range4'][j], r['slope15'][j]); how[p] = r['how'][j]; done[p] = True
    finally:
        if own:
            R.close()
    o = _kept(t); m = ~np.isin(o['key'], t['key'][done]); o = {c: v[m] for c, v in o.items()}      # measured again: the new one counts
    new = dict(zip(('key', *_METRICS), (t['key'][done], ql[done], qr[done], qs[done], how[done])))
    return write(kg, t, {c: np.concatenate([o[c], new[c]]) for c in o},
                 {'min_h': float(min_h), 'windows': len(wins), 'mb': round(cost_mb([w[0] for w in wins]), 2)}, t0, flags)


# === SECTION: store (data/tree_slope.sqlite) ===

COLS = ('kg', 'digest', 'metric', 'rule', 'dataset', 'min_h', 'n', 'n_medium', 'n_high', 'n_measured', 'n_open', 'n_placed', 'h_max', 'h_max_ok',
        'windows', 'mb', 'seconds', 'ts', 'sig')       # n .. h_max_ok count the apices >= min_h
_METRICS = ('loss', 'range4', 'slope15', 'how')        # how: 1 exact, 3 placed; 2 / 0 = nearby / not found by the matcher before 30 Dec 2026 (``redo`` settles them)
_SCHEMA = ('CREATE TABLE IF NOT EXISTS kg (kg TEXT PRIMARY KEY, digest TEXT, metric TEXT, rule TEXT, dataset TEXT, min_h REAL, n INT, '
           'n_medium INT, n_high INT, n_measured INT, n_open INT, h_max REAL, h_max_ok REAL, windows INT, mb REAL, seconds REAL, '
           'ts INT, sig TEXT, data BLOB)',
           'CREATE TABLE IF NOT EXISTS flag (cell INTEGER, kg TEXT, PRIMARY KEY (cell, kg)) WITHOUT ROWID',
           'CREATE TABLE IF NOT EXISTS exc (kg TEXT, cell INTEGER, h2 INT, risk INT, PRIMARY KEY (kg, cell, h2, risk)) WITHOUT ROWID')


def _db_path() -> Path:
    return Path(os.environ.get('TREE_SLOPE_DB') or Path(__file__).resolve().parent / 'data' / 'tree_slope.sqlite')


def _conn(write_: bool = False, path=None):
    p = Path(path or _db_path())
    if not write_:
        c = sqlite3.connect(f'file:{p}?mode=ro', uri=True, timeout=5)
        return c
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p, timeout=60)
    c.execute('PRAGMA journal_mode=WAL')
    for q in _SCHEMA:
        c.execute(q)
    if 'n_placed' not in _cols(c):                      # stores before 30 Dec 2026
        c.execute('ALTER TABLE kg ADD COLUMN n_placed INT')
    return c


def _cols(c) -> list:
    """The run-record columns this store has (a peer's or an older one can lack the last ones)."""
    have = {r[1] for r in c.execute('PRAGMA table_info(kg)')}
    return [k for k in COLS if k in have]


def keys_of(x, y) -> np.ndarray:
    return (np.asarray(x).astype(np.uint64) << np.uint64(32)) | np.asarray(y).astype(np.uint64)


def _xy(k) -> tuple:
    return (k >> np.uint64(32)).astype(np.int64), (k & np.uint64(0xFFFFFFFF)).astype(np.int64)


def _digest(kg: str):
    if SRC is not None:
        return SRC.digest(kg)
    import cells_api as ca
    h = ca.header(kg)
    return None if h is None else str(h.get('neo1_digest')) + ca._pos_fix.tag(kg)


def _shuf(a) -> bytes:
    a = np.asarray(a); return a.view(np.uint8).reshape(-1, a.itemsize).T.tobytes()


def _unshuf(b, t):
    t = np.dtype(t); return np.frombuffer(b, np.uint8).reshape(t.itemsize, -1).T.copy().reshape(-1).view(t)


def pack(key, ql, qr, qs, how) -> bytes:
    """Sorted keys as per-column deltas (~8.5 bit each, close to the entropy of a point set) + byte columns.
    Far below every threshold range4 / slope15 are written as 0: the class cannot change, the bytes vanish."""
    if not key.size:
        return b''
    x, y = _xy(key)
    ux, cnt = np.unique(x, return_counts=True); y0 = int(y.min())
    d = np.diff(y - y0, prepend=0); st = np.cumsum(cnt) - cnt; d[st] = y[st] - y0
    far = (ql < 3 / Q_M) & (qr < 7 / Q_M) & (qs < 40 / Q_DEG)
    head = np.array([key.size, ux.size, y0], '<u4').tobytes()
    return zlib.compress(head + _shuf(np.diff(ux, prepend=0).astype('<u4')) + _shuf(cnt.astype('<u4')) + _shuf(d.astype('<u4'))
                         + ql.tobytes() + np.where(far, 0, qr).astype(np.uint8).tobytes()
                         + np.where(far, 0, qs).astype(np.uint8).tobytes() + how.tobytes(), 9)


def unpack(b: bytes) -> dict:
    if not b:
        z = np.zeros(0, np.uint8)
        return {'key': np.zeros(0, np.uint64), 'loss': z, 'range4': z, 'slope15': z, 'how': z}
    b = zlib.decompress(b); n, m, y0 = np.frombuffer(b, '<u4', 3).tolist(); o = 12
    ux = np.cumsum(_unshuf(b[o:o + 4 * m], '<u4').astype(np.int64)); o += 4 * m
    cnt = _unshuf(b[o:o + 4 * m], '<u4').astype(np.int64); o += 4 * m
    d = _unshuf(b[o:o + 4 * n], '<u4').astype(np.int64); o += 4 * n
    st = np.cumsum(cnt) - cnt; c = np.cumsum(d)
    y = c - np.repeat(c[st] - d[st], cnt) + y0
    v = {'key': keys_of(np.repeat(ux, cnt), y)}
    for k in ('loss', 'range4', 'slope15', 'how'):
        v[k] = np.frombuffer(b, np.uint8, n, o); o += n
    return v


def classes(d: dict) -> np.ndarray:
    """Stage-2 class per stored row; UNRATED where the apex pixel was not found."""
    return classify(*dequantise(d['loss'], d['range4'], d['slope15']))


def _band(min_h: float) -> tuple:
    """Cell slopes whose apices are measured: the national run (trees from ``LOW_H`` up) reads every steep cell."""
    return WIDE if min_h <= LOW_H else BAND


def write(kg: str, t: dict, m: dict, info: dict, t0: float, flags: bool = True) -> dict:
    """Store measurements ``m`` + the run record over the apices ``t`` (x, y, h, s90)."""
    import tile_index
    key, i = np.unique(m['key'], return_index=True); m = {c: np.asarray(m[c], np.uint8)[i] for c in _METRICS}
    blob = pack(key, *(m[c] for c in _METRICS))
    f = np.flatnonzero(t['h'] >= info['min_h']); x, y, h, s90 = (np.asarray(t[c])[f] for c in ('x', 'y', 'h', 's90'))
    r = _combine({'key': key, **m, 'risk': classes(m)}, x, y, s90)
    risk = r['risk']; ok = h[risk != HIGH]
    k = np.isin(keys_of(x, y), key); lo, hi = _band(info['min_h']); band = (s90 >= lo) & (s90 < hi)
    row = {'kg': kg, 'digest': _digest(kg), 'metric': METRIC_ID, 'rule': RULE_ID, 'dataset': str(tile_index.DEFAULT_DATASET),
           'n': int(h.size), 'n_medium': int((risk == MEDIUM).sum()), 'n_high': int((risk == HIGH).sum()), 'n_measured': int(k.sum()),
           'n_open': int((band & ~k).sum()), 'n_placed': int((m['how'] == PLACED).sum()), 'h_max': float(h.max()) if h.size else None, 'h_max_ok': float(ok.max()) if ok.size else None,
           'ts': int(time.time()), 'sig': hashlib.sha1(blob).hexdigest()[:12], 'seconds': round(time.time() - t0, 1), **info}
    # measured apices whose class differs from the cell's: what a consumer of the bins cannot derive itself
    j = np.flatnonzero((r['src'] == 1) & (risk != terrain_class(s90)) & (h >= EXC_MIN_H)); exc = []
    if j.size:
        import ne_rebin
        exc = list(zip([kg] * j.size, ne_rebin.cells_of_xy(x[j], y[j]).astype(np.int64).tolist(),
                       np.clip(np.round(h[j] * 2.0), 1, 254).astype(int).tolist(), risk[j].tolist()))
    c = _conn(True)
    with c:
        c.execute('DELETE FROM exc WHERE kg=?', (kg,)); c.executemany('INSERT OR IGNORE INTO exc VALUES (?,?,?,?)', exc)
        c.execute(f'INSERT OR REPLACE INTO kg ({",".join(COLS)},data) VALUES ({",".join("?" * (len(COLS) + 1))})', [row[a] for a in COLS] + [blob])
    c.close()
    _snap['t'] = 0.0
    if flags:
        row['flags'] = sync_flags(kg, x, y, h, s90, r)
    return dict(row, bytes=len(blob))


# === SECTION: public record (one auto-slope flag per cell) and human verdicts ===

SOURCE = 'auto-slope'
HINT = 'slope'
FLAG_MIN_H = 45.0               # lower high-risk apices carry h_risk on the row, not a report of their own


def sync_flags(kg: str, x, y, h, s90, r: dict) -> dict:
    """One report per res-12 cell with a high-risk apex >= FLAG_MIN_H (subject = the tallest of them)."""
    import cells_api as ca
    import ne_rebin
    import public_flags as pf
    i = np.flatnonzero((h >= FLAG_MIN_H) & (r['risk'] == HIGH)); items = []
    if i.size:
        cell = ne_rebin.cells_of_xy(x[i], y[i]).astype(np.int64)
        lon, lat = ca._tf('EPSG:3035', 'EPSG:4326').transform(x[i], y[i])
        o = np.lexsort((-h[i], cell)); u, first, cnt = np.unique(cell[o], return_index=True, return_counts=True)
        js = lambda v: json.dumps(v, separators=(',', ':'))     # noqa: E731
        for c, a, n in zip(u.tolist(), o[first].tolist(), cnt.tolist()):
            j = int(i[a]); hh = float(h[j]); obs = {'h_m': hh, 'h_up_m': round(max(hh - float(r['loss'][j]), 0), 2), 'cell_slope_p90': int(s90[j])}
            if r['src'][j]:
                obs.update(range4_m=float(r['range4'][j]), slope15_deg=float(r['slope15'][j]))
            items.append({'cell': c, 'lon': float(lon[a]), 'lat': float(lat[a]), 'observed': js(obs),
                          'expected': js({'hint': HINT, 'h_risk': 'high', 'source': SOURCES[int(r['src'][j])], 'rule': RULE_ID, 'n': n})})
    c = _conn(True); now = {i_['cell'] for i_ in items}
    was = {q[0] for q in c.execute('SELECT cell FROM flag WHERE kg=?', (kg,))}
    # KG files overlap: a report goes stale only when no other KG carries its cell
    gone = [g for g in was - now if not c.execute('SELECT 1 FROM flag WHERE cell=? AND kg!=?', (g, kg)).fetchone()]
    out = pf.auto_sync(kg, SOURCE, 'trees', 'wrong_height', items, gone) if items or gone else {'upserted': 0, 'stale': 0}
    if was != now:
        with c:
            c.execute('DELETE FROM flag WHERE kg=?', (kg,))
            c.executemany('INSERT INTO flag VALUES (?,?)', [(g, kg) for g in now])
    c.close()
    return out


# === SECTION: read side ===

CACHE_KGS = 24
_STAT_S, _REJ_S = 10.0, 60.0
_lru: 'OrderedDict' = OrderedDict()
_lock = threading.RLock()
_snap: dict = {'t': 0.0, 'path': None, 'stamp': None, 'sig': {}, 'rej': frozenset(), 'rej_t': 0.0, 'rej_kg': {}}


def _stamp(p: Path):
    out = []
    for q in (p, p.with_name(p.name + '-wal')):
        try:
            st = q.stat(); out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def _snapshot() -> dict:
    """{kg: sig} + the cells a human released.  One stat() per 10 s, like ne_linear."""
    now = time.time(); p = _db_path()
    if now - _snap['t'] < _STAT_S and _snap['path'] == p:
        return _snap
    with _lock:
        st = _stamp(p)
        if st != _snap['stamp'] or p != _snap['path']:
            sig = {}
            if st[0]:
                try:
                    c = _conn()
                    sig = dict(c.execute('SELECT kg, sig FROM kg WHERE metric=? AND length(data)>0', (METRIC_ID,))); c.close()
                except Exception as e:  # noqa: BLE001 — keep serving the last good state
                    log.warning('tree_slope store: %s', e); sig = _snap['sig']
            _snap.update(stamp=st, path=p, sig=sig)
        if st[0] and (now - _snap['rej_t'] >= _REJ_S or _snap['t'] == 0.0):
            try:
                import public_flags as pf
                rej = frozenset(pf.auto_cells(None, SOURCE, status='rejected'))
                if rej != _snap['rej']:
                    rk = {}
                    if rej:
                        c = _conn()
                        for cell, kg in c.execute('SELECT cell, kg FROM flag'):
                            if cell in rej:
                                rk.setdefault(kg, []).append(cell)
                        c.close()
                    _snap.update(rej=rej, rej_kg={k: frozenset(v) for k, v in rk.items()})
            except Exception as e:  # noqa: BLE001
                log.debug('tree_slope verdicts: %s', e)
            _snap['rej_t'] = now
        _snap['t'] = now
        return _snap


def load(kg: str, raw: bool = False) -> dict | None:
    """1 m measurements of one KG (key, metrics, how, risk) or None."""
    kg = str(kg).zfill(5); sn = _snapshot(); sig = sn['sig'].get(kg)
    if sig is None:
        return None
    tag = (str(sn['path']), sig)
    with _lock:
        v = _lru.get(kg)
        if v is not None and v[0] == tag:
            _lru.move_to_end(kg)
            return v[1]
    try:
        c = _conn(); b = c.execute('SELECT data FROM kg WHERE kg=?', (kg,)).fetchone(); c.close()
        d = unpack(b[0]); d['risk'] = classes(d)
    except Exception as e:  # noqa: BLE001 — a bad row must never break /trees/bbox: stage 1 answers
        log.warning('tree_slope %s: %s', kg, e); d = None
    with _lock:
        _lru[kg] = (tag, d)
        while len(_lru) > CACHE_KGS:
            _lru.popitem(last=False)
    return d


def _in_measured(s: dict, ids) -> np.ndarray:
    """Which cells hold a measured apex.  The cell list costs 0.3 s in a large KG: built for the national
    passes on first use, never for /trees/bbox."""
    if 'cells' not in s:
        import ne_rebin
        s['cells'] = np.unique(ne_rebin.cells_of_xy(*_xy(s['key']))).astype(np.uint64)
    c = s['cells']
    return c[np.minimum(np.searchsorted(c, ids), c.size - 1)] == ids


def released(kg: str) -> np.ndarray:
    """Cells of a KG whose report a human rejected: their apices are not high."""
    return np.array(sorted(_snapshot()['rej_kg'].get(str(kg).zfill(5), ())), np.uint64)


def tok(kg: str) -> str:
    """Content token of what the store adds for a KG ('' = nothing: stage 1 alone, covered by RULE_ID)."""
    kg = str(kg).zfill(5); sn = _snapshot(); s = sn['sig'].get(kg); r = sn['rej_kg'].get(kg)
    return (s or '') + (f'-{hashlib.sha1(repr(sorted(r)).encode()).hexdigest()[:6]}' if r else '')


def state_token(kgs) -> str:
    """Token for ETags: the rule + what the store adds for these KGs."""
    return ','.join([RULE_ID] + [f'{k}:{t}' for k in sorted({str(g).zfill(5) for g in kgs}) if (t := tok(k))])


def corpus_token() -> str:
    """One token for all ratings (national generations)."""
    sn = _snapshot()
    return RULE_ID + (hashlib.sha1(repr((sorted(sn['sig'].items()), sorted(sn['rej']))).encode()).hexdigest()[:12] if sn['sig'] or sn['rej'] else '')


def consumer() -> dict:
    """``/api/v1/trees/slope-risk``: all a consumer of the bins / blocks / NEO1 rows needs to derive the class
    of every apex from the ``slope_p90`` it already holds, plus the few apices where a measurement differs."""
    exc = []
    if _db_path().exists():
        try:
            c = _conn()
            exc = c.execute('SELECT DISTINCT e.cell, e.h2, e.risk FROM exc e JOIN kg k ON k.kg=e.kg WHERE k.metric=? AND k.rule=? '
                            'ORDER BY 1, 2, 3', (METRIC_ID, RULE_ID)).fetchall(); c.close()
        except sqlite3.Error as e:
            log.warning('tree_slope exceptions: %s', e)
    return {'rule': RULE_ID, 'gen': corpus_token(), 'field': 'slope_p90', 'unit': 'deg', 'unknown': 255, 'medium_from': T_MED, 'high_from': T_HIGH,
            'median_height_error': {'slope_p90': list(LOSS_AT[0]), 'm': list(LOSS_AT[1])},
            'apply': 'class of every apex in a cell = high if slope_p90 >= high_from, medium if >= medium_from, else low (255 = not rated); '
                     'then exceptions, then cells_released (high becomes low)',
            'exceptions': {'fields': ['cell', 'tree_h', 'h_risk'], 'min_height_m': EXC_MIN_H,
                           'note': 'tree_h = u8 x0.5 m, the entry of that cell in the bins column tree_h; lower trees are measured too, '
                                   'but not listed: their final class is h_risk of /api/v1/trees/bbox',
                           'rows': [[f'{a:x}', b, RISKS[r]] for a, b, r in exc]},
            'cells_released': [f'{a:x}' for a in sorted(_snapshot()['rej'])]}


def _combine(s: dict | None, x, y, s90) -> dict:
    """Stage 1 for every row, overruled by the measurement ``s`` where there is one."""
    n = len(x); nan = np.full(n, np.nan, np.float32)
    out = {'loss': terrain_loss(s90), 'range4': nan, 'slope15': nan.copy(), 'risk': terrain_class(s90), 'src': np.zeros(n, np.uint8)}
    if n and s is not None and s['key'].size:
        k = keys_of(x, y); i = np.minimum(np.searchsorted(s['key'], k), s['key'].size - 1)
        j = np.flatnonzero((s['key'][i] == k) & (s['risk'][i] != UNRATED)); i = i[j]
        for c, v in zip(('loss', 'range4', 'slope15'), dequantise(s['loss'][i], s['range4'][i], s['slope15'][i])):
            out[c][j] = v
        out['risk'][j] = s['risk'][i]; out['src'][j] = 1
    return out


def rows(kg: str, x, y, s90, cell=None, raw: bool = False) -> dict:
    """loss, range4, slope15 (NaN = not measured), risk (255 = not rated), src (index in SOURCES) per served apex."""
    out = _combine(load(kg), x, y, s90)
    rel = np.zeros(0, np.uint64) if raw or cell is None else released(kg)
    if rel.size:
        out['risk'][np.isin(np.asarray(cell).astype(np.uint64), rel) & (out['risk'] == HIGH)] = LOW
    return out


def h_up(h, loss) -> np.ndarray:
    """h - loss, floored at 0; NaN stays NaN."""
    return np.maximum(np.asarray(h, np.float32) - loss, 0)


def high_words(kg: str, ids, s90, cell_row, words) -> np.ndarray:
    """Bool per NET1 word (``cell_row`` = its row in ``ids`` / ``s90``): height risk high, as :func:`rows`
    says, but only the few apices in measured cells are placed on the map."""
    cell_row = np.asarray(cell_row); out = (terrain_class(s90) == HIGH)[cell_row]
    if not out.size:
        return out
    s = load(kg); rel = released(kg); ids = np.asarray(ids).astype(np.uint64)
    if s is not None and s['key'].size:
        j = np.flatnonzero(_in_measured(s, ids)[cell_row])
        if j.size:
            import cells_api as ca
            u, inv = np.unique(cell_row[j], return_inverse=True)
            cen = ca._centres_3035(ids[u])[inv]; d = ca.decode_trees(np.asarray(words)[j])
            r = _combine(s, (cen[:, 0] + d['dx']).astype(np.int32), (cen[:, 1] + d['dy']).astype(np.int32), np.asarray(s90)[cell_row[j]])
            out[j] = r['risk'] == HIGH
    if rel.size:
        out &= ~np.isin(ids, rel)[cell_row]
    return out


def high_table(t, ci, words) -> np.ndarray:
    """:func:`high_words` for ``cells_api.Table.gather_trees()`` output."""
    out = np.zeros(len(words), bool); ci = np.asarray(ci)
    if not out.size:
        return out
    out = (terrain_class(t.obs['s90']) == HIGH)[ci]
    for k, kg in enumerate(t.kgs):
        if load(kg) is not None or released(kg).size:
            m = np.flatnonzero((np.asarray(t.kg_idx) == k)[ci])
            out[m] = high_words(kg, t.ids, t.obs['s90'], ci[m], words[m])
    return out


# === SECTION: ops ===

def runs() -> list:
    """The run records, one dict per KG (QC ledger, --status)."""
    if not _db_path().exists():
        return []
    c = _conn(); q = _cols(c)
    out = [dict(dict.fromkeys(COLS), **dict(zip(q, r))) for r in c.execute(f'SELECT {",".join(q)} FROM kg ORDER BY kg')]
    c.close()
    return out


def pending(min_h: float = MIN_H, measure: bool = False) -> list:
    """KGs with apices >= min_h whose record is missing or outdated (``measure``: or has unmeasured uncertain
    apices); tallest first."""
    import cells_api as ca
    have = {r['kg']: r for r in runs()}; out = []
    for kg in ca._files():
        if not str(kg).isdigit():
            continue
        r = have.get(kg)
        if r and (r['digest'], r['metric'], r['rule']) == (_digest(kg), METRIC_ID, RULE_ID) and r['min_h'] <= min_h and not (measure and r['n_open']):
            continue
        hm = _h_max(kg)
        if hm >= min_h or r:
            out.append((-hm, kg))
    return [k for _, k in sorted(out)]


def _h_max(kg: str) -> float:
    """Tallest apex of a KG by its chunk index (upper bound); no chunk is opened."""
    import cells_api as ca
    hdr = ca.header(kg, with_chunks=True) or {}
    v = [c.get('hmax') for c in hdr.get('chunks') or ()]
    return max((float(a) for a in v if a is not None), default=0.0) if any(a is not None for a in v) else 99.0


def plan(min_h: float = MIN_H, kgs=None) -> dict:
    """What --measure would read.  Local data only."""
    o = {'min_h': min_h, 'kgs': 0, 'apices': 0, 'read': 0, 'windows': 0, 'mb': 0.0}
    for kg in kgs or pending(min_h, True):
        t = _todo(kg, min_h, full=False); w = windows(t['x'], t['y'], t['read'])
        o['kgs'] += 1; o['apices'] += int(t['h'].size); o['read'] += int(t['read'].size); o['windows'] += len(w); o['mb'] += cost_mb([b for b, _ in w])
    return dict(o, mb=round(o['mb'], 1))


def topup(budget_s: float = 900.0, max_mb: float = 40.0, flags: bool = True, quiet: bool = False) -> dict:
    """Hourly: moved and new trees get their 1 m measurement.  A KG is due when its file, position frame or rule
    changed, or when a steep tree without a measurement is left; everything already measured is kept by its
    position on the ground, so only blocks under the missing trees are read, at most ``max_mb`` per run (the rest
    waits for the next hour and carries the cell-slope rating meanwhile).  Without a national store: run records only."""
    if any(r['min_h'] <= LOW_H for r in runs()):
        return sync(LOW_H, budget_s, flags, max_mb, True, quiet)
    return sync(MIN_H, budget_s, flags, quiet=quiet)


def sync(min_h: float = MIN_H, budget_s: float = 3000.0, flags: bool = True, max_mb: float | None = None, measure: bool = False, quiet: bool = False) -> dict:
    """Bring the run records (and with ``measure`` the 1 m metrics) up to date, tallest KG first.  Resumable."""
    t0 = time.time(); todo = pending(min_h, measure); n = 0; mb = 0.0; hi = 0; R = Rasters() if todo and measure else None; down = 0
    try:
        for kg in todo:
            if time.time() - t0 > budget_s or (max_mb is not None and mb >= max_mb) or down >= 3:
                break
            try:
                if R is not None and len(R.ds) > 8:
                    R.close()
                r = rate_kg(kg, min_h, rasters=R, flags=flags, band=_band(min_h)) if measure else sync_kg(kg, min_h, flags)
                down = 0
            except Exception as e:  # noqa: BLE001
                print(f'tree_slope {kg}: {type(e).__name__}: {e}', flush=True); down += 1
                continue
            n += 1; mb += r['mb']; hi += r['n_high']
            if not quiet:
                print(json.dumps({k: r[k] for k in ('kg', 'n', 'n_medium', 'n_high', 'n_measured', 'n_open', 'h_max', 'h_max_ok', 'mb', 'seconds')}), flush=True)
    finally:
        if R is not None:
            R.close()
    out = {'todo': len(todo), 'done': n, 'high': hi, 'mb': round(mb, 1), 's': round(time.time() - t0, 1)}
    print('tree_slope', 'measure:' if measure else 'sync:', out, flush=True)
    return out


def install(path, flags: bool = True, quiet: bool = True) -> dict:
    """Take over the measurements of a store made on a peer.  They belong to a position on the ground, so
    they stay valid across file versions; one without an apex at its place is dropped.  Resumable: a KG whose
    measurements are all here already is skipped."""
    c = _conn(path=path); out = {'installed': 0, 'same': 0, 'measurements': 0, 'dropped': 0, 'refused': []}
    have = {r['kg']: r for r in runs()}
    for (kg,) in c.execute('SELECT kg FROM kg WHERE length(data)>0 ORDER BY kg').fetchall():
        metric, sig, b, lo = c.execute('SELECT metric, sig, data, min_h FROM kg WHERE kg=?', (kg,)).fetchone()
        dig = _digest(kg); r = have.get(kg)
        if metric != METRIC_ID or dig is None:
            out['refused'].append(kg)
            continue
        if r and r['sig'] == sig and (r['digest'], r['rule']) == (dig, RULE_ID):
            out['same'] += 1
            continue
        t = _todo(kg, 0.0, full=True); t['all_keys'] = True; d = unpack(b); o = _kept(t)
        k = np.isin(d['key'], t['key']); new = k & ~np.isin(d['key'], o['key'])
        write(kg, t, {q: np.concatenate([o[q], d[q][new]]) for q in o}, {'min_h': float(lo), 'windows': 0, 'mb': 0.0}, time.time(), flags)
        out['installed'] += 1; out['measurements'] += int(new.sum()); out['dropped'] += int((~k).sum())
        if not quiet and out['installed'] % 50 == 0:
            print('tree_slope install:', {q: v for q, v in out.items() if q != 'refused'}, flush=True)
    c.close()
    return out


def status() -> dict:
    r = runs(); s = lambda k: sum(v[k] or 0 for v in r)      # noqa: E731
    return {'rule': RULE_ID, 'metric': METRIC_ID, 'kgs': len(r), **{k: s(k) for k in ('n', 'n_medium', 'n_high', 'n_measured', 'n_open')},
            'h_max': max((v['h_max'] or 0 for v in r), default=None), 'h_max_ok': max((v['h_max_ok'] or 0 for v in r), default=None),
            'released_cells': len(_snapshot()['rej']), 'last': max((v['ts'] for v in r), default=None), 'db_bytes': _db_path().stat().st_size if r else 0}


def trace(lon: float, lat: float, radius_m: float = 6.0) -> list:
    """Everything the QC knows about the trees at a point, nearest first."""
    import cells_api as ca
    import h3
    import ne_trees as nt
    X, Y = ca._tf('EPSG:4326', 'EPSG:3035').transform(lon, lat); out = []; rec = {r['kg']: r for r in runs()}
    for c in h3.grid_disk(h3.latlng_to_cell(lat, lon, 10), 1):
        for q in ca._chunk_rows(np.array([h3.str_to_int(c)], np.uint64)):
            kg = q['kg']; ch = ca._load_chunk(kg, q, ca.header(kg), qa=False); hs, ci, d = nt._decode('trees', ch)
            if not hs.size:
                continue
            cen = ch.centres(); x = (cen[ci, 0] + d['dx']).astype(np.int32); y = (cen[ci, 1] + d['dy']).astype(np.int32)
            dist = np.hypot(x - X, y - Y); i = np.flatnonzero(dist <= radius_m); s9 = ch.obs['s90'][ci[i]]; cell = ch.ids[ci[i]]
            v = rows(kg, x[i], y[i], s9, cell); w = rows(kg, x[i], y[i], s9, raw=True); t1 = terrain_class(s9)
            f = lambda z: None if z != z else round(float(z), 2)   # noqa: E731
            nm = lambda z: None if z == UNRATED else RISKS[z]      # noqa: E731
            for a, j in enumerate(i.tolist()):
                out.append({'dist_m': round(float(dist[j]), 1), 'kg': kg, 'cell': f'{int(cell[a]):x}', 'x': int(x[j]), 'y': int(y[j]), 'h_m': float(hs[j]),
                            'h_risk': nm(v['risk'][a]), 'h_up_m': f(h_up(hs[j], v['loss'][a])), 'h_risk_source': SOURCES[int(v['src'][a])],
                            'before_verdict': nm(w['risk'][a]), 'cell_slope_p90': int(s9[a]), 'cell_slope_risk': nm(t1[a]), 'loss_m': f(v['loss'][a]),
                            'range4_m': f(v['range4'][a]), 'slope15_deg': f(v['slope15'][a]), 'rule': RULE_ID, 'run_ts': (rec.get(kg) or {}).get('ts')})
    return sorted(out, key=lambda r: r['dist_m'])


# === SECTION: CLI ===

if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--sync', action='store_true', help='run records + flags, local data only')
    ap.add_argument('--measure', action='store_true', help='also measure the uncertain apices on the 1 m BEV DTM')
    ap.add_argument('--topup', action='store_true', help='hourly: run records + 1 m measurement of moved / new trees')
    ap.add_argument('--kg', nargs='*', default=[]); ap.add_argument('--bbox', help='w,s,e,n (WGS84), with --kg --measure')
    ap.add_argument('--min-h', type=float, default=MIN_H); ap.add_argument('--every', action='store_true', help='measure outside BAND too (calibration)')
    ap.add_argument('--max-mb', type=float); ap.add_argument('--budget-s', type=float, default=3000.0)
    ap.add_argument('--no-flags', action='store_true', help='peers: keep the public flag store alone')
    ap.add_argument('--quiet', action='store_true'); ap.add_argument('--tree', help='lon,lat')
    ap.add_argument('--plan', action='store_true'); ap.add_argument('--install', nargs='*', default=[]); ap.add_argument('--status', action='store_true')
    a = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)
    box = None
    if a.bbox:
        from rasterio.warp import transform_bounds
        box = transform_bounds('EPSG:4326', 'EPSG:3035', *map(float, a.bbox.split(',')))
    for f in a.install:
        print(json.dumps(install(f, not a.no_flags, quiet=False)), flush=True)
    if a.plan:
        print(json.dumps(plan(a.min_h, a.kg or None)))
    elif a.kg:
        for k in a.kg:
            print(json.dumps(rate_kg(k, a.min_h, box, flags=not a.no_flags, every=a.every) if a.measure else sync_kg(k, a.min_h, not a.no_flags)), flush=True)
    elif a.topup:
        topup(a.budget_s, 40.0 if a.max_mb is None else a.max_mb, not a.no_flags, a.quiet)
    elif a.sync or a.measure:
        sync(a.min_h, a.budget_s, not a.no_flags, a.max_mb, a.measure, a.quiet)
    if a.tree:
        print(json.dumps(trace(*map(float, a.tree.split(','))), indent=1))
    if a.status:
        print(json.dumps(status()))

"""wire_mask — pixels of overhead wires in the 1 m BEV surface model, for the "trees" that are none.

A wire is a ridge 1-2 px wide, so it vanishes under a 5 x 5 m opening; a crown does not.  ``thin`` = surface minus
opening = height of the ridge above what lies right beside it (no terrain model needed).  A pixel counts as wire when
  1. it lies in the corridor of a known line (OpenStreetMap power line / cableway: only WHERE to look) or in a substation,
  2. thin >= 2 m,
  3. along the line, over 61 m, at least 60 % of the metres have a thin pixel (+-1 px) of similar height (>= 60 %):
     single trees fail this, but rows of narrow spruce tops sometimes pass, therefore
  4. each stretch (<= 100 m) has to prove itself against its own surroundings: the same test on parallel strips beside
     the line, clear of every other known line, must give <= 5 % of the pixels.  In forest most stretches fail; there
     nothing is hidden.  Rule #1 of ``ne_linear`` holds: rather a wire left in than a tree taken out.
     Thin pixels may fill at most 25 % of the strip: in a dense thicket they fill 30 % and more, and any line through it
     looks covered.
  5. in a proven stretch gappy wires count too (50 %), if that wider test also stays clean beside the line.
Built once on a VM (``--build``), no apices needed; the primary compares its apices with the mask (``ne_linear``), so
moved and new trees are covered without another run.  Store: ``data/wire_mask.sqlite``, one row per 1024 m unit.

    python3 wire_mask.py --lines at.json --build --workers 3      # resumable
    python3 wire_mask.py --status
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import zlib
from pathlib import Path

import numpy as np

ALGO = 'wm-1'
U = 1024                        # m, unit
HALF = {'line': 22, 'minor_line': 8, 'aerialway': 8}      # m, corridor half-width: outer conductor + map error
LAYERS = ('line', 'minor_line', 'aerialway', 'substation')
AERIAL = {'cable_car', 'gondola', 'chair_lift', 'mixed_lift', 'drag_lift', 't-bar', 'j-bar', 'platter', 'goods'}
SUB_MIN_M2 = 1000.0             # smaller substations are kiosks
OPEN = 5                        # px
THIN_MIN = 2.0                  # m
ALONG = 61                      # m
STRICT, WIDE = (0.6, 0.6), (0.5, 0.5)     # (share of metres covered, similar height)
BESIDE = (45, -45, 70, -70, 95, -95)      # m, side strips: the two nearest clear ones
CLEAN, DENSE = 0.05, 1.0        # side pixels / own pixels at most; own pixels per metre at least
FILL = 0.25                     # thin pixels / strip area at most
LEVELS = tuple(1.2 * 1.25 ** i for i in range(18))        # m, steps of "similar height"
MARGIN = 160                    # px around a unit: side strips + run along the line
NEAR, SHARE = 2, 0.6            # apex rule: thin >= SHARE * h within NEAR px


# === SECTION: rule (pure) ===

def thin(d: np.ndarray) -> np.ndarray:
    from scipy.ndimage import grey_opening
    ok = np.isfinite(d)
    if not ok.any():
        return np.zeros(d.shape, np.float32)
    d = np.where(ok, d, np.nan)
    lo = np.where(ok, d, 1e6); t = np.where(ok, d, 0) - np.where(ok, grey_opening(lo, (OPEN, OPEN)), 0)      # a hole never lowers its rim
    return np.where(ok & (t < 200) & (t > 0), t, 0).astype(np.float32)


def strip(th: np.ndarray, x0: float, y1: float, a, b, half: float, rule: tuple = STRICT) -> tuple:
    """(row, col) of the wire pixels along the segment a -> b; ``th`` has its north-west corner at x0, y1."""
    from scipy.ndimage import maximum_filter1d, uniform_filter1d
    a, b = np.asarray(a, float), np.asarray(b, float); L = float(np.hypot(*(b - a)))
    if L < 1:
        return np.zeros(0, int), np.zeros(0, int)
    u = (b - a) / L; pad = ALONG // 2; t = np.arange(-pad, L + pad + .01)[:, None]; s = np.arange(-half - 1, half + 1.01)[None]
    c = np.floor(a[0] + t * u[0] - s * u[1] - x0).astype(int); r = np.floor(y1 - (a[1] + t * u[1] + s * u[0])).astype(int)
    ok = (r >= 0) & (c >= 0) & (r < th.shape[0]) & (c < th.shape[1])
    v = np.where(ok, th[np.clip(r, 0, th.shape[0] - 1), np.clip(c, 0, th.shape[1] - 1)], 0)
    if v.max(initial=0) < THIN_MIN:
        return np.zeros(0, int), np.zeros(0, int)
    side = maximum_filter1d(v, 3, axis=1); hit = np.zeros(v.shape, bool)
    lev = np.searchsorted(LEVELS, rule[1] * v, 'right') - 1             # highest level <= rule[1] * own height
    for q in np.unique(lev[v >= THIN_MIN]).tolist():
        cov = uniform_filter1d((side >= LEVELS[max(q, 0)]).astype(np.float32), ALONG, axis=0, mode='constant')
        hit |= (lev == q) & (cov >= rule[0])
    hit &= ok & (v >= THIN_MIN)
    return r[hit], c[hit]


def _apart(a, b, c, d) -> float:
    """Smallest distance between two short segments (sampled, +-3 m)."""
    f = np.linspace(0, 1, 21)[:, None]; p, q = a + (b - a) * f, c + (d - c) * f
    return float(np.sqrt(((p[:, None] - q[None]) ** 2).sum(-1).min()))


def proven(th: np.ndarray, x0: float, y1: float, a, b, c: str, lines: list) -> tuple:
    """(row, col) of the wire pixels of one stretch, empty unless it stands out from its surroundings (rule 4, 5)."""
    none = np.zeros(0, int), np.zeros(0, int); L = float(np.hypot(*(b - a)))
    if L < 1:
        return none
    r, k = strip(th, x0, y1, a, b, HALF[c])
    if r.size < DENSE * L or strip(th, x0, y1, a, b, HALF[c], (0, 1e-9))[0].size > FILL * (L + ALONG) * (2 * HALF[c] + 3):
        return none
    n = np.array([-(b - a)[1], (b - a)[0]]) / L; mid = (a + b) / 2; side = []
    near = [(p, q, o) for p, q, o in lines if np.hypot(*((p + q) / 2 - mid)) < 260]
    for off in BESIDE:
        p, q = a + n * off, b + n * off
        if all(_apart(p, q, u, v) > HALF[c] + HALF[o] for u, v, o in near):
            side.append((p, q))
            if len(side) == 2:
                break
    if not side or max(strip(th, x0, y1, p, q, HALF[c])[0].size for p, q in side) > CLEAN * r.size:
        return none
    w = strip(th, x0, y1, a, b, HALF[c], WIDE)
    return w if max(strip(th, x0, y1, p, q, HALF[c], WIDE)[0].size for p, q in side) <= CLEAN * w[0].size else (r, k)


def on_wire(get, x, y, h) -> np.ndarray:
    """Which apices (integer metres, height) sit on a wire pixel.  ``get(i, j)`` -> u8 unit raster (m) or None."""
    x = np.asarray(x, np.int64); y = np.asarray(y, np.int64); best = np.zeros(x.size, np.uint8); cache = {}
    if not x.size:
        return np.zeros(0, bool)
    for dx in range(-NEAR, NEAR + 1):
        for dy in range(-NEAR, NEAR + 1):
            X, Y = x + dx, y - 1 + dy; k = (X // U) * 100_000 + Y // U          # pixel (r, c) covers x0+c .. , y1-r-1 .. : apex row = y1 - y
            for q in np.unique(k).tolist():
                if q not in cache:
                    cache[q] = get(q // 100_000, q % 100_000)
                m = cache[q]
                if m is not None:
                    j = np.flatnonzero(k == q); best[j] = np.maximum(best[j], m[U - 1 - Y[j] % U, X[j] % U])
    return best >= np.maximum(SHARE * np.asarray(h, float) - 0.5, 1)             # thin is stored rounded to 1 m


# === SECTION: lines ===

def pieces(path) -> tuple:
    """Overpass JSON -> ({unit: [(a, b, layer)]}, {unit: [polygon]}) in EPSG:3035, pieces <= 100 m."""
    from pyproj import Transformer
    from shapely.geometry import Polygon
    f = Transformer.from_crs(4326, 3035, always_xy=True); seg = {}; pol = {}
    for w in json.load(open(path))['elements']:
        t = w['tags']; p = t.get('power'); g = np.array(f.transform([q['lon'] for q in w['geometry']], [q['lat'] for q in w['geometry']])).T
        if p == 'substation':
            if len(g) >= 4:
                a = Polygon(g).buffer(0)
                if a.area >= SUB_MIN_M2:
                    x0, y0, x1, y1 = a.bounds
                    for i in range(int(x0 // U), int(x1 // U) + 1):
                        for j in range(int(y0 // U), int(y1 // U) + 1):
                            pol.setdefault((i, j), []).append(a)
            continue
        c = p if p in ('line', 'minor_line') else 'aerialway' if t.get('aerialway') in AERIAL else None
        if c is None:
            continue
        for a, b in zip(g[:-1], g[1:]):
            n = int(np.hypot(*(b - a)) // 100) + 1
            for q in range(n):
                s, e = a + (b - a) * q / n, a + (b - a) * (q + 1) / n; w_ = HALF[c]
                for i in range(int((min(s[0], e[0]) - w_) // U), int((max(s[0], e[0]) + w_) // U) + 1):
                    for j in range(int((min(s[1], e[1]) - w_) // U), int((max(s[1], e[1]) + w_) // U) + 1):
                        seg.setdefault((i, j), []).append((s, e, c))
    return seg, pol


def surface(R, box, seg, pol) -> np.ndarray:
    """DSM of the unit + margin, read only where a corridor runs (64 m steps; blocks stay in the RAM cache)."""
    S = 64; x0, y0, x1, y1 = box; n = (x1 - x0 + S - 1) // S; need = np.zeros((n, n), bool)
    for a, b, c in seg:
        L = float(np.hypot(*(b - a))); g = HALF[c] + 95 + 8
        for f in np.linspace(0, 1, int(L // 32) + 2):
            p = a + (b - a) * f; q = [int(v) for v in ((p[0] - g - x0) // S, (p[0] + g - x0) // S, (y1 - p[1] - g) // S, (y1 - p[1] + g) // S)]
            need[max(q[2], 0):max(q[3] + 1, 0), max(q[0], 0):max(q[1] + 1, 0)] = True
    for a in pol:
        bx = a.bounds; need[max(int((y1 - bx[3] - 8) // S), 0):max(int((y1 - bx[1] + 8) // S) + 1, 0), max(int((bx[0] - 8 - x0) // S), 0):max(int((bx[2] + 8 - x0) // S) + 1, 0)] = True
    out = np.full((y1 - y0, x1 - x0), np.nan, np.float32)
    for r in range(n):
        c = 0
        while c < n:
            if need[r, c]:
                e = c
                while e < n and need[r, e]:
                    e += 1
                w = (x0 + c * S, max(y1 - (r + 1) * S, y0), min(x0 + e * S, x1), y1 - r * S)
                try:
                    out[r * S:r * S + w[3] - w[1], c * S:c * S + w[2] - w[0]] = R.read('DSM', w)
                except ValueError:                      # no sheet there: outside Austria
                    pass
                c = e
            else:
                c += 1
    return out


def unit(R, i: int, j: int, seg, pol, others=()) -> tuple:
    """(u8 raster U x U: thin height in m, 0 = no wire; pixels per layer)."""
    box = (i * U - MARGIN, j * U - MARGIN, (i + 1) * U + MARGIN, (j + 1) * U + MARGIN)
    th = thin(surface(R, box, seg, pol)); m = np.zeros(th.shape, np.uint8); n = dict.fromkeys(LAYERS, 0)
    lines = [*seg, *others]
    for a, b, c in seg:
        r, k = proven(th, box[0], box[3], a, b, c, lines); n[c] += int((m[r, k] == 0).sum()); m[r, k] = np.clip(np.round(th[r, k]), 1, 255)
    if pol:
        from rasterio.features import rasterize
        from rasterio.transform import from_origin
        p = rasterize([(a, 1) for a in pol], th.shape, transform=from_origin(box[0], box[3], 1, 1)).astype(bool) & (th >= THIN_MIN) & (m == 0)
        n['substation'] = int(p.sum()); m[p] = np.clip(np.round(th[p]), 1, 255)
    return m[MARGIN:-MARGIN, MARGIN:-MARGIN], n


# === SECTION: store ===

def db_path() -> Path:
    return Path(os.environ.get('WIRE_MASK_DB') or Path(__file__).resolve().parent / 'data' / 'wire_mask.sqlite')


def _conn(write: bool = False):
    p = db_path()
    if not write:
        return sqlite3.connect(f'file:{p}?mode=ro', uri=True, timeout=10) if p.exists() else None
    c = sqlite3.connect(p, timeout=60); c.execute('PRAGMA journal_mode=WAL')
    c.execute('CREATE TABLE IF NOT EXISTS unit (i INT, j INT, n INT, layers TEXT, data BLOB, PRIMARY KEY (i, j)) WITHOUT ROWID')
    c.execute('CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)')
    return c


def pack(m: np.ndarray) -> bytes:
    k = np.flatnonzero(m).astype(np.int64)
    if not k.size:
        return b''
    d = np.diff(k, prepend=0).astype('<u4')                    # gaps: mostly 1 or one line further
    return zlib.compress(np.uint32(k.size).tobytes() + d.view('u1').reshape(-1, 4).T.tobytes() + m.ravel()[k].tobytes(), 9)


def unpack(b: bytes) -> np.ndarray | None:
    if not b:
        return None
    z = zlib.decompress(b); n = int(np.frombuffer(z, '<u4', 1)[0]); d = np.frombuffer(z, 'u1', 4 * n, 4).reshape(4, n).T.copy().view('<u4').ravel()
    m = np.zeros(U * U, np.uint8); m[np.cumsum(d.astype(np.int64))] = np.frombuffer(z, 'u1', n, 4 + 4 * n)
    return m.reshape(U, U)


def reader(cache: int = 64):
    """``get(i, j)`` over the store for :func:`on_wire`; None without a store."""
    from functools import lru_cache
    c = _conn() if tag() else None
    if c is None:
        return None
    if (c.execute("SELECT v FROM meta WHERE k='algo'").fetchone() or [None])[0] != ALGO:
        return None

    @lru_cache(cache)
    def get(i, j):
        r = c.execute('SELECT data FROM unit WHERE i=? AND j=?', (i, j)).fetchone()
        return unpack(r[0]) if r else None
    return get


_tag: dict = {'t': 0.0, 'v': ''}


def tag() -> str:
    """'' without a complete store, else its identity: part of the KG digest in ``ne_linear``, so installing a mask makes every KG due."""
    now = time.time()
    if now - _tag['t'] > 10:
        s = status() if db_path().exists() else {}
        _tag.update(t=now, v=f"~{s['algo']}.{s['pixels']}" if s.get('complete') else '')
    return _tag['v']


def status() -> dict:
    c = _conn()
    if c is None:
        return {'ready': False}
    m = dict(c.execute('SELECT k, v FROM meta')); n, px, by = c.execute('SELECT count(*), sum(n), sum(length(data)) FROM unit').fetchone()
    return {'ready': True, **m, 'units': n, 'complete': n >= int(m.get('units_total', 1 << 60)), 'pixels': px or 0, 'mb': round((by or 0) / 1e6, 1)}


_W: dict = {}


def _work(a):
    import tree_slope
    k, seg, pol = a
    if 'R' not in _W:
        os.environ.setdefault('GDAL_CACHEMAX', '128'); _W['R'] = tree_slope.Rasters()
    if len(_W['R'].ds) > 6:
        _W['R'].close()
    try:
        m, n = unit(_W['R'], *k, seg, pol)
        return k, int((m > 0).sum()), n, pack(m), None
    except Exception as e:  # noqa: BLE001 — stays open, the next run takes it
        return k, 0, {}, b'', f'{type(e).__name__}: {e}'


def build(lines, workers: int = 3, limit: int | None = None) -> bool:
    import multiprocessing as mp
    seg, pol = pieces(lines); c = _conn(True); keys = sorted(set(seg) | set(pol), key=lambda k: (k[0] // 8, k[1] // 8, k))
    old = dict(c.execute('SELECT k, v FROM meta'))
    if old.get('algo', ALGO) != ALGO:
        raise SystemExit(f'store of {old["algo"]}: move it away first')
    src = json.load(open(lines)).get('osm3s', {}).get('timestamp_osm_base', '')
    with c:
        c.executemany('INSERT OR REPLACE INTO meta VALUES (?,?)', [('algo', ALGO), ('units_total', str(len(keys))), ('lines', f'OpenStreetMap contributors (ODbL), {src}'),
                      ('surface', 'BEV ALS DSM 1 m (CC BY 4.0)')])
    have = set(c.execute('SELECT i, j FROM unit')); todo = [(k, seg.get(k, []), pol.get(k, [])) for k in keys if k not in have][:limit]
    # high-voltage lines first: most of the false trees
    todo.sort(key=lambda t: not any(s[2] == 'line' for s in t[1]) and not t[2]); t0 = time.time(); bad = 0; px = 0
    print(f'{len(keys)} units, {len(todo)} to do', flush=True)
    with mp.get_context('spawn').Pool(workers, maxtasksperchild=400) as pool:
        for q, (k, n, by, b, err) in enumerate(pool.imap_unordered(_work, todo, 4), 1):
            if err:
                bad += 1; print(k, err, flush=True)
            else:
                px += n
                with c:
                    c.execute('INSERT OR REPLACE INTO unit VALUES (?,?,?,?,?)', (*k, n, json.dumps(by), b))
            if q % 200 == 0 or q == len(todo):
                s = time.time() - t0; print(f'{time.strftime("%F %T")} {q}/{len(todo)} units, {px / 1e6:.1f} M wire pixels, {bad} failed, {s / 3600:.2f} h, about {s / q * (len(todo) - q) / 3600:.1f} h left', flush=True)
    c.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    return bad == 0


if __name__ == '__main__':
    a = sys.argv[1:]; val = lambda k, d=None: a[a.index(k) + 1] if k in a else d              # noqa: E731
    if '--build' in a:
        sys.exit(0 if build(val('--lines'), int(val('--workers', 3)), int(val('--limit', 0)) or None) else 1)
    print(json.dumps(status(), indent=1))

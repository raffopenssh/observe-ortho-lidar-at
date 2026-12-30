"""wire_mask — pixels of overhead wires in the 1 m BEV surface model, for the "trees" that are none.

A wire is a ridge 1-2 px wide, so it vanishes under a 5 x 5 m opening; a crown does not.  ``thin`` = surface minus
opening = height of the ridge above what lies right beside it (no terrain model needed).  A pixel counts as wire when
  1. it lies in the corridor of a known line (OpenStreetMap power line / cableway: only WHERE to look);
     substations are left out: there the rule took 12 % of the trees of comparison areas,
  2. thin >= 2 m, and nothing but air below: under an 11 x 11 m opening the ridge is not much higher (thin >= 70 % of that).
     Tops of a hedge or a wood stand on a body of canopy and fail this,
  3. along the line, over 61 m, at least 60 % of the metres have a thin pixel (+-1 px) of similar height (>= 60 %):
     single trees fail this, but rows of narrow spruce tops sometimes pass, therefore
  4. each stretch (<= 100 m) has to prove itself against its own surroundings: the same test on parallel strips beside
     the line, clear of every other known line, must give <= 5 % of the pixels.  In forest most stretches fail; there
     nothing is hidden.  Rule #1 of ``ne_linear`` holds: rather a wire left in than a tree taken out.
     Thin pixels (before test 2) may fill at most 30 % of the strip: in a dense thicket they fill more, and any line through it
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
import threading
import time
import zlib
from pathlib import Path

import numpy as np

ALGO = 'wm-1'
U = 1024                        # m, unit
HALF = {'line': 22, 'minor_line': 8, 'aerialway': 8}      # m, corridor half-width: outer conductor + map error
LAYERS = ('line', 'minor_line', 'aerialway')
AERIAL = {'cable_car', 'gondola', 'chair_lift', 'mixed_lift', 'drag_lift', 't-bar', 'j-bar', 'platter', 'goods'}
OPEN, BODY, AIR = 5, 11, 0.7    # px, px; thin / height over the wider opening at least
THIN_MIN = 2.0                  # m
ALONG = 61                      # m
STRICT, WIDE, ANY = (0.6, 0.6), (0.5, 0.5), (0, 1e-9)     # (share of metres covered, similar height)
BESIDE = (45, -45, 70, -70, 95, -95)      # m, side strips: the two nearest clear ones
CLEAN, DENSE = 0.05, 1.0        # side pixels / own pixels at most; own pixels per metre at least
FILL = 0.30                     # thin pixels / strip area at most
LEVELS = tuple(1.2 * 1.25 ** i for i in range(18))        # m, steps of "similar height"
MARGIN = 160                    # px around a unit: side strips + run along the line
NEAR, SHARE = 2, 0.6            # apex rule: thin >= SHARE * h within NEAR px


# === SECTION: rule (pure) ===

def thin(d: np.ndarray, raw: bool = False):
    """Height of the ridges, 0 where canopy lies below; ``raw``: also the picture before that second test (for FILL)."""
    from scipy.ndimage import grey_opening
    ok = np.isfinite(d)
    if not ok.any():
        return (np.zeros(d.shape, np.float32),) * 2 if raw else np.zeros(d.shape, np.float32)
    lo = np.where(ok, d, 1e6); z = np.where(ok, d, 0)                            # a hole never lowers its rim
    t, w = (np.where(ok, z - np.where(ok, grey_opening(lo, (q, q)), 0), 0) for q in (OPEN, BODY))
    t = np.where((t < 200) & (t > 0), t, 0).astype(np.float32); air = np.where(t >= AIR * w, t, 0)
    return (air, t) if raw else air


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


def wirelike(th: np.ndarray, raw: np.ndarray, x0: float, y1: float, a, b, c: str):
    """Rule 1-3 and FILL on the line itself: (row, col) or None.  Needs no side strips; most stretches end here."""
    L = float(np.hypot(*(b - a)))
    if L < 1 or strip(th, x0, y1, a, b, HALF[c], ANY)[0].size < DENSE * L or strip(raw, x0, y1, a, b, HALF[c], ANY)[0].size > FILL * (L + ALONG) * (2 * HALF[c] + 3):
        return None
    r, k = strip(th, x0, y1, a, b, HALF[c])
    return (r, k) if r.size >= DENSE * L else None


def beside(a, b, c: str, lines: list) -> list:
    """The two nearest side strips clear of every known line."""
    n = np.array([-(b - a)[1], (b - a)[0]]) / float(np.hypot(*(b - a))); mid = (a + b) / 2; side = []
    near = [(p, q, o) for p, q, o in lines if np.hypot(*((p + q) / 2 - mid)) < 260]
    for off in BESIDE:
        p, q = a + n * off, b + n * off
        if all(_apart(p, q, u, v) > HALF[c] + HALF[o] for u, v, o in near):
            side.append((p, q))
            if len(side) == 2:
                break
    return side


def proven(th: np.ndarray, x0: float, y1: float, a, b, c: str, lines: list, raw: np.ndarray) -> tuple:
    """(row, col) of the wire pixels of one stretch, empty unless it stands out from its surroundings (rule 4, 5)."""
    none = np.zeros(0, int), np.zeros(0, int); own = wirelike(th, raw, x0, y1, a, b, c); side = beside(a, b, c, lines) if own else []
    if not side or max(strip(th, x0, y1, p, q, HALF[c])[0].size for p, q in side) > CLEAN * own[0].size:
        return none
    w = strip(th, x0, y1, a, b, HALF[c], WIDE)
    return w if max(strip(th, x0, y1, p, q, HALF[c], WIDE)[0].size for p, q in side) <= CLEAN * w[0].size else own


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

def pieces(path) -> dict:
    """Overpass JSON -> {unit: [(a, b, layer)]} in EPSG:3035, pieces <= 100 m."""
    from pyproj import Transformer
    f = Transformer.from_crs(4326, 3035, always_xy=True); seg = {}
    for w in json.load(open(path))['elements']:
        t = w['tags']; p = t.get('power'); g = np.array(f.transform([q['lon'] for q in w['geometry']], [q['lat'] for q in w['geometry']])).T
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
    return seg


S = 64                          # m, read step
_CPU = threading.Lock()         # one unit computes, the others download: threads cost little memory


class Surface:
    """DSM of a unit + margin, read only where asked (S steps; GDAL keeps the blocks), and its thin picture."""

    def __init__(self, R, box):
        self.R, self.box = R, box; h, w = box[3] - box[1], box[2] - box[0]
        self.n = (w + S - 1) // S; self.have = np.zeros((self.n, self.n), bool)
        self.d = np.full((h, w), np.nan, np.float32); self.th = np.zeros((h, w), np.float32); self.raw = np.zeros((h, w), np.float32)

    def add(self, seg, reach) -> None:
        """Read all within ``reach`` m of the segments (a, b) and bring ``th`` / ``raw`` up to date."""
        x0, _, _, y1 = self.box; need = np.zeros_like(self.have); n = self.n
        for (a, b), g in zip(seg, reach):
            for f in np.linspace(0, 1, int(np.hypot(*(b - a)) // 32) + 2):
                p = a + (b - a) * f; q = [int(v) for v in ((p[0] - g - x0) // S, (p[0] + g - x0) // S, (y1 - p[1] - g) // S, (y1 - p[1] + g) // S)]
                need[max(q[2], 0):max(q[3] + 1, 0), max(q[0], 0):max(q[1] + 1, 0)] = True
        need &= ~self.have
        if not need.any():
            return
        jobs = []
        for r in range(n):
            c = 0
            while c < n:
                if need[r, c]:
                    e = c
                    while e < n and need[r, e]:
                        e += 1
                    jobs.append((r, c, (x0 + c * S, max(y1 - (r + 1) * S, self.box[1]), min(x0 + e * S, self.box[2]), y1 - r * S))); c = e
                else:
                    c += 1
        if hasattr(self.R, 'want'):                     # bev_blocks: send for all of it at once
            self.R.want([('DSM', w) for _, _, w in jobs])
        for r, c, w in jobs:
            try:
                self.d[r * S:r * S + w[3] - w[1], c * S:c * S + w[2] - w[0]] = self.R.read('DSM', w)
            except ValueError:                          # no sheet there: outside Austria
                pass
        with _CPU:
            self._thin(need)

    def _thin(self, need) -> None:
        n = self.n; self.have |= need; e = 2 * BODY; h, w = self.d.shape                   # what an opening can see
        t = need.copy(); t[1:] |= need[:-1]; t[:-1] |= need[1:]; u = t.copy(); t[:, 1:] |= u[:, :-1]; t[:, :-1] |= u[:, 1:]; t &= self.have
        for r in range(0, n, 4):
            for c in range(0, n, 4):
                k = np.argwhere(t[r:r + 4, c:c + 4])
                if k.size:
                    (r0, c0), (r1, c1) = k.min(0) * S + (r * S, c * S), (k.max(0) + 1) * S + (r * S, c * S)
                    y, x = max(r0 - e, 0), max(c0 - e, 0); q = thin(self.d[y:min(r1 + e, h), x:min(c1 + e, w)], True); z = np.s_[r0 - y:min(r1, h) - y, c0 - x:min(c1, w) - x]
                    self.th[r0:r1, c0:c1], self.raw[r0:r1, c0:c1] = q[0][z], q[1][z]


def unit(R, i: int, j: int, seg, others=()) -> tuple:
    """(u8 raster U x U: thin height in m, 0 = no wire; pixels per layer).  The side strips are read only for
    stretches that look like a wire: less traffic, same result."""
    box = (i * U - MARGIN, j * U - MARGIN, (i + 1) * U + MARGIN, (j + 1) * U + MARGIN); m = np.zeros((U + 2 * MARGIN,) * 2, np.uint8)
    s = Surface(R, box); n = dict.fromkeys(LAYERS, 0); lines = [*seg, *others]; X, Y = box[0], box[3]
    s.add([(a, b) for a, b, _ in seg], [max(HALF[c] + 2, ALONG // 2 + 1) + 2 * BODY for _, _, c in seg])
    with _CPU:
        good = [(a, b, c) for a, b, c in seg if wirelike(s.th, s.raw, X, Y, a, b, c)]
    if good:
        side = [(p, q, c) for a, b, c in good for p, q in beside(a, b, c, lines)]
        s.add([(p, q) for p, q, _ in side], [max(HALF[c] + 2, ALONG // 2 + 1) + 2 * BODY for _, _, c in side])
    for a, b, c in good:
        with _CPU:
            r, k = proven(s.th, X, Y, a, b, c, lines, s.raw)
        n[c] += int((m[r, k] == 0).sum()); m[r, k] = np.clip(np.round(s.th[r, k]), 1, 255)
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


THREADS = int(os.environ.get('WIRE_THREADS') or 8)         # per process: most of the time is waiting for the network
_W = None


def _one(a):
    k, seg = a
    try:
        m, n = unit(_W, *k, seg)
        return k, int((m > 0).sum()), n, pack(m), None
    except Exception as e:  # noqa: BLE001 — stays open, the next run takes it
        return k, 0, {}, b'', f'{type(e).__name__}: {e}'


def _work(chunk):
    """Neighbouring units side by side in threads (GDAL and scipy release the GIL), one block cache for all."""
    global _W, _POOL
    if _W is None:
        from concurrent.futures import ThreadPoolExecutor
        import bev_blocks
        _POOL = ThreadPoolExecutor(THREADS); _W = bev_blocks.Blocks(threads=int(os.environ.get('WIRE_LOADS') or 12), cache_mb=200)
    return list(_POOL.map(_one, chunk))


def build(lines, workers: int = 3, limit: int | None = None) -> bool:
    import multiprocessing as mp
    seg = pieces(lines); c = _conn(True); keys = sorted(seg, key=lambda k: (k[0] // 8, k[1] // 8, k))
    old = dict(c.execute('SELECT k, v FROM meta'))
    if old.get('algo', ALGO) != ALGO:
        raise SystemExit(f'store of {old["algo"]}: move it away first')
    src = json.load(open(lines)).get('osm3s', {}).get('timestamp_osm_base', '')
    with c:
        c.executemany('INSERT OR REPLACE INTO meta VALUES (?,?)', [('algo', ALGO), ('units_total', str(len(keys))), ('lines', f'OpenStreetMap contributors (ODbL), {src}'),
                      ('surface', 'BEV ALS DSM 1 m (CC BY 4.0)')])
    have = set(c.execute('SELECT i, j FROM unit')); todo = [(k, seg[k]) for k in keys if k not in have][:limit]
    # high-voltage lines first: most of the false trees
    todo.sort(key=lambda t: not any(s[2] == 'line' for s in t[1])); t0 = time.time(); bad = 0; px = 0
    print(f'{len(keys)} units, {len(todo)} to do', flush=True)
    chunks = [todo[q:q + 4 * THREADS] for q in range(0, len(todo), 4 * THREADS)]
    with mp.get_context('spawn').Pool(workers, maxtasksperchild=30) as pool:
        for q, (k, n, by, b, err) in enumerate((r for rs in pool.imap_unordered(_work, chunks) for r in rs), 1):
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

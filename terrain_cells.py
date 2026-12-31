"""terrain_cells — four columns per H3 res-12 cell from the 1 m DTM: signs of man-made relief, not proof (docs/terrain-tiles.md).

    bench_pct   % of the cell on level strips 2.5-12 m wide: own slope < 10 deg, surroundings (31 m window, without the strip) > 15 deg
    ditch_pct   % in narrow hollows: >= 0.3 m deep, at most 8 m wide (closing with an octagon of 9 m), connected over >= 25 m
    hollow_pct  % in closed hollows (no outflow) that are >= 0.3 m deep somewhere
    micro_cm    RMS of d = DTM minus its mean in a 9 m radius, cm

Measured on the 1 m grid across cell borders, then shared out: every 2 m square goes to the cell its centre lies in.  A cell belongs to
the block that holds its centre, so it is complete in one block.  Called by ``terrain_tiles.unit_1m`` with the DTM it has read anyway.
"""
from __future__ import annotations

import ctypes
import functools
import math
import os
import subprocess
import tempfile
import zlib
from pathlib import Path

import numpy as np

RES, PARENT = 12, 7
NCH = 7 ** (RES - PARENT)                       # 16,807 children of a res-7 cell
COLS = (('bench_pct', np.uint8, 255), ('ditch_pct', np.uint8, 255), ('hollow_pct', np.uint8, 255), ('micro_cm', np.uint16, 65535))
RAW = COLS + (('hollow_deep_pct', np.uint8, 255),)          # unit blobs only: the part of hollow_pct that is itself >= 0.3 m deep (merge --deep)
MARGIN = 130                                    # m read around a block: hollows and ditches up to about this size are seen whole


@functools.lru_cache(1)
def _lib():
    so = Path(tempfile.gettempdir()) / f'terrain_cells_{os.getuid()}_{os.getpid()}.so'
    subprocess.check_call(['gcc', '-O2', '-shared', '-fPIC', '-o', str(so), str(Path(__file__).with_name('terrain_cells.c'))]); r = ctypes.CDLL(str(so)); so.unlink()
    return r


# === SECTION: signs on the 1 m grid (pure) ===

def hollows(z: np.ndarray, deep: float = 0.3) -> tuple:
    """(whole hollows that are *deep* somewhere, their deep part)."""
    from scipy.ndimage import label
    q = np.ascontiguousarray(np.round((z - z.min()) * 100).astype(np.int32)); w = np.empty_like(q); p = ctypes.c_void_p
    if _lib().flood(q.ctypes.data_as(p), w.ctypes.data_as(p), *q.shape, int(q.max()) + 2):
        raise MemoryError('flood')
    d = w - q; lb, n = label(d > 0, np.ones((3, 3))); ok = np.zeros(n + 1, bool); ok[lb[d >= round(deep * 100)]] = True; ok[0] = False
    return ok[lb], d >= round(deep * 100)


def _spread(a: np.ndarray, op) -> np.ndarray:
    """Dilation (np.maximum) or erosion (np.minimum) with an octagon 9 px across: square 5 x 5, then twice the 4-neighbours."""
    from scipy.ndimage import maximum_filter, minimum_filter
    a = (maximum_filter if op is np.maximum else minimum_filter)(a, 5, mode='nearest')
    for _ in range(2):
        b = a.copy(); op(b[1:], a[:-1], out=b[1:]); op(b[:-1], a[1:], out=b[:-1]); op(b[:, 1:], a[:, :-1], out=b[:, 1:]); op(b[:, :-1], a[:, 1:], out=b[:, :-1]); a = b
    return a


def ditches(z: np.ndarray, deep: float = 0.3, long: float = 25) -> np.ndarray:
    from scipy.ndimage import find_objects, label
    m = _spread(_spread(z, np.maximum), np.minimum) - z >= deep; lb, n = label(m, np.ones((3, 3)))
    ln = np.array([0.0] + [math.hypot(a.stop - a.start, b.stop - b.start) for a, b in find_objects(lb)])
    return ln[lb] >= long


def benches(slope: np.ndarray) -> np.ndarray:
    from scipy.ndimage import distance_transform_edt as edt, uniform_filter
    lev = slope < 10
    if lev.all() or not lev.any():
        return np.zeros(lev.shape, bool)
    e = edt(lev).astype(np.float32); keep = lev & (edt(e <= 1.5) <= 1.5)                    # at least 3 px wide
    if (e > 6.5).any():
        keep &= edt(e <= 6.5) > 6.5                                                        # not part of a level area over 12 m wide
    o = (~keep).astype(np.float32); f = lambda a: uniform_filter(a, 31, mode='nearest')    # noqa: E731
    return keep & (f(slope * o) > 15 * np.maximum(f(o), 1e-3))


# === SECTION: cells ===

def lattice(E: np.ndarray, N: np.ndarray, reach: float) -> tuple:
    """(ids, centre E, centre N, find) of the cells within *reach* m of the middle of the points; find(E, N) = index into ids.
    H3 is a hexagon lattice with a smooth distortion: local i, j are cubic polynomials of E, N over a few km."""
    import h3
    from pyproj import Transformer
    e0, n0 = float(E.mean()), float(N.mean()); lon, lat = Transformer.from_crs(3035, 4326, always_xy=True).transform(e0, n0)
    o = h3.latlng_to_cell(lat, lon, RES); c = h3.grid_disk(o, int(reach / 15.5) + 2); ij = np.array([h3.cell_to_local_ij(o, x) for x in c]); ll = np.array([h3.cell_to_latlng(x) for x in c])
    X, Y = Transformer.from_crs(4326, 3035, always_xy=True).transform(ll[:, 1], ll[:, 0]); ids = np.array([h3.str_to_int(x) for x in c], np.uint64)
    P = lambda a, b: [np.ones_like(a), a, b, a * a, a * b, b * b, a ** 3, a * a * b, a * b * b, b ** 3]          # noqa: E731
    ij = ij - ij.min(0)                           # local i, j are large numbers: keep the fractions exact
    k = np.linalg.lstsq(np.stack(P((X - e0) / 1e3, (Y - n0) / 1e3), 1), ij, rcond=None)[0]; T = np.full(ij.max(0) + 1, -1, np.int32); T[tuple(ij.T)] = np.arange(len(c))

    def grid(e, n):
        """find() for the grid of the columns e and the rows n: the cubic is one in e with coefficients per row."""
        a, b = ((v - o_) / 1e3 for v, o_ in ((e, e0), (n, n0))); one = np.ones_like(b); K = lambda c: (c[0] * one + c[2] * b + c[5] * b * b + c[9] * b ** 3, c[1] * one + c[4] * b + c[8] * b * b, c[3] * one + c[6] * 0 + c[7] * b, c[6] * one)       # noqa: E731
        A = np.stack([np.ones_like(a), a, a * a, a ** 3]).astype(np.float32); f = lambda c: np.stack(K(c), 1).astype(np.float32) @ A           # noqa: E731
        return look(f(k[:, 0]), f(k[:, 1]))

    def look(i, j):
        q, r = i, -j; s = -q - r; Q, R, S = np.round(q), np.round(r), np.round(s); dq, dr, ds = abs(Q - q), abs(R - r), abs(S - s)           # cube rounding
        u = (dq > dr) & (dq > ds); v = ~u & (dr > ds); Q = np.where(u, -R - S, Q); R = np.where(v, -Q - S, R)
        i, j = Q.astype(np.int32), (-R).astype(np.int32); g = (i >= 0) & (j >= 0) & (i < T.shape[0]) & (j < T.shape[1])
        return np.where(g, T[np.where(g, i, 0), np.where(g, j, 0)], -1)

    def find(e, n):
        a, b = (np.asarray(v, np.float64) for v in ((e - e0) / 1e3, (n - n0) / 1e3)); i = j = 0
        for t, ci, cj in zip(P(a, b), k[:, 0], k[:, 1]):
            i = i + ci * t; j = j + cj * t
        return look(i, j)
    find.grid = grid
    return ids, X, Y, find, ll


def block(pre: dict, box, own) -> tuple:
    """(ids, {column: values}) of the cells with ``own(lon, lat, E, N)``; *pre*: what
    ``terrain_tiles.base_block`` kept (z, slope, d, bad), covering *box* at 1 m, pixel (0, 0) centred on (box[0], box[3])."""
    z, s, d, bad = pre['z'].astype(np.float32), pre['slope'], pre['d'], pre['bad']; R, C = (n - n % 2 for n in z.shape)
    two = lambda a: a[:R, :C].reshape(R // 2, 2, C // 2, 2).mean((1, 3), dtype=np.float32).ravel()          # noqa: E731
    E, N = np.meshgrid(box[0] + 0.5 + 2.0 * np.arange(C // 2), box[3] - 0.5 - 2.0 * np.arange(R // 2)); ids, X, Y, find, ll = lattice(E, N, math.hypot(R, C) / 2 - MARGIN + 40)
    at = find.grid(E[0], N[:, 0]).ravel(); g = at >= 0; cnt = lambda a: np.bincount(at[g], a[g], ids.size)         # noqa: E731
    ok = two(~bad); n = cnt(ok); full = np.bincount(at[g], minlength=ids.size); mine = own(ll[:, 1], ll[:, 0], X, Y) & (full > 0); null = (n * 2 < full)[mine]; out = {}; hol, dp = hollows(z)
    for (name, t, no), a in zip(RAW, (benches(s), ditches(z), hol, d * d, dp)):
        v = cnt(two(a) * ok)[mine] / np.maximum(n[mine], 1e-6); v = np.sqrt(v) * 100 if name == 'micro_cm' else v * 100
        out[name] = np.where(null, no, np.clip(np.round(v), 0, no - 1 if t is np.uint16 else 100)).astype(t)
    return ids[mine], out


# === SECTION: store ===

def pos(ids: np.ndarray) -> tuple:
    """(res-7 parent, position 0..16806 among its children): base-7 number of the digits 8..12."""
    ids = ids.astype(np.uint64); p = np.zeros(ids.shape, np.int64)
    for r in range(PARENT + 1, RES + 1):
        p = p * 7 + (ids >> np.uint64(3 * (15 - r)) & np.uint64(7)).astype(np.int64)
    low = np.uint64((1 << 3 * (15 - PARENT)) - 1); par = (ids & ~(np.uint64(15) << np.uint64(52))) | np.uint64(PARENT) << np.uint64(52) | low
    return par, p


def pack(ids: np.ndarray, cols: dict) -> bytes:
    o = np.argsort(ids); par, p = pos(ids[o]); u, k = np.unique(par, return_inverse=True); q = k * NCH + p
    raw = np.array([len(u), len(q)], '<u4').tobytes() + u.astype('<u8').tobytes() + np.diff(q, prepend=0).astype('<u4').view(np.uint8).reshape(-1, 4).T.tobytes()
    return zlib.compress(raw + b''.join(cols[n][o].astype(np.dtype(t).newbyteorder('<')).tobytes() for n, t, _ in RAW), 6)


def unpack(b: bytes) -> tuple:
    b = zlib.decompress(b); nu, n = np.frombuffer(b, '<u4', 2); u = np.frombuffer(b, '<u8', nu, 8); at = 8 + 8 * int(nu)
    q = np.ascontiguousarray(np.frombuffer(b, np.uint8, 4 * n, at).reshape(4, -1).T).view('<u4').ravel().astype(np.int64).cumsum(); at += 4 * int(n); out = {}
    for name, t, _ in RAW:
        d = np.dtype(t).newbyteorder('<'); out[name] = np.frombuffer(b, d, n, at); at += int(n) * d.itemsize
    return u, q // NCH, q % NCH, out


# === SECTION: national table (one row per res-7 parent) ===

def raw_path() -> Path:
    """Unit blobs written by the tile run."""
    return Path(os.environ.get('TERRAIN_TILES_DIR') or Path(__file__).resolve().parent / 'data') / 'terrain_cells.sqlite'


def table_path() -> Path:
    return Path(os.environ.get('TERRAIN_CELLS_DB') or Path(__file__).resolve().parent / 'data' / 'terrain_cells_h3.sqlite')


def _planes(cols: dict) -> bytes:
    """The four columns one after the other, 16,807 values each; u16 as low bytes, then high bytes."""
    return b''.join(cols[n].tobytes() if t is np.uint8 else cols[n].astype('<u2').view(np.uint8).reshape(-1, 2).T.tobytes() for n, t, _ in COLS)


def merge(units_total: int, deep: bool = False) -> dict:
    """Unit blobs -> table, written beside and renamed when whole.  *deep*: hollow_pct counts only what is itself >= 0.3 m deep."""
    import json
    import sqlite3
    import time
    src = sqlite3.connect(f'file:{raw_path()}?mode=ro', uri=True); n, bad = src.execute('SELECT count(*), sum(error IS NOT NULL) FROM unit').fetchone(); part = table_path().with_suffix('.part'); part.unlink(missing_ok=True)
    if n != units_total or bad:
        raise SystemExit(f'{n} of {units_total} units, {bad} with errors')
    c = sqlite3.connect(part); c.execute('PRAGMA page_size=4096'); c.execute('CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)'); c.execute('CREATE TABLE cell7 (id INTEGER PRIMARY KEY, data BLOB NOT NULL)'); c.execute('CREATE TABLE piece (p INTEGER, u INTEGER, a INTEGER, b INTEGER)')
    for u, d in src.execute('SELECT id, data FROM unit WHERE data IS NOT NULL'):
        par, k, _, _ = unpack(d); at = np.flatnonzero(np.diff(k, prepend=-1)).tolist() + [k.size]
        c.executemany('INSERT INTO piece VALUES (?,?,?,?)', [(int(par[k[a]]), u, a, b) for a, b in zip(at, at[1:])])
    c.execute('CREATE INDEX pi ON piece (p)'); dup = cells = 0; stat = {n_: [0, 0] for n_, _, _ in COLS}; get = functools.lru_cache(24)(lambda u: unpack(src.execute('SELECT data FROM unit WHERE id=?', (u,)).fetchone()[0]))
    for (p,) in c.execute('SELECT DISTINCT p FROM piece ORDER BY p').fetchall():
        full = {n_: np.full(NCH, no, t) for n_, t, no in COLS}; seen = np.zeros(NCH, np.uint8)
        for u, a, b in c.execute('SELECT u, a, b FROM piece WHERE p=?', (p,)).fetchall():
            _, _, q, cols = get(u); q = q[a:b]; seen[q] += 1
            for n_ in full:
                full[n_][q] = cols['hollow_deep_pct' if deep and n_ == 'hollow_pct' else n_][a:b]
        dup += int((seen > 1).sum()); cells += int((seen > 0).sum()); c.execute('INSERT INTO cell7 VALUES (?,?)', (p, zlib.compress(_planes(full), 6)))
        for n_, _, no in COLS:
            v = full[n_][full[n_] != no]; stat[n_][0] += v.size; stat[n_][1] += int((v > 0).sum())
    if dup:
        raise SystemExit(f'{dup} cells came from two blocks')
    c.execute('DROP TABLE piece'); doc = {'hollow_pct': 'deep part' if deep else 'whole hollow', 'cells': cells, 'with_value': {k: v[0] for k, v in stat.items()}, 'above_zero': {k: v[1] for k, v in stat.items()}, 'built_at': int(time.time())}
    doc['version'] = f'{zlib.crc32(json.dumps(doc, sort_keys=True).encode()):08x}'; c.execute('INSERT INTO meta VALUES (?,?)', ('doc', json.dumps(doc))); c.commit(); c.execute('VACUUM'); c.close(); os.replace(part, table_path())
    return doc


@functools.lru_cache(1)
def table() -> dict | None:
    """The table's description, None when it is not installed.  Read once per process: a new table needs a restart."""
    import json
    import sqlite3
    try:
        c = sqlite3.connect(f'file:{table_path()}?mode=ro', uri=True)
        try:
            return json.loads(c.execute("SELECT v FROM meta WHERE k='doc'").fetchone()[0])
        finally:
            c.close()
    except (sqlite3.Error, TypeError, ValueError):
        return None


@functools.lru_cache(64)
def _parent(p: int):
    import sqlite3
    c = sqlite3.connect(f'file:{table_path()}?mode=ro', uri=True, timeout=5)
    try:
        r = c.execute('SELECT data FROM cell7 WHERE id=?', (p,)).fetchone()
    finally:
        c.close()
    return None if r is None else np.frombuffer(zlib.decompress(r[0]), np.uint8).reshape(5, NCH)


def lookup(ids: np.ndarray, names) -> dict:
    """Columns for res-12 ids; null (255, 65535) where there is no terrain."""
    par, q = pos(np.asarray(ids)); out = {n: np.full(q.size, no, t) for n, t, no in COLS if n in names}
    for p in np.unique(par):
        d = _parent(int(p)); m = par == p
        if d is not None:
            for k, (n, _, _) in enumerate(COLS):
                if n in out:
                    out[n][m] = d[k][q[m]] if k < 3 else d[3][q[m]].astype(np.uint16) | d[4][q[m]].astype(np.uint16) << 8
    return out


if __name__ == '__main__':
    import argparse
    import json
    a = argparse.ArgumentParser(description=__doc__.split('\n')[0]); a.add_argument('--merge', type=int, metavar='UNITS', help='unit blobs -> table; UNITS = 2125 for Austria'); a.add_argument('--deep', action='store_true', help='hollow_pct: only the part >= 0.3 m deep'); o = a.parse_args()
    print(json.dumps(merge(o.merge, o.deep) if o.merge else table(), indent=1))

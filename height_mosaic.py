"""height_mosaic — HEIGHT MOSAIC (Höhenmosaik): do tall and short trees stand side by side?

    mosaic  = semivariance of tree heights between trees < 8 m apart / variance of all heights in the stand
    stand_h = height of the stand's tall trees, m (95th percentile, slope-corrected)

Near 0: neighbours are alike (even stand, or separate blocks of equal height).  Near 1: a neighbour differs
as much as any other tree of the stand.  Two measurements, no classes, no score, no training data.
It describes the STRUCTURE of a forest, not its age — never label it age / naturalness / old growth.

Definition (normative; ``docs/height-mosaic.md``).  Trees = the default /trees/bbox set, h >= 3 m; h_risk
high is left out and counted.  One value per H3 res-11 cell from the cell + 3 rings (37 cells, ~8 ha).

How it is computed — everything is an integer sum, so the cut into units / tiles leaves no trace:

  collect()        one pass over the trees of a unit of the national build (``cells_national``: same
                   chunks as served, same apices, same units) -> per res-11 cell: tree heights (sorted
                   quarter metres = n, sum_h, sum_h2 and the histogram in 1 byte per tree), n_risk, pair
                   sums, slope and crown sums.  Trees that may have a partner in another unit are kept
                   as the unit's RIM.  Stored once per unit (``data/ne/mosaic/parts``).
  compute_block()  one res-6 hexagon of output cells (~36 km2) on the dense H3 lattice: adds the pairs
                   that cross units (rim x rim, each once), then the ring sums.  Never reads trees again;
                   another window size = K, no new tree pass.
  build_store()    blocks whose contributing units did not change are copied from the previous store.

    python3 height_mosaic.py --status | --enable | --disable
    python3 height_mosaic.py --pilot 60346,60348 [--out DIR]     # these KGs only, nothing published
    python3 cells_national.py --build                            # national (only once enabled)
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import shutil
import struct
import threading
import time
from collections import OrderedDict
from pathlib import Path

import numpy as np

log = logging.getLogger('height_mosaic')

# === SECTION: definition ===

ALGO = 'mosaic-1'
PARTS_ALGO = 'mp1'             # layout / content of a unit part (independent of the window)
RES = 11                       # output cell
K = 3                          # rings of the window
PAIR_M = 8                     # trees closer than this are neighbours
MIN_Q = 12                     # 3 m in quarter metres
VAR_MIN = 0.5
MIN_N, MIN_PAIRS, MAX_RISK, MAX_SLOPE, MIN_STAND_H = 100, 40, 0.30, 55.0, 6.0
MIN_WOODED, MIN_CROWN = 0.60, 0.30
WOODED_U8 = 26                 # crown cover >= 10 % on the /254 scale (25.4)
CORR_DEG = (5.0, 15.0, 25.0, 35.0, 45.0, 55.0)
CORR_M = (0.5, 1.0, 1.5, 2.2, 3.0, 4.5)
WINDOW_CELLS = 3 * K * (K + 1) + 1
WINDOW_R12 = 7 * WINDOW_CELLS  # res-12 cells of the window: the base of the wooded share
NULL = 255
MOSAIC_CAP, STAND_CAP = 250, 254
NHB = 128                      # 0.5 m height bins (quarter-metre byte // 2)

# === SECTION: H3 lattice (Austria lies inside ONE res-0 cell) ===
# Below a hexagonal base cell the index is a plain hierarchy of the triangular lattice: position (i, j)
# at res r = M_r * position(parent) + unit(digit).  Vectorised, no h3 call per cell; tests check it
# against h3.grid_disk / cell_to_parent.

BASE_CELL = 15
_UNIT = np.array([(0, 0), (-1, -1), (0, 1), (-1, 0), (1, 0), (0, -1), (1, 1)], np.int64)       # digit -> (i, j)
_M = {1: ((2, 1), (-1, 3)), 0: ((3, -1), (1, 2))}      # r odd (class III) / even: rows of M_r
_F = {1: 2, 0: 4}                                      # (i + f*j) mod 7 is 0 on the parent lattice
_DIG = {p: np.argsort([(int(u[0]) + f * int(u[1])) % 7 for u in _UNIT]) for p, f in _F.items()}


def keys(ids: np.ndarray, res: int) -> np.ndarray:
    """H3 ids of one resolution -> their digits as one base-7 number (same order as the ids; u32 up to res 11)."""
    a = np.asarray(ids).astype(np.uint64)
    if a.size and not (((a >> np.uint64(45)) & np.uint64(127)) == BASE_CELL).all():
        raise ValueError('height_mosaic: cell outside H3 base cell 15 (Austria)')
    k = np.zeros(a.shape, np.int64)
    for r in range(1, res + 1):
        k = k * 7 + ((a >> np.uint64(3 * (15 - r))) & np.uint64(7)).astype(np.int64)
    return k


def ids_of(k: np.ndarray, res: int) -> np.ndarray:
    """Inverse of :func:`keys`."""
    k = np.asarray(k).astype(np.int64)
    out = np.full(k.shape, (1 << 59) | (res << 52) | (BASE_CELL << 45) | ((1 << (3 * (15 - res))) - 1), np.uint64)
    for r in range(res, 0, -1):
        k, d = np.divmod(k, 7)
        out |= d.astype(np.uint64) << np.uint64(3 * (15 - r))
    return out


def ij_of(k: np.ndarray, res: int, r0: int = 0) -> tuple[np.ndarray, np.ndarray]:
    """Lattice position of base-7 keys that hold the digits r0+1 .. res."""
    k = np.asarray(k).astype(np.int64); i = np.zeros(k.shape, np.int64); j = i.copy()
    for r in range(r0 + 1, res + 1):
        d = _UNIT[(k // 7 ** (res - r)) % 7]; (a, b), (c, e) = _M[r & 1]
        i, j = a * i + b * j + d[..., 0], c * i + e * j + d[..., 1]
    return i, j


def up(i, j, res: int):
    """(i, j) at *res* -> (parent i, parent j, digit)."""
    p = res & 1; d = _DIG[p][(i + _F[p] * j) % 7]
    x = i - _UNIT[d, 0]; y = j - _UNIT[d, 1]; (a, b), (c, e) = _M[p]
    return (e * x - b * y) // 7, (a * y - c * x) // 7, d


def key_of_ij(i, j, res: int) -> np.ndarray:
    """Base-7 key of lattice positions (-1 = outside the base cell)."""
    i = np.asarray(i, np.int64); j = np.asarray(j, np.int64); k = np.zeros(i.shape, np.int64)
    for r in range(res, 0, -1):
        i, j, d = up(i, j, r); k = k + d * 7 ** (res - r)
    return np.where((i == 0) & (j == 0), k, -1)


# === SECTION: collect (steps 1 + 2 of the definition, one unit) ===

def pairs_within(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """(m, 2) index pairs of trees < PAIR_M apart, each once.  Positions are whole metres."""
    if len(x) < 2:
        return np.zeros((0, 2), np.int64)
    from scipy.spatial import cKDTree
    xy = np.stack([x - x.min(), y - y.min()], 1).astype(np.float64)
    return cKDTree(xy, leafsize=24, balanced_tree=False, compact_nodes=False).query_pairs(
        (PAIR_M ** 2 - 0.5) ** 0.5, output_type='ndarray')


def _rim(ids12: np.ndarray, r10s: np.ndarray, ci: np.ndarray, x: np.ndarray, y: np.ndarray, cen: np.ndarray) -> np.ndarray:
    """Row indices of the trees that can have a partner < 8 m away in a res-10 cell this unit does not own.
    Such a partner stands in an adjacent res-12 cell (the next but one is an edge length, ~10.8 m, away)."""
    if not len(ci):
        return np.zeros(0, np.int64)
    first = np.flatnonzero(np.diff(ci, prepend=-1)); cells = ci[first]; inv = np.cumsum(np.diff(ci, prepend=-1) != 0) - 1
    i, j = ij_of(keys(ids12[cells], 12), 12)
    own = np.unique(keys(r10s, 10))
    from ne_rebin import _centres
    a, b = ij_of(keys(ids12[cells[len(cells) // 2]:][:1], 12), 12)
    c0 = ids_of(key_of_ij(np.r_[a, a + _UNIT[1:, 0]], np.r_[b, b + _UNIT[1:, 1]], 12), 12)
    v = _centres(c0).astype(np.float64); v = v[1:] - v[0]
    keep = np.zeros(len(ci), bool)
    dx = x - cen[:, 0]; dy = y - cen[:, 1]
    for n in range(6):
        pi, pj, _ = up(i + _UNIT[n + 1, 0], j + _UNIT[n + 1, 1], 12); pi, pj, _ = up(pi, pj, 11)
        far = ~np.isin(key_of_ij(pi, pj, 10), own)
        if far.any():
            L = float(np.hypot(*v[n]))
            # the neighbour lies beyond the shared edge, L/2 along its direction; 2 m for the metre snapping
            keep |= far[inv] & ((dx * v[n, 0] + dy * v[n, 1]) / L >= L / 2 - PAIR_M - 2.0)
    return np.flatnonzero(keep)


def collect(ids12, s90, cf, r10s, ci, cen, dx, dy, q, high) -> dict:
    """Step 1-2 sums of one unit.  ``ids12`` ascending unique res-12 ids with slope_p90 / crown cover bytes
    (255 = none); ``r10s`` = res-10 chunks the unit owns; per tree (ordered by cell) the row ``ci``, its cell
    centre ``cen`` (n, 2), offsets ``dx`` ``dy`` (m), height ``q`` (quarter metres) and the h_risk-high flag."""
    k12 = keys(ids12, 12); k11 = k12 // 7
    key, inv = np.unique(k11, return_inverse=True); m = len(key)
    bc = lambda w: np.bincount(inv, weights=w, minlength=m).astype(np.int64)              # noqa: E731
    s90 = np.asarray(s90); cf = np.asarray(cf); so = s90 != 255; co = cf != 255
    out = {'key': key.astype(np.uint32), 'sn': bc(so), 'ss': bc(np.where(so, s90, 0)), 'cn': bc(co),
           'cs': bc(np.where(co, cf, 0)), 'cw': bc(co & (cf >= WOODED_U8))}
    ok = np.asarray(q) >= MIN_Q; risk = np.asarray(high) & ok; ok &= ~risk
    out['nr'] = np.bincount(inv[ci[risk]], minlength=m)
    ci = ci[ok]; cen = cen[ok]; q = np.asarray(q)[ok].astype(np.int64); c = inv[ci]
    x = cen[:, 0].astype(np.int64) + dx[ok]; y = cen[:, 1].astype(np.int64) + dy[ok]
    p = pairs_within(x, y); d2 = (q[p[:, 0]] - q[p[:, 1]]) ** 2; ends = np.concatenate([c[p[:, 0]], c[p[:, 1]]])
    out['inc'] = np.bincount(ends, minlength=m)                                           # pair ends: 2 x pairs
    out['dq2'] = np.bincount(ends, weights=np.concatenate([d2, d2]), minlength=m).astype(np.int64)
    out['nt'] = np.bincount(c, minlength=m)
    o = np.lexsort((q, c)); out['q'] = q[o].astype(np.uint8)
    r = _rim(np.asarray(ids12), np.asarray(r10s), ci, x, y, cen)
    out.update(rc=c[r], rx=x[r], ry=y[r], rq=q[r].astype(np.uint8))
    return out


# delta-coded on disk: name -> decoded dtype (heights ascend inside a cell; rim trees follow the cells)
_DELTA = {'key': np.uint32, 'q': np.uint8, 'rc': np.int64, 'rx': np.int64, 'ry': np.int64}
_PLAIN = ('sn', 'ss', 'cn', 'cs', 'cw', 'nr', 'inc', 'dq2', 'nt', 'rq')


def pack_part(p: dict, pack) -> dict:
    out = {k: pack(p[k]) for k in _PLAIN}
    for k in _DELTA:
        a = np.asarray(p[k]).astype(np.int64)
        out[k] = np.diff(a, prepend=0).astype(np.uint8) if k == 'q' else pack(np.diff(a, prepend=0))
    return out


def unpack_part(z) -> dict:
    out = {k: z[k].astype(np.int64) for k in _PLAIN}
    for k, dt in _DELTA.items():
        out[k] = np.cumsum(z[k], dtype=np.uint8) if k == 'q' else np.cumsum(z[k], dtype=np.int64).astype(dt)
    out['key'] = out['key'].astype(np.int64)
    nt = out['nt']; cell = np.repeat(np.arange(len(nt)), nt); q = out['q'].astype(np.int64)
    out['off'] = np.concatenate([[0], np.cumsum(nt)])
    out['sq'] = np.bincount(cell, weights=q, minlength=len(nt)).astype(np.int64)
    out['sq2'] = np.bincount(cell, weights=q * q, minlength=len(nt)).astype(np.int64)
    out['b6'], out['bs'] = np.unique(out['key'] // B, return_index=True)
    out['bs'] = np.append(out['bs'], len(nt))
    return out


# === SECTION: windows (steps 3 + 4, one block) ===

BRES = 6
B = 7 ** (RES - BRES)          # output cells per block
_LUT = None


def _block_ij(b6: int):
    """Lattice positions of the B output cells of a block."""
    global _LUT
    if _LUT is None:
        _LUT = ij_of(np.arange(B), RES, BRES)
    i, j = ij_of(np.array([b6 * B]), RES)              # digit 0 below = the block's centre
    return _LUT[0] + i, _LUT[1] + j


def neighbours6(b6: int) -> list[int]:
    i, j = ij_of(np.array([b6]), BRES)
    return [int(k) for k in key_of_ij(i + _UNIT[1:, 0], j + _UNIT[1:, 1], BRES) if k >= 0]


def ring_sum(a: np.ndarray, k: int = K) -> np.ndarray:
    """Sum over grid_disk(k) on a dense (i, j, ...) lattice array; the outer k rows / columns are not valid."""
    c = np.cumsum(a, axis=1, dtype=np.int64 if a.dtype != np.int32 else np.int32)
    c = np.concatenate([np.zeros_like(c[:, :1]), c], axis=1); n0, n1 = a.shape[:2]
    out = np.zeros((n0, n1) + a.shape[2:], c.dtype)
    for di in range(-k, k + 1):                        # |di|, |dj|, |di - dj| <= k
        lo, hi = max(-k, di - k), min(k, di + k)
        out[k:n0 - k, k:n1 - k] += c[k + di:n0 - k + di, k + hi + 1:n1 - k + hi + 1] - c[k + di:n0 - k + di, k + lo:n1 - k + lo]
    return out


def slope_corr(deg) -> np.ndarray:
    return np.interp(deg, CORR_DEG, CORR_M)


_SUMS = ('sn', 'ss', 'cn', 'cs', 'cw', 'nr', 'inc', 'dq2', 'nt', 'sq', 'sq2')


def compute_block(b6: int, parts: list[dict], k: int = K, detail: bool = False) -> dict:
    """Values of the output cells of one block from all unpacked unit parts that touch it or its neighbours.
    -> {'loc': local key 0..B-1 of the cells with a value, 'mosaic', 'stand_h' (float)}; ``detail`` adds
    every window sum (all cells)."""
    pad = k + 1                                        # +1 ring: partners of trees in the outermost window cells
    ci, cj = _block_ij(b6); i0, j0 = ci.min() - pad, cj.min() - pad
    H, W = int(ci.max() - i0 + pad + 1), int(cj.max() - j0 + pad + 1)
    g = {n: np.zeros(H * W, np.int64) for n in _SUMS}; at = ci - i0, cj - j0
    qs = []; rim = []; want = np.array([b6] + neighbours6(b6))
    for u, p in enumerate(parts):
        s = [np.arange(p['bs'][t], p['bs'][t + 1]) for t in np.flatnonzero(np.isin(p['b6'], want))]
        if not s:
            continue
        s = np.concatenate(s); i, j = ij_of(p['key'][s], RES); i -= i0; j -= j0
        m = (i >= 0) & (i < H) & (j >= 0) & (j < W); s = s[m]
        if not s.size:
            continue
        pos = i[m] * W + j[m]
        for n in _SUMS:
            g[n][pos] += p[n][s]
        nt = p['nt'][s]; tot = int(nt.sum())
        if tot:
            t = np.repeat(p['off'][s] - np.concatenate([[0], np.cumsum(nt)[:-1]]), nt) + np.arange(tot)
            qs.append((np.repeat(pos, nt), p['q'][t]))
        if len(p['rc']):
            lut = np.full(len(p['key']), -1, np.int64); lut[s] = pos; rp = lut[p['rc']]; r = np.flatnonzero(rp >= 0)
            if r.size:
                rim.append((rp[r], p['rx'][r], p['ry'][r], p['rq'][r].astype(np.int64), np.full(r.size, u)))
    if len(rim) > 1:                                   # pairs across units: found here, once, by nobody else
        rp, x, y, q, un = (np.concatenate(a) for a in zip(*rim))
        pr = pairs_within(x, y); pr = pr[un[pr[:, 0]] != un[pr[:, 1]]]
        d2 = (q[pr[:, 0]] - q[pr[:, 1]]) ** 2; ends = np.concatenate([rp[pr[:, 0]], rp[pr[:, 1]]])
        g['inc'] += np.bincount(ends, minlength=H * W)
        g['dq2'] += np.bincount(ends, weights=np.concatenate([d2, d2]), minlength=H * W).astype(np.int64)
    w = {n: ring_sum(a.reshape(H, W), k)[at].astype(np.float64) for n, a in g.items()}
    n = w['nt']; n1 = np.maximum(n, 1); r12 = 7 * (3 * k * (k + 1) + 1)
    slope = np.where(w['sn'] > 0, w['ss'] / np.maximum(w['sn'], 1), np.inf)
    ok = ((n >= MIN_N) & (w['inc'] >= 2 * MIN_PAIRS) & (w['nr'] < MAX_RISK * (n + w['nr'])) & (slope < MAX_SLOPE)
          & (w['cw'] >= MIN_WOODED * r12) & (w['cs'] >= MIN_CROWN * 254 * np.maximum(w['cn'], 1)))
    do = np.ones(B, bool) if detail else ok
    p95 = np.zeros(B)
    if do.any() and qs:
        pos = np.concatenate([a for a, _ in qs]); hb = np.concatenate([b for _, b in qs]).astype(np.int64) >> 1
        nb = int(hb.max()) + 1
        h = np.bincount(pos * nb + hb, minlength=H * W * nb).astype(np.int32).reshape(H, W, nb)
        cum = np.cumsum(ring_sum(h, k)[at[0][do], at[1][do]], axis=1)
        p95[do] = (np.argmax(cum >= np.ceil(0.95 * n[do] - 1e-9)[:, None], axis=1) + 0.5) * 0.5
    stand = p95 - slope_corr(np.minimum(slope, 90)); ok &= stand >= MIN_STAND_H
    var = np.maximum(w['sq2'] / n1 / 16.0 - (w['sq'] / n1 / 4.0) ** 2, VAR_MIN)
    # sum_sv = dq2 / 64 (half pair, quarter metres, / 2), pairs = inc / 2
    mos = w['dq2'] / 32.0 / np.maximum(w['inc'], 1) / var
    loc = np.flatnonzero(ok)
    out = {'loc': loc, 'mosaic': mos[loc], 'stand_h': stand[loc]}
    if detail:
        out['all'] = {'n': n, 'pairs': w['inc'] / 2, 'sum_h': w['sq'] / 4, 'sum_h2': w['sq2'] / 16, 'sum_sv': w['dq2'] / 64,
                      'slope': slope, 'n_risk': w['nr'], 'wooded': w['cw'] / r12, 'crown': w['cs'] / np.maximum(w['cn'], 1) / 254,
                      'mosaic': mos, 'stand_h': stand, 'ok': ok}
    return out


# === SECTION: build (fed by the cells_national pass; batch tier only, never in gunicorn) ===

ENABLE_FLAG = Path('data/height_mosaic_enabled')       # absent = the national pass does not build this layer
YEAR0 = 2000
BLOCK_DT = np.dtype([('b6', '<u4'), ('off', '<u4'), ('n', '<u4'), ('lat', '<f4'), ('lng', '<f4'), ('sig', 'S20'),
                     ('mask', 'u1', ((B + 7) // 8,))])
VALS = ('mosaic', 'stand_h', 'year')                   # one byte per row each
HEX_RESES = (10, 9, 8)
LRU_MB = int(os.environ.get('HEIGHT_MOSAIC_LRU_MB', '300'))
DOC = ('Height mosaic shows whether tall and short trees stand side by side or neighbours are equally tall. '
       'It describes the structure of a forest, not its age.')
DOC_DE = ('Das Höhenmosaik zeigt, ob hohe und niedrige Bäume nebeneinander stehen oder ob die Nachbarn gleich hoch sind. '
          'Es beschreibt den Aufbau eines Waldes, nicht sein Alter.')


def _dir() -> Path:
    import cells_api as ca
    return ca.NE_DIR / 'mosaic'


def parts_dir() -> Path:
    import cells_api as ca
    return ca.NE_DIR / 'national' / 'mosaic_parts'


def enabled() -> bool:
    return ENABLE_FLAG.exists()


def unit_sig(u: dict) -> str:
    """Signature of a unit's part: the unit of the national plan (files, position frames, tree QA, slope
    ratings, rules) + the part layout.  The window is not in it: other rings need no tree pass."""
    return f'{PARTS_ALGO}-{u["sig"]}'


class MosaicAcc:
    """Rides ``cells_national.Acc.add_table`` like ``tree_stands.StandAcc``: one table = one unit."""

    def __init__(self):
        self.part: dict | None = None

    def add(self, t, ci, words, high) -> None:
        import cells_api as ca
        from ne_rebin import _centres
        if self.part is not None:
            raise RuntimeError('height_mosaic: a unit is one table')
        d = ca.decode_trees(words); u, inv = np.unique(ci, return_inverse=True)
        self.part = collect(t.ids, t.obs['s90'], t.obs['cf'], np.unique(np.array([c.r10 for c in t.chunks], np.uint64)), np.asarray(ci),
                            _centres(t.ids[u])[inv].reshape(-1, 2), np.asarray(d['dx']).astype(np.int64), np.asarray(d['dy']).astype(np.int64),
                            np.rint(np.asarray(d['h_m']) * 4).astype(np.int64), high)


def save_part(uid: str, sig: str, part: dict | None, d: Path | None = None) -> None:
    import cells_national as cn
    out = {'sig': np.array(sig)}
    if part is not None:
        out.update(pack_part(part, cn._pack), b6=np.unique(part['key'] // B).astype(np.uint32))
    p = cn._unit_path(uid, d or parts_dir()); p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f'{p.stem}.tmp{os.getpid()}.npz')
    np.savez_compressed(tmp, **out); os.replace(tmp, p)


def part_sig(uid: str, d: Path | None = None) -> str | None:
    import cells_national as cn
    return cn._unit_sig(uid, d or parts_dir())


def _block_sig(items: list, base: str) -> bytes:
    import hashlib
    return hashlib.sha1(json.dumps([base, sorted(items)]).encode()).hexdigest()[:20].encode()


def _q8(v: np.ndarray, scale: float, cap: int) -> np.ndarray:
    return np.minimum(np.floor(v * scale + 0.5), cap).astype(np.uint8)


def _finish(b6: int, parts: list[dict]) -> tuple:
    """One block -> (mask bits, mosaic, stand_h, year) bytes."""
    import als_years
    from ne_rebin import _centres
    r = compute_block(b6, parts); m = np.zeros(B, np.uint8); m[r['loc']] = 1
    c = _centres(ids_of(b6 * B + r['loc'], RES)); y, _ = als_years.cell_years_3035(c[:, 0], c[:, 1])
    yr = np.where(y == als_years.NULL, NULL, np.clip(y.astype(np.int64) - YEAR0, 0, 254)).astype(np.uint8)
    return np.packbits(m), _q8(r['mosaic'], 100, MOSAIC_CAP), _q8(r['stand_h'], 4, STAND_CAP), yr


def build_store(units: list[dict], gen: str, built_at: str, d: Path | None = None, out: Path | None = None, prog=None) -> dict:
    """All blocks from the unit parts -> the published store (directory swap).  A block whose units (its own and
    those of the 6 blocks around it) are unchanged is copied from the store on disk."""
    import als_years
    import cells_national as cn
    import h3.api.numpy_int as hn
    t0 = time.time(); out = out or _dir(); d = d or parts_dir()
    touch: dict[int, set] = {}; sig = {}
    for u in units:
        with np.load(cn._unit_path(u['id'], d)) as z:
            sig[u['id']] = str(z['sig'])
            if sig[u['id']] != unit_sig(u):
                raise RuntimeError(f'height_mosaic: part of unit {u["id"]} is not current')
            for b in (z['b6'].tolist() if 'b6' in z.files else ()):
                touch.setdefault(b, set()).add(u['id'])
    base = f'{ALGO}|{K}|{als_years.ALGO}|{als_years.NEWEST_DATASET}|{als_years.OLDEST_DATASET}'
    old = open_store(out) if (out / 'meta.json').exists() else None
    oldrow = {int(r): i for i, r in enumerate(old['blocks']['b6'])} if old else {}
    cache: 'OrderedDict[str, tuple]' = OrderedDict(); size = 0

    def part(uid):
        nonlocal size
        if uid in cache:
            cache.move_to_end(uid); return cache[uid][0]
        with np.load(cn._unit_path(uid, d)) as z:
            p = unpack_part(z)
        n = sum(a.nbytes for a in p.values()); cache[uid] = (p, n); size += n
        while size > LRU_MB << 20 and len(cache) > 1:
            size -= cache.popitem(last=False)[1][1]
        return p

    order = sorted(touch); rows = np.zeros(len(order), BLOCK_DT); cols = [[], [], []]; off = 0; made = 0
    for i, b in enumerate(order):
        uids = sorted(set().union(*(touch.get(x, ()) for x in [b] + neighbours6(b))))
        s = _block_sig([[u, sig[u]] for u in uids], base); j = oldrow.get(b)
        if j is not None and old['blocks'][j]['sig'] == s:
            r = old['blocks'][j]; sl = slice(int(r['off']), int(r['off']) + int(r['n']))
            got = (r['mask'],) + tuple(np.array(old[c][sl]) for c in VALS)
        else:
            got = _finish(b, [part(u) for u in uids]); made += 1
        n = len(got[1]); ll = hn.cell_to_latlng(int(ids_of(np.array([b]), BRES)[0]))
        rows[i] = (b, off, n, ll[0], ll[1], s, got[0]); off += n
        for a, c in zip(cols, got[1:]):
            a.append(c)
        if prog is not None:
            prog.set(mosaic_done=i + 1, mosaic_total=len(order))
    data = {c: (np.concatenate(a) if a else np.zeros(0, np.uint8)) for c, a in zip(VALS, cols)}
    tmp = out.with_name(f'{out.name}.tmp-{os.getpid()}'); oldd = out.with_name(f'{out.name}.old')
    shutil.rmtree(tmp, ignore_errors=True); tmp.mkdir(parents=True)
    np.save(tmp / 'blocks.npy', rows)
    for c, a in data.items():
        np.save(tmp / f'{c}.npy', a)
    st = {'blocks': rows, **data}; hexes = {}
    for res in HEX_RESES:
        got = [rollup(*block_rows(st, i), res) for i in range(len(rows))]
        blob = hex_blob(res, *(np.concatenate(x) for x in zip(*got)), gen, built_at) if got else hex_blob(res, *_EMPTY, gen, built_at)
        (tmp / f'hex{res}.nex.gz').write_bytes(blob[0]); hexes[str(res)] = {'n': blob[1], 'bytes_gz': len(blob[0])}
    meta = {'algo': ALGO, 'gen': gen, 'built_at': built_at, 'source': 'cells_national build pass', 'res': RES, 'rings': K,
            'pair_m': PAIR_M, 'rows': int(off), 'blocks': int(len(rows)), 'blocks_built': made, 'blocks_reused': len(order) - made,
            'bytes': sum(p.stat().st_size for p in tmp.iterdir()), 'hex': hexes, 'build_s': round(time.time() - t0, 1)}
    (tmp / 'meta.json').write_text(json.dumps(meta, indent=1))
    del old
    shutil.rmtree(oldd, ignore_errors=True)
    if out.exists():
        os.rename(out, oldd)
    os.rename(tmp, out); shutil.rmtree(oldd, ignore_errors=True)
    return meta


def read_meta() -> dict | None:
    try:
        return json.loads((_dir() / 'meta.json').read_text())
    except (OSError, ValueError):
        return None


# === SECTION: store access + roll-up ===

_EMPTY = tuple(np.zeros(0, t) for t in (np.uint64, np.float64, np.float64, np.float64, np.uint8))


def open_store(d: Path) -> dict:
    return {'meta': json.loads((d / 'meta.json').read_text()), 'blocks': np.load(d / 'blocks.npy', mmap_mode='r'),
            **{c: np.load(d / f'{c}.npy', mmap_mode='r') for c in VALS}}


def block_rows(st: dict, i: int) -> tuple:
    """(base-7 keys ascending, mosaic, stand_h, year bytes) of stored block *i*."""
    r = st['blocks'][i]; a, n = int(r['off']), int(r['n'])
    loc = np.flatnonzero(np.unpackbits(r['mask'], count=B))
    return (int(r['b6']) * B + loc,) + tuple(np.asarray(st[c][a:a + n]) for c in VALS)


def rollup(key, mosaic, stand_h, year, res: int) -> tuple:
    """Res-11 rows -> (ids, share, mean log2 mosaic, mean stand_h, newest flight year) per hexagon of *res*: the one
    implementation behind the national tables and the area query.  share = children with a value / ALL children;
    the log is averaged, not the ratio."""
    f = 7 ** (RES - res); p = key // f; st = np.flatnonzero(np.diff(p, prepend=-1))
    if not len(st):
        return _EMPTY
    n = np.diff(np.append(st, len(p)))
    lg = np.log2(np.maximum(mosaic / 100.0, 0.02))
    y = np.where(year == NULL, 0, year)
    return (ids_of(p[st], res), n / f, np.add.reduceat(lg, st) / n, np.add.reduceat(stand_h.astype(np.int64), st) / n / 4.0,
            np.maximum.reduceat(y, st).astype(np.uint8))


_COL11 = (('mosaic', 'u8', 'ratio', 0.01), ('stand_h', 'u8', 'm', 0.25), ('als_year', 'u8', f'year - {YEAR0}', None))
_COLHEX = (('share', 'u8', 'share of res-11 children with a value', 1 / 254), ('mosaic_log2', 'i8', 'mean log2(max(mosaic, 0.02))', 0.05),
           ('stand_h', 'u8', 'm, mean', 0.25), ('als_year', 'u8', f'newest year - {YEAR0}', None))


def _nex1(res: int, ids, cols: list, specs, gen: str, built_at: str, **extra) -> bytes:
    import cells_api as ca
    data = [np.diff(np.asarray(ids).astype(np.int64), prepend=0).astype('<u8')] + cols
    cs = [{'name': 'id', 'dtype': 'u64', 'bytes': data[0].nbytes, 'unit': 'h3', 'agg': 'key'}]
    for (nm, dt, unit, scale), a in zip(specs, cols):
        cs.append({'name': nm, 'dtype': dt, 'bytes': int(a.nbytes), 'unit': unit, **({'scale': scale} if scale else {}),
                   **({'nodata': 0 if res < RES else NULL} if nm == 'als_year' else {})})
    hdr = {'algo': ALGO, 'kind': 'height_mosaic', 'res': res, 'n': int(len(ids)), 'gen': gen, 'built_at': built_at, 'ids': 'delta_u64',
           'columns': cs, 'fields': [c[0] for c in specs], 'what': DOC, 'window': f'res-11 cell + {K} rings (~8 ha), pairs < {PAIR_M} m',
           'semantics': 'only cells with a value; a missing cell = no value (never 0)', 'attribution': ca.ATTRIBUTION,
           'license': 'CC-BY-4.0', 'license_url': ca.LICENSE_URL, 'source_service': 'srtm-lidar-at', **extra}
    hb = json.dumps(hdr, separators=(',', ':'), ensure_ascii=False).encode()
    return b'NEX1' + struct.pack('<I', len(hb)) + hb + b''.join(np.ascontiguousarray(a).tobytes() for a in data)


def _hex_cols(share, lg, sh, year) -> list:
    return [np.maximum(_q8(share, 254, 254), 1), np.rint(lg / 0.05).astype(np.int8), _q8(sh, 4, STAND_CAP), year]


def hex_blob(res: int, ids, share, lg, sh, year, gen: str, built_at: str) -> tuple[bytes, int]:
    return gzip.compress(_nex1(res, ids, _hex_cols(share, lg, sh, year), _COLHEX, gen, built_at), 6), len(ids)


# === SECTION: request path (mmap, read-only) ===

MAX_HEXES = 20_000             # JSON rows per request
MAX_BIN = 250_000              # res-11 rows per NEX1 area body (~540 km2 of closed forest)
MAX_BLOCKS = 48                # res-6 blocks decoded per request (~1700 km2)
_lock = threading.Lock()
_sem = threading.BoundedSemaphore(2)
_tab: dict = {'key': None, 't': 0.0, 'v': None}


def table() -> dict | None:
    now = time.time()
    with _lock:
        if _tab['v'] is not None and now - _tab['t'] < 30:
            return _tab['v']
        try:
            key = (_dir() / 'meta.json').stat().st_mtime_ns
        except OSError:
            _tab.update(t=now, v=None, key=None); return None
        if key != _tab['key']:
            try:
                _tab.update(key=key, v=open_store(_dir()))
            except Exception as e:  # noqa: BLE001 - mid-swap: keep the old table one more round
                log.warning('height_mosaic: open: %s', e)
        _tab['t'] = now
        return _tab['v']


def _year(v: int, null: int):
    return None if v == null else YEAR0 + int(v)


def cell(cid: int) -> dict | None:
    """The value for the single-cell JSON (any id of res 11 or finer); None = store not built."""
    t = table()
    if t is None:
        return None
    r = (int(cid) >> 52) & 15; out = {'mosaic': None, 'stand_h_m': None, 'als_year': None}
    if r < RES:
        return None
    try:
        k = int(keys(np.array([cid], np.uint64), RES)[0])
    except ValueError:
        return out
    b, loc = divmod(k, B); i = int(np.searchsorted(t['blocks']['b6'], b)); out['cell'] = f'{int(ids_of(np.array([k]), RES)[0]):x}'
    if i < len(t['blocks']) and int(t['blocks']['b6'][i]) == b:
        bits = np.unpackbits(t['blocks'][i]['mask'], count=B)
        if bits[loc]:
            p = int(t['blocks'][i]['off']) + int(bits[:loc].sum())
            out.update(mosaic=int(t['mosaic'][p]) / 100, stand_h_m=int(t['stand_h'][p]) / 4, als_year=_year(int(t['year'][p]), NULL))
    return out


def _blocks_near(t, w, s, e, n) -> np.ndarray:
    la, lo = t['blocks']['lat'], t['blocks']['lng']      # a block's cells lie within ~5 km of its centre
    return np.flatnonzero((lo >= w - 0.08) & (lo <= e + 0.08) & (la >= s - 0.055) & (la <= n + 0.055))


def _select(t, area: dict, res: int) -> list:
    """Rows (rolled up to *res*) of the output hexagons in an area.  h3 = hierarchy; bbox / geometry = hexagon
    centre inside; kg / state = the product that serves the hexagon's (centre) res-10 cell, as in tree_stands.
    A hexagon is always complete: its figures equal the national table."""
    import h3
    import h3.api.numpy_int as hn
    import tree_stands as ts
    bl = t['blocks']; cand = None; rng = None; r10 = None; geom = None; box = area.get('bbox')

    def both(x):
        return x if cand is None else np.intersect1d(cand, x)

    if area.get('h3'):
        if len(area['h3']) > ts.MAX_AREA_CELLS:
            raise ts.BadQuery(f'more than {ts.MAX_AREA_CELLS} H3 cells: send a compacted set (h3.compact_cells)')
        lo = []; hi = []
        for c in area['h3']:
            try:
                v = int(c, 16) if isinstance(c, str) else int(c); r = (v >> 52) & 15
                if not h3.is_valid_cell(h3.int_to_str(v)):
                    raise ValueError
                k = int(keys(np.array([v], np.uint64), min(r, res))[0])
            except (ValueError, TypeError, OverflowError):
                raise ts.BadQuery(f'not an H3 cell in Austria: {c!r}')
            f = 7 ** (RES - min(r, res)); lo.append(k * f); hi.append((k + 1) * f)
        o = np.argsort(lo); lo = np.array(lo, np.int64)[o]; hi = np.maximum.accumulate(np.array(hi, np.int64)[o]); rng = lo, hi
        b = bl['b6'].astype(np.int64) * B; i = np.searchsorted(lo, b + B, 'left') - 1
        cand = both(np.flatnonzero((i >= 0) & (hi[np.maximum(i, 0)] > b)))
    if area.get('geometry') is not None:
        import shapely
        geom = ts._geom(area['geometry']); shapely.prepare(geom); cand = both(_blocks_near(t, *geom.bounds))
    if box:
        cand = both(_blocks_near(t, *box))
    kgst = {k: area[k] for k in ('kg', 'state') if area.get(k) not in (None, '')}
    if kgst:
        tt = ts.table()
        if tt is None:
            raise ts.BadQuery('kg / state need the tree stand index, which is not built yet')
        r10 = keys(np.asarray(tt['ids'])[ts.area_idx(tt, kgst)], 10)
        cand = both(np.flatnonzero(np.isin(bl['b6'], np.unique(r10 // 7 ** 4))))
    if cand is None:
        raise ts.BadQuery('needs an area: h3 | bbox | kg | state | geometry (all of Austria: res=8|9|10&format=bin)')
    if len(cand) > MAX_BLOCKS:
        raise ts.BadQuery(f'area too large ({len(cand)} blocks of ~36 km2, max {MAX_BLOCKS}): split it, or take res=8|9|10&format=bin')
    got = []
    for i in cand.tolist():
        key, *v = block_rows(t, i); f = 7 ** (RES - res); m = np.ones(len(key), bool); p = key // f
        if rng is not None:
            j = np.searchsorted(rng[0], p * f, 'right') - 1; m &= (j >= 0) & (p * f < rng[1][np.maximum(j, 0)])
        if r10 is not None:
            m &= np.isin(key // 7 if res == RES else p * 7 ** (10 - res), r10)
        if (geom is not None or box) and m.any():
            u, inv = np.unique(p[m], return_inverse=True)
            ll = np.array([hn.cell_to_latlng(c) for c in ids_of(u, res).tolist()]); ok = np.ones(len(u), bool)
            if box:
                ok &= (ll[:, 1] >= box[0]) & (ll[:, 1] <= box[2]) & (ll[:, 0] >= box[1]) & (ll[:, 0] <= box[3])
            if geom is not None:
                ok &= shapely.contains_xy(geom, ll[:, 1], ll[:, 0])
            m[np.flatnonzero(m)[~ok[inv]]] = False
        if m.any():
            row = (key[m],) + tuple(a[m] for a in v)
            got.append((ids_of(row[0], RES),) + row[1:] if res == RES else rollup(*row, res))
    return [np.concatenate(x) for x in zip(*got)] if got else []


def query(area: dict, res: int = RES, binary: bool = False):
    """Area query -> JSON dict, or NEX1 bytes (``binary``); None = store not built."""
    import h3
    import tree_stands as ts
    t = table()
    if t is None:
        return None
    if res not in (RES,) + HEX_RESES:
        raise ts.BadQuery('res must be 8..11')
    with _sem:
        c = _select(t, area, res)
    m = t['meta']; n = len(c[0]) if c else 0; cap = MAX_BIN if binary else MAX_HEXES
    if n > cap:
        raise ts.BadQuery(f'{n} hexagons (max {cap}): shrink the area, lower res' + ('' if binary else ' or take format=bin'))
    if not c:
        c = [np.zeros(0, np.uint64)] + [np.zeros(0, np.uint8)] * 3 if res == RES else list(_EMPTY)
    if binary:
        return _nex1(res, c[0], c[1:] if res == RES else _hex_cols(*c[1:]), _COL11 if res == RES else _COLHEX, m['gen'], m['built_at'])
    cols = {'h3': [h3.int_to_str(int(x)) for x in c[0]]}
    if res == RES:
        cols.update(mosaic=[v / 100 for v in c[1].tolist()], stand_h_m=[v / 4 for v in c[2].tolist()], als_year=[_year(v, NULL) for v in c[3].tolist()])
    else:
        cols.update(share=np.round(c[1], 3).tolist(), mosaic_log2=np.round(c[2], 2).tolist(), stand_h_m=np.round(c[3], 2).tolist(),
                    als_year=[_year(v, 0) for v in c[4].tolist()])
    return {'hex_res': res, 'count': n, 'columns': cols, 'what': DOC, 'gen': m['gen'], 'built_at': m['built_at']}


def etag(m: dict, rep: str) -> str:
    return f'"hm-{ALGO}-{m["gen"]}-{rep}"'


# === SECTION: CLI ===

def pilot(kgs: list[str], out: Path) -> dict:
    """Units of the given products only -> a store under *out* (nothing published).  Values near the edge of
    the selection lack trees; the timing and bytes extrapolate to Austria by chunks and trees."""
    import cells_national as cn
    ca = cn.ca; ca._tree_qa.sync(); us = cn.plan()
    sel = [u for u in us if set(u['kgsigs']) & set(kgs)]
    if not sel:
        raise SystemExit('no such product on this host')
    pd = out / 'parts'; t0 = time.time()
    st = cn.run_units([dict(u, need=('mosaic',)) for u in sel], jobs=1, mosaic_d=pd); t1 = time.time()
    m = build_store(sel, 'pilot', cn._iso_now(), d=pd, out=out / 'store'); t2 = time.time()
    trees = 0
    for u in sel:
        with np.load(cn._unit_path(u['id'], pd)) as z:
            trees += len(z['q']) if 'q' in z.files else 0
    pb = sum(p.stat().st_size for p in pd.glob('*/*.npz')); al = sum(u['chunks'] for u in us)
    return {'units': len(sel), 'chunks': st['chunks'], 'chunks_austria': al, 'trees': trees, 'collect_s': round(t1 - t0, 1), 'windows_s': round(t2 - t1, 1),
            'parts_bytes': pb, 'store': m, 'austria_estimate': {'collect_core_h': round((t1 - t0) * al / max(1, st['chunks']) / 3600, 1),
                                                                'parts_mb': round(pb * 549e6 / max(1, trees) / 1e6)}}


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('--status', action='store_true')
    ap.add_argument('--enable', action='store_true', help='build this layer with the national pass from now on')
    ap.add_argument('--disable', action='store_true')
    ap.add_argument('--pilot', metavar='KG,KG', help='build these products into --out, publish nothing')
    ap.add_argument('--out', default='data/ne/mosaic_pilot')
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    if a.enable:
        ENABLE_FLAG.touch()
    if a.disable:
        ENABLE_FLAG.unlink(missing_ok=True)
    if a.pilot:
        print(json.dumps(pilot([k.strip() for k in a.pilot.split(',')], Path(a.out)), indent=1))
    else:
        print(json.dumps({'enabled': enabled(), 'store': read_meta()}, indent=1))

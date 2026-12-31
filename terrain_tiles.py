"""terrain_tiles — three prebuilt national tilesets from the BEV ALS DTM, same contract as ``hillshade_1m`` (docs/terrain-tiles.md).

    height     z 7-13   terrain-RGB, lossless: metres = -10000 + (R * 65536 + G * 256 + B) * 0.1, area means of the DTM
    slope-1m   z 12-16  slope classes, lossless: Horn 3 x 3 at 1 m; lower zooms average the degrees, then classify
    traces-1m  z 12-16  local relief: grey = 150 + GAIN * d / (s + FLOOR), d = DTM - mean (9 m radius), s = RMS of d (36 m radius)

One SQLite file per set (tables as in hillshade_1m), 512 px tiles.  slope-1m and traces-1m are built in ONE pass: the 1 m DTM
(~9 GB per 50 km sheet) is read once.  height reads the 4 m overviews: 1/15 of the bytes.  All filters run on the metric 1 m grid
(EPSG:3035) with a margin of 48 m, so a pixel does not depend on the tile or unit it is computed in: no seams.
Outline and alpha rule are those of hillshade_1m.  The primary serves finished bytes; it only converts formats (WebP / PNG).

    python3 terrain_tiles.py --build slope-1m traces-1m --workers 3     # resumable; also --build height
    python3 terrain_tiles.py --status | --check height
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import io
import json
import logging
import math
import os
import sqlite3
import time
from pathlib import Path
from urllib.parse import quote

import numpy as np
import terrain_fast as tf
from flask import Blueprint, Response, jsonify, request

from hillshade_1m import BLOCK, BOUNDS, T, ZU, _SCHEMA, tid, units

log = logging.getLogger('terrain_tiles')
bp = Blueprint('terrain_tiles', __name__)
fold = tf.fold

LIMITS = (5, 10, 20, 30, 40)                                    # deg, lower bound included
COLOURS = ('#dee2d6', '#acca96', '#eede84', '#eea64e', '#d0583c', '#80305c')
R_MEAN, R_VAR = 9, 36           # m, radii of the mean and of the RMS
GAIN, FLOOR = 40, 0.10          # grey per s; m (0.05 shows plough lines in the plains, 0.20 loses fine tracks)
MARGIN = R_MEAN + R_VAR + 3     # m
Q_TRACES = {16: 38, 15: 38, 14: 40, 13: 43, 12: 43}             # AVIF; no zoom further from the exact greys than the approved WebP q30, a third smaller at z 16 (31 Dec 2026)
SPEED = int(os.environ.get('TERRAIN_AVIF_SPEED') or 6)          # 8: 15-20 % larger, half the time; same accuracy
PSNR = {'tune': 'psnr', 'aq-mode': '0', 'deltaq-mode': '0'}     # bytes where the error is, not where an eye would look
SEA = 100_000                   # terrain-RGB of 0 m, under transparent pixels
SRC_HEIGHT = 'DTM/2'            # 4 m overviews
MIN_FREE = 8e9                  # bytes of disk: below it a build stops (and goes on at the next start)

SETS = {
    'height': {'algo': 'ht-1', 'z': (7, 13), 'ext': 'webp', 'tiles': 'webp', 'qgis': 'webp', 'title': 'terrain height',
               'extra': {'encoding': 'mapbox', 'heights': {'formula': 'metres = -10000 + (R * 65536 + G * 256 + B) * 0.1', 'values': 'area means of the DTM; never resampled as colours',
                                                           'transparent': 'no height (colour under it means 0 m): test alpha first'}}},
    'slope-1m': {'algo': 'sl-1', 'z': (12, 16), 'ext': 'webp', 'tiles': 'webp', 'qgis': 'webp', 'title': 'slope 1 m',
                 'extra': {'native_resolution_m': 1, 'classes': [{'from': a, 'to': b, 'colour': c} for a, b, c in zip((0, *LIMITS), (*LIMITS, None), COLOURS)],
                           'method': 'Horn 3x3 on the 1 m DTM, degrees; lower zooms: mean of the degrees, then classified'}},
    'traces-1m': {'algo': 'tr-1', 'z': (12, 16), 'ext': 'avif', 'tiles': 'avif', 'qgis': 'webp', 'title': 'terrain traces 1 m',
                  'extra': {'native_resolution_m': 1, 'encoding': {'flat': 150, 'formula': f'150 + {GAIN} * d / (s + {FLOOR} m), 0..254', 'd': f'DTM minus its mean in a {R_MEAN} m radius',
                                                                   's': f'RMS of d in a {R_VAR} m radius'}}},
}
SETS['traces-1m']['algo'] += f'.{GAIN}.{FLOOR}.a38'


# === SECTION: pixels (pure) ===

@functools.lru_cache(4)
def _disc(radius: int, shape: tuple) -> np.ndarray:
    """Spectrum of a disc, centred on pixel (0, 0)."""
    from scipy.fft import rfft2
    y, x = np.mgrid[-radius:radius + 1, -radius:radius + 1]; k = np.zeros(shape); q = y * y + x * x <= radius * radius
    k[y[q], x[q]] = 1.0 / q.sum()
    return rfft2(k)


def _mean(a: np.ndarray, radius: int) -> np.ndarray:
    """Mean in a disc.  Wraps around: the outer *radius* pixels are wrong."""
    from scipy.fft import irfft2, rfft2
    return irfft2(rfft2(a) * _disc(radius, a.shape), s=a.shape)


def fill(z: np.ndarray) -> np.ndarray:
    """Nearest height under the gaps."""
    bad = np.isnan(z)
    if not bad.any():
        return z
    from scipy.ndimage import distance_transform_edt
    return z[tuple(distance_transform_edt(bad, return_distances=False, return_indices=True))]


def horn(z: np.ndarray, m: float = 1.0) -> np.ndarray:
    """Slope in degrees, Horn 3 x 3, without the outer ring."""
    a, b, c, d, f, g, h, i = z[:-2, :-2], z[:-2, 1:-1], z[:-2, 2:], z[1:-1, :-2], z[1:-1, 2:], z[2:, :-2], z[2:, 1:-1], z[2:, 2:]
    x = (c - a) + 2 * (f - d) + (i - g); y = (g - a) + 2 * (h - b) + (i - c)
    return np.degrees(np.arctan(np.sqrt(x * x + y * y) / (8 * m)))


def relief(z: np.ndarray, ok: np.ndarray | None = None) -> tuple:
    """(d, s) in metres at 1 m; ``ok``: pixels with data, the others do not count.  Outer R_MEAN + R_VAR pixels are wrong."""
    z = z.astype(np.float64) - float(z.mean())
    if ok is None or ok.all():
        d = z - _mean(z, R_MEAN); v = _mean(d * d, R_VAR)
    else:
        w = ok.astype(np.float64); f = lambda a, r: _mean(a * w, r) / np.maximum(_mean(w, r), 1e-6)     # noqa: E731
        d = z - f(z, R_MEAN); v = f(d * d, R_VAR)
    return d, np.sqrt(np.maximum(v, 0))


def grey(d: np.ndarray, s: np.ndarray, gain: float = GAIN, floor: float = FLOOR) -> np.ndarray:
    return np.clip(150 + gain * d / (s + floor), 0, 254)


def classify(deg: np.ndarray) -> np.ndarray:
    return np.digitize(deg, LIMITS).astype(np.uint8)            # 5.0 is in the class 5-10


def rgb_height(h: np.ndarray, a: np.ndarray) -> np.ndarray:
    u = np.where(a, np.round((np.where(a, h, 0).astype(np.float64) + 10000) * 10), SEA).astype(np.uint32)
    return np.stack([u >> 16, u >> 8 & 255, u & 255], -1).astype(np.uint8)


def height_of(im) -> tuple:
    v = np.asarray(im.convert('RGBA')).astype(np.float64)
    return -10000 + (v[..., 0] * 65536 + v[..., 1] * 256 + v[..., 2]) * 0.1, v[..., 3] > 0


# === SECTION: tiles ===

def _rgba(rgb: np.ndarray, a: np.ndarray):
    from PIL import Image
    return Image.fromarray(rgb if a.all() else np.dstack([rgb, a.astype(np.uint8) * 255]))


def _la(g: np.ndarray, a: np.ndarray):
    from PIL import Image
    return Image.fromarray(g) if a.all() else Image.merge('LA', (Image.fromarray(g), Image.fromarray(a.astype(np.uint8) * 255)))


def encode(name: str, v: np.ndarray, a: np.ndarray, z: int = 16) -> bytes | None:
    """The stored tile; None = nothing in it.  Alpha is 0 or 255 in every set."""
    from PIL import Image
    if not a.any():
        return None
    b = io.BytesIO()
    if name == 'traces-1m':
        g = np.round(np.where(a, v, 150)).astype(np.uint8); _la(g, a).save(b, 'avif', quality=Q_TRACES[z], speed=SPEED, max_threads=1, advanced=PSNR if a.all() else {**PSNR, **ALPHA})
    elif name == 'slope-1m':
        return tf.pack_classes(tf.classes(v, a, LIMITS))         # half the bytes of lossless WebP, which is made on request (slope_webp)
    else:
        _rgba(rgb_height(v, a), a).save(b, 'webp', lossless=True, quality=60, method=4, exact=True)
    return b.getvalue()


PALETTE = np.array([[int(c[i:i + 2], 16) for i in (1, 3, 5)] for c in COLOURS] + [[0, 0, 0]], np.uint8)


@functools.lru_cache(256)
def slope_webp(b: bytes) -> bytes:
    """Lossless WebP of a stored slope tile."""
    c = tf.unpack_classes(b); o = io.BytesIO(); _rgba(PALETTE[c], c < 6).save(o, 'webp', lossless=True, quality=20, method=4)          # 13 ms; method 6: 1.7 s, 7 % smaller
    return o.getvalue()


@functools.lru_cache(128)
def _png(b: bytes) -> bytes:
    from PIL import Image
    o = io.BytesIO(); Image.open(io.BytesIO(b)).save(o, 'PNG', compress_level=6)
    return o.getvalue()


@functools.lru_cache(256)
def _traces_webp(b: bytes) -> bytes:
    """For programs without AVIF (QGIS): high quality, so that the second lossy step adds next to nothing."""
    from PIL import Image
    im = Image.open(io.BytesIO(b)); o = io.BytesIO(); im.convert('RGBA' if 'A' in im.mode else 'RGB').save(o, 'WEBP', quality=95, method=2, alpha_quality=100)
    return o.getvalue()


def convert(name: str, b: bytes, ext: str) -> bytes:
    have = SETS[name]['ext']; b = slope_webp(b) if b[:2] == tf.MAGIC else b
    if name == 'traces-1m' and b[:4] == b'RIFF':         # units from before 31 Dec 2026, 07:00: WebP q30
        return b
    return b if ext == have else _png(b) if ext == 'png' else _traces_webp(b)


# === SECTION: build ===

def grid(z: int, x: int, y: int, n: int) -> tuple:
    """EPSG:3035 E, N of the pixel centres of n x n tiles from (x, y).  Exact every 32 px, bilinear between: < 1 mm off."""
    from hillshade_tiles import _to3035
    k = 2.0 ** z; m = n * T; c = np.arange(0, m + 1, 32) - 0.0; p = c / T                    # pixel edges; centres lie between
    E, N = _to3035().transform(*np.meshgrid((x + p) / k * 360 - 180, np.degrees(np.arctan(np.sinh(math.pi * (1 - 2 * (y + p) / k))))))
    return tuple(tf.lerp32(a - a[0, 0], m) + a[0, 0] for a in (E, N))


_R = None


def _blocks():
    global _R
    if _R is None:
        import bev_blocks
        _R = bev_blocks.Blocks(threads=int(os.environ.get('TERRAIN_LOADS') or 8), cache_mb=int(os.environ.get('TERRAIN_CACHE_MB') or 320))
    return _R


def _boxes(ux: int, uy: int, read_plan=None) -> list:
    """[(j, i, E, N, inside, box)] of the base blocks of a unit that touch Austria."""
    import austria_mask
    k = 1 << (16 - ZU); out = []
    for j in range(0, k, BLOCK):
        for i in range(0, k, BLOCK):
            E, N = grid(16, ux * k + i, uy * k + j, BLOCK); ins = austria_mask.inside(E, N)
            if ins is None:
                raise RuntimeError('no national outline (austria_mask.py --fetch)')
            if ins.any():
                M = MARGIN + 1; out.append((j, i, ins, (int(E.min()) - M, int(N.min()) - M, int(E.max()) + M + 1, int(N.max()) + M + 1)))
    return out


def base_block(z: np.ndarray, box, E, N, keep: dict | None = None) -> tuple:
    """(slope deg, grey, ok) at the points from the 1 m heights of *box*; pixel (0, 0) is centred on (box[0], box[3]).
    *keep* gets the filled heights, the slope and d on the 1 m grid (for the cell columns)."""
    from scipy.fft import next_fast_len
    bad = np.isnan(z); gaps = bool(bad.any()); z = fill(z) if gaps else z; f = lambda a, o=0.0: tf.bilin(a, E, N, box[0], box[3], o)     # noqa: E731
    p = [next_fast_len(n, True) - n for n in z.shape]; w = lambda a, m: np.pad(a, ((0, p[0]), (0, p[1])), m)       # noqa: E731
    d, s = relief(w(z, 'edge'), w(~bad, 'edge') if gaps else None)
    ok = f(bad.astype(np.float32)) <= 0.01 if gaps else np.ones(E.shape, bool)              # as in hillshade_1m.sample
    h = horn(z); g = grey(d, s)[:z.shape[0], :z.shape[1]].astype(np.float32); del s
    if keep is not None:
        keep.update(bad=bad, z=z, slope=np.pad(h, 1, 'edge').astype(np.float32), d=d[:z.shape[0], :z.shape[1]].astype(np.float32))
    return f(h, -1.0), f(g), ok


def cut(name: str, v: np.ndarray, a: np.ndarray, z: int, x: int, y: int, down: int) -> tuple:
    """(tiles, v, a): tiles of zoom z .. down from arrays whose corner is tile (x, y) of zoom z; v, a come back folded once more."""
    out = []
    while z >= down:
        for j in range(v.shape[0] // T):
            for i in range(v.shape[1] // T):
                s = np.s_[j * T:(j + 1) * T, i * T:(i + 1) * T]; b = encode(name, v[s], a[s], z)
                if b:
                    out.append((tid(z, x + i, y + j), b))
        v, a = fold(v, a); z -= 1; x >>= 1; y >>= 1
    return out, v, a


def pyramid(name: str, v: np.ndarray, a: np.ndarray, ux: int, uy: int, zmax: int) -> list:
    k = 1 << (zmax - ZU)
    return cut(name, v, a, zmax, ux * k, uy * k, ZU)[0]


# flat tiles of hillshade-1m: AVIF q45 leaves 1-3 grey levels, too much once a map raises the contrast on level ground
LEVEL, SMOOTH, FLAT_SHARE = 8, 3, 0.4      # greys around 180 (about 2.5 deg); grey range in 5 x 5 pixels; share of the tile's opaque pixels


def is_flat(g: np.ndarray, a: np.ndarray) -> bool:
    n = int(a.sum()); lv = a & (abs(g.astype(np.float32) - 180) <= LEVEL)
    return n > 0 and int(lv.sum()) >= FLAT_SHARE * n and int((lv & _smooth(g, SMOOTH)).sum()) >= FLAT_SHARE * n


def _smooth(g: np.ndarray, r: float) -> np.ndarray:
    return tf.smooth(g, r)


def _level(g: np.ndarray, a: np.ndarray) -> np.ndarray:
    return a & (abs(g.astype(np.int16) - 180) <= LEVEL) & _smooth(g, SMOOTH)


def flat_error(g: np.ndarray, a: np.ndarray, d: np.ndarray, sm=None) -> tuple:
    """(share of opaque pixels more than 1 grey off, the same on smooth level ground only)."""
    e = (d.astype(np.int16) - g + 1).view(np.uint16) > 2; e &= a; sm = _level(g, a) if sm is None else sm
    return e.sum() / max(int(a.sum()), 1), e[sm].mean() if sm.any() else 0.0


def encode_flat(g: np.ndarray, a: np.ndarray, start: int = 1) -> tuple:
    """(AVIF, step) with 99 % of the pixels within 1 grey, smooth level ground 99.8 %; the lowest quality of QF that does it."""
    from PIL import Image
    im = _la(np.where(a, g, 180).astype(np.uint8), a); seen = {}; sm = _level(g, a)

    def go(k):
        if k not in seen:
            b = io.BytesIO(); im.save(b, 'avif', quality=QF[k], speed=SPEED, max_threads=1, advanced=PSNR if a.all() else {**PSNR, **ALPHA}); q = Image.open(io.BytesIO(b.getvalue())); e, f = flat_error(g, a, np.asarray(q if q.mode == 'RGB' else q.convert('RGB'))[..., 0], sm); seen[k] = (b.getvalue(), e <= 0.01 and f <= 0.002)
        return seen[k][1]
    k = start
    if go(k):
        while k and go(k - 1):
            k -= 1
    else:
        while k < len(QF) - 1 and not go(k):
            k += 1
        go(k)
    return seen[k][0], k


QF = (75, 82, 85, 88, 90, 92, 94, 95, 96, 97, 98, 99, 100)
ALPHA = {'a:end-usage': 'q', 'a:cq-level': '0', 'a:lossless': '1'}


def _halo(x: int, y: int) -> tuple:
    """hillshade_1m.lattice(x, y, BLOCK), exact every 32 px, linear between."""
    from hillshade_tiles import _to3035
    k = 2.0 ** 16; n = BLOCK * T + 2; m = -(-n // 32) * 32; p = (np.arange(0, m + 1, 32) - 1) / T; lat = np.degrees(np.arctan(np.sinh(math.pi * (1 - 2 * (y + p) / k))))
    E, N = _to3035().transform(*np.meshgrid((x + p) / k * 360 - 180, lat)); mid = math.atan(math.sinh(math.pi * (1 - 2 * (y + (n // 2 - 0.5) / T) / k)))
    return tuple(tf.lerp32(a - a[0, 0], m)[:n, :n] + a[0, 0] for a in (E, N)) + (40075016.686 * math.cos(mid) / k / T,)


def shade_block(R, x: int, y: int) -> tuple:
    """(grey uint8, ok) of BLOCK x BLOCK z 16 tiles, what hillshade_1m.build_unit computes before AVIF (points < 1 mm off)."""
    import austria_mask
    import hillshade_1m as h
    E, N, m = _halo(x, y); ins = austria_mask.inside(E[1:-1, 1:-1], N[1:-1, 1:-1]); box = (int(E.min()) - 8, int(N.min()) - 8, int(E.max()) + 9, int(N.max()) + 9); n = BLOCK * T
    dtm = R('DTM', box) if ins.any() else None
    if dtm is None or np.isnan(dtm).all():
        return np.full((n, n), 180, np.uint8), np.zeros((n, n), bool)
    v = h.shade(h.sample(dtm, box[0], box[3], E, N) if np.isnan(dtm).any() else tf.cubic(dtm, E, N, box[0], box[3]), m); ok = ins & np.isfinite(v)
    return np.where(ok, np.round(np.nan_to_num(v, nan=180.0)), 180).astype(np.uint8), ok


class _Flat:
    """The flat tiles of one unit."""
    def __init__(self, read, ux, uy):
        self.read, self.u, self.k, self.out, self.n = read, (ux, uy), 1 << (16 - ZU), [], 6
        self.low = {}; self.level = np.zeros((self.k // BLOCK,) * 2)

    def _tiles(self, g, a, z, x, y, down):
        while z >= down:
            for j in range(g.shape[0] // T):
                for i in range(g.shape[1] // T):
                    s = np.s_[j * T:(j + 1) * T, i * T:(i + 1) * T]; q = np.round(g[s]).astype(np.uint8)
                    if is_flat(q, a[s]):
                        b, self.n = encode_flat(q, a[s], self.n); self.out.append((tid(z, x + i, y + j), b))
            g, a = fold(g, a); z -= 1; x >>= 1; y >>= 1
        return g, a

    def shade(self, j, i):
        x, y = self.u[0] * self.k + i, self.u[1] * self.k + j; g, a = shade_block(self.read, x, y); self.low[j, i] = self._tiles(g, a, 16, x, y, 14)

    def block(self, j, i, deg, ok):
        """deg: slope at z 16.  Shades the block when any of its tiles can be flat."""
        lv = deg < 4; lv &= ok
        if lv.mean() * BLOCK * BLOCK >= 0.8 * FLAT_SHARE * 0.02:                       # range of 2 deg: more than SMOOTH greys of any light
            lv &= _smooth(deg, 2)
        lv = lv.reshape(BLOCK, T, BLOCK, T).mean((1, 3)); n = ok.reshape(BLOCK, T, BLOCK, T).mean((1, 3)); self.level[j // BLOCK, i // BLOCK] = lv.mean()
        if ((n > 0) & (lv >= 0.8 * FLAT_SHARE * n)).any():
            self.shade(j, i)

    def finish(self, blocks):
        q = self.level.reshape(2, 2, 2, 2).mean((1, 3))
        if q.max() < 0.8 * FLAT_SHARE * min(1, len(blocks) / 16):                # no z 13 tile can be flat, so z 12 cannot either
            return self.out
        h = T >> 1; G = np.full((2 * T, 2 * T), 180, np.float32); A = np.zeros(G.shape, bool)
        for j, i in blocks:
            if (j, i) not in self.low:
                self.shade(j, i)
            g, a = self.low[j, i]; s = np.s_[j // BLOCK * h:(j // BLOCK + 1) * h, i // BLOCK * h:(i // BLOCK + 1) * h]; G[s] = np.where(a, g, 180); A[s] = a
        self._tiles(G, A, 13, self.u[0] * 2, self.u[1] * 2, 12)
        return self.out


def unit_1m(ux: int, uy: int, read=None, more: bool = True) -> dict:
    """One z 12 unit from one read of the DTM: slope-1m, traces-1m and, with ``more``, the flat tiles of hillshade-1m ('flat') and the
    cell columns ('cells', packed; None and 'cells_error' when they fail: they never stop the tiles).  Base blocks are finished one by one."""
    import terrain_cells as tc
    from hillshade_tiles import _to3035
    k = 1 << (16 - ZU); bl = _boxes(ux, uy); h = T >> 1; names = ('slope-1m', 'traces-1m'); out = {n: [] for n in names}; low = {n: np.zeros((2 * T, 2 * T), np.float32) for n in names}; A = np.zeros((2 * T, 2 * T), bool)
    if read is None:
        R = _blocks(); bl = [b for b in bl if R.ti.find_tiles_for_bbox(*b[3])]; read = R.read
        R.plan([('DTM', (b[3][0] - D, b[3][1] - D, b[3][2] + D, b[3][3] + D)) for b in bl for D in ((tc.MARGIN - MARGIN) * more,)])
    else:
        f = read; read = lambda _, b: f(b)     # noqa: E731
    flat = _Flat(read, ux, uy); D = tc.MARGIN - MARGIN if more else 0; ids, cols, err, done = [], [], None, []
    for j, i, ins, box in bl:
        big = (box[0] - D, box[1] - D, box[2] + D, box[3] + D); w = read('DTM', big); pre = {} if more and err is None else None
        if np.isnan(w[D:w.shape[0] - D, D:w.shape[1] - D] if D else w).all():
            continue
        x, y = ux * k + i, uy * k + j; E, N = grid(16, x, y, BLOCK); a, b, ok = base_block(w, big, E, N, pre); del E, N, w; ok &= ins; s = np.s_[j // BLOCK * h:(j // BLOCK + 1) * h, i // BLOCK * h:(i // BLOCK + 1) * h]; done.append((j, i))
        for n, v, no in (('slope-1m', a, 0), ('traces-1m', b, 150)):
            t, v, q = cut(n, np.where(ok, v, no).astype(np.float32), ok, 16, x, y, 14); out[n] += t; low[n][s] = np.where(q, v, no); A[s] = q
        if more:
            flat.block(j, i, a, ok)
            if err is None:
                try:
                    def own(lon, lat, e, n, X=x // BLOCK, Y=y // BLOCK):
                        import austria_mask
                        m = 2.0 ** 14; q = np.zeros(lon.size, bool)
                        for de, dn in ((0, 0), (11, 0), (-11, 0), (0, 11), (0, -11)):
                            q |= austria_mask.inside(e + de, n + dn)
                        return q & (np.floor((lon + 180) / 360 * m) == X) & (np.floor((1 - np.arcsinh(np.tan(np.radians(lat))) / math.pi) / 2 * m) == Y)
                    p, c = tc.block(pre, big, own); pre = None; ids.append(p); cols.append(c)
                except Exception as q:  # noqa: BLE001 — columns may fail, tiles may not
                    err = f'{type(q).__name__}: {q}'
    for n in names:
        out[n] += cut(n, low[n], A, 13, ux * 2, uy * 2, ZU)[0]
    if more:
        out['flat'] = flat.finish(done); out['cells_error'] = err
        out['cells'] = None if err or not ids else tc.pack(np.concatenate(ids), {n: np.concatenate([c[n] for c in cols]) for n, _, _ in tc.RAW})
    return out


def pack_cm(h: np.ndarray, a: np.ndarray, ok: np.ndarray) -> bytes:
    """Work copy of the z 13 heights in 1 cm steps, for the shade of set ``hillshade``.  Wholly inside Austria only the last digit is kept,
    the rest is in the height tiles; other units keep all, also the heights beyond the border (the shade needs a neighbour)."""
    import zlib
    cm = np.where(ok, np.round((np.where(ok, h, 0) + 10000) * 100), 0).astype(np.int64)
    if a.all():
        d = (cm - 10 * np.round((h + 10000) * 10).astype(np.int64) + 5).astype(np.uint8).ravel()         # 0..10
        z = zlib.compressobj(6, zlib.DEFLATED, 15, 9, zlib.Z_HUFFMAN_ONLY); return b'd' + z.compress((d[::2] * 11 + d[1::2]).tobytes()) + z.flush()
    d = np.diff(cm, axis=1, prepend=0); d = np.diff(d, axis=0, prepend=0).astype('<i4')
    return b'f' + zlib.compress(d.view(np.uint8).reshape(-1, 4).T.tobytes(), 6)


def unpack_cm(b: bytes, dm=None) -> tuple:
    """(heights in m, ok).  ``dm``: the unit's 1024 x 1024 heights from the tiles, needed for kind 'd'."""
    import zlib
    n = 2 * T; q = np.frombuffer(zlib.decompress(b[1:]), np.uint8)
    if b[:1] == b'd':
        cm = np.round((dm + 10000) * 10).astype(np.int64) * 10 + np.stack([q // 11, q % 11], -1).reshape(n, n).astype(np.int64) - 5
    else:
        cm = np.ascontiguousarray(q.reshape(4, -1).T).view('<i4').reshape(n, n).astype(np.int64).cumsum(0).cumsum(1)
    return cm / 100 - 10000, cm > 0


def side(name: str) -> sqlite3.Connection:
    """Stores filled beside a set: 'hillshade_flat' (tile) and 'terrain_cells' (unit blobs)."""
    c = sqlite3.connect(db_path('height').with_name(name + '.sqlite'), timeout=60); c.execute('PRAGMA page_size=512' if name == 'hillshade_flat' else 'PRAGMA page_size=4096')
    c.execute('CREATE TABLE IF NOT EXISTS tile (id INTEGER PRIMARY KEY, data BLOB NOT NULL)'); c.execute('CREATE TABLE IF NOT EXISTS unit (id INTEGER PRIMARY KEY, data BLOB, error TEXT)'); c.commit()
    return c


def work_path() -> Path:
    return db_path('height').with_name('height_z13_cm.sqlite')


def unit_height(ux: int, uy: int, layer: str = SRC_HEIGHT, sub: int = 4) -> dict:
    """height z 13 and 12 of one unit: mean of sub x sub points per z 13 pixel, bilinear in the 4 m means."""
    import austria_mask
    n = 2 * T * sub; z = 13 + int(math.log2(sub)); st = 4; R = _blocks(); H = np.zeros((2 * T, 2 * T)); A = np.zeros((2 * T, 2 * T), bool); O = A.copy(); q = 2 * T // st; w = n // T // st; jobs = []
    for j in range(st):
        for i in range(st):
            E, N = grid(z, (ux << (z - ZU)) + i * w, (uy << (z - ZU)) + j * w, w); C = lambda a: a.reshape(q, sub, q, sub).mean((1, 3))      # noqa: E731
            ins = austria_mask.inside(C(E), C(N))
            if ins is None:
                raise RuntimeError('no national outline (austria_mask.py --fetch)')
            box = (int(E.min()) - 9, int(N.min()) - 9, int(E.max()) + 10, int(N.max()) + 10)
            if ins.any() and R.ti.find_tiles_for_bbox(*box):
                jobs.append((j, i, ins, box, E, N))
    R.plan([(layer, b[3]) for b in jobs])
    for j, i, ins, box, E, N in jobs:
        v = R.points(layer, box, E, N, linear=True).reshape(q, sub, q, sub); g = np.isfinite(v); c = g.sum((1, 3)); s = np.s_[j * q:(j + 1) * q, i * q:(i + 1) * q]
        O[s] = c * 2 >= sub * sub; A[s] = ins & O[s]; H[s] = np.where(g, v, 0).sum((1, 3), dtype=np.float64) / np.maximum(c, 1)
    return {'height': pyramid('height', np.where(A, H, 0), A, ux, uy, 13), 'work': pack_cm(H, A, O)}


def _job(names, group) -> list:
    out = []
    for u in group:
        t = time.time()
        try:
            r = unit_height(*u) if names == ('height',) else unit_1m(*u); e = None
        except Exception as x:  # noqa: BLE001 — unit stays open
            r, e = None, f'{type(x).__name__}: {x}'
            if _R is not None:
                _R.close()
        out.append((u, r, e, round(time.time() - t, 1), time.process_time(), _R.bytes if _R else 0))
    return out


def morton(u) -> int:
    """Units in this order share most of their edges with units just done: their blocks are still in the cache."""
    return sum((u[0] >> b & 1) << 2 * b | (u[1] >> b & 1) << 2 * b + 1 for b in range(ZU))


def low_zooms(name: str = 'height') -> int:
    """z 11 .. 7 of ``height`` from the stored z 12 heights (0.1 m); weights = number of pixels with data."""
    from PIL import Image
    c = _open_rw(name); z0 = SETS[name]['z'][0]; n = 0; mask = (1 << 20) - 1
    ids = [r[0] for r in c.execute('SELECT id FROM tile WHERE id >= ? AND id < ?', (tid(ZU, 0, 0), tid(ZU + 1, 0, 0)))]
    for z in range(ZU - 1, z0 - 1, -1):
        up = {}
        for i in ids:
            up.setdefault((i >> 20 & mask) >> 1 << 20 | (i & mask) >> 1, []).append(i)
        ids = []
        with c:
            for p, ch in up.items():
                H = np.zeros((2 * T, 2 * T)); A = np.zeros((2 * T, 2 * T), bool)
                for i in ch:
                    x, y = (i >> 20 & mask) & 1, (i & mask) & 1; s = np.s_[y * T:(y + 1) * T, x * T:(x + 1) * T]
                    H[s], A[s] = height_of(Image.open(io.BytesIO(c.execute('SELECT data FROM tile WHERE id=?', (i,)).fetchone()[0])))
                q = lambda v: v[::2, ::2] + v[1::2, ::2] + v[::2, 1::2] + v[1::2, 1::2]        # noqa: E731
                w = q(A.astype(float)); b = encode(name, q(np.where(A, H, 0)) / np.maximum(w, 1), w >= 2); i = z << 40 | p
                c.execute('DELETE FROM tile WHERE id=?', (i,))
                if b:
                    c.execute('INSERT INTO tile VALUES (?,?)', (i, b)); ids.append(i); n += 1
    with c:
        c.execute('INSERT OR REPLACE INTO meta VALUES ("low", ?)', (str(n),))
    c.close()
    return n


def build(names, workers: int = 2, only=None) -> dict:
    """One pass for all *names* (height alone, or slope-1m + traces-1m).  A killed worker breaks the pool: exit, restart, go on."""
    import shutil
    from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
    import multiprocessing as mp
    import tile_index
    names = tuple(sorted(names))
    if names not in (('height',), ('slope-1m', 'traces-1m')):
        raise SystemExit('build height alone, or slope-1m and traces-1m together (one read of the DTM)')
    db = {n: _open_rw(n) for n in names}; al = units(); want = [u for u in al if only is None or u in only]; bad = n = 0; t0 = time.time(); size = dict.fromkeys(names, 0); net = {}
    for c in db.values():
        with c:
            c.execute('INSERT OR REPLACE INTO meta VALUES ("dataset", ?)', (str(tile_index.DEFAULT_DATASET),)); c.execute('INSERT OR REPLACE INTO meta VALUES ("units", ?)', (str(len(al)),))
    wk = None; sd = {n: side(n) for n in ('hillshade_flat', 'terrain_cells')} if names != ('height',) else {}
    if names == ('height',):
        wk = sqlite3.connect(work_path(), timeout=60); wk.execute('CREATE TABLE IF NOT EXISTS unit (id INTEGER PRIMARY KEY, data BLOB NOT NULL)'); wk.commit()
    have = set.intersection(*({r[0] for r in c.execute('SELECT id FROM unit')} for c in db.values()))
    again = set.intersection(*({r[0] for r in c.execute('SELECT id FROM unit_old')} if c.execute('SELECT 1 FROM sqlite_master WHERE name="unit_old"').fetchone() else set() for c in db.values()))
    todo = sorted((u for u in want if tid(ZU, *u) not in have), key=lambda u: (tid(ZU, *u) in again, morton(u))); groups = {}          # unit_old: there already with older encoders, done again last
    for u in todo:
        groups.setdefault((tid(ZU, *u) in again, morton(u) >> 4), []).append(u)         # 4 x 4 units
    groups = list(groups.values()); print(f'{"+".join(names)}: {len(want)} units, {len(todo)} to do', flush=True)
    with ProcessPoolExecutor(workers, mp_context=mp.get_context('spawn')) as ex:
        run = set()
        while groups or run:
            while groups and len(run) < workers:                # single units come back at once within a group of four
                g = groups.pop(0); run.add(ex.submit(_job, names, g[:4])); groups[:0] = [g[4:]] if g[4:] else []
            done, run = wait(run, return_when=FIRST_COMPLETED)
            for u, r, err, sec, cpu, by in (x for f in done for x in f.result()):
                if err:
                    bad += 1; print(f'unit {u}: {err}', flush=True)
                    continue
                n += 1
                if wk is not None:              # first: a unit marked as done always has its work copy
                    with wk:
                        wk.execute('INSERT OR REPLACE INTO unit VALUES (?,?)', (tid(ZU, *u), r['work']))
                for k, c in sd.items():
                    with c:
                        if k == 'hillshade_flat':
                            c.executemany('INSERT OR REPLACE INTO tile VALUES (?,?)', r['flat']); size['flat'] = size.get('flat', 0) + sum(len(d) for _, d in r['flat'])
                        else:
                            size['cells'] = size.get('cells', 0) + len(r['cells'] or b'')
                            if r['cells_error']:
                                print(f'unit {u}: columns failed, tiles are fine: {r["cells_error"]}', flush=True)
                        c.execute('INSERT OR REPLACE INTO unit VALUES (?,?,?)', (tid(ZU, *u), r['cells'] if k == 'terrain_cells' else None, r['cells_error']))
                for k, c in db.items():
                    b = sum(len(d) for _, d in r[k]); size[k] += b
                    with c:
                        c.executemany('INSERT OR REPLACE INTO tile VALUES (?,?)', r[k]); c.execute('INSERT OR REPLACE INTO unit VALUES (?,?,?,?,?)', (tid(ZU, *u), int(time.time()), len(r[k]), b, sec))
                el = time.time() - t0
                print(f'{time.strftime("%F %T")} {n}/{len(todo)} unit {u} in {sec} s; total {" ".join(f"{k} {v / 1e6:.0f} MB" for k, v in size.items())}, {el / 3600:.1f} h, about {el / n * (len(todo) - n) / 3600:.1f} h left', flush=True)
            if bad >= 12 or shutil.disk_usage(db_path(names[0]).parent).free < MIN_FREE:
                print('too many errors or less than 8 GB of disk free, stopping', flush=True); bad += 1; groups = []
    for c in db.values():
        c.close()
    if names == ('height',) and not bad:
        print(f'low zooms: {low_zooms()} tiles', flush=True)
    return {'done': n, 'failed': bad, 'left': len(todo) - n}


# === SECTION: store ===

def recode() -> dict:
    """slope-1m tiles stored as WebP -> class code, in small commits beside a running build; the freed pages are used again."""
    from PIL import Image
    c = _open_rw('slope-1m'); lut = {int(r) << 16 | int(g) << 8 | int(b): i for i, (r, g, b) in enumerate(PALETTE[:6])}; at = -1; n = old = new = 0; key = np.array(sorted(lut)); val = np.array([lut[k] for k in key], np.uint8)
    while rows := c.execute('SELECT id, data FROM tile WHERE id > ? ORDER BY id LIMIT 200', (at,)).fetchall():
        at = rows[-1][0]; out = []
        for i, d in rows:
            if d[:4] == b'RIFF':
                q = np.asarray(Image.open(io.BytesIO(d)).convert('RGBA')).astype(np.uint32); k = q[..., 0] << 16 | q[..., 1] << 8 | q[..., 2]; j = np.minimum(np.searchsorted(key, k), 5); a = q[..., 3] > 0
                if (key[j] != k)[a].any():
                    raise SystemExit(f'tile {i}: unknown colour')
                m = np.where(a, val[j], 6).astype(np.uint8); b = tf.pack_classes(m)
                if (tf.unpack_classes(b) != m).any():
                    raise SystemExit(f'tile {i}: code does not come back')
                out.append((b, i)); n += 1; old += len(d); new += len(b)
        if out:
            with c:
                c.executemany('UPDATE tile SET data=? WHERE id=?', out)
    c.close()
    return {'recoded': n, 'mb_before': round(old / 1e6, 1), 'mb_after': round(new / 1e6, 1)}


def db_path(name: str) -> Path:
    return Path(os.environ.get('TERRAIN_TILES_DIR') or Path(__file__).resolve().parent / 'data') / f'{name.replace("-", "_")}.sqlite'


def _open_rw(name: str) -> sqlite3.Connection:
    p = db_path(name); p.parent.mkdir(parents=True, exist_ok=True); new = not p.exists(); c = sqlite3.connect(p, timeout=60); algo = SETS[name]['algo']
    if new:
        c.execute('PRAGMA page_size=512')
    for q in _SCHEMA:
        c.execute(q)
    c.execute('INSERT OR IGNORE INTO meta VALUES ("algo", ?)', (algo,)); c.commit()
    if c.execute('SELECT v FROM meta WHERE k="algo"').fetchone()[0] != algo:
        raise SystemExit(f'{p} was built by another algorithm; move it away first')
    return c


def _ro(name: str):
    p = db_path(name)
    return sqlite3.connect(f'file:{p}?mode=ro', uri=True, timeout=5) if p.exists() else None


def status(name: str) -> dict:
    c = _ro(name)
    if c is None:
        return {'ready': False, 'complete': False}
    m = dict(c.execute('SELECT k, v FROM meta')); n, t, b, ts = c.execute('SELECT count(*), sum(tiles), sum(bytes), max(ts) FROM unit').fetchone(); c.close(); want = int(m.get('units') or 0)
    v = hashlib.blake2b(repr((m.get('algo'), m.get('dataset'), n, t, b, ts, m.get('low'))).encode(), digest_size=5).hexdigest(); low = int(m.get('low') or 0)
    return {'ready': bool(n), 'version': v, 'algo': m.get('algo'), 'dataset': m.get('dataset'), 'units': n, 'units_total': want, 'complete': n >= want > 0 and (name != 'height' or low > 0),
            'tiles': (t or 0) + low, 'mb': round((b or 0) / 1e6, 1), 'file_mb': round(db_path(name).stat().st_size / 1e6, 1), 'built_at': ts}


def check(name: str) -> dict:
    """Before the copy goes live: database intact, every unit has its tiles, a sample decodes and has hard alpha."""
    from PIL import Image
    c = _ro(name); s = status(name); ok = c.execute('PRAGMA quick_check').fetchone()[0]; n = c.execute('SELECT count(*) FROM tile').fetchone()[0]; bad = 0
    for _, d in c.execute('SELECT id, data FROM tile WHERE id % 97 = 0'):
        try:
            im = Image.open(io.BytesIO(convert(name, d, SETS[name]['ext']))); bad += im.size != (T, T) or ('A' in im.mode and not np.isin(np.asarray(im.getchannel('A')), (0, 255)).all())
        except Exception:  # noqa: BLE001
            bad += 1
    c.close()
    return {**s, 'sqlite': ok, 'tiles_found': n, 'bad_in_sample': bad, 'ok': ok == 'ok' and n == s['tiles'] and not bad and s['complete']}


def get(name: str, z: int, x: int, y: int) -> bytes | None:
    c = _ro(name)
    if c is None:
        return None
    try:
        r = c.execute('SELECT data FROM tile WHERE id=?', (tid(z, x, y),)).fetchone()
    finally:
        c.close()
    return r[0] if r else None


# === SECTION: HTTP ===

_NAMES = '<any("height", "slope-1m", "traces-1m"):name>'


CACHE = 'public, max-age=31536000, immutable'                  # only for addresses with the current ?v=


@functools.lru_cache(16)
def _version_at(name, mtime):
    return status(name).get('version')


def _version(name):
    p = db_path(name)
    return _version_at(name, p.stat().st_mtime_ns) if p.exists() else None


@bp.route(f'/tiles/{_NAMES}/<int:z>/<int:x>/<int:y>.<any(avif, webp, png):ext>')
def tile(name, z, x, y, ext):
    q = SETS[name]; z0, z1 = q['z']
    if ext not in (q['tiles'], 'webp'):
        return jsonify({'error': f'{name} comes as {q["tiles"]} or webp'}), 404
    if not (z0 <= z <= z1 and x < 2 ** z and y < 2 ** z):
        return jsonify({'error': f'z must be {z0}..{z1}, x and y inside the tile grid (512 px tiles)'}), 400
    try:
        b = get(name, z, x, y)
    except sqlite3.Error as e:
        log.warning('%s: %s', name, e); r = jsonify({'error': 'store unavailable'}); r.status_code = 503; r.headers['Retry-After'] = '60'; r.headers['Access-Control-Allow-Origin'] = '*'
        return r
    h = {'Access-Control-Allow-Origin': '*', 'Cache-Control': CACHE if request.args.get('v') == _version(name) else 'public, max-age=300'}
    if b is None:
        return Response(status=204, headers=h)
    h['ETag'] = '"' + hashlib.blake2b(b, digest_size=8).hexdigest() + ('' if ext == q['ext'] else '-' + ext[0]) + '"'
    if request.headers.get('If-None-Match') == h['ETag']:
        return Response(status=304, headers=h)
    if name == 'traces-1m' and ext == 'webp' and b[:4] != b'RIFF':          # a QGIS print asks for many at once
        from hillshade_tiles import kept
        b = kept('traces-1m-webp95', z, x, y, b, lambda s: convert(name, s, ext))
    return Response(b := convert(name, b, ext) if b[:4] != b'RIFF' or ext != 'webp' else b, mimetype='image/webp' if b[:4] == b'RIFF' else f'image/{ext}', headers=h)


@bp.route(f'/tiles/{_NAMES}.json')
def tilejson(name):
    q = SETS[name]; base = request.url_root.rstrip('/')
    if request.headers.get('X-Forwarded-Proto') == 'https' and base.startswith('http://'):
        base = 'https://' + base[7:]
    s = status(name); v = f"?v={s['version']}" if s.get('version') else ''; u = lambda e: f'{base}/tiles/{name}/{{z}}/{{x}}/{{y}}.{e}{v}'     # noqa: E731
    r = jsonify({'tilejson': '3.0.0', 'name': f'srtm-lidar-at {q["title"]}', 'scheme': 'xyz', 'format': q['tiles'], 'tileSize': T, 'tiles': [u(q['tiles'])], 'tiles_webp': [u('webp')],
                 'qgis_uri': 'type=xyz&url=' + quote(u(q['qgis']), safe=':/{}') + f'&zmin={q["z"][0]}&zmax={q["z"][1]}&tilePixelRatio=2' + ('&interpretation=maptilerterrain' if name == 'height' else ''),
                 'minzoom': q['z'][0], 'maxzoom': q['z'][1], 'bounds': list(BOUNDS), 'leaflet': {'tileSize': T, 'zoomOffset': -1}, **q['extra'],
                 'alpha': '0 or 255; transparent outside Austria and where the terrain model has no data; empty tiles answer 204',
                 'attribution': 'BEV ALS DTM (CC BY 4.0, bearbeitet); Staatsgrenze © OpenStreetMap contributors (ODbL)', 'status': s})
    r.headers['Cache-Control'] = 'public, max-age=300'; r.headers['Access-Control-Allow-Origin'] = '*'
    return r


def main() -> int:
    a = argparse.ArgumentParser(description=__doc__.split('\n')[0]); a.add_argument('--build', nargs='+', choices=list(SETS)); a.add_argument('--workers', type=int, default=2)
    a.add_argument('--units', help='x,y;x,y (z 12): only these'); a.add_argument('--status', action='store_true'); a.add_argument('--recode', action='store_true', help='slope tiles stored as WebP -> class code'); a.add_argument('--check', choices=list(SETS)); o = a.parse_args(); logging.basicConfig(level=logging.WARNING)
    if o.build:
        r = build(o.build, o.workers, {tuple(map(int, u.split(','))) for u in o.units.split(';')} if o.units else None); print(json.dumps(r))
        return 1 if r['failed'] or r['left'] else 0
    r = recode() if o.recode else check(o.check) if o.check else {n: status(n) for n in SETS}; print(json.dumps(r, indent=1))
    return 0 if r.get('ok', True) else 1


if __name__ == '__main__':
    raise SystemExit(main())

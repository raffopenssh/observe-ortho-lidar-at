"""hillshade_low — /tiles/hillshade (256 px PNG, z 7-17) from area-mean heights, with the light and tone of hillshade-1m.

z 7-13 are shaded from the 1 m terrain model averaged down to each zoom (never from a smaller hillshade) and stored in
``data/hillshade_low.sqlite``; z 14-17 are z 13 enlarged, made on request.  Source: the work copy of the height run
(``height_z13_cm.sqlite``, 1 cm steps).  One vertical exaggeration per zoom, the same for all of Austria (JSON: encoding.exaggeration).

Switch: ``hillshade_tiles`` serves this set as soon as a complete store is there.  Taking the file away brings the old 25 m set back.

    python3 hillshade_low.py --build [--k 13=1.0,12=1.2,...] | --calibrate | --check
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import io
import json
import math
import os
import shutil
import sqlite3
import time
from pathlib import Path

import numpy as np

ALGO, T, Z0, Z1, ZTOP, FLAT = 'hl-2', 256, 7, 13, 17, 180
BOUNDS = (9.4, 46.3, 17.2, 49.1)
X0, Y0, NX, NY = 67 * 32, 43 * 32, 4 * 32, 3 * 32          # z 12 units covered: whole z 7 tiles (67..70, 43..45)
AREA = (2213, 1430, 2215, 1432)                             # Johnsbach: z 12 tiles for the exaggeration


def db_path() -> Path:
    return Path(os.environ.get('HILLSHADE_LOW_DB') or Path(__file__).resolve().parent / 'data' / 'hillshade_low.sqlite')


def tid(z, x, y):
    return z << 40 | x << 20 | y


def lat_rows(z: int, y0: int, n: int) -> np.ndarray:
    """Latitude of n pixel rows from row y0 (whole map)."""
    return np.degrees(np.arctan(np.sinh(math.pi * (1 - 2 * (y0 + 0.5 + np.arange(n)) / (T << z)))))


# the map client recognises this set by the word "azimuths" in the JSON field encoding.light (hillshade_tiles._low_json): keep it
PAD = 4                      # pixels read around a tile


def _faces(z: np.ndarray, full: np.ndarray, m) -> np.ndarray:
    """Mean shade (light of hillshade-1m) of the four faces around each pixel: forward and backward slope in each direction.  Central
    differences leave crests level, which draws bright lines along every ridge.  A side without full height takes the opposite slope."""
    from hillshade_1m import AZ
    c = z[1:-1, 1:-1]; pair = lambda p, q, a, b: (np.where(a, p, np.where(b, q, 0)), np.where(b, q, np.where(a, p, 0)))       # noqa: E731
    X = pair((z[1:-1, 2:] - c) / m, (c - z[1:-1, :-2]) / m, full[1:-1, 2:], full[1:-1, :-2]); Y = pair((z[2:, 1:-1] - c) / m, (c - z[:-2, 1:-1]) / m, full[2:, 1:-1], full[:-2, 1:-1]); o = 0
    for dx in X:
        for dy in Y:
            g2 = dx * dx + dy * dy; e = np.sqrt(0.5 / (1 + g2)); num = np.zeros_like(g2); den = num.copy()
            for a in AZ:
                s, k = math.sin(math.radians(a)), math.cos(math.radians(a)); w = (dx * k + dy * s) ** 2 + 1e-6 * g2 + 1e-12; num += w * np.clip(e * (1 + k * dy - s * dx), 0, 1); den += w
            o = o + num / den * 255
    return o / 4


def grey(h: np.ndarray, m, k: float) -> np.ndarray:
    """Shade of a ``window``; its PAD ring is consumed.  Pixels only partly covered by the terrain model (negative there) have a
    skewed mean height: they take the grey of the nearest full one."""
    from scipy.ndimage import distance_transform_edt
    full = np.isfinite(h) & (h > 0); P = PAD - 1; n, c = h.shape; mm = np.broadcast_to(np.asarray(m, np.float64).reshape(-1, 1), (n - 2 * PAD, 1)); mm = np.pad(mm, ((P, P), (0, 0)), 'edge')
    g = _faces(np.where(full, h, 0).astype(np.float64) * k, full, mm); f = full[1:-1, 1:-1]
    if not f.all():
        if not f.any():
            return np.full((n - 2 * PAD, c - 2 * PAD), float(FLAT))
        d, ix = distance_transform_edt(~f, return_indices=True); g = np.where(d <= P, g[tuple(ix)], FLAT)
    return g[P:-P, P:-P]


# === SECTION: heights, one memory-mapped grid per zoom ===

def heights(tmp: Path) -> dict:
    import terrain_tiles as tt
    w = sqlite3.connect(f'file:{tt.work_path()}?mode=ro', uri=True); t = sqlite3.connect(f'file:{tt.db_path("height")}?mode=ro', uri=True); G = {}
    for z in range(Z1, Z0 - 1, -1):
        s = (NY * T * 2 >> (Z1 - z), NX * T * 2 >> (Z1 - z)); G[z] = np.memmap(tmp / f'z{z}.f4', np.float32, 'w+', shape=s)
    from PIL import Image
    n = 0
    for i, b in w.execute('SELECT id, data FROM unit'):
        x, y = i >> 20 & 0xFFFFF, i & 0xFFFFF; dm = None
        if not b:
            continue
        if b[:1] == b'd':
            dm = np.zeros((1024, 1024))
            for j in range(2):
                for k in range(2):
                    r = t.execute('SELECT data FROM tile WHERE id=?', (tid(13, 2 * x + k, 2 * y + j),)).fetchone()
                    if r:
                        dm[j * 512:j * 512 + 512, k * 512:k * 512 + 512] = tt.height_of(Image.open(io.BytesIO(r[0])))[0]
        h, ok = tt.unpack_cm(b, dm); q = lambda v: v.reshape(512, 2, 512, 2).sum((1, 3)); c = q(ok.astype(float)); v = q(np.where(ok, h, 0)) / np.maximum(c, 1)       # noqa: E731
        r, s = (y - Y0) * 2 * T, (x - X0) * 2 * T; G[Z1][r:r + 512, s:s + 512] = np.where(c >= 2, np.where(c == 4, v + 1000, -v - 1000), 0); n += 1        # height + 1000; 0 = none, negative = partly covered
    for z in range(Z1 - 1, Z0 - 1, -1):
        a, o = G[z + 1], G[z]
        for r in range(0, o.shape[0], 512):
            v = np.asarray(a[2 * r:2 * r + 1024]); q = lambda u: u.reshape(u.shape[0] // 2, 2, -1, 2).sum((1, 3))       # noqa: E731
            c = q((v != 0).astype(np.float32)); w = q(abs(v).astype(np.float64)) / np.maximum(c, 1); o[r:r + 512] = np.where(c >= 2, np.where(q((v > 0).astype(np.float32)) == 4, w, -w), 0)
    return {'n': n, **G}


def window(G, z: int, r0: int, c0: int, n: int, m: int) -> np.ndarray:
    """Heights + 1000 of n rows, m columns and PAD around them; negative = partly covered, NaN = none."""
    a = G[z]; o = np.full((n + 2 * PAD, m + 2 * PAD), np.nan, np.float32); R, C = r0 - PAD, c0 - PAD; r, c = max(R, 0), max(C, 0); v = np.asarray(a[r:max(r0 + n + PAD, 0), c:max(c0 + m + PAD, 0)])
    o[r - R:r - R + v.shape[0], c - C:c - C + v.shape[1]] = np.where(v != 0, v, np.nan)
    return o


def metres(z: int, y0: int, n: int) -> np.ndarray:
    return (40075016.686 / (T << z) * np.cos(np.radians(lat_rows(z, y0, n))))[:, None]


# === SECTION: exaggeration ===

def calibrate(G, store: str) -> dict:
    """Per zoom the exaggeration that gives the mean |grey - 180| of hillshade-1m z 12 at AREA; never falls towards low zooms."""
    from PIL import Image
    c = sqlite3.connect(f'file:{store}?mode=ro', uri=True); d = []
    for x in range(AREA[0], AREA[2] + 1):
        for y in range(AREA[1], AREA[3] + 1):
            r = c.execute('SELECT data FROM tile WHERE id=?', (tid(12, x, y),)).fetchone()
            if r is None:
                raise SystemExit(f'hillshade-1m z 12 {x}/{y} is not there yet')
            d.append(abs(np.asarray(Image.open(io.BytesIO(r[0])).convert('L')).astype(float) - FLAT).mean())
    want = float(np.mean(d)); out = {}; last = 1.0
    for z in range(Z1, Z0 - 1, -1):
        s = T * 2 >> (Z1 - z); r0, c0 = (AREA[1] - Y0) * s, (AREA[0] - X0) * s; n = 3 * s; h = window(G, z, r0, c0, n, n); m = metres(z, (Y0 * s) + r0, n); f = lambda k: abs(grey(h, m, k) - FLAT).mean()       # noqa: E731
        lo, hi = 0.5, 12.0
        for _ in range(30):
            k = (lo + hi) / 2; lo, hi = (k, hi) if f(k) < want else (lo, k)
        k = max(last, round(round(lo / 0.05) * 0.05, 2)); last = k; out[z] = {'k': k, 'mean': round(float(f(k)), 2), 'mean_k1': round(float(f(1.0)), 2), 'target': round(want, 2)}
    return out


# === SECTION: build ===

def png(g: np.ndarray, a: np.ndarray) -> bytes:
    from PIL import Image
    im = Image.fromarray(g) if a.all() else Image.merge('LA', (Image.fromarray(g), Image.fromarray(a.astype(np.uint8) * 255))); b = io.BytesIO(); im.save(b, 'PNG', optimize=True)
    return b.getvalue()


def inside(z: int, x: int, y: int, n: int = 1) -> np.ndarray:
    import austria_mask
    from hillshade_tiles import _to3035
    p = (np.arange(n * T) + 0.5) / T; lon = (x + p) / 2 ** z * 360 - 180; E, N = _to3035().transform(*np.meshgrid(lon, lat_rows(z, y * T, n * T))); m = austria_mask.inside(E, N)
    if m is None:
        raise RuntimeError('no national outline (austria_mask.py --fetch)')
    return m


def tile_pixels(G, z: int, x: int, y: int, k: float):
    """(grey uint8, alpha) of one stored tile; two pixels beyond the border keep their grey for the enlarged zooms."""
    from scipy.ndimage import binary_dilation
    s = 12 - z; r0 = y * T - (Y0 * T >> s if s >= 0 else Y0 * T << -s); c0 = x * T - (X0 * T >> s if s >= 0 else X0 * T << -s); h = window(G, z, r0, c0, T, T); ok = np.isfinite(h[PAD:-PAD, PAD:-PAD])
    if not ok.any():
        return None
    a = inside(z, x, y) & ok
    if not a.any() and z < Z1:
        return None
    g = np.clip(np.round(grey(h, metres(z, y * T, T), k)), 0, 255); near = ok & binary_dilation(np.pad(a, 3), iterations=3)[3:-3, 3:-3]
    return np.where(near, g, FLAT).astype(np.uint8), a


def build(k: dict, tmp: Path, store: str) -> dict:
    import austria_mask
    import terrain_tiles as tt
    s = tt.status('height')
    if not s.get('complete'):
        raise SystemExit(f'height set not complete: {s}')
    tmp.mkdir(parents=True, exist_ok=True); G = heights(tmp); cal = calibrate(G, store); K = {z: k.get(z, cal[z]['k']) for z in cal}; print('exaggeration', K, json.dumps(cal), flush=True)
    part = db_path().with_suffix('.part'); part.unlink(missing_ok=True); c = sqlite3.connect(part); c.execute('PRAGMA page_size=4096'); c.execute('CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)'); c.execute('CREATE TABLE tile (id INTEGER PRIMARY KEY, data BLOB NOT NULL)'); st = {}
    for z in range(Z0, Z1 + 1):
        n = q = lo = hi = px = 0; f = 2.0 ** (z - 12)
        for y in range(int(Y0 * f), int((Y0 + NY) * f)):
            for x in range(int(X0 * f), int((X0 + NX) * f)):
                r = tile_pixels(G, z, x, y, K[z])
                if r is None or not r[1].any():
                    continue
                b = png(*r); c.execute('INSERT INTO tile VALUES (?,?)', (tid(z, x, y), b)); n += 1; q += len(b); v = r[0][r[1]]; px += v.size; lo += int((v == 0).sum()); hi += int((v == 255).sum())
        c.commit(); st[z] = {'tiles': n, 'mb': round(q / 1e6, 1), 'black_pct': round(100 * lo / px, 3), 'white_pct': round(100 * hi / px, 3)}; print('z', z, st[z], flush=True)
    meta = {'algo': ALGO, 'complete': True, 'built_at': int(time.time()), 'exaggeration': {str(z): v for z, v in K.items()}, 'calibration': cal, 'zooms': st, 'outline': austria_mask.version(), 'source_version': s.get('version')}
    meta['version'] = hashlib.blake2b(json.dumps(meta, sort_keys=True).encode(), digest_size=5).hexdigest(); c.execute('INSERT INTO meta VALUES (?,?)', ('doc', json.dumps(meta))); c.commit(); c.close(); os.replace(part, db_path()); shutil.rmtree(tmp)
    return meta


# === SECTION: read side ===

@functools.lru_cache(4)
def _doc(path, mtime):
    c = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
    try:
        return json.loads(c.execute("SELECT v FROM meta WHERE k='doc'").fetchone()[0])
    except (sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        c.close()


def doc():
    """The published build or None (then the old set is served)."""
    p = db_path()
    try:
        d = _doc(str(p), p.stat().st_mtime_ns)
    except OSError:
        return None
    return d if d and d.get('complete') else None


def _get(z, x, y):
    c = sqlite3.connect(f'file:{db_path()}?mode=ro', uri=True, timeout=5)
    try:
        r = c.execute('SELECT data FROM tile WHERE id=?', (tid(z, x, y),)).fetchone()
    finally:
        c.close()
    return r[0] if r else None


@functools.lru_cache(64)
def _pixels(z, x, y, version):
    from PIL import Image
    b = _get(z, x, y)
    return None if b is None else np.asarray(Image.open(io.BytesIO(b)).convert('LA'))[..., 0]


def enlarged(z: int, x: int, y: int, version: str) -> bytes | None:
    """z 14-17: bilinear between the z 13 pixels, across tile edges; the outline at full sharpness."""
    f = 1 << (z - Z1); X, Y = x // f, y // f
    if _pixels(Z1, X, Y, version) is None:
        return None
    a = inside(z, x, y)
    if not a.any():
        return None
    p = lambda o: (o * T + np.arange(T) + 0.5) / f - 0.5                                           # noqa: E731  position in z 13 pixels of tile X, Y
    u, v = p(x - X * f), p(y - Y * f); r0, c0 = int(np.floor(v[0])), int(np.floor(u[0])); n = T // f + 2; q = np.empty((n, n)); me = _pixels(Z1, X, Y, version)
    for i in range(n):
        for j in (0, 1, 2):                                                                        # tile left, own, right
            s = c0 + np.arange(n); m = np.floor_divide(s, T) == j - 1
            if m.any():
                R = r0 + i; t = _pixels(Z1, X + j - 1, Y + R // T, version)
                q[i, m] = t[R % T, s[m] % T] if t is not None else me[min(max(R, 0), T - 1), np.clip(s[m], 0, T - 1)]
    i, j = np.floor(v).astype(int), np.floor(u).astype(int); dv, du = (v - i)[:, None], (u - j)[None]; i -= r0; j -= c0; g = lambda e, h: q[np.ix_(i + e, j + h)]       # noqa: E731
    o = (g(0, 0) * (1 - du) + g(0, 1) * du) * (1 - dv) + (g(1, 0) * (1 - du) + g(1, 1) * du) * dv
    return png(np.where(a, np.round(o), FLAT).astype(np.uint8), a)


def tile(z: int, x: int, y: int) -> bytes | None:
    return _get(z, x, y) if z <= Z1 else enlarged(z, x, y, doc()['version'])


def check() -> dict:
    d = doc(); c = sqlite3.connect(f'file:{db_path()}?mode=ro', uri=True); s = c.execute('PRAGMA quick_check').fetchone()[0]; n = dict(c.execute('SELECT id >> 40, count(*) FROM tile GROUP BY 1')); ok = bool(d) and s == 'ok' and n == {int(z): v['tiles'] for z, v in d['zooms'].items()}
    return {'ok': ok, 'sqlite': s, 'tiles': n, 'file_mb': round(db_path().stat().st_size / 1e6, 1), 'doc': d}


if __name__ == '__main__':
    a = argparse.ArgumentParser(description=__doc__.split('\n')[0]); a.add_argument('--build', action='store_true'); a.add_argument('--check', action='store_true'); a.add_argument('--k'); a.add_argument('--tmp', default=str(Path(__file__).resolve().parent / 'data' / 'low_tmp')); o = a.parse_args()
    if o.build:
        import hillshade_1m
        build({int(p.split('=')[0]): float(p.split('=')[1]) for p in o.k.split(',')} if o.k else {}, Path(o.tmp), str(hillshade_1m.db_path()))
    r = check(); print(json.dumps(r, indent=1)); raise SystemExit(0 if r['ok'] else 1)

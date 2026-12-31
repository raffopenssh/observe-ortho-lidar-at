"""hillshade_1m — national 1 m hillshade from the BEV ALS DTM, one SQLite file of ready 512 px AVIF tiles.

BUILD (a VM with free bandwidth, never the primary): ``--build`` walks Austria in z 12 units (~6.6 km), reads the
1 m DTM straight from the BEV COGs, resamples it once (cubic spline) to the tile lattice, shades, encodes.  One
transaction per unit: stop and restart at any time.  Zooms below the base are area means of the unit's own shade.
SERVE (primary): copy the file to ``data/hillshade_1m.sqlite``.  The route reads finished bytes: no render, no gate.

* Tiles: 512 px, z 12..16 in XYZ tile coordinates (Leaflet: tileSize 512, zoomOffset -1); z 16 = 0.81 m per pixel.
* Light: four lamps (225, 270, 315, 360 deg, altitude 45) weighted by sin^2(aspect - azimuth).  One lamp at 315
  leaves 9 % of a cliff scene pure black, exactly where trees need checking; this 0.1 %, in 30 % fewer bytes.
  Flat = 180, as in /tiles/hillshade.  Shade is a picture: tree classes come from the DTM itself (tree_slope).
* Alpha: tiles cut by the border or by missing DTM are RGBA; all others are plain grey and fully opaque.

    python3 hillshade_1m.py --build [--workers 2] [--bbox w,s,e,n] [--max-units N]
    python3 hillshade_1m.py --status | --check | --export z/x/y out.avif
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
from flask import Blueprint, Response, jsonify, request

log = logging.getLogger('hillshade_1m')
bp = Blueprint('hillshade_1m', __name__)

ALGO = 'h1m-1'                  # bump on any change of the pixels; a store of another algo is refused by --build
T = 512
Z, ZU = 16, 12                  # base zoom, unit zoom (also the lowest one stored)
QUALITY, SPEED = 45, 6          # AVIF: rmse ~2.3 grey levels; speed 5 is 5 % smaller and four times slower
BLOCK = 4                       # base tiles per side shaded in one go
AZ = (225.0, 270.0, 315.0, 360.0)
BOUNDS = (9.4, 46.3, 17.2, 49.1)
_SCHEMA = ('CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)',
           'CREATE TABLE IF NOT EXISTS unit (id INTEGER PRIMARY KEY, ts INT, tiles INT, bytes INT, seconds REAL)',
           'CREATE TABLE IF NOT EXISTS tile (id INTEGER PRIMARY KEY, data BLOB NOT NULL)')


def db_path() -> Path:
    return Path(os.environ.get('HILLSHADE_1M_DB') or Path(__file__).resolve().parent / 'data' / 'hillshade_1m.sqlite')


def tid(z: int, x: int, y: int) -> int:
    return z << 40 | x << 20 | y


# === SECTION: pixels ===

def shade(z: np.ndarray, m: float) -> np.ndarray:
    """Grey (float, 0..255) of a DTM with *m* metres per pixel; the outer pixel ring is consumed."""
    dy = (z[2:, 1:-1] - z[:-2, 1:-1]) / (2 * m); dx = (z[1:-1, 2:] - z[1:-1, :-2]) / (2 * m)
    g2 = dx * dx + dy * dy; r = np.sqrt(0.5 / (1 + g2)); num = np.zeros_like(g2); den = num.copy()
    for a in AZ:
        s, c = math.sin(math.radians(a)), math.cos(math.radians(a))
        w = (dx * c + dy * s) ** 2 + 1e-6 * g2 + 1e-12           # sin^2(aspect - azimuth), up to the factor g2
        num += w * np.clip(r * (1 + c * dy - s * dx), 0, 1); den += w
    return num / den * 255


def sample(dtm: np.ndarray, x0: float, y1: float, E, N) -> np.ndarray:
    """Cubic spline of a 1 m grid read by ``tree_slope.Rasters.read((x0, .., .., y1))``; NaN where it has gaps.
    The BEV sheets start at x.5, so pixel (0, 0) of that window is centred on (x0, y1), a whole metre."""
    from scipy.ndimage import distance_transform_edt, map_coordinates
    rc = np.stack([y1 - N, E - x0]).astype(np.float32); bad = np.isnan(dtm); gaps = bad.any()
    if gaps:                    # nearest height under the gaps: no spline ringing next to them
        dtm = dtm[tuple(distance_transform_edt(bad, return_distances=False, return_indices=True))]
    out = map_coordinates(dtm, rc, order=3, mode='nearest', output=np.float32)
    if gaps:
        out[map_coordinates(bad.astype(np.float32), rc, order=1, mode='constant', cval=1.0) > 0.01] = np.nan
    return out


def lattice(x: int, y: int, n: int):
    """EPSG:3035 E, N of the pixel centres of n x n base tiles from (x, y) with a 1 px halo, metres per pixel."""
    from hillshade_tiles import _to3035
    k = 2.0 ** Z; p = (np.arange(n * T + 2) - 0.5) / T
    lon = (x + p) / k * 360 - 180; lat = np.degrees(np.arctan(np.sinh(math.pi * (1 - 2 * (y + p) / k))))
    E, N = _to3035().transform(*np.meshgrid(lon, lat))
    return E, N, 40075016.686 * math.cos(math.radians(lat[lat.size // 2])) / k / T


def encode(g: np.ndarray, a: np.ndarray) -> bytes | None:
    """AVIF of one tile; None = nothing in it."""
    from PIL import Image
    if not a.any():
        return None
    im = Image.fromarray(g)
    if not a.all():
        im = Image.merge('LA', (im, Image.fromarray(a.astype(np.uint8) * 255)))
    b = io.BytesIO(); im.save(b, 'avif', quality=QUALITY, speed=SPEED, max_threads=1)
    return b.getvalue()


def fold(g: np.ndarray, a: np.ndarray) -> tuple:
    """Half size: mean of the opaque ones of four pixels, opaque from two on."""
    q = lambda v: v[::2, ::2] + v[1::2, ::2] + v[::2, 1::2] + v[1::2, 1::2]      # noqa: E731
    n = q(a.astype(np.float32)); s = q(np.where(a, g, 0).astype(np.float32))
    return np.where(n > 0, s / np.maximum(n, 1), 180), n >= 2


# === SECTION: build ===

_R = None


def _read(box) -> np.ndarray | None:
    global _R
    import tile_index
    import tree_slope
    if not tile_index.find_tiles_for_bbox(*box):
        return None
    if _R is None:
        import raster_io        # noqa: F401 — sets the GDAL environment; then smaller caches, there are several workers
        os.environ.update(GDAL_CACHEMAX='192', VSI_CACHE_SIZE=str(16 << 20)); _R = tree_slope.Rasters()
    if len(_R.ds) > 6:
        _R.close()
    return _R.read('DTM', box)


def build_unit(ux: int, uy: int, read=_read) -> dict:
    """All tiles of one z 12 unit: {id, tiles [(id, bytes)], seconds}.  Raises when the source fails."""
    import austria_mask
    t0 = time.time(); k = 1 << (Z - ZU); n = k * T; x0, y0 = ux * k, uy * k; out = []
    G = np.full((n, n), 180, np.uint8); A = np.zeros((n, n), bool)
    for j in range(0, k, BLOCK):
        for i in range(0, k, BLOCK):
            E, N, m = lattice(x0 + i, y0 + j, BLOCK)
            ins = austria_mask.inside(E[1:-1, 1:-1], N[1:-1, 1:-1])
            if ins is None:
                raise RuntimeError('no national outline (austria_mask.py --fetch)')
            if not ins.any():
                continue
            box = (int(E.min()) - 8, int(N.min()) - 8, int(E.max()) + 9, int(N.max()) + 9)
            dtm = read(box)
            if dtm is None or np.isnan(dtm).all():
                continue
            v = shade(sample(dtm, box[0], box[3], E, N), m); ok = ins & np.isfinite(v)
            s = np.s_[j * T:(j + BLOCK) * T, i * T:(i + BLOCK) * T]
            G[s] = np.where(ok, np.round(np.nan_to_num(v, nan=180.0)), 180).astype(np.uint8); A[s] = ok
    g, a = G, A
    for z in range(Z, ZU - 1, -1):
        k = 1 << (z - ZU)
        for j in range(k):
            for i in range(k):
                s = np.s_[j * T:(j + 1) * T, i * T:(i + 1) * T]; b = encode(np.round(g[s]).astype(np.uint8), a[s])
                if b:
                    out.append((tid(z, ux * k + i, uy * k + j), b))
        if z > ZU:
            g, a = fold(g, a)
    return {'id': tid(ZU, ux, uy), 'tiles': out, 'seconds': round(time.time() - t0, 1)}


def units(bbox=BOUNDS) -> list:
    """Units that touch Austria, row by row (neighbours share DTM blocks)."""
    import austria_mask
    from hillshade_tiles import _to3035, tile_bounds
    f = lambda lon, lat: (int((lon + 180) / 360 * 2 ** ZU), int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * 2 ** ZU))  # noqa: E731
    (x0, y1), (x1, y0) = f(bbox[0], bbox[1]), f(bbox[2], bbox[3]); out = []
    for y in range(y0, y1 + 1):
        for x in range(x0, x1 + 1):
            b = tile_bounds(ZU, x, y); c = austria_mask.inside(*(np.atleast_1d(v) for v in _to3035().transform((b[0] + b[2]) / 2, (b[1] + b[3]) / 2)))
            if austria_mask.near_border(*b) or (c is not None and c.any()):
                out.append((x, y))
    return out


def _open_rw() -> sqlite3.Connection:
    p = db_path(); p.parent.mkdir(parents=True, exist_ok=True); new = not p.exists(); c = sqlite3.connect(p, timeout=60)
    if new:
        c.execute('PRAGMA page_size=512')           # tiles are 0.4-30 KB: small pages, no 2 KB lost per blob
    for q in _SCHEMA:
        c.execute(q)
    c.execute('INSERT OR IGNORE INTO meta VALUES ("algo", ?)', (ALGO,)); c.commit()
    if c.execute('SELECT v FROM meta WHERE k="algo"').fetchone()[0] != ALGO:
        raise SystemExit(f'{p} was built by another algorithm; move it away first')
    return c


def _job(u):
    try:
        return u, build_unit(*u), None
    except Exception as e:  # noqa: BLE001 — unit stays open
        return u, None, f'{type(e).__name__}: {e}'


def build(workers: int = 2, bbox=BOUNDS, max_units: int | None = None) -> dict:
    import multiprocessing as mp
    import shutil
    import tile_index
    c = _open_rw(); have = {r[0] for r in c.execute('SELECT id FROM unit')}; al = units(bbox)
    todo = [u for u in al if tid(ZU, *u) not in have][:max_units]; t0 = time.time(); n = bad = row = 0; size = 0
    with c:
        c.execute('INSERT OR REPLACE INTO meta VALUES ("dataset", ?)', (str(tile_index.DEFAULT_DATASET),))
        c.execute('INSERT OR REPLACE INTO meta VALUES ("units", ?)', (str(len(units())),))
    print(f'hillshade_1m: {len(al)} units, {len(todo)} to do', flush=True)
    with mp.get_context('spawn').Pool(workers, maxtasksperchild=40) as pool:
        for u, r, err in pool.imap_unordered(_job, todo):
            if err:
                bad += 1; row += 1; print(f'unit {u}: {err}', flush=True)
                if row >= 6:                        # source down: leave, the next start goes on here
                    pool.terminate()
                    break
                continue
            row = 0; n += 1; b = sum(len(d) for _, d in r['tiles']); size += b
            with c:
                c.executemany('INSERT OR REPLACE INTO tile VALUES (?,?)', r['tiles'])
                c.execute('INSERT OR REPLACE INTO unit VALUES (?,?,?,?,?)', (r['id'], int(time.time()), len(r['tiles']), b, r['seconds']))
            el = time.time() - t0
            print(f'{time.strftime("%F %T")} {n}/{len(todo)} unit {u} {len(r["tiles"])} tiles {b / 1e6:.1f} MB in {r["seconds"]} s; '
                  f'total {size / 1e6:.0f} MB, {el / 3600:.1f} h, about {el / n * (len(todo) - n) / 3600:.1f} h left', flush=True)
            if shutil.disk_usage(db_path().parent).free < 1.5e9:
                print('less than 1.5 GB of disk free, stopping', flush=True); pool.terminate(); bad += 1
                break
    c.close()
    return {'done': n, 'failed': bad, 'left': len(todo) - n}


# === SECTION: read side ===

def _ro():
    p = db_path()
    return sqlite3.connect(f'file:{p}?mode=ro', uri=True, timeout=5) if p.exists() else None


def status() -> dict:
    c = _ro()
    if c is None:
        return {'ready': False}
    m = dict(c.execute('SELECT k, v FROM meta')); n, t, b, ts = c.execute('SELECT count(*), sum(tiles), sum(bytes), max(ts) FROM unit').fetchone(); c.close()
    want = int(m.get('units') or 0)
    v = hashlib.blake2b(repr((m.get('algo'), m.get('dataset'), n, t, b, ts)).encode(), digest_size=5).hexdigest()     # changes with every rebuilt unit
    return {'ready': bool(n), 'version': v, 'algo': m.get('algo'), 'dataset': m.get('dataset'), 'units': n, 'units_total': want, 'complete': n >= want > 0,
            'tiles': t or 0, 'mb': round((b or 0) / 1e6, 1), 'file_mb': round(db_path().stat().st_size / 1e6, 1), 'built_at': ts}


def check() -> dict:
    """Before the copy goes live: database intact, every unit has its tiles, a sample decodes."""
    from PIL import Image
    c = _ro(); s = status(); ok = c.execute('PRAGMA quick_check').fetchone()[0]
    n = c.execute('SELECT count(*) FROM tile').fetchone()[0]; bad = 0
    for i, d in c.execute('SELECT id, data FROM tile WHERE id % 997 = 0'):
        try:
            bad += Image.open(io.BytesIO(d)).size != (T, T)
        except Exception:  # noqa: BLE001
            bad += 1
    c.close()
    return {**s, 'sqlite': ok, 'tiles_found': n, 'bad_in_sample': bad, 'ok': ok == 'ok' and n == s['tiles'] and not bad and s['complete']}


def get(z: int, x: int, y: int) -> bytes | None:
    c = _ro()
    if c is None:
        return None
    try:
        r = c.execute('SELECT data FROM tile WHERE id=?', (tid(z, x, y),)).fetchone()
    finally:
        c.close()
    return r[0] if r else None


CACHE = 'public, max-age=31536000, immutable'                  # only for addresses with the current ?v=


@functools.lru_cache(4)
def _version_at(path, mtime):
    return status().get('version')


def _version():
    p = db_path()
    return _version_at(str(p), p.stat().st_mtime_ns) if p.exists() else None


@functools.lru_cache(256)
def webp(b: bytes) -> bytes:
    """The stored tile as WebP for programs without AVIF (QGIS): about 10 ms.  Tiles that are mostly level ground go out lossless,
    because maps raise the contrast there and a second lossy step would show."""
    from PIL import Image
    im = Image.open(io.BytesIO(b)); o = io.BytesIO(); q = np.asarray(im.convert('LA')); a = q[..., 1] >= 128; flat = a.any() and (abs(q[..., 0][a].astype(int) - 180) <= 8).mean() >= 0.5
    im.convert('RGBA' if 'A' in im.mode else 'RGB').save(o, 'WEBP', **({'lossless': True, 'quality': 20, 'method': 2} if flat else {'quality': 75, 'method': 2}))
    return o.getvalue()


@bp.route('/tiles/hillshade-1m/<int:z>/<int:x>/<int:y>.<any(avif, webp):ext>')
def tile(z, x, y, ext='avif'):
    if not (ZU <= z <= Z and x < 2 ** z and y < 2 ** z):
        return jsonify({'error': f'z must be {ZU}..{Z}, x and y inside the tile grid (512 px tiles)'}), 400
    try:
        b = get(z, x, y)
    except sqlite3.Error as e:
        log.warning('hillshade_1m: %s', e); r = jsonify({'error': 'store unavailable'}); r.status_code = 503; r.headers['Retry-After'] = '60'; r.headers['Access-Control-Allow-Origin'] = '*'
        return r
    h = {'Access-Control-Allow-Origin': '*', 'X-Resolution-M': '1', 'Cache-Control': CACHE if request.args.get('v') == _version() else 'public, max-age=300'}
    if b is None:
        return Response(status=204, headers=h)
    h['ETag'] = '"' + hashlib.blake2b(b, digest_size=8).hexdigest() + ('-w' if ext == 'webp' else '') + '"'
    if request.headers.get('If-None-Match') == h['ETag']:
        return Response(status=304, headers=h)
    if ext == 'webp':
        from hillshade_tiles import kept
        b = kept('hillshade-1m-webp', z, x, y, b, webp)
    return Response(b, mimetype=f'image/{ext}', headers=h)


@bp.route('/tiles/hillshade-1m.json')
def tilejson():
    base = request.url_root.rstrip('/')
    if request.headers.get('X-Forwarded-Proto') == 'https' and base.startswith('http://'):
        base = 'https://' + base[7:]
    s = status(); q = f"?v={s['version']}" if s.get('version') else ''         # tiles live a year in browsers: a rebuild gets new URLs
    r = jsonify({'tilejson': '3.0.0', 'name': 'srtm-lidar-at hillshade 1 m', 'scheme': 'xyz', 'format': 'avif', 'tileSize': T,
                 'tiles': [f'{base}/tiles/hillshade-1m/{{z}}/{{x}}/{{y}}.avif{q}'], 'minzoom': ZU, 'maxzoom': Z,
                 'tiles_webp': [f'{base}/tiles/hillshade-1m/{{z}}/{{x}}/{{y}}.webp{q}'],
                 'qgis_uri': 'type=xyz&url=' + quote(f'{base}/tiles/hillshade-1m/{{z}}/{{x}}/{{y}}.webp{q}', safe=':/{}') + f'&zmin={ZU}&zmax={Z}&tilePixelRatio=2',
                 'bounds': list(BOUNDS),
                 'native_resolution_m': 1, 'leaflet': {'tileSize': T, 'zoomOffset': -1},
                 'encoding': {'flat': 180, 'light': 'azimuths 225, 270, 315, 360, altitude 45, weighted by sin^2(aspect - azimuth)'},
                 'alpha': 'transparent outside Austria and where the terrain model has no data; empty tiles answer 204',
                 'attribution': 'BEV ALS DTM (CC BY 4.0, bearbeitet); Staatsgrenze © OpenStreetMap contributors (ODbL)', 'status': s})
    r.headers['Cache-Control'] = 'public, max-age=300'; r.headers['Access-Control-Allow-Origin'] = '*'
    return r


def main() -> int:
    a = argparse.ArgumentParser(description=__doc__.split('\n')[0]); a.add_argument('--build', action='store_true'); a.add_argument('--status', action='store_true')
    a.add_argument('--check', action='store_true'); a.add_argument('--workers', type=int, default=2); a.add_argument('--bbox'); a.add_argument('--max-units', type=int)
    a.add_argument('--export', nargs=2, metavar=('Z/X/Y', 'FILE')); o = a.parse_args(); logging.basicConfig(level=logging.WARNING)
    if o.build:
        r = build(o.workers, tuple(map(float, o.bbox.split(','))) if o.bbox else BOUNDS, o.max_units); print(json.dumps(r))
        return 1 if r['failed'] else 0
    if o.export:
        Path(o.export[1]).write_bytes(get(*map(int, o.export[0].split('/'))) or b'')
        return 0
    r = check() if o.check else status(); print(json.dumps(r, indent=1))
    return 0 if r.get('ok', True) else 1


if __name__ == '__main__':
    raise SystemExit(main())

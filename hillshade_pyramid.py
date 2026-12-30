"""hillshade_pyramid — prebuilt hillshade tiles for z 7, 8, 9 (docs/hillshade-seams.md → Low zooms).

Every tile is ONE fold of the finished z 10 shade (never a shaded coarse DEM,
never a fold of a fold): area mean over the opaque z 10 px, an output px is
opaque when at least half of its source px are, then the contrast the mean
takes away is put back around flat ground::

    v = 180 + (mean - 180) * GAIN[z]      rounded, clamped to 1..255

Blocks of 2/4/8 px never cross a tile edge, so neighbours cannot disagree.

Nothing is computed per request: ``--build`` (``hillshade-pyramid.timer``,
primary, no-op while current) writes ``data/hillshade_pyramid/<build>/z/x/y.png``
and then swaps ``current.json``; ``hillshade_tiles`` only reads.  A build is
current while the tileset version AND the latest ingest of every KG match.
z 10 tiles come from the shared PNG disk cache, so a rebuild after one ingest
re-renders only the z 10 tiles that KG touches.

    python3 hillshade_pyramid.py --build [--force]
    python3 hillshade_pyramid.py --status
    python3 tests/test_hillshade_pyramid.py

Changing GAIN or fold() changes already-served tiles: bump
``hillshade_tiles.RENDER_VERSION`` with it (clients cache for a year on it).
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import os
import shutil
import sys
import time
from pathlib import Path

import numpy as np

ZMIN, SRC_Z = 7, 10
GAIN = {9: 1.2, 8: 1.4, 7: 1.6}
FLAT = 180                               # == hillshade_tiles.FLAT_GREY
TILE = 256
BOUNDS = (9.4, 46.3, 17.2, 49.1)         # TileJSON bounds; padded to whole z 7 tiles below
DIR = Path(os.environ.get('HILLSHADE_PYRAMID_DIR',
                          str(Path(__file__).resolve().parent / 'data' / 'hillshade_pyramid')))
_cur: dict = {'key': None, 'doc': None}


# --- fold ------------------------------------------------------------------
def fold(grey, alpha, f: int, gain: float):
    """(grey, alpha) uint8 → the same, *f* times smaller."""
    h, w = grey.shape[0] // f, grey.shape[1] // f
    op = alpha > 0
    n = op.reshape(h, f, w, f).sum((1, 3))
    s = np.where(op, grey, 0).astype(np.int64).reshape(h, f, w, f).sum((1, 3))
    ok = 2 * n >= f * f
    mean = s / np.maximum(n, 1)
    v = np.clip(np.rint(FLAT + (mean - FLAT) * gain), 1, 255)
    return np.where(ok, v, 0).astype(np.uint8), np.where(ok, 255, 0).astype(np.uint8)


def decode(png: bytes):
    from PIL import Image
    a = np.asarray(Image.open(io.BytesIO(png)).convert('RGBA'))
    return a[..., 0], a[..., 3]


def encode(grey, alpha) -> bytes:
    """Same PNG flavour as hillshade_tiles.render (RGBA, level 6)."""
    from PIL import Image
    buf = io.BytesIO()
    Image.fromarray(np.dstack([grey, grey, grey, alpha]), 'RGBA').save(
        buf, format='PNG', optimize=False, compress_level=6)
    return buf.getvalue()


def fold_z7(x7: int, y7: int, source):
    """Yield ``(z, x, y, png)`` for the non-empty z 7-9 tiles under one z 7 tile.
    ``source(x, y)`` → z 10 PNG bytes, falsy = no data."""
    k = 1 << (SRC_Z - ZMIN)
    grey = np.zeros((k * TILE, k * TILE), np.uint8)
    alpha = np.zeros_like(grey)
    for j in range(k):
        for i in range(k):
            png = source(x7 * k + i, y7 * k + j)
            if png:
                at = np.s_[j * TILE:(j + 1) * TILE, i * TILE:(i + 1) * TILE]
                grey[at], alpha[at] = decode(png)
    for z in range(SRC_Z - 1, ZMIN - 1, -1):
        g, a = fold(grey, alpha, 1 << (SRC_Z - z), GAIN[z])
        m = 1 << (z - ZMIN)
        for j in range(m):
            for i in range(m):
                at = np.s_[j * TILE:(j + 1) * TILE, i * TILE:(i + 1) * TILE]
                if a[at].any():
                    yield z, x7 * m + i, y7 * m + j, encode(g[at], a[at])


# --- read side (web workers) -------------------------------------------------
def current():
    """Manifest of the published build or None; re-read only when it changes."""
    p = DIR / 'current.json'
    try:
        st = p.stat()
        key = (st.st_mtime_ns, st.st_ino)
        if _cur['key'] != key:
            doc = json.loads(p.read_text())
            doc['tiles'] = frozenset(doc['tiles'])
            _cur.update(doc=doc, key=key)
        return _cur['doc']
    except (OSError, ValueError, KeyError):
        return None


def read(doc, z: int, x: int, y: int) -> bytes:
    """PNG bytes, b'' = no Austria in the tile.  OSError if the file is gone."""
    if f'{z}/{x}/{y}' not in doc['tiles']:
        return b''
    return (DIR / doc['build'] / str(z) / str(x) / f'{y}.png').read_bytes()


# --- build side (batch tier) -------------------------------------------------
def z7_tiles():
    from math import asinh, pi, radians, tan
    n = 1 << ZMIN
    def row(lat):
        return int((1 - asinh(tan(radians(lat))) / pi) / 2 * n)
    w, s, e, nn = BOUNDS
    return [(x, y) for x in range(int((w + 180) / 360 * n), int((e + 180) / 360 * n) + 1)
            for y in range(row(nn), row(s) + 1)]


def _source(x: int, y: int) -> bytes:
    """The z 10 tile exactly as served: shared disk cache, else rendered (and cached)."""
    import hillshade_tiles as hs
    import search_index as si
    kgs = si.get_index().kgs_in_bbox(*hs.tile_bounds(SRC_Z, x, y))
    if not kgs:
        return b''
    key = f'hillshade/{SRC_Z}/{x}/{y}/{hs._stamp(kgs)}'
    png = hs._disk_get(key)
    if png is None:
        png = hs.render(SRC_Z, x, y, 'hillshade', kgs=kgs) or b''
        hs._disk_put(key, png)
    return png


def _wanted() -> tuple:
    """(tileset version, stamp over every KG of the pyramid)."""
    import hillshade_tiles as hs
    import search_index as si
    t = z7_tiles()
    w, _, _, n = hs.tile_bounds(ZMIN, *min(t))
    _, s, e, _ = hs.tile_bounds(ZMIN, *max(t))
    kgs = si.get_index().kgs_in_bbox(w, s, e, n)
    return hs.tileset_version(), hashlib.blake2b(
        repr((hs._stamp(kgs), sorted(GAIN.items()))).encode(), digest_size=6).hexdigest()


def build(force: bool = False, source=None, wanted=None) -> dict:
    """Build + publish when the published one is not current.  An exception or an
    empty country leaves the published build in place."""
    DIR.mkdir(parents=True, exist_ok=True)
    with open(DIR / 'build.lock', 'w') as lk:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {'state': 'busy'}
        version, stamp = (wanted or _wanted)()       # before the first read: an ingest meanwhile → next run
        old = current()
        if old and not force and (old['version'], old['stamp']) == (version, stamp):
            return {'state': 'current', **summary(old)}
        src, t0 = source or _source, time.time()
        name = f'{stamp}-{int(t0 * 1000):x}'
        out, tiles, size, n10 = DIR / name, [], {}, 0

        def counted(x, y):
            nonlocal n10
            png = src(x, y)
            n10 += bool(png)
            return png
        try:
            for x7, y7 in z7_tiles():
                for z, x, y, png in fold_z7(x7, y7, counted):
                    p = out / str(z) / str(x) / f'{y}.png'
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(png)
                    tiles.append(f'{z}/{x}/{y}')
                    size[z] = size.get(z, 0) + len(png)
            if not tiles:
                raise RuntimeError('no z 10 tile has data — nothing published')
            doc = {'build': name, 'version': version, 'stamp': stamp, 'tiles': tiles,
                   'count': {str(z): sum(t.startswith(f'{z}/') for t in tiles) for z in sorted(size)},
                   'kb': {str(z): round(size[z] / 1000, 1) for z in sorted(size)},
                   'gain': {str(z): g for z, g in sorted(GAIN.items())}, 'z10_tiles': n10,
                   'secs': round(time.time() - t0, 1),
                   'built_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
            tmp = DIR / 'current.json.tmp'
            tmp.write_text(json.dumps(doc))
            os.replace(tmp, DIR / 'current.json')
        except BaseException:
            shutil.rmtree(out, ignore_errors=True)
            raise
        keep = {name, (old or {}).get('build')}      # a worker may still hold the previous manifest
        for d in DIR.iterdir():
            if d.is_dir() and d.name not in keep:
                shutil.rmtree(d, ignore_errors=True)
        return {'state': 'built', **summary(doc)}


def summary(doc) -> dict:
    return {**{k: v for k, v in doc.items() if k != 'tiles'},
            'tile_count': len(doc['tiles']), 'total_kb': round(sum(doc['kb'].values()), 1)}


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--build', action='store_true')
    ap.add_argument('--force', action='store_true', help='rebuild even when current')
    ap.add_argument('--status', action='store_true')
    a = ap.parse_args()
    if a.build:
        print(json.dumps(build(a.force)))
    else:
        d = current()
        print(json.dumps(summary(d) if d else {'state': 'not built'}))
        sys.exit(0 if d else 1)

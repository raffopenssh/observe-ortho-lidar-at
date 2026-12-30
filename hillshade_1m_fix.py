"""hillshade_1m_fix — two repairs of a finished hillshade-1m store, each one transaction (all or nothing), new status.version.

    --border   alpha of the border tiles exactly 0 or 255 (cut at 128, stored lossless); the greys are the stored ones, no download
    --flat     swaps in the flat tiles from data/hillshade_flat.sqlite (made by terrain_tiles --build slope-1m traces-1m), when that
               store holds every unit

    HILLSHADE_1M_DB=... python3 hillshade_1m_fix.py --border | --flat
"""
from __future__ import annotations

import argparse
import io
import json
import sqlite3
import time
from concurrent.futures import ProcessPoolExecutor

import numpy as np

import hillshade_1m as h
import terrain_tiles as tt

MASK = (1 << 20) - 1


def harden(d: bytes) -> bytes | None:
    """The border tile with hard alpha; the tile itself when it is opaque or hard already; None when nothing is left."""
    from PIL import Image
    im = Image.open(io.BytesIO(d))
    if 'A' not in im.mode:
        return d
    q = np.asarray(im.convert('LA')); a = q[..., 1]
    if np.isin(a, (0, 255)).all():
        return d
    m = a >= 128
    if not m.any():
        return None
    b = io.BytesIO(); kw = {} if m.all() else {'advanced': tt.ALPHA}; g = Image.fromarray(np.where(m, q[..., 0], 180).astype(np.uint8))
    (g if m.all() else Image.merge('LA', (g, Image.fromarray(m.astype(np.uint8) * 255)))).save(b, 'avif', quality=75, speed=6, max_threads=1, **kw)
    return b.getvalue()


def _hard(p):
    return p[0], harden(p[1]), p[1]


def _unit(i: int) -> int:
    z = i >> 40
    return h.tid(h.ZU, (i >> 20 & MASK) >> (z - h.ZU), (i & MASK) >> (z - h.ZU))


def _apply(c, new, key: str) -> dict:
    """new: iterable of (id, bytes or None = delete)."""
    n = gone = 0; units = set(); c.execute('BEGIN IMMEDIATE')
    try:
        for i, b in new:
            if b is None:
                c.execute('DELETE FROM tile WHERE id=?', (i,)); gone += 1
            else:
                c.execute('UPDATE tile SET data=? WHERE id=?', (b, i))
            n += 1; units.add(_unit(i))
        now = int(time.time()); B = {}
        for i, s in c.execute('SELECT id, length(data) FROM tile'):
            u = _unit(i); q = B.setdefault(u, [0, 0]); q[0] += 1; q[1] += s
        for u in units:
            c.execute('UPDATE unit SET ts=?, tiles=?, bytes=? WHERE id=?', (now, *B.get(u, (0, 0)), u))
        c.execute('INSERT OR REPLACE INTO meta VALUES (?, ?)', (key, str(now))); c.execute('COMMIT')
    except BaseException:
        c.execute('ROLLBACK'); raise
    return {'changed': n, 'removed': gone, 'units': len(units)}


def _open():
    s = h.status()
    if not s.get('complete'):
        raise SystemExit(f'store not complete: {s}')
    c = sqlite3.connect(h.db_path(), timeout=60, isolation_level=None); c.execute('PRAGMA cache_size=-50000')
    return c


def border(workers: int = 2) -> dict:
    c = _open(); r = sqlite3.connect(f'file:{h.db_path()}?mode=ro', uri=True); out = []
    alpha = (p for p in r.execute('SELECT id, data FROM tile') if b'auxl' in p[1][:600])            # AVIF with an alpha plane
    with ProcessPoolExecutor(workers) as ex:
        while True:
            g = [p for _, p in zip(range(400), alpha)]
            if not g:
                break
            out += [(i, b) for i, b, old in ex.map(_hard, g, chunksize=20) if b is not old and b != old]
    r.close()
    return _apply(c, out, 'border')


def flat() -> dict:
    c = _open(); f = sqlite3.connect(f'file:{tt.db_path("height").with_name("hillshade_flat.sqlite")}?mode=ro', uri=True)
    have = {r[0] for r in f.execute('SELECT id FROM unit')}; want = {r[0] for r in c.execute('SELECT id FROM unit')}
    if want - have:
        raise SystemExit(f'{len(want - have)} units of the flat store are missing')
    return _apply(c, f.execute('SELECT id, data FROM tile'), 'flat')


if __name__ == '__main__':
    a = argparse.ArgumentParser(description=__doc__.split('\n')[0]); a.add_argument('--border', action='store_true'); a.add_argument('--flat', action='store_true'); o = a.parse_args()
    if o.border:
        print('border', json.dumps(border()), flush=True)
    if o.flat:
        print('flat', json.dumps(flat()), flush=True)
    s = h.check(); print(json.dumps(s, indent=1)); raise SystemExit(0 if s['ok'] else 1)

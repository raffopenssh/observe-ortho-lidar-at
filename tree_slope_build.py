"""tree_slope_build — measure tree heights on steep ground (``tree_slope`` stage 2) on a VM WITHOUT the corpus.

Apices come from the public per-KG containers (``/api/v1/kg/<code>/cells?format=h3b``: positions as served),
one KG at a time and not kept; rasters straight from the BEV COGs.  The result is an ordinary
``tree_slope`` store that the primary takes over with ``tree_slope.py --install``.
"""
from __future__ import annotations

import logging
import os
import zlib
from pathlib import Path

import numpy as np

log = logging.getLogger('tree_slope_build')
BASE = os.environ.get('SRTM_BASE', 'http://localhost:8100')


class Public:
    """Apices of the KG in hand, decoded from its public container."""

    def __init__(self, keep: Path | None = None):
        import requests
        self.s = requests.Session(); self.s.headers['User-Agent'] = 'srtm-lidar-dev tree_slope_build'
        self.keep = keep; self.kg = None; self.v = None; self.dig = None; self.bytes = 0

    def _blob(self, kg: str) -> bytes:
        p = self.keep / f'{kg}.h3b' if self.keep else None
        if p is not None and p.exists():
            return p.read_bytes()
        import time
        for a in range(6):
            try:
                r = self.s.get(f'{BASE}/api/v1/kg/{kg}/cells?format=h3b', timeout=120)
                if r.status_code == 200:
                    self.bytes += len(r.content)
                    return r.content
                wait = float(r.headers.get('Retry-After') or 10 * 2 ** a); why = r.status_code
            except OSError as e:
                wait, why = 10 * 2 ** a, e
            log.warning('container %s: %s, again in %.0f s', kg, why, wait); time.sleep(min(wait, 600))
        raise RuntimeError(f'container {kg} unavailable')

    def _load(self, kg: str) -> None:
        if self.kg == kg:
            return
        self.v, self.dig = decode(self._blob(kg)); self.kg = kg

    def digest(self, kg: str) -> str:
        self._load(kg)
        return self.dig

    def apices(self, kg: str, min_h: float = 0.0) -> tuple:
        self._load(kg); m = self.v[2] >= min_h
        return tuple(a[m] for a in self.v)


def decode(b: bytes) -> tuple:
    """h3b container -> ((x, y, h, slope_p90) of every apex, digest)."""
    import json
    import struct
    import cells_api as ca
    import ne_h3
    n = struct.unpack_from('<I', b, len(ne_h3.H3B_MAGIC) + 1)[0]; o = len(ne_h3.H3B_MAGIC) + 5
    hdr = json.loads(b[o:o + n]); base = int(hdr['body_offset']); out = [[], [], [], []]
    rb = hdr['record_bytes']
    if (rb['nec1'], rb['neo1'], rb['net1']) != (0, ca.REC, 4):
        raise ValueError(f'unknown record layout {rb}')
    for c in hdr['chunks']:
        t = int(c['trees'] or 0)
        if not t:
            continue
        z = zlib.decompress(b[base + c['off']:base + c['off'] + c['len']]); k = int(c['cells']); e = k * ca.REC
        obs = np.frombuffer(ne_h3._unshuffle(z[:e], ca.REC, k), ca.OBS_DT); d = ca.decode_trees(np.frombuffer(ne_h3._unshuffle(z[e:e + 4 * t], 4, t), '<u4'))
        i = np.repeat(np.arange(k), obs['tn'].astype(np.int64))
        if i.size != t:
            raise ValueError('tree counts do not match the rows')
        cen = ca._centres_3035(obs['id'])
        for q, v in zip(out, ((cen[i, 0] + d['dx']).astype(np.int32), (cen[i, 1] + d['dy']).astype(np.int32), d['h_m'].astype(np.float32), obs['s90'][i])):
            q.append(v)
    return tuple(np.concatenate(v) if v else np.zeros(0, t) for v, t in zip(out, (np.int32, np.int32, np.float32, np.uint8))), hdr['neo1_digest']


# === SECTION: national run ===

MIN_H = 3.0


def _codes() -> list:
    import json
    return sorted(json.loads((Path(__file__).resolve().parent / 'kg_bbox_r1.json').read_text())['bbox'])


_W: dict = {}


def _legacy() -> list:
    """KGs with an apex the first matcher did not find, or with three it only placed nearby."""
    import tree_slope as ts
    out = []; con = ts._conn()
    for kg, b in con.execute('SELECT kg, data FROM kg WHERE length(data) > 0'):
        h = ts.unpack(b)['how']
        if (h == 0).any() or (h == 2).sum() >= 3:
            out.append(kg)
    con.close()
    return sorted(out)


def _redo(kg: str):
    return _job(kg, True)


def _job(kg: str, redo: bool = False):
    import time
    import tree_slope as ts
    if not _W:
        import os
        import raster_io        # noqa: F401 — sets the GDAL environment; then smaller caches, there are several workers
        os.environ.update(GDAL_CACHEMAX='192', VSI_CACHE_SIZE=str(16 << 20))
        _W['pub'] = ts.SRC = Public(); _W['ras'] = ts.Rasters()
    R = _W['ras']
    if len(R.ds) > 8:
        R.close()
    for a in range(3):
        try:
            return kg, ts.rate_kg(kg, MIN_H, rasters=R, flags=False, band=ts.WIDE, redo=redo), None
        except Exception as e:  # noqa: BLE001 — the KG stays open
            err = f'{type(e).__name__}: {e}'; log.warning('%s: %s', kg, err); R.close(); time.sleep(30 * (a + 1))
    return kg, None, err


def run(workers: int = 2, kgs=None, max_n: int | None = None, redo: bool = False) -> dict:
    """Every KG once: apices >= 3 m in cells with slope_p90 >= 46 measured on the 1 m rasters.  Resumable."""
    import multiprocessing as mp
    import time
    import tree_slope as ts
    done = {r['kg'] for r in ts.runs() if r['min_h'] <= MIN_H and r['metric'] == ts.METRIC_ID}
    al = kgs or (_legacy() if redo else _codes()); todo = [k for k in al if redo or k not in done][:max_n]; t0 = time.time(); n = bad = row = 0; tot = {'n': 0, 'n_measured': 0, 'mb': 0.0}
    ts._conn(True).close(); print(f'tree_slope_build: {len(al)} KGs, {len(todo)} to do', flush=True)
    with mp.get_context('spawn').Pool(workers, maxtasksperchild=25) as pool:
        for kg, r, err in pool.imap_unordered(_redo if redo else _job, todo, chunksize=4):      # neighbours share raster blocks
            if err:
                bad += 1; row += 1; print(f'{kg}: {err}', flush=True)
                if row >= 6:                    # source down
                    pool.terminate()
                    break
                continue
            n += 1; row = 0
            for k in tot:
                tot[k] += r[k]
            if n % 10 == 0 or n == len(todo):
                el = time.time() - t0
                print(f'{time.strftime("%F %T")} {n}/{len(todo)} KGs, {tot["n"] / 1e6:.1f} M trees, {tot["n_measured"] / 1e6:.2f} M measured, '
                      f'{tot["mb"] / 1e3:.1f} GB rasters, {el / 3600:.1f} h, about {el / n * (len(todo) - n) / 3600:.1f} h left', flush=True)
    return {'done': n, 'failed': bad, 'left': len(todo) - n, **tot}


if __name__ == '__main__':
    import argparse
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0]); p.add_argument('--workers', type=int, default=2)
    p.add_argument('--kg', help='comma separated codes; default = all of Austria'); p.add_argument('--max', type=int); a = p.parse_args()
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s %(message)s'); r = run(a.workers, a.kg and a.kg.split(','), a.max); print(r)
    if not (a.kg or a.max or r['failed']):          # what the first matcher left open
        r = run(a.workers, redo=True); print('second look', r)
    raise SystemExit(1 if r['failed'] else 0)

"""bev_blocks — window reads from the BEV 1 m GeoTIFFs for the one-off national builds, same pixels as ``tree_slope.Rasters``.

Those builds spend > 90 % of their time waiting: BEV answers after 0.2-0.4 s whatever the size, one read after the other, and
GDAL keeps a 611 524 entry block index per open DSM sheet and thread (that memory got the workers killed).  Here
  * the index of a sheet is loaded once per process (and kept on disk),
  * neighbouring blocks go into one range request, no block is requested twice while it is cached,
  * a pool of threads only downloads and unpacks; ``plan`` / ``want`` announce windows, so the data is there when it is read,
  * the cache has a fixed size.
~32 connections per machine is where BEV's throughput levels off (30 Dec 2026).

    R = Blocks(threads=12, cache_mb=200); R.plan([('DTM', box), ...]); a = R.read('DTM', box)

Layer 'DTM/2' = second overview of the sheets, 1/4 of the pixels per side, 1/16 of the bytes.  An overview pixel is the mean
of its 4 x 4 m to 0.06 m rms in steep ground (0.02 m for 'DTM/1'), counted from the sheet's corner.  The geotransform GDAL derives
(3.99976 m, 50001 -> 12501) is wrong, by up to 3 m of position at the far edge (measured 30 Dec 2026).  Use ``points``, not ``read``.
"""
from __future__ import annotations

import os
import random
import struct
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

INDEX = Path(os.environ.get('BEV_INDEX_DIR') or Path.home() / '.cache' / 'bev_index')
GAP = 2                         # blocks read along to save a request
MAX_RUN = 2_000_000             # bytes per request at most
_HEAD = ('W', 'H', 'bw', 'bh', 'X', 'Y', 'nodata')              # whole numbers (X, Y in half metres: sheets start at x.5)
_TY = {1: 'u1', 2: 'S1', 3: '<u2', 4: '<u4', 12: '<f8', 16: '<u8'}


class Run:
    __slots__ = ('f', 'keys', 'c0', 'size', 'seen')


class Blocks:
    def __init__(self, threads: int = 12, cache_mb: int = 200):
        import tile_index
        import urllib3
        self.ti = tile_index; self.pool = ThreadPoolExecutor(threads); self.lock = threading.RLock(); self.cap = cache_mb << 20; self.busy = 2 * threads
        self.http = urllib3.PoolManager(maxsize=threads + 4, timeout=urllib3.Timeout(connect=20, read=60), retries=False)
        self.sheets = {}; self.ds = {}                          # ``ds``: the interface of Rasters
        self.close(); self.requests = self.bytes = 0; self.wait = 0.0

    def close(self) -> None:
        """Forget all blocks (also after an error); downloads under way end by themselves."""
        with self.lock:
            self.at = {}; self.runs = OrderedDict(); self.todo = deque(); self.size = self.unread = self.flying = 0

    # --- download side ---
    def _range(self, url: str, a: int, n: int) -> bytes:
        for q in range(6):
            try:
                r = self.http.request('GET', url, headers={'Range': f'bytes={a}-{a + n - 1}'})
                if r.status == 206 and len(r.data) == n:
                    self.requests += 1; self.bytes += n
                    return r.data
                e = f'HTTP {r.status}, {len(r.data)} of {n} bytes'
            except Exception as x:  # noqa: BLE001 — network
                e = f'{type(x).__name__}: {x}'
            time.sleep((1, 3, 10, 30, 60, 0)[q] * random.uniform(0.7, 1.3))
        raise OSError(f'{url} {a}+{n}: {e}')

    def _sheet(self, layer: str, t) -> dict:
        with self.lock:
            k = self.sheets.setdefault((layer, t), {'lock': threading.Lock()})
        with k['lock']:
            if 'off' not in k:
                layer, _, lv = layer.partition('/'); lv = int(lv or 0)
                url = self.ti.get_tile_url(layer, t[0], t[1], self.ti.DEFAULT_DATASET).replace('/vsicurl/', ''); p = INDEX / (url.rsplit('/', 2)[1] + '_' + url.rsplit('/', 1)[1] + (f'_ov{lv}' if lv else '') + '.npy')
                if not p.exists():                              # row 0: head, then per block offset, size
                    z = self._index(url, lv); p.parent.mkdir(parents=True, exist_ok=True); q = p.with_suffix(f'.{os.getpid()}.npy')
                    np.save(q, np.concatenate([np.array([[z[a] for a in _HEAD], [0] * len(_HEAD)], np.float64).T.astype(np.int64), np.stack([z['off'], z['cnt']], 1)])); os.replace(q, p)
                m = np.load(p, mmap_mode='r'); n = len(_HEAD)   # mapped: all processes share one copy
                k.update(url=url, **dict(zip(_HEAD, m[:n, 0].tolist())), off=m[n:, 0], cnt=m[n:, 1]); k['X'] /= 2; k['Y'] /= 2
                k['sx'], k['sy'] = (1 << lv,) * 2
        return k

    def _index(self, url: str, level: int = 0) -> dict:
        h = self._range(url, 0, 16)
        if h[:4] != b'II\x2b\0':
            raise ValueError(f'{url}: not a little-endian BigTIFF')
        o = struct.unpack('<Q', h[8:])[0]; geo = None
        for lv in range(level + 1):
            b = self._range(url, o, 4096); T = {}; m = struct.unpack('<Q', b[:8])[0]; o = struct.unpack('<Q', b[8 + 20 * m:16 + 20 * m])[0]
            for q in range(m):
                tag, ty, c = struct.unpack('<HHQ', b[8 + 20 * q:20 + 20 * q]); v = b[20 + 20 * q:28 + 20 * q]; n = c * np.dtype(_TY[ty]).itemsize if ty in _TY else 0
                if n and (tag not in (324, 325) or lv == level):
                    T[tag] = np.frombuffer(v[:n] if n <= 8 else self._range(url, struct.unpack('<Q', v)[0], n), _TY[ty])
            if lv == 0:
                geo = {q: T[q] for q in (33550, 33922, 42113)}
            elif not o and lv < level or int(T[254][0]) != 1:
                raise ValueError(f'{url}: no overview {level}')
        T.update(geo)
        g = lambda t, d=None: int(T[t][0]) if t in T else d          # noqa: E731
        if (g(258), g(259), g(277, 1), g(339), g(317, 1)) != (32, 5, 1, 3, 1) or 34264 in T or tuple(T[33550][:2]) != (1.0, 1.0) or T[33922][:2].any():
            raise ValueError(f'{url}: unexpected layout')
        nod = float(np.clip(float(T[42113].tobytes().split(b'\0')[0]), -1e6, 1e6))       # DSM: -3.4e38; beyond +-9000 is a gap anyway
        if any(v != int(v) for v in (2 * T[33922][3], 2 * T[33922][4], nod)):
            raise ValueError(f'{url}: origin or nodata is not a whole number')
        W, H, bw, bh = g(256), g(257), g(322), g(323)
        if T[324].size != -(-W // bw) * -(-H // bh):
            raise ValueError(f'{url}: block index does not fit')
        return {'W': W, 'H': H, 'bw': bw, 'bh': bh, 'X': 2 * T[33922][3], 'Y': 2 * T[33922][4], 'nodata': nod, 'off': T[324].astype(np.int64), 'cnt': T[325].astype(np.int64)}

    @staticmethod
    def _unpack(s: dict, data: bytes, off, cnt) -> np.ndarray:
        """Blocks side by side, unpacked by GDAL from a small TIFF in memory: the decoder of every other read."""
        from rasterio.io import MemoryFile
        n = len(off); T = [(256, 4, n * s['bw']), (257, 4, s['bh']), (258, 3, 32), (259, 3, 5), (262, 3, 1), (277, 3, 1), (322, 4, s['bw']), (323, 4, s['bh']), (324, 4, 0), (325, 4, 0), (339, 3, 3)]
        e = 8 + 2 + 12 * len(T) + 4; o = np.asarray(off - off[0] + e + 8 * n, '<u4'); c = np.asarray(cnt, '<u4'); h = b'II*\0' + struct.pack('<IH', 8, len(T))
        for tag, ty, v in T:
            a = {324: o, 325: c}.get(tag)
            h += struct.pack('<HHI', tag, ty, 1 if a is None else n) + (struct.pack('<I', v) if a is None else a.tobytes() if n == 1 else struct.pack('<I', e + (4 * n if tag == 325 else 0)))
        with MemoryFile(h + b'\0' * 4 + o.tobytes() + c.tobytes() + data) as m, m.open(driver='GTiff') as d:
            a = d.read(1)
        a[(a == np.float32(s['nodata'])) | (np.abs(a) > 9000)] = np.nan
        for q in np.flatnonzero(np.asarray(cnt) == 0):
            a[:, q * s['bw']:(q + 1) * s['bw']] = np.nan
        return a

    def _load(self, s: dict, i: int, n: int):
        o, c = s['off'][i:i + n], s['cnt'][i:i + n]
        if not c.any():
            return np.full((s['bh'], n * s['bw']), np.nan, np.float32)
        o = np.where(c == 0, o[c > 0][0], o)
        return self._unpack(s, self._range(s['url'], int(o[0]), int(o[-1] + c[-1] - o[0])), o, c)

    def _landed(self, _f) -> None:
        with self.lock:
            self.flying -= 1
        self._feed()

    # --- reader side ---
    def _parts(self, layer: str, box) -> list:
        x0, y0, x1, y1 = box; out = []
        for t in self.ti.find_tiles_for_bbox(*box):
            s = self._sheet(layer, t); f, h = s['sx'], s['sy']; co, ro = int(np.floor((x0 - s['X']) / f)), int(np.floor((s['Y'] - y1) / h))       # same pixels as raster_io
            e, g = (co + x1 - x0, ro + y1 - y0) if f == 1 else (int(np.ceil((x1 - s['X']) / f)), int(np.ceil((s['Y'] - y0) / h)))
            c0, r0 = max(co, 0), max(ro, 0); c1, r1 = min(e, s['W']), min(g, s['H'])
            if c1 > c0 and r1 > r0:
                out.append((t, s, co, ro, c0, r0, c1, r1))
        return out

    def want(self, reads, ahead: bool = False) -> None:
        """Send for whatever is missing of the windows (layer, box), neighbours in one request."""
        need = {}
        for layer, box in reads:
            for t, s, _, _, c0, r0, c1, r1 in self._parts(layer, box):
                for r in range(r0 // s['bh'], (r1 - 1) // s['bh'] + 1):
                    need.setdefault((layer, t, r), (s, set()))[1].update(range(c0 // s['bw'], (c1 - 1) // s['bw'] + 1))
        with self.lock:
            for (layer, t, r), (s, cs) in need.items():
                w = -(-s['W'] // s['bw']); cs = sorted(c for c in cs if not self._good((layer, t, r, c)))
                while cs:
                    n = 1
                    while n < len(cs) and cs[n] - cs[n - 1] <= GAP + 1 and s['off'][r * w + cs[n]] + s['cnt'][r * w + cs[n]] - s['off'][r * w + cs[0]] <= MAX_RUN \
                            and (np.diff(s['off'][r * w + cs[n - 1]:r * w + cs[n] + 1]) > 0).all():
                        n += 1
                    a, m = cs[0], cs[n - 1] - cs[0] + 1; cs = cs[n:]; u = Run(); u.c0 = a; u.seen = not ahead; u.size = m * s['bw'] * s['bh'] * 4; u.keys = [(layer, t, r, a + q) for q in range(m)]
                    self.at.update(dict.fromkeys(u.keys, u)); self.runs[id(u)] = u; self.size += u.size; self.flying += 1
                    if ahead:
                        self.unread += u.size
                    u.f = self.pool.submit(self._load, s, r * w + a, m); u.f.add_done_callback(self._landed)
            if self.size > self.cap:                    # oldest first; what was ordered ahead and not read yet stays, and so does what this call needs
                here = {id(self.at[layer, t, r, c]) for (layer, t, r), (_, cs) in need.items() for c in cs}
                for i, u in list(self.runs.items()):
                    if self.size <= self.cap:
                        break
                    if u.seen and u.f.done() and i not in here:
                        self._forget(i, u)

    def _forget(self, i, u) -> None:
        del self.runs[i]; self.size -= u.size
        if not u.seen:
            self.unread -= u.size
        for k in u.keys:
            if self.at.get(k) is u:
                del self.at[k]

    def _good(self, k) -> bool:
        u = self.at.get(k)
        if u is not None and u.f.done() and u.f.exception() is not None:       # failed: ask again
            self._forget(id(u), u); u = None
        return u is not None

    def plan(self, reads) -> None:
        """The windows to come, in order; they are ordered ahead as far as the cache allows."""
        with self.lock:
            for u in self.runs.values():                # left over from the plan before: may go
                u.seen = True
            self.unread = 0; self.todo = deque(reads)
        self._feed()

    def _feed(self) -> None:
        while True:
            with self.lock:
                if not self.todo or self.flying >= self.busy or self.unread > self.cap // 2:
                    return
                q = [self.todo.popleft() for _ in range(min(8, len(self.todo)))]
            try:
                self.want(q, True)              # outside the lock: it may have to load the index of a sheet
            except (OSError, ValueError):       # the reader meets the same error
                pass

    def _fetch(self, layer: str, box) -> list:
        """[(part, block row, run, future)] for a window, ordered and marked as read."""
        if not self.ti.find_tiles_for_bbox(*box):
            raise ValueError(f'no sheet covers {box}')
        parts = self._parts(layer, box); got = []
        with self.lock:
            self.want([(layer, box)])
            for p in parts:
                t, s, _, _, c0, r0, c1, r1 = p; seen = set()
                for r in range(r0 // s['bh'], (r1 - 1) // s['bh'] + 1):
                    for c in range(c0 // s['bw'], (c1 - 1) // s['bw'] + 1):
                        u = self.at[layer, t, r, c]
                        if (r, id(u)) not in seen:
                            seen.add((r, id(u))); got.append((p, r, u, u.f)); self.runs.move_to_end(id(u))
                            if not u.seen:
                                u.seen = True; self.unread -= u.size
        self._feed()
        return got

    @staticmethod
    def _paste(out, g, co: int, ro: int) -> None:
        (_, s, _, _, c0, r0, c1, r1), r, u, f = g
        b = f.result(); y = r * s['bh']; x = u.c0 * s['bw']; a0, a1 = max(y, r0), min(y + b.shape[0], r1); e0, e1 = max(x, c0), min(x + b.shape[1], c1)
        v = out[a0 - ro:a1 - ro, e0 - co:e1 - co]; w = b[a0 - y:a1 - y, e0 - x:e1 - x]; v[...] = np.where(np.isnan(w), v, w)

    def read(self, layer: str, box) -> np.ndarray:
        x0, y0, x1, y1 = box; t0 = time.time(); got = self._fetch(layer, box); out = np.full((y1 - y0, x1 - x0), np.nan, np.float32)
        for g in got:
            self._paste(out, g, g[0][2], g[0][3])
        self.wait += time.time() - t0
        return out

    def points(self, layer: str, box, E, N, linear: bool = False) -> np.ndarray:
        """Value at each point, from an overview too: the pixel it lies in, or bilinear between pixel centres (then *box* needs a
        margin of two pixels).  At the edge of a sheet the bilinear plane runs on for half a pixel."""
        t0 = time.time(); got = self._fetch(layer, box); out = np.full(E.shape, np.nan, np.float32); part = {}
        for g in got:
            part.setdefault(g[0][0], []).append(g)
        for gs in part.values():
            _, s, _, _, c0, r0, c1, r1 = gs[0][0]; a = np.full((r1 - r0, c1 - c0), np.nan, np.float32)
            for g in gs:
                self._paste(a, g, c0, r0)
            if linear:
                x = (E - s['X']) / s['sx'] - 0.5 - c0; y = (s['Y'] - N) / s['sy'] - 0.5 - r0; w = c1 - c0; h = r1 - r0
                q = (x >= -0.51) & (y >= -0.51) & (x <= w - 0.49) & (y <= h - 0.49); c = np.clip(np.floor(x).astype(np.int32), 0, w - 2); r = np.clip(np.floor(y).astype(np.int32), 0, h - 2)
                x = (x - c).astype(np.float32); y = (y - r).astype(np.float32); a = a.ravel(); k = r * w + c
                v = (a[k] * (1 - x) + a[k + 1] * x) * (1 - y) + (a[k + w] * (1 - x) + a[k + w + 1] * x) * y; out = np.where(q & np.isnan(out), v, out)
                continue
            c = np.floor((E - s['X']) / s['sx']).astype(np.int32) - c0; r = np.floor((s['Y'] - N) / s['sy']).astype(np.int32) - r0
            if len(part) == 1 and c.min() >= 0 and r.min() >= 0 and c.max() < c1 - c0 and r.max() < r1 - r0:
                out = a.ravel()[r * (c1 - c0) + c]
            else:
                q = (c >= 0) & (r >= 0) & (c < c1 - c0) & (r < r1 - r0) & np.isnan(out); out[q] = a[r[q], c[q]]
        self.wait += time.time() - t0
        return out

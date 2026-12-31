"""terrain_fast — the C parts of the terrain tiles: filters (terrain_fast.c) and the slope class codec (class_codec.c).
Compiled once per machine into the user's cache; needs gcc."""
from __future__ import annotations

import ctypes
import functools
import hashlib
import os
import subprocess
from pathlib import Path

import numpy as np

_P = ctypes.c_void_p


@functools.lru_cache(4)
def lib(name: str):
    src = Path(__file__).with_name(name + '.c'); cpu = next((x for x in open('/proc/cpuinfo') if x.startswith('flags')), '')
    d = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache') / 'srtm_c'; d.mkdir(parents=True, exist_ok=True)
    so = d / f'{name}_{hashlib.blake2b(src.read_bytes() + cpu.encode(), digest_size=6).hexdigest()}.so'
    if not so.exists():
        tmp = so.with_suffix(f'.{os.getpid()}'); subprocess.check_call(['gcc', '-O3', '-march=native', '-shared', '-fPIC', '-o', str(tmp), str(src), '-lm']); os.replace(tmp, so)
    return ctypes.CDLL(str(so))


def _p(a):
    return a.ctypes.data_as(_P)


def _f(a):
    return np.ascontiguousarray(a, np.float32)


def bilin(a: np.ndarray, E: np.ndarray, N: np.ndarray, e0: float, n0: float, off: float = 0.0) -> np.ndarray:
    a, E, N = _f(a), np.ascontiguousarray(E, np.float64), np.ascontiguousarray(N, np.float64); o = np.empty(E.shape, np.float32); d = ctypes.c_double
    lib('terrain_fast').bilin(_p(a), *a.shape, _p(E), _p(N), d(e0), d(n0), d(off), ctypes.c_long(E.size), _p(o))
    return o


def cubic(a: np.ndarray, E: np.ndarray, N: np.ndarray, e0: float, n0: float) -> np.ndarray:
    """scipy's map_coordinates(order=3) for points well inside *a* (no gaps)."""
    from scipy.ndimage import spline_filter
    m = float(a.mean()); q = _f(spline_filter(a.astype(np.float64) - m, 3)); E, N = np.ascontiguousarray(E, np.float64), np.ascontiguousarray(N, np.float64); o = np.empty(E.shape, np.float32); d = ctypes.c_double
    lib('terrain_fast').cubic(_p(q), *q.shape, _p(E), _p(N), d(e0), d(n0), ctypes.c_long(E.size), _p(o))
    return o + np.float32(m)


def lerp32(q: np.ndarray, m: int) -> np.ndarray:
    q = np.ascontiguousarray(q, np.float64); o = np.empty((m, m)); lib('terrain_fast').lerp32(_p(q), len(q), m, _p(o))
    return o


def classes(deg: np.ndarray, ok: np.ndarray, limits) -> np.ndarray:
    """0..5, 6 = no data."""
    deg, ok, li = _f(deg), np.ascontiguousarray(ok, np.uint8), np.array(limits, np.float32); o = np.empty(deg.shape, np.uint8)
    lib('terrain_fast').classify(_p(deg), _p(ok), ctypes.c_long(deg.size), _p(li), _p(o))
    return o


def smooth(g: np.ndarray, r: float) -> np.ndarray:
    g = _f(g); o = np.empty(g.shape, np.uint8); lib('terrain_fast').smooth(_p(g), *g.shape, ctypes.c_float(r), _p(o))
    return o.view(bool)


def closing(z: np.ndarray) -> np.ndarray:
    z = _f(z); o = np.empty_like(z); lib('terrain_fast').closing(_p(z), *z.shape, _p(o))
    return o


def benches(slope: np.ndarray) -> np.ndarray:
    s = _f(slope); o = np.empty(s.shape, np.uint8); lib('terrain_fast').benches(_p(s), *s.shape, _p(o))
    return o.view(bool)


def fold(g: np.ndarray, a: np.ndarray) -> tuple:
    g, a = _f(g), np.ascontiguousarray(a, np.uint8); o = np.empty((g.shape[0] // 2, g.shape[1] // 2), np.float32); q = np.empty(o.shape, np.uint8)
    lib('terrain_fast').fold(_p(g), _p(a), *g.shape, _p(o), _p(q))
    return o, q.view(bool)


# === SECTION: class maps ===

MAGIC = b'C1'                   # a stored slope tile: C1 + coded 512 x 512 classes; a tile that starts with RIFF is a WebP


def pack_classes(c: np.ndarray) -> bytes:
    c = np.ascontiguousarray(c, np.uint8); b = np.empty(c.size + 1024, np.uint8); n = lib('class_codec').enc(_p(c), *c.shape, _p(b))
    if n < 0:
        raise MemoryError('class_codec')
    return MAGIC + b[:n].tobytes()


def unpack_classes(b: bytes, n: int = 512) -> np.ndarray:
    q = np.frombuffer(b, np.uint8, offset=2).copy(); o = np.empty((n, n), np.uint8)
    if lib('class_codec').dec(_p(o), n, n, _p(q), q.size):
        raise MemoryError('class_codec')
    return o

"""The C filters against scipy, the class codec there and back."""
import os
import sys

import numpy as np
from scipy import ndimage as nd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import terrain_fast as F  # noqa: E402

R = np.random.default_rng(3); Z = nd.gaussian_filter(R.normal(0, 60, (301, 280)), 4).astype(np.float32); P = R.uniform(10, 260, (2, 90, 70))


def test_points():
    e, n = 1000.0 + P[0], 5000.0 - P[1]
    assert abs(F.bilin(Z, e, n, 1000, 5000) - nd.map_coordinates(Z, [P[1], P[0]], order=1)).max() < 1e-4
    assert abs(F.cubic(Z, e, n, 1000, 5000) - nd.map_coordinates(Z, [P[1], P[0]], order=3, mode='nearest')).max() < 1e-3
    y, x = np.mgrid[:5, :5] * 32.0; q = F.lerp32(3 * x - 2 * y, 128); c = np.arange(128) + 0.5; assert np.allclose(q, 3 * c[None] - 2 * c[:, None])


def test_filters():
    assert (F.smooth(Z, 3) == (nd.maximum_filter(Z, 5) - nd.minimum_filter(Z, 5) <= 3)).all()
    f = nd.binary_dilation(np.pad(np.ones((5, 5), bool), 2), nd.generate_binary_structure(2, 1), 2)
    a = nd.grey_dilation(Z, footprint=f, mode='nearest'); b = nd.grey_erosion(a, footprint=f, mode='nearest'); assert (F.closing(Z)[12:-12, 12:-12] == b[12:-12, 12:-12]).all()
    s = abs(Z) * 6; lev = s < 10; e = nd.distance_transform_edt(lev); keep = lev & (nd.distance_transform_edt(e <= 1.5) <= 1.5) & (nd.distance_transform_edt(e <= 6.5) > 6.5)
    if not (e > 6.5).any():
        keep = lev & (nd.distance_transform_edt(e <= 1.5) <= 1.5)
    o = (~keep).astype(np.float32); m = lambda v: nd.uniform_filter(v, 31, mode='nearest')      # noqa: E731
    w = keep & (m(s * o) > 15 * np.maximum(m(o), 1e-3)); assert w.any() and (F.benches(s) != w).mean() < 1e-4


def test_codec():
    c = np.clip(nd.gaussian_filter(R.normal(3, 40, (512, 512)), 9), 0, 6).astype(np.uint8); noise = R.integers(0, 7, (512, 512), dtype=np.uint8)
    for m in (c, noise, c * 0, c * 0 + 6):
        b = F.pack_classes(m); assert b[:2] == F.MAGIC and (F.unpack_classes(b) == m).all()
    assert len(F.pack_classes(c * 0)) < 200


if __name__ == '__main__':
    for k, f in list(globals().items()):
        if k.startswith('test_'):
            f(); print('ok', k, flush=True)
    print('ALL OK')

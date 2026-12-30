"""wire_mask: wires are found, trees are not, the store returns what was built.  No corpus, no network."""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import numpy as np

import wire_mask as W

I, J = 4500, 2700; X0, Y0 = I * W.U, J * W.U                       # unit origin (south-west)


class Scene:
    """100 m a.s.l. on a 40 % slope; three conductors sagging 12 -> 8 m; crowns (cones) wherever asked."""

    def __init__(self, crowns=(), wires=True):
        self.crowns = crowns; self.wires = wires

    def read(self, layer, b):
        xx, yy = np.meshgrid(np.arange(b[0], b[2]), np.arange(b[3] - 1, b[1] - 1, -1)); n = np.zeros(xx.shape)
        if self.wires:
            sag = 8 + 4 * ((xx - X0) % 300 / 150.0 - 1) ** 2
            for off in (-5, 0, 5):
                n = np.where(yy == np.floor(Y0 + 500 + off + .1 * (xx - X0)), sag, n)
        for x, y, h, r in self.crowns:
            c, w, e = int(x) - b[0], b[3] - 1 - int(y), int(r) + 1; s = np.s_[max(w - e, 0):max(w + e + 1, 0), max(c - e, 0):max(c + e + 1, 0)]
            q = np.hypot(xx[s] - x, yy[s] - y); n[s] = np.maximum(n[s], h * np.clip(1 - q / (2 * r), 0, 1) * (q <= r))
        return (100 + .4 * xx - .4 * X0 + n).astype(np.float32)


SEG = [(np.array([X0 + a, Y0 + 502 + .1 * a]), np.array([X0 + a + 100, Y0 + 512 + .1 * a]), 'line') for a in range(0, 1000, 100)]


def test_wires_yes_trees_no():
    rng = np.random.default_rng(1); a = np.arange(60, 960, 23)
    big = [(X0 + q, int(Y0 + 500 + .1 * q + d), float(h), 4.0) for q, d, h in zip(a, rng.integers(-18, 19, a.size), rng.uniform(8, 25, a.size))]
    young = [(X0 + q, int(Y0 + 500 + .1 * q + 15), 4.0, 1.5) for q in range(70, 960, 40)]      # thin crowns, one every 40 m
    get = lambda m: (lambda i, j: m if (i, j) == (I, J) else None)                             # noqa: E731
    m, n = W.unit(Scene(big + young, wires=False), I, J, SEG)
    x, y, h = (np.array(v) for v in zip(*[t[:3] for t in big + young])); y = y + 1            # served y = north edge of the pixel
    assert not W.on_wire(get(m), x, y, h).any(), 'a tree was taken for a wire'
    m, n = W.unit(Scene(), I, J, SEG); assert n['line'] > 2000 and m.max() <= 13
    wx = np.arange(X0 + 40, X0 + 980, 5); wy = np.floor(Y0 + 505 + .1 * (wx - X0)).astype(int) + 1; wh = 8 + 4 * ((wx - X0) % 300 / 150.0 - 1) ** 2
    assert W.on_wire(get(m), wx, wy, wh).mean() > .97                                          # parallel conductors: the old rule skips them
    assert W.on_wire(get(m), wx + 2, wy - 1, wh).mean() > .9                                   # position 1-2 m off (tile overlap)
    assert not W.on_wire(get(m), wx, wy, np.full(wx.size, 30.0)).any()                         # a tall tree standing in the line stays
    assert not W.on_wire(get(m), wx, wy + 40, wh).any()


def test_a_wood_is_no_wire():
    rng = np.random.default_rng(3); q = [(int(X0 + a), int(Y0 + b), float(h), 1.5) for a, b, h in zip(rng.integers(0, 1000, 9000), rng.integers(440, 680, 9000), rng.uniform(8, 14, 9000))]
    m, n = W.unit(Scene(q, wires=False), I, J, SEG); assert n['line'] == 0, n            # narrow tops everywhere: also beside the line


def test_a_thicket_beside_a_field_is_no_wire():
    rng = np.random.default_rng(4); q = [(int(X0 + a), int(Y0 + 500 + .1 * a + b), float(h), 1.5) for a, b, h in zip(rng.integers(0, 1000, 9000), rng.integers(-20, 24, 9000), rng.uniform(4, 9, 9000))]
    m, n = W.unit(Scene(q, wires=False), I, J, SEG); assert n['line'] == 0, n            # KG 01705: the side strips lie on the open field
    old = W.FILL; W.FILL = 9
    try:
        assert W.unit(Scene(q, wires=False), I, J, SEG)[1]['line'] > 1000               # it is this limit that stops it
    finally:
        W.FILL = old


def test_a_hedge_along_the_line_is_no_wire():
    rng = np.random.default_rng(5); a = np.arange(0, 1000, 3)                                 # windbreak 9 m wide: body 6 m, tops 8-10 m (KG 05020, 30120)
    b = np.arange(1000); q = [(int(X0 + v), int(Y0 + 510 + .1 * v + o), 12.0, 3.0) for v in a for o in (-3, 0, 3)]
    q += [(int(X0 + v), int(Y0 + 510 + .1 * v), float(h), 1.0) for v, h in zip(b[b % 4 > 0], rng.uniform(15, 17, 750))]
    old = W.AIR, W.FILL; W.FILL = 9
    try:
        assert W.unit(Scene(q, wires=False), I, J, SEG)[1]['line'] == 0
        W.AIR = 0; assert W.unit(Scene(q, wires=False), I, J, SEG)[1]['line'] > 500          # it is the wider opening that stops it
    finally:
        W.AIR, W.FILL = old


def test_holes_and_outside():
    d = np.full((40, 40), 5.0, np.float32); d[:, :10] = np.nan; assert W.thin(d).max() == 0 and np.isfinite(W.thin(d)).all()
    assert W.thin(np.full((9, 9), np.nan)).max() == 0
    assert not W.on_wire(lambda i, j: None, np.array([5]), np.array([5]), np.array([5.0])).any() and W.on_wire(None, [], [], []).size == 0


def test_store_and_tag():
    rng = np.random.default_rng(2); m = np.where(rng.random((W.U, W.U)) < .004, rng.integers(1, 60, (W.U, W.U)), 0).astype(np.uint8)
    assert np.array_equal(W.unpack(W.pack(m)), m) and W.pack(m * 0) == b'' and W.unpack(b'') is None
    old = os.environ.get('WIRE_MASK_DB'); os.environ['WIRE_MASK_DB'] = str(Path(tempfile.mkdtemp()) / 'w.sqlite')
    try:
        W._tag['t'] = 0.0; assert W.tag() == '' and W.reader() is None
        c = W._conn(True)
        with c:
            c.executemany('INSERT INTO meta VALUES (?,?)', [('algo', W.ALGO), ('units_total', '2')])
            c.execute('INSERT INTO unit VALUES (?,?,?,?,?)', (I, J, 1, '{}', W.pack(m)))
        W._tag['t'] = 0.0; assert W.tag() == '' and W.reader() is None       # half a mask is not used
        with c:
            c.execute('INSERT INTO unit VALUES (?,?,?,?,?)', (I, J + 1, 0, '{}', b''))
        W._tag['t'] = 0.0; assert W.tag().startswith('~' + W.ALGO)
        g = W.reader(); assert np.array_equal(g(I, J), m) and g(I, J + 1) is None and g(1, 1) is None
        import ne_linear as nl, h3, ne_rebin
        r, k = np.argwhere(m > 2)[:60].T; x, y = X0 + k, Y0 + W.U - r; h = m[r, k].astype(float)
        d = {'x': x, 'y': y, 'h': h, 'cr': np.full(60, 5.0), 'cell': ne_rebin.cells_of_xy(x, y).astype(np.uint64)}
        hit, runs = nl.wire_runs(d, np.zeros(60, bool)); assert hit.all() and sum(q['n'] for q in runs) == 60 and all(q['src'] == 'wire' for q in runs)
        hit, runs = nl.wire_runs(d, np.ones(60, bool)); assert not hit.any() and not runs                   # a chain already holds them
    finally:
        W._tag['t'] = 0.0; os.environ.pop('WIRE_MASK_DB') if old is None else os.environ.update(WIRE_MASK_DB=old)


def test_lines():
    p = Path(tempfile.mkdtemp()) / 'l.json'; g = [{'lon': 15.0, 'lat': 48.0}, {'lon': 15.01, 'lat': 48.0}]
    box = [{'lon': 15 + a, 'lat': 48 + b} for a, b in ((0, 0), (.001, 0), (.001, .001), (0, .001), (0, 0))]
    p.write_text(json.dumps({'elements': [{'tags': {'power': 'line'}, 'geometry': g}, {'tags': {'aerialway': 'station'}, 'geometry': g},
                                          {'tags': {'aerialway': 'gondola'}, 'geometry': g}, {'tags': {'power': 'substation'}, 'geometry': box}]}))
    seg = W.pieces(p); s = [q for v in seg.values() for q in v]
    assert {q[2] for q in s} == {'line', 'aerialway'} and max(np.hypot(*(b - a)) for a, b, _ in s) <= 100


if __name__ == '__main__':
    for n_, f_ in list(globals().items()):
        if n_.startswith('test_'):
            f_(); print('ok', n_)

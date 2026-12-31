"""terrain_cells: signs on synthetic relief, cell lattice against h3, store.  No network."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import h3  # noqa: E402
import numpy as np  # noqa: E402
from pyproj import Transformer  # noqa: E402

import terrain_cells as C  # noqa: E402
import terrain_tiles as X  # noqa: E402

Y_, X_ = np.mgrid[:400, :420].astype(float)


def test_bench():
    for w, hit in ((2, 0), (4, 1), (10, 1), (18, 0)):            # road w m wide across a slope of 30 deg
        z = 0.577 * (np.minimum(X_, 200) + np.maximum(X_ - 200 - w, 0)); s = np.zeros_like(z); s[1:-1, 1:-1] = X.horn(z); b = C.benches(s)[50:-50, 50:-50]
        assert (b.any(1).mean() > 0.99) == bool(hit) and (not hit or abs(b.sum(1).mean() - w) <= 2), (w, b.sum(1).mean())
    z = np.where(X_ < 200, 0, np.minimum((X_ - 200) * 0.7, 2)); s = np.zeros_like(z); s[1:-1, 1:-1] = X.horn(z); assert not C.benches(s)[50:-50, 50:-50].any()      # step in a field


def test_ditch():
    for w, deep, ln, hit in ((4, 0.5, 100, 1), (4, 0.2, 100, 0), (14, 0.5, 100, 0), (4, 0.5, 12, 0)):
        for sl in (0, 0.5):
            z = sl * Y_; z[(abs(X_ - 200) < w / 2) & (abs(Y_ - 200) < ln / 2)] -= deep; assert C.ditches(z.astype('f4'))[50:-50, 50:-50].any() == bool(hit), (w, deep, ln, sl)


def test_hollow():
    r = np.hypot(X_ - 200, Y_ - 200); f = lambda d, s: C.hollows((900 + s * X_ - d * np.exp(-(r / 15) ** 2)).astype('f4'))[0]       # noqa: E731
    assert f(1, 0)[200, 200] and not f(0.2, 0).any() and not f(1, 0.5).any() and not C.hollows((0.1 * X_).astype('f4'))[0].any()
    w, d = C.hollows((900 - np.exp(-(r / 15) ** 2)).astype('f4')); assert 0 < d.sum() < w.sum() and w[d].all()


def test_lattice_and_store():
    e, n = 4650500.0, 2749500.0; r = np.random.default_rng(0); E, N = e + r.uniform(-900, 900, 20000), n + r.uniform(-900, 900, 20000); ids, _, _, find, _ = C.lattice(np.array([e]), np.array([n]), 1300)
    lon, lat = Transformer.from_crs(3035, 4326, always_xy=True).transform(E, N); t = np.array([h3.str_to_int(h3.latlng_to_cell(a, o, 12)) for a, o in zip(lat, lon)], np.uint64); k = find(E, N)
    ok = (ids[k] == t).mean(); print('  same cell as h3:', ok); assert (k >= 0).all() and ok > 0.999
    q, w = np.arange(e - 1000, e + 1000, 7.0), np.arange(n + 1000, n - 1000, -7.0); eq = (find.grid(q, w) == find(*np.meshgrid(q, w))).mean(); print('  grid = points:', eq); assert eq > 0.9999
    par, p = C.pos(ids[:200]); assert all(h3.str_to_int(h3.cell_to_parent(h3.int_to_str(int(i)), 7)) == int(a) and h3.cell_to_child_pos(h3.int_to_str(int(i)), 7) == b for i, a, b in zip(ids, par, p))
    cols = {n_: r.integers(0, 101, ids.size).astype(t_) for n_, t_, _ in C.RAW}; u, a, q, back = C.unpack(C.pack(ids, cols)); o = np.argsort(ids); par, p = C.pos(ids[o])
    assert (u[a] == par).all() and (q == p).all() and all((back[n_] == cols[n_][o]).all() for n_ in cols)


def test_table():
    import os, sqlite3, tempfile                                             # noqa: E401
    d = Path(tempfile.mkdtemp()); os.environ['TERRAIN_TILES_DIR'] = str(d); os.environ['TERRAIN_CELLS_DB'] = str(d / 'h3.sqlite'); r = np.random.default_rng(1); ids = np.array([h3.str_to_int(x) for x in h3.grid_disk(h3.latlng_to_cell(47.5, 15.0, 12), 60)], np.uint64)
    cols = {n: r.integers(0, 101 if t is np.uint8 else 65000, ids.size).astype(t) for n, t, _ in C.RAW}; half = r.random(ids.size) < 0.5; s = sqlite3.connect(C.raw_path()); s.execute('CREATE TABLE unit (id INTEGER PRIMARY KEY, data BLOB, error TEXT)')
    for k, m in ((1, half), (2, ~half)):
        s.execute('INSERT INTO unit VALUES (?,?,NULL)', (k, C.pack(ids[m], {n: v[m] for n, v in cols.items()})))
    s.execute('INSERT INTO unit VALUES (3,NULL,NULL)'); s.commit(); doc = C.merge(3); assert doc['cells'] == ids.size and C.table()['version'] == doc['version']
    q = r.permutation(ids.size)[:500]; g = C.lookup(ids[q], [n for n, _, _ in C.COLS]); assert all((g[n] == cols[n][q]).all() for n in g); assert C.merge(3, True)['hollow_pct'] == 'deep part'; C.table.cache_clear(); C._parent.cache_clear(); assert (C.lookup(ids[q], ['hollow_pct'])['hollow_pct'] == cols['hollow_deep_pct'][q]).all(); far = C.lookup(np.array([h3.str_to_int(h3.latlng_to_cell(48.5, 16.0, 12))], np.uint64), ['micro_cm']); assert far == {'micro_cm': np.array([65535])}


if __name__ == '__main__':
    for k_, f_ in list(globals().items()):
        if k_.startswith('test_'):
            f_(); print('ok', k_, flush=True)
    print('ALL OK')

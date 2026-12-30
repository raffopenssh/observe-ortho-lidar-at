"""tree_slope: the class rule on real 1 m DTM clips (the reported Gesaeuse trees), apex location, store, and
the read side: nothing dropped, heights untouched, high-risk heights out of max / bands unless asked for.
Runs offline; the live part is skipped without a corpus."""
import os, sys, tempfile
from pathlib import Path
R = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(R))
os.environ['TREE_SLOPE_DB'] = os.path.join(tempfile.mkdtemp(prefix='ts_'), 't.sqlite')
import numpy as np
import tree_slope as T

F = np.load(R / 'tests/data/tree_slope_cases.npz')     # DTM 41 x 41 m around the apex pixel, cm above its lowest pixel
NAME = {n: i for i, n in enumerate(T.RISKS)}


def test_reported_trees():
    """table of the report: lon, lat, h, h_up, range4, slope15, class.  The class must hold for every tree.  The
    metrics come from another 1 m grid than the table's (BEV, not the 2010 provincial DTM): on flat to steep ground they agree
    within 1.7 m / 3 deg; at the cliff edge one pixel is several metres, there only the class counts."""
    for d, h, tab, want, lon in zip(F['dtm_cm'], F['h'], F['table'], F['expect'], F['lon']):
        l, r, s = T.metrics(d / 100.0, [20], [20]); got = int(T.classify(l, r, s)[0])
        assert T.RISKS[got] == want, (lon, want, T.RISKS[got], l, r, s)
        assert abs(s[0] - tab[3]) <= 3, (lon, s, tab)
        if want != 'high':
            assert abs(h - l[0] - tab[1]) <= 1.75 and abs(r[0] - tab[2]) <= 1.5, (lon, h - l, r, tab)
        q = T.classify(*T.dequantise(*T.quantise(l, r, s)))
        assert q[0] == got, 'stored bytes give another class'


def test_cell_slope_stage():
    """Stage 1 (no raster) alone: 10 of 11; the odd one lies in BAND, where the 1 m measurement decides."""
    c = T.terrain_class(F['s90']); want = np.array([NAME[w] for w in F['expect']])
    off = np.flatnonzero(c != want)
    assert off.size <= 1 and all(T.BAND[0] <= F['s90'][i] < T.BAND[1] for i in off), (off, F['s90'])
    assert T.terrain_class(np.array([255, 0, T.T_MED - 1, T.T_MED, T.T_HIGH - 1, T.T_HIGH, 90], np.uint8)).tolist() == [255, 0, 0, 1, 1, 2, 2]
    l = T.terrain_loss(np.arange(0, 91, dtype=np.uint8)); assert (np.diff(l) >= 0).all() and np.isnan(T.terrain_loss(np.array([255]))[0])


def test_rule_edges():
    c = lambda *a: int(T.classify(*a))           # noqa: E731
    assert c(8.0, 13.99, 64.9) == T.MEDIUM and c(8.01, 0, 0) == T.HIGH and c(0, 14, 0) == T.HIGH and c(0, 0, 65) == T.HIGH
    assert c(5.0, 13, 51.9) == T.LOW and c(5.01, 0, 0) == T.MEDIUM and c(0, 0, 52) == T.MEDIUM and c(np.nan, 0, 0) == T.UNRATED
    rng = np.random.default_rng(1); m = (rng.uniform(0, 12, 20000), rng.uniform(0, 18, 20000), rng.uniform(30, 75, 20000))
    assert (T.classify(*m) == T.classify(*T.dequantise(*T.quantise(*m)))).all()


def test_plane_and_gaps():
    yy, xx = np.mgrid[0:81, 0:81].astype(float)
    l, r, s = T.metrics(xx + 0.5 * yy, [40], [40]); assert abs(s[0] - np.degrees(np.arctan(np.hypot(1, .5)))) < 1e-3
    d = xx.copy(); d[40, 43] = np.nan; assert np.isnan(T.metrics(d, [40], [40])[0][0])                # gap next to the stem: not rated
    d = xx.copy(); d[30:34, 40:50] = np.nan; assert abs(T.metrics(d, [40], [40])[2][0] - 45) < 1e-3  # gap further out: fitted on the rest


def test_locate_shifted_patch():
    """Heights in 0.25 m steps + a patch shift of whole pixels: the apex pixel is found again."""
    rng = np.random.default_rng(3); g = rng.uniform(2, 20, (300, 300)).astype(np.float32); n = 80
    r = rng.integers(20, 280, n); c = rng.integers(20, 280, n); g[r, c] = rng.uniform(25, 45, n)
    h = np.round(g[r, c] * 4) / 4
    rr, cc, how = T.locate(g, r + 2 + rng.integers(0, 2, n), c - 1 + rng.integers(0, 2, n), h)
    assert (how == T.EXACT).mean() > 0.9 and ((rr == r) & (cc == c)).mean() > 0.9
    rr, cc, how = T.locate(np.zeros((300, 300)), r, c, h)                            # another surface: the served place counts
    assert (how == T.PLACED).all() and np.hypot(rr - r, cc - c).max() < 3


def test_tile_overlap_every_tree_is_placed():
    """Heights blended from two frames 1-2 px apart exist on no pixel; every apex still gets its crown."""
    rng = np.random.default_rng(3); n = 400; nd = np.zeros((n, n), np.float32); yy, xx = np.mgrid[-4:5, -4:5]
    g = np.array([(r, c) for r in range(20, 380, 11) for c in range(20, 380, 11)]) + rng.integers(-2, 3, (33 * 33, 2)); H = rng.uniform(8, 35, len(g))
    for (r, c), h in zip(g, H):
        v = nd[r - 4:r + 5, c - 4:c + 5]; np.maximum(v, h - 1.7 * np.hypot(yy, xx), out=v)
    a = np.clip((g[:, 1] - 120) / 160, 0, 1)                                             # frame A -> blend -> frame B
    blend = (1 - a) * nd[g[:, 0], g[:, 1]] + a * nd[g[:, 0] + 1, g[:, 1] + 1]
    s = np.where(a[:, None] > .5, 1, 0); r0, c0 = g[:, 0] - s[:, 0], g[:, 1] - s[:, 0]
    r, c, how = T.locate(nd, r0, c0, np.round(blend * 4) / 4)
    assert set(how.tolist()) <= {T.EXACT, T.PLACED} and (how == T.PLACED).any()
    assert (np.hypot(r - g[:, 0], c - g[:, 1]) <= 1.5).mean() > 0.97


def test_store_and_combine():
    x = np.array([4650000, 4650000, 4650007], np.int64); y = np.array([2750001, 2750044, 2750002], np.int64)
    k = T.keys_of(x, y); q = T.quantise([9.0, 0.5, np.nan], [20, 1, np.nan], [70, 12, np.nan])
    d = T.unpack(T.pack(k, *q, np.array([1, 1, 0], np.uint8)))
    assert (d['key'] == k).all() and d['loss'].tolist() == q[0].tolist(); d['risk'] = T.classes(d)
    assert d['risk'].tolist() == [T.HIGH, T.LOW, T.UNRATED]
    r = T._combine(d, np.r_[x, 1], np.r_[y, 1], np.array([10, 80, 80, 255], np.uint8))
    assert r['risk'].tolist() == [T.HIGH, T.LOW, T.HIGH, T.UNRATED] and r['src'].tolist() == [1, 1, 0, 0]    # measured wins, else stage 1
    assert T.state_token(['1']) == T.RULE_ID == T.corpus_token()                  # no store: the rule alone
    p = Path(os.environ['TREE_SLOPE_DB']); p.write_bytes(b'garbage' * 99); T._snap.update(t=0.0)
    assert T.load('00001') is None and T.rows('1', x, y, np.array([80, 10, 10], np.uint8))['risk'].tolist() == [2, 0, 0]     # broken store: stage 1
    p.unlink(); T._snap.update(t=0.0)


def test_peer_run_and_install():
    """The national run (all heights, cells from 46 deg) made on a VM without the corpus, taken over twice."""
    class Src:                                  # stands in for the public containers and for the corpus
        def digest(self, kg): return 'd1'
        def apices(self, kg, min_h=0.0): return tuple(a[V[2] >= min_h] for a in V)
    class Ras:                                  # tilted plane with a 20 m cliff, trees of height h on it
        def read(self, layer, b):
            xx, yy = np.meshgrid(np.arange(b[0], b[2]), np.arange(b[3], b[1], -1)); g = xx * 0.5 + np.where(xx > 4650050, 20.0, 0.0)
            if layer == 'DSM':
                for a, c, h in zip(V[0], V[1], V[2]):
                    g = g + np.where((xx == a) & (yy == c), h, 0.0)
            return g.astype(np.float32)
    x = np.array([4650020, 4650050, 4650080, 4650020, 4650090], np.int32); y = np.array([2750020, 2750050, 2750080, 2750090, 2750020], np.int32)
    V = (x, y, np.array([12.0, 20.0, 50.0, 2.0, 30.0], np.float32), np.array([50, 60, 80, 80, 20], np.uint8))
    db = os.environ['TREE_SLOPE_DB']; peer = db + '.peer'; T.SRC = Src()
    try:
        os.environ['TREE_SLOPE_DB'] = peer; r = T.rate_kg('1', 3.0, rasters=Ras(), flags=False, band=T.WIDE)
        assert r['n_measured'] == 3, r                                      # not the 2 m tree, not the one at 20 deg
        os.environ['TREE_SLOPE_DB'] = db; T._snap['t'] = 0.0
        a = T.install(peer, flags=False); assert (a['installed'], a['measurements'], a['dropped']) == (1, 3, 0), a
        assert T.install(peer, flags=False)['same'] == 1                    # resumable: nothing to do
        T._snap['t'] = 0.0; q = T.rows('1', x, y, V[3]); assert q['src'].tolist() == [1, 1, 1, 0, 0]
        assert q['risk'].tolist() == [T.LOW, T.HIGH, T.LOW, T.HIGH, T.LOW], q      # cliff foot: high although 60 deg says medium
        assert len(T.consumer()['exceptions']['rows']) == 1                 # only the 50 m tree is listed
        assert T._in_measured(T.load('1'), np.array([5], np.uint64)).tolist() == [False]
        V = tuple(v[1:] for v in V); os.unlink(db); T._snap['t'] = 0.0
        assert T.install(peer, flags=False)['dropped'] == 1                 # a tree that is gone takes its measurement along
    finally:
        T.SRC = None; os.environ['TREE_SLOPE_DB'] = db; Path(db).unlink(missing_ok=True); Path(peer).unlink(missing_ok=True); T._snap['t'] = 0.0


def test_topup_reads_only_what_is_missing():
    """Hourly top-up: a moved and a new tree are measured, everything else is kept by its position; then nothing is due."""
    import cells_api as ca
    state = {'dig': 'd1'}; reads = []
    class Src:
        def digest(self, kg): return state['dig']
        def apices(self, kg, min_h=0.0): return tuple(a[V[2] >= min_h] for a in V)
    class Ras:
        ds = {}
        def read(self, layer, b):
            reads.append((layer, b)); xx, yy = np.meshgrid(np.arange(b[0], b[2]), np.arange(b[3], b[1], -1)); g = xx * 0.5
            if layer == 'DSM':
                for a, c, h in zip(V[0], V[1], V[2]):
                    g = g + np.where((xx == a) & (yy == c), h, 0.0)
            return g.astype(np.float32)
        def close(self): pass
    X, Y = 4650020, 2750020
    V = (np.array([X, X + 3000], np.int32), np.array([Y, Y], np.int32), np.array([12.0, 20.0], np.float32), np.array([60, 60], np.uint8))
    keep = ca._files, T._h_max, T.Rasters; ca._files = lambda: {'00001': {}}; T._h_max = lambda kg: float(V[2].max()); T.Rasters = Ras; T.SRC = Src()
    try:
        assert T.pending(T.MIN_H) == [] and T.topup(flags=False, quiet=True) is not None and not reads       # no national store: no measurement
        T.rate_kg('1', T.LOW_H, rasters=Ras(), flags=False, band=T.WIDE); reads.clear()
        assert T.pending(T.LOW_H, True) == []                                # complete: nothing due, nothing read
        T.topup(flags=False, quiet=True); assert not reads
        V = (np.array([X, X + 3001, X + 6000], np.int32), np.array([Y, Y, Y], np.int32), np.array([12.0, 20.0, 8.0], np.float32), np.array([60, 60, 60], np.uint8))
        state['dig'] = 'd2'                                                  # new file: one tree moved by 1 m, one is new
        assert T.pending(T.LOW_H, True) == ['00001']
        T.topup(flags=False, quiet=True); T._snap['t'] = 0.0
        assert len(reads) == 4 and all(b[0] > X + 1000 for _, b in reads), reads      # two blocks, not the one under the unchanged tree
        r = T.runs()[0]; assert (r['n'], r['n_measured'], r['n_open'], r['min_h']) == (3, 3, 0, T.LOW_H), r
        assert T.rows('1', *V[:2], V[3])['src'].tolist() == [1, 1, 1] and T.load('1')['key'].size == 3       # the old position is gone
        reads.clear(); T.topup(flags=False, quiet=True); assert not reads and T.pending(T.LOW_H, True) == []
    finally:
        ca._files, T._h_max, T.Rasters = keep; T.SRC = None; Path(os.environ['TREE_SLOPE_DB']).unlink(missing_ok=True); T._snap['t'] = 0.0


def test_machine_report_hides_nothing():
    """``wrong_height`` from a person hides the tree; the same claim from auto-slope must not."""
    import public_flags as pf
    assert T.SOURCE in pf.TREE_QC_SOURCES and "'auto-slope'" in pf.tree_qc_sql()
    src = (R / 'ne_trees.py').read_text() + (R / 'tree_user.py').read_text()
    assert src.count('tree_qc_sql') >= 2


def test_live_report_and_verdict():
    """sync writes reports; the trees stay visible, also in a process that never heard of the source; a human
    ``rejected`` makes them count again (class low, new ETag token); a person's own report still hides a tree."""
    import cells_api as ca, ne_trees as nt, public_flags as pf
    kg = '67404'; b = (14.60, 47.535, 14.63, 47.555)
    if kg not in ca._files() or not nt.bbox_state(*b)['ready']:
        print('  (no Johnsbach in this corpus, skipped)'); return
    old = pf.DB_PATH, pf.SALT_PATH; pf._DICT.clear(); pf._DICT_REV.clear(); d = Path(tempfile.mkdtemp()); pf.DB_PATH = d / 'f.sqlite'; pf.SALT_PATH = d / 'salt'
    get = lambda: nt.points_bbox(*b, 'trees', min_height=45, limit=5000)['trees']       # noqa: E731
    try:
        n0 = get(); r = T.sync_kg(kg); assert r['n_high'] > 0 and r['flags']['upserted'] > 0 and r['mb'] == 0
        pf._DICT.pop(('source', T.SOURCE), None); nt._pf_cache.clear(); nt._fr_cache.clear(); n1 = get()
        assert [t['height_m'] for t in n1] == [t['height_m'] for t in n0], 'a machine report hid a tree'
        c = pf._conn(); c.execute('UPDATE report SET ts_last=1'); c.commit(); T.sync_kg(kg)
        assert c.execute('SELECT max(ts_last) FROM report').fetchone()[0] == 1, 'a second run must write nothing'
        tk = T.state_token([kg]); hi = [t for t in n1 if t['h_risk'] == 'high']; t = hi[0]
        c = pf._conn(); c.execute('UPDATE report SET status=2 WHERE cell=?', (int(t['cell'], 16),)); c.commit()
        T._snap.update(t=0.0, rej_t=0.0)
        now = {(q['lon'], q['lat']): q for q in get()}
        assert now[t['lon'], t['lat']]['h_risk'] == 'low' and T.state_token([kg]) != tk and len(now) == len(n1)
        g = next(q for q in hi if q['cell'] != t['cell'])
        pf.auto_sync(kg, 'someone', 'trees', 'wrong_height', [{'cell': int(g['cell'], 16), 'lon': g['lon'], 'lat': g['lat'], 'expected': None, 'observed': None}])
        nt._pf_cache.clear(); nt._fr_cache.clear(); assert len(get()) == len(n1) - 1
    finally:
        pf.DB_PATH, pf.SALT_PATH = old; pf._DICT.clear(); pf._DICT_REV.clear(); Path(os.environ['TREE_SLOPE_DB']).unlink(missing_ok=True)
        T._snap.update(t=0.0, rej_t=0.0, rej=frozenset(), rej_kg={}); nt._pf_cache.clear(); nt._fr_cache.clear()


def test_live_consumer():
    """slope_p90 + /trees/slope-risk give a consumer of the cells the class /trees/bbox serves, measured trees included."""
    import cells_api as ca, ne_trees as nt
    if '67404' not in ca._files():
        print('  (no Johnsbach in this corpus, skipped)'); return
    x, y, h, s90 = T.apices('67404', 45.0); i = np.flatnonzero((s90 >= T.BAND[0]) & (s90 < T.BAND[1]) & (T.terrain_class(s90) == T.HIGH))[:3]
    o = np.argsort(T.keys_of(x[i], y[i])); i = i[o]; z = np.full(i.size, 4, np.uint8)     # measured: harmless
    try:
        t = T._todo('67404', 45.0, full=False)
        T.write('67404', t, {'key': T.keys_of(x[i], y[i]), 'loss': z, 'range4': z, 'slope15': z, 'how': np.ones(i.size, np.uint8)},
                {'min_h': 45.0, 'windows': 0, 'mb': 0.0}, 0.0, flags=False)
        T._snap['t'] = 0.0; c = T.consumer(); exc = {(int(a, 16), b): r for a, b, r in c['exceptions']['rows']}
        assert len(exc) == i.size and set(exc.values()) == {'low'}
        import ne_rebin
        cell = ne_rebin.cells_of_xy(x, y); srv = T.rows('67404', x, y, s90, cell)['risk']
        for a, hh, s, r in zip(cell.tolist(), h.tolist(), s90.tolist(), srv.tolist()):
            want = 'high' if s >= c['high_from'] else 'medium' if s >= c['medium_from'] else 'low'
            assert exc.get((a, int(np.round(hh * 2))), want) == T.RISKS[r]
    finally:
        Path(os.environ['TREE_SLOPE_DB']).unlink(missing_ok=True); T._snap['t'] = 0.0


def test_live_nothing_lost():
    import cells_api as ca, ne_trees as nt
    fs = ca._files(); b = (14.60, 47.535, 14.63, 47.555)
    if '67404' not in fs or not nt.bbox_state(*b)['ready']:
        print('  (no Johnsbach in this corpus, skipped)'); return
    f = ('x', 'y', 'h_m', 'h_up', 'h_risk', 'h_risk_source', 'als_year'); q = dict(min_height=20, limit=nt.MAX_LIMIT_COLUMNS)
    a = nt.columns_bbox(*b, 'trees', fields=f, **q); o = nt.columns_bbox(*b, 'trees', fields=f, include_high_risk=False, **q)
    hi = a['columns']['h_risk'].count('high'); assert hi > 0
    assert a['n'] == o['n'] + hi and o['columns']['h_risk'].count('high') == 0 and o['left_out_high_risk'] == hi
    assert all(u is None or 0 <= u <= h for u, h in zip(a['columns']['h_up'], a['columns']['h_m']))
    base = nt.columns_bbox(*b, 'trees', **q); assert base['columns']['h_m'] == a['columns']['h_m'], 'raw heights changed'
    r = nt.points_bbox(*b, 'trees', min_height=20, limit=50)['trees'][0]; assert {'height_m', 'h_up', 'h_risk', 'als_year'} <= set(r)
    # the per-word path (statistics) and the per-row path (map) agree apex for apex
    import h3
    n = 0
    for c in ca.header('67404', with_chunks=True)['chunks'][::60]:
        ch = ca._load_chunk('67404', dict(c, r10=int(c['r10'], 16)), ca.header('67404')); hs, ci, d = nt._decode('trees', ch)
        if hs.size:
            cen = ch.centres(); v = T.rows('67404', (cen[ci, 0] + d['dx']).astype(int), (cen[ci, 1] + d['dy']).astype(int), ch.obs['s90'][ci], ch.ids[ci])
            assert ((v['risk'] == T.HIGH) == T.high_words('67404', ch.ids, ch.obs['s90'], ci, ch.trees)).all(); n += hs.size
    assert n


if __name__ == '__main__':
    for k, f in list(globals().items()):
        if k.startswith('test_'):
            f(); print('ok', k)
    print('ALL OK')

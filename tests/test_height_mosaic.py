"""height_mosaic: lattice arithmetic vs h3, the definition vs a naive implementation, synthetic stands, unit / tile
independence, store + incremental rebuild, area query, routes.  Needs no corpus.  python3 tests/test_height_mosaic.py"""
import gzip
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import h3
import numpy as np

import cells_national as cn
import height_mosaic as hm
import ne_rebin

CENTRE = h3.latlng_to_cell(47.75, 15.11, 11)
I = lambda c: int(c, 16)                                                                 # noqa: E731
_cache = {}


def _stand(rings=9, seed=1, per_cell=3.2, slope=5, crown=200):
    """Res-12 cells of grid_disk(rings) around CENTRE and random tree positions, one table as the pass sees it."""
    if (rings, seed) not in _cache:
        rng = np.random.default_rng(seed)
        ids = np.sort(np.array([I(k) for c in h3.grid_disk(CENTRE, rings) for k in h3.cell_to_children(c, 12)], np.uint64))
        cen = ne_rebin._centres(ids)
        n = int(per_cell * len(ids)); ci = rng.integers(0, len(ids), n)
        x = cen[ci, 0] + rng.integers(-9, 10, n); y = cen[ci, 1] + rng.integers(-9, 10, n)
        c = ne_rebin.cells_of_xy(x, y); p = np.minimum(np.searchsorted(ids, c), len(ids) - 1); ok = ids[p] == c
        o = np.flatnonzero(ok)[np.argsort(p[ok], kind='stable')]
        _cache[(rings, seed)] = (ids, cen, p[o], x[o], y[o])
    ids, cen, ci, x, y = _cache[(rings, seed)]
    return {'ids': ids, 'cen': cen, 'ci': ci, 'x': x, 'y': y, 's90': np.full(len(ids), slope, np.uint8),
            'cf': np.full(len(ids), crown, np.uint8), 'high': np.zeros(len(ci), bool)}


def _part(t, q, sel=None):
    m = np.ones(len(t['ids']), bool) if sel is None else sel
    new = np.cumsum(m) - 1; k = m[t['ci']]; ci = t['ci'][k]; cen = t['cen'][ci]
    p = hm.collect(t['ids'][m], t['s90'][m], t['cf'][m], np.unique(cn.parent_ids(t['ids'][m], 10)), new[ci], cen,
                   t['x'][k] - cen[:, 0], t['y'][k] - cen[:, 1], q[k], t['high'][k])
    return p


def _rt(p):
    return hm.unpack_part(hm.pack_part(p, cn._pack))


def _key(c):
    return int(hm.keys(np.array([I(c)], np.uint64), 11)[0])


def _at(parts, c=CENTRE):
    k = _key(c); r = hm.compute_block(k // hm.B, parts, detail=True)['all']
    return {n: a[k % hm.B] for n, a in r.items()}


def test_lattice_matches_h3():
    rng = np.random.default_rng(0)
    pts = [h3.latlng_to_cell(a, o, 12) for a, o in zip(rng.uniform(46.3, 49.1, 300), rng.uniform(9.4, 17.2, 300))]
    for res in (6, 10, 11, 12):
        cells = [h3.cell_to_parent(c, res) if res < 12 else c for c in pts]
        ids = np.array([I(c) for c in cells], np.uint64); k = hm.keys(ids, res)
        assert np.array_equal(hm.ids_of(k, res), ids) and np.array_equal(np.argsort(k, kind='stable'), np.argsort(ids, kind='stable'))
        i, j = hm.ij_of(k, res); assert np.array_equal(hm.key_of_ij(i, j, res), k)
        for r in (1, 3):
            off = [(a, b) for a in range(-r, r + 1) for b in range(-r, r + 1) if abs(a - b) <= r]
            for n in range(0, 300, 29):
                got = hm.ids_of(hm.key_of_ij(i[n] + np.array([o[0] for o in off]), j[n] + np.array([o[1] for o in off]), res), res)
                assert set(got.tolist()) == {I(c) for c in h3.grid_disk(cells[n], r)}
    k = hm.keys(np.array([I(c) for c in pts], np.uint64), 12); i, j = hm.ij_of(k, 12); a, b, _ = hm.up(i, j, 12)
    assert hm.ids_of(hm.key_of_ij(a, b, 11), 11).tolist() == [I(h3.cell_to_parent(c, 11)) for c in pts]
    assert hm.WINDOW_CELLS == 37 == len(h3.grid_disk(CENTRE, 3)) and 7 ** 11 < 2 ** 32
    try:
        hm.keys(np.array([I(h3.latlng_to_cell(40, -100, 11))], np.uint64), 11); raise AssertionError
    except ValueError:
        pass


def test_equal_heights_give_0():
    t = _stand(); r = _at([_rt(_part(t, np.full(len(t['ci']), 80)))])
    assert r['ok'] and r['mosaic'] == 0 and r['pairs'] > 40
    assert abs(r['stand_h'] - (20.25 - 0.5)) < 1e-9                      # bin centre of 20.0-20.5 minus corr(5 deg)


def test_shuffled_heights_give_1():
    got = []
    for s in range(5):
        t = _stand(seed=s); q = np.random.default_rng(s).integers(40, 140, len(t['ci'])); r = _at([_rt(_part(t, q))]); got.append(r['mosaic'])
        assert r['ok'] and 0.75 < r['mosaic'] < 1.25
    assert abs(np.mean(got) - 1) < 0.08, got


def test_two_blocks_give_almost_0():
    t = _stand(); q = np.where(t['x'] < np.median(t['x']), 40, 120) + np.random.default_rng(3).integers(-2, 3, len(t['ci']))
    r = _at([_rt(_part(t, q))]); assert r['ok'] and r['mosaic'] < 0.08
    assert _at([_rt(_part(t, np.random.default_rng(4).permutation(q)))])['mosaic'] > 0.75        # the same heights, mixed


def test_one_unit_or_four_bit_identical():
    t = _stand(); q = np.random.default_rng(5).integers(8, 160, len(t['ci'])); t['high'] = np.random.default_rng(6).random(len(q)) < 0.05
    b = _key(CENTRE) // hm.B; ref = hm.compute_block(b, [_rt(_part(t, q))], detail=True)['all']; assert ref['ok'].sum() > 50
    r10 = cn.parent_ids(t['ids'], 10); med = np.median(t['cen'], axis=0)
    for cut in (np.searchsorted(np.unique(r10), r10) % 4,                                 # interleaved chunks: the worst case
                (lambda c: (c[:, 0] > med[0]) * 2 + (c[:, 1] > med[1]))(t['cen'][np.searchsorted(r10, r10)])):
        P = [_part(t, q, cut == k) for k in range(4)]
        assert all(len(p['rc']) for p in P)
        for parts in ([_rt(p) for p in P], [_rt(p) for p in P[::-1]]):
            got = hm.compute_block(b, parts, detail=True)['all']
            assert all(np.array_equal(ref[k], got[k]) for k in ref)


def test_definition_vs_naive():
    """Every sum and result against a direct, slow reading of the definition."""
    t = _stand(rings=6, seed=9); rng = np.random.default_rng(9); q = np.clip(rng.normal(70, 25, len(t['ci'])), 6, 200).astype(int)
    t['high'] = rng.random(len(q)) < 0.1; t['s90'] = rng.integers(0, 60, len(t['ids'])).astype(np.uint8); t['s90'][::17] = 255
    t['cf'] = rng.integers(0, 256, len(t['ids'])).astype(np.uint8)
    par = np.array([h3.cell_to_parent(h3.int_to_str(int(c)), 11) for c in t['ids']]); P = [_rt(_part(t, q))]
    ok = (q >= 12) & ~t['high']; x, y, h, c = t['x'][ok], t['y'][ok], q[ok] / 4.0, par[t['ci'][ok]]
    d = np.hypot(x[:, None] - x[None], y[:, None] - y[None]) < 8; np.fill_diagonal(d, False)
    n_i = d.sum(1) / 2; sv_i = (d * (h[:, None] - h[None]) ** 2 / 2).sum(1) / 2          # half of each pair to each tree
    for cc in [CENTRE] + list(h3.grid_disk(CENTRE, 2))[::4]:
        r = _at(P, cc); w = np.isin(c, list(h3.grid_disk(cc, 3))); wc = np.isin(par, list(h3.grid_disk(cc, 3)))
        s = t['s90'][wc]; s = s[s != 255].mean(); cf = t['cf'][wc]; wooded = ((cf != 255) & (cf / 254 >= 0.1)).sum() / 259
        assert r['n'] == w.sum() and r['pairs'] == n_i[w].sum() and abs(r['sum_sv'] - sv_i[w].sum()) < 1e-6
        assert abs(r['sum_h'] - h[w].sum()) < 1e-6 and abs(r['sum_h2'] - (h[w] ** 2).sum()) < 1e-6 and abs(r['slope'] - s) < 1e-9
        assert r['n_risk'] == np.isin(par[t['ci']][(q >= 12) & t['high']], list(h3.grid_disk(cc, 3))).sum() and abs(r['wooded'] - wooded) < 1e-9
        var = max((h[w] ** 2).mean() - h[w].mean() ** 2, 0.5); assert abs(r['mosaic'] - sv_i[w].sum() / n_i[w].sum() / var) < 1e-9
        hs = np.sort(h[w]); p95 = np.floor(hs[int(np.ceil(0.95 * len(hs))) - 1] * 2) / 2 + 0.25
        assert abs(r['stand_h'] - (p95 - np.interp(s, [5, 15, 25, 35, 45, 55], [.5, 1, 1.5, 2.2, 3, 4.5]))) < 1e-9


def test_no_value_conditions():
    base = _stand(); n = len(base['ci']); q = np.random.default_rng(2).integers(40, 140, n)
    assert _at([_rt(_part(base, q))])['ok']
    for change in ({'s90': np.full(len(base['ids']), 55, np.uint8)}, {'s90': np.full(len(base['ids']), 255, np.uint8)},
                   {'cf': np.full(len(base['ids']), 25, np.uint8)}, {'cf': np.full(len(base['ids']), 76, np.uint8)},
                   {'high': np.random.default_rng(1).random(n) < 0.4}, {'high': np.ones(n, bool)}):
        assert not _at([_rt(_part({**base, **change}, q))])['ok'], change
    assert not _at([_rt(_part(base, np.full(n, 24)))])['ok']                       # 6.25 - 0.5 m < 6 m
    few = {**base, 'ci': base['ci'][::25], 'x': base['x'][::25], 'y': base['y'][::25], 'high': base['high'][::25]}
    assert not _at([_rt(_part(few, q[::25]))])['ok']


def _publish(tmp, parts, sigs):
    units = []
    for k, p in enumerate(parts):
        u = {'id': f'k9000{k}', 'sig': sigs[k]}; hm.save_part(u['id'], hm.unit_sig(u), p, tmp / 'parts'); units.append(u)
    return hm.build_store(units, 'g' + ''.join(sigs), '2026-12-29T00:00:00Z', d=tmp / 'parts', out=tmp / 'store')


def test_store_incremental_query_routes():
    import tree_stands as ts
    tmp = Path(tempfile.mkdtemp(prefix='hm_')); real = hm._dir
    try:
        t = _stand(rings=14, seed=11); q = np.random.default_rng(11).integers(30, 150, len(t['ci']))
        far = h3.latlng_to_cell(48.4, 14.2, 11); t2 = dict(_stand())                # a second stand, far away: its blocks must be reused
        cut = np.searchsorted(np.unique(cn.parent_ids(t['ids'], 10)), cn.parent_ids(t['ids'], 10)) % 2
        parts = [_part(t, q, cut == 0), _part(t, q, cut == 1)]
        global CENTRE
        near = CENTRE; CENTRE = far; _cache.clear()
        try:
            t2 = _stand(); parts.append(_part(t2, np.full(len(t2['ci']), 80)))
        finally:
            CENTRE = near; _cache.clear()
        m = _publish(tmp, parts, ['a', 'b', 'c']); assert m['rows'] > 200 and m['blocks_reused'] == 0
        st = hm.open_store(tmp / 'store'); rows = [hm.block_rows(st, i) for i in range(len(st['blocks']))]
        # the bytes are the block values, only cells with a value
        b = _key(CENTRE) // hm.B; r = hm.compute_block(b, [_rt(p) for p in parts]); i = int(np.flatnonzero(st['blocks']['b6'] == b)[0])
        assert np.array_equal(rows[i][0], b * hm.B + r['loc']) and np.abs(rows[i][1] / 100 - np.minimum(r['mosaic'], 2.5)).max() <= 0.00501
        assert np.abs(rows[i][2] / 4 - r['stand_h']).max() <= 0.1251
        # one part changes -> only the blocks around it are computed, the result equals a full build
        q2 = q.copy(); q2[::7] += 9; p2 = [_part(t, q2, cut == 0), _part(t, q2, cut == 1), parts[2]]
        m2 = _publish(tmp, p2, ['A', 'B', 'c']); assert 0 < m2['blocks_reused'] < m2['blocks_built'] + m2['blocks_reused']
        shutil.copytree(tmp / 'store', tmp / 'inc'); shutil.rmtree(tmp / 'store'); m3 = _publish(tmp, p2, ['A', 'B', 'c']); assert m3['blocks_reused'] == 0
        for f in ('blocks', 'mosaic', 'stand_h', 'year'):
            assert np.array_equal(np.load(tmp / 'inc' / f'{f}.npy'), np.load(tmp / 'store' / f'{f}.npy')), f
        # stale part refused
        try:
            hm.build_store([{'id': 'k90000', 'sig': 'x'}], 'g', '', d=tmp / 'parts', out=tmp / 'no'); raise AssertionError
        except RuntimeError:
            pass
        # queries
        hm._dir = lambda: tmp / 'store'; hm._tab.update(key=None, t=0, v=None)
        p7 = h3.cell_to_parent(CENTRE, 7); a = hm.query({'h3': [p7]}); assert a['count'] > 100
        assert all(h3.cell_to_parent(c, 7) == p7 for c in a['columns']['h3']) and a['columns']['h3'] == sorted(a['columns']['h3'])
        la, lo = h3.cell_to_latlng(CENTRE); box = [lo - .003, la - .002, lo + .003, la + .002]
        bb = hm.query({'bbox': box}); geo = {'type': 'Polygon', 'coordinates': [[[box[0], box[1]], [box[2], box[1]], [box[2], box[3]], [box[0], box[3]], [box[0], box[1]]]]}
        want = [c for c in hm.query({'h3': [h3.cell_to_parent(CENTRE, 5)]})['columns']['h3']
                if box[1] <= h3.cell_to_latlng(c)[0] <= box[3] and box[0] <= h3.cell_to_latlng(c)[1] <= box[2]]
        assert bb['columns']['h3'] == want and len(want) > 20 and hm.query({'geometry': geo})['columns'] == bb['columns']
        assert hm.query({'h3': [CENTRE, p7]})['count'] == a['count'] and hm.query({'h3': [h3.cell_to_center_child(CENTRE, 12)]})['columns']['h3'] == [CENTRE]
        one = hm.cell(I(h3.cell_to_center_child(CENTRE, 12))); k = bb['columns']['h3'].index(CENTRE)
        assert one['cell'] == CENTRE and one['mosaic'] == bb['columns']['mosaic'][k] and one['stand_h_m'] == bb['columns']['stand_h_m'][k]
        assert hm.cell(I(h3.latlng_to_cell(46.7, 13.0, 12)))['mosaic'] is None                    # null, never 0
        for res in hm.HEX_RESES:                                                                  # roll-up: naive, area query and national table agree
            hdr, c = cn.decode(gzip.decompress((tmp / 'store' / f'hex{res}.nex.gz').read_bytes())); assert hdr['res'] == res and hdr['n'] == len(c['id'])
            par = h3.cell_to_parent(CENTRE, res); kids = [x for x in h3.cell_to_children(par, 11)]; v = [hm.cell(I(x)) for x in kids]; v = [x for x in v if x['mosaic'] is not None]
            j = int(np.flatnonzero(c['id'] == I(par))[0]); g = hm.query({'h3': [par]}, res)['columns']
            assert abs(c['share'][j] / 254 - len(v) / len(kids)) <= 0.002 and abs(g['share'][0] - len(v) / len(kids)) <= 0.0006
            lg = np.mean([np.log2(max(x['mosaic'], 0.02)) for x in v]); assert abs(c['mosaic_log2'][j] * 0.05 - lg) <= 0.0251 and abs(g['mosaic_log2'][0] - lg) <= 0.0051
            assert abs(c['stand_h'][j] / 4 - np.mean([x['stand_h_m'] for x in v])) <= 0.126
        for bad in ({}, {'h3': ['zz']}):
            try:
                hm.query(bad); raise AssertionError
            except ts.BadQuery:
                pass
        import public_api
        c = public_api.app.test_client(); u = f'/api/v1/trees/mosaic?h3={p7}'
        r = c.get(u); assert r.status_code == 200 and r.get_json()['columns'] == a['columns'] and r.headers['X-Mosaic-Gen'] == m3['gen']
        assert c.get(u, headers={'If-None-Match': r.headers['ETag']}).status_code == 304
        r = c.get(u + '&format=bin', headers={'Accept-Encoding': 'gzip'}); hdr, col = cn.decode(gzip.decompress(r.data))
        assert hdr['fields'] == ['mosaic', 'stand_h', 'als_year'] and np.allclose(col['mosaic'] / 100, a['columns']['mosaic']) and len(col['id']) == a['count']
        assert c.get(u + '&format=bin', headers={'If-None-Match': r.headers['ETag']}).status_code == 304
        r = c.get('/api/v1/trees/mosaic?res=9&format=bin'); assert r.status_code == 200 and cn.decode(r.data)[0]['kind'] == 'height_mosaic'
        assert c.get('/api/v1/trees/mosaic?format=bin').status_code == 400 and c.get('/api/v1/trees/mosaic').status_code == 400 and c.get('/api/v1/trees/mosaic?h3=zz').status_code == 400
        assert c.post('/api/v1/trees/mosaic', json={'geometry': geo}).get_json()['columns'] == bb['columns']
        hm._dir = lambda: tmp / 'none'; hm._tab.update(key=None, t=0, v=None)
        assert c.get(u).status_code == 503 and hm.cell(I(h3.cell_to_center_child(CENTRE, 12))) is None
    finally:
        hm._dir = real; hm._tab.update(key=None, t=0, v=None); shutil.rmtree(tmp, ignore_errors=True)


def test_words():
    """It is structure: the public words never call it age, naturalness or old growth."""
    import public_docs
    assert hm.DOC in public_docs.LLM_TXT.replace('\n', ' ').replace('    ', '') or hm.DOC in ' '.join(public_docs.LLM_TXT.split())
    for w in ('old growth', 'old-growth', 'naturalness', 'urwald'):
        assert w not in (hm.DOC + hm.DOC_DE + json.dumps(hm._COL11) + json.dumps(hm._COLHEX)).lower()


if __name__ == '__main__':
    for n, f in list(globals().items()):
        if n.startswith('test_'):
            f(); print('ok', n)

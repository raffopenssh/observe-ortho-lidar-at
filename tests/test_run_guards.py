"""Guards added after the 2026 run (docs/qc-lessons.md → What the next run should do differently):
national clip at read time, BEV source identity, raster sidecars in checkpoint tars."""
import os, sys, json, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import numpy as np
from rasterio.transform import from_origin


def test_clip_national():
    import raster_io, austria_mask
    st = austria_mask._load()
    if not st:      # the outline is fetched at run time (austria_mask.ensure), not in git
        print('skip clip_national (no outline file)'); return
    # a point on the outline: a 600 m tile around it has pixels on both sides
    x, y = (float(v) for v in st['line'].interpolate(0.37, normalized=True).coords[0])
    n = 600
    tf = from_origin(round(x) - n // 2, round(y) + n // 2, 1.0, 1.0)
    d = {'dtm': np.ones((n, n), np.float32), 'dsm': np.ones((n, n), np.float32) * 2,
         'ndsm': np.ones((n, n), np.float32), 'mask': np.ones((n, n), bool), 'transform': tf}
    ro = np.load  # arrays may be read-only mmaps: the clip must copy
    d['dtm'].setflags(write=False)
    k = raster_io.clip_national(d, 100.0)
    assert 0 < k < n * n, k
    assert int(np.isnan(d['dtm']).sum()) == k == int((~d['mask']).sum()) == d['outline_clip_px']
    assert np.isnan(d['ndsm'][~d['mask']]).all() and np.isfinite(d['dsm'][d['mask']]).all()
    # kept = inside OR within 100 m of the outline
    keep = austria_mask.grid_mask(tf.c, tf.f, n, n, 1.0, 100.0)
    assert (keep == d['mask']).all()
    k0 = raster_io.clip_national(dict(d, dtm=np.ones((n, n), np.float32), mask=np.ones((n, n), bool)), 0.0)
    assert k0 > k
    # inland tile: untouched, same objects
    c = st['poly'].representative_point()
    tf2 = from_origin(round(c.x), round(c.y), 1.0, 1.0)
    a = np.ones((50, 50), np.float32)
    d2 = {'dtm': a, 'dsm': a, 'ndsm': a, 'mask': np.ones((50, 50), bool), 'transform': tf2}
    assert raster_io.clip_national(d2, 100.0) == 0 and d2['dtm'] is a
    # off by default: the interactive tier and the detectors read unclipped
    assert raster_io.OUTLINE_CLIP_M is None and raster_io.RECORD_SOURCES is False
    print('ok clip_national', k, k0)


def test_source_identity():
    import raster_io
    a = [{'layer': 'DTM', 'file': 'a.tif', 'etag': '1'}, {'layer': 'DSM', 'file': 'b.tif', 'etag': '1'}]
    b = [{'layer': 'DTM', 'file': 'a.tif', 'etag': '1'}, {'layer': 'DSM', 'file': 'b.tif', 'etag': '2'}]
    assert raster_io.sources_changed(a, a) == [] and raster_io.sources_changed(a, b) == ['b.tif']
    assert raster_io.sources_changed(a, [{'layer': 'DSM', 'file': 'b.tif'}]) == []      # unknown ≠ changed
    assert raster_io.sources_changed(None, b) == []
    import austria_processor as ap
    assert ap._compact_sources([{'layer': 'DTM', 'file': 'a.tif', 'etag': '1', 'size': 3, 'dataset': 'x'}]) == \
        [{'file': 'a.tif', 'etag': '1'}]
    assert raster_io.sources_changed(ap._compact_sources(a), b) == ['b.tif']   # compact vs full form
    print('ok source_identity')


def test_chkpt_rasters():
    import tile_checkpoint_registry as reg, tile_raster_sidecar as trs
    with tempfile.TemporaryDirectory() as td:
        src, dst = Path(td) / 'src', Path(td) / 'dst'
        rng = np.random.default_rng(1)
        ident = [{'layer': 'DTM', 'file': 'a.tif', 'etag': 'e1'}]
        want = {}
        for t in (0, 1, 2):
            (src / '00001').mkdir(parents=True, exist_ok=True)
            (src / '00001' / f'tile_{t}.pkl').write_bytes(b'pickle%d' % t)
            if t == 2:
                continue                       # tile without a sidecar
            h, w = 300 + t, 257
            dtm = (500 + np.cumsum(rng.normal(0, .05, (h, w)), 1)).astype(np.float32)
            dsm = dtm + np.abs(rng.normal(0, 3, (h, w))).astype(np.float32)
            dtm[:5] = np.nan
            valid = np.isfinite(dtm); valid[:, :7] = False
            ndsm = np.where(valid, dsm - dtm, np.nan).astype(np.float32)
            if t == 1:
                ndsm[50, 50] = 99.0            # not derivable → shipped in full
            trs.persist_dtm_dsm(src, '00001', t, {'dtm': dtm, 'dsm': dsm, 'ndsm': ndsm, 'sources': ident,
                                                  'transform': from_origin(4e6, 2.7e6, 1, 1), 'shape': (h, w)})
            want[t] = (dtm, dsm, ndsm)
        reg.CKPT_ROOT = src
        blob = reg._bundle_tile_pickles('00001')
        assert blob and len(blob) < 3 * 300 * 257 * 4 * 2
        reg.CKPT_ROOT = dst
        assert reg._unpack_bundle(blob, '00001') == 3
        assert reg.LAST_UNPACK == {'rasters': 2, 'identity': 0}, reg.LAST_UNPACK
        for t, (dtm, dsm, ndsm) in want.items():
            got = trs.load_dtm_dsm(dst, '00001', t)
            for k, ref in (('dtm', dtm), ('dsm', dsm), ('ndsm', ndsm)):
                assert got[k].dtype == np.float32 and np.array_equal(got[k], ref, equal_nan=True), (t, k)
            assert trs.read_meta(dst, '00001', t)['bev_source'] == ident
        assert trs.load_dtm_dsm(dst, '00001', 2) is None
        # no room for rasters: pickles + identity only, a later re-read keeps the first identity
        reg.CKPT_ROOT = src
        cap, reg.MAX_BUNDLE_BYTES = reg.MAX_BUNDLE_BYTES, len(reg._tar_gz(
            [(p.name, p) for p in sorted((src / '00001').glob('tile_*.pkl'))])) + reg.RASTER_MARGIN_BYTES + 2000
        try:
            small = reg._bundle_tile_pickles('00001')
        finally:
            reg.MAX_BUNDLE_BYTES = cap
        dst2 = Path(td) / 'dst2'; reg.CKPT_ROOT = dst2
        assert reg._unpack_bundle(small, '00001') == 3 and reg.LAST_UNPACK == {'rasters': 0, 'identity': 2}
        assert trs.load_dtm_dsm(dst2, '00001', 0) is None
        dtm, dsm, ndsm = want[0]
        trs.persist_dtm_dsm(dst2, '00001', 0, {'dtm': dtm, 'dsm': dsm, 'ndsm': ndsm,
                                               'sources': [{'layer': 'DTM', 'file': 'a.tif', 'etag': 'e2'}],
                                               'transform': from_origin(4e6, 2.7e6, 1, 1), 'shape': dtm.shape})
        m = trs.read_meta(dst2, '00001', 0)
        assert m['bev_source'] == ident and m['bev_source_reread'][0]['etag'] == 'e2'
        # an old reader (pickles by basename) still works on a new bundle: covered by the member layout
        import tarfile, gzip, io
        names = tarfile.open(fileobj=gzip.GzipFile(fileobj=io.BytesIO(blob))).getnames()
        assert names[:3] == ['tile_0.pkl', 'tile_1.pkl', 'tile_2.pkl'] and 'tile_0/raster/dtm.f32z' in names
    print('ok chkpt_rasters', len(blob), len(small))


if __name__ == '__main__':
    test_clip_national(); test_source_identity(); test_chkpt_rasters()
    print('ALL OK')


def test_neighbour_registration():
    import neighbour_registration as nr
    rng = np.random.default_rng(3)
    # smooth synthetic terrain sampled at 5 m, block-averaged to 25 m at a chosen offset
    yy, xx = np.mgrid[0:3000:5, 0:4000:5].astype(np.float64)
    z5 = (400 + 60 * np.sin(xx / 310.0) * np.cos(yy / 270.0) + 25 * np.sin((xx + 2 * yy) / 90.0)).astype(np.float32)

    def grid(x0, y0, cols, rows, dx=0.0, dy=0.0):
        """25 m cells of the terrain whose rasters sit (dx, dy) m off: cell (r, c) declared at
        x0 + c·25 holds terrain from x0 + c·25 + dx (dy: north positive)."""
        c5 = int((x0 + dx) / 5); r5 = int((3000 - (y0 + dy)) / 5)
        blk = z5[r5:r5 + rows * 5, c5:c5 + cols * 5].reshape(rows, 5, cols, 5).mean((1, 3))
        return {'elev': blk.astype(np.float32), 'x0': float(x0), 'y0': float(y0)}

    A = grid(500, 2500, 60, 60)
    B = grid(1500, 2700, 70, 80)                       # overlaps A's east part
    p = nr.compare(A, B)
    assert p['whole'][1] == 'aligned' and p['whole'][2] == (0.0, 0.0), p['whole']
    A5 = grid(500, 2500, 60, 60, dx=5.0, dy=-5.0)      # ours holds terrain from 5 m SE = rasters (−5, +5) off
    p = nr.compare(A5, B)
    assert p['whole'][1] == 'shifted' and p['whole'][2] == (5.0, -5.0), p['whole']
    # one tile of ours shifted, the rest fine → tiles-shifted, tile named
    Am = grid(500, 2500, 60, 60)
    Am['elev'][0:30, 40:60] = A5['elev'][0:30, 40:60]
    tiles = [(1, 0, 40, 30, 60), (2, 30, 40, 60, 60), (3, 0, 0, 60, 40)]
    res = nr.summarise({'B': nr.compare(Am, B, tiles)}, len(tiles))
    assert res['verdict'] == 'tiles-shifted' and list(res['tiles']) == [1], res
    assert nr.summarise({'B': nr.compare(A, B, tiles)}, 3)['verdict'] == 'aligned'
    # flat ground: no signal, never a finding
    F = {'elev': np.full((60, 60), 200, np.float32), 'x0': 500.0, 'y0': 2500.0}
    F2 = {'elev': np.full((80, 70), 200, np.float32), 'x0': 1500.0, 'y0': 2700.0}
    assert nr.summarise({'B': nr.compare(F, F2)})['verdict'] == 'no-signal'
    # other terrain altogether → mismatch
    C = dict(B, elev=B['elev'] + rng.normal(0, 30, B['elev'].shape).astype(np.float32))
    assert nr.summarise({'C': nr.compare(A, C)}).get('mismatch') == ['C']
    # end to end through v2_verify with injected neighbours; network-free
    import v21_products as v21, v2_verify
    def doc(code, g, **kw):
        return dict({'kg_code': code, 'terrain': {'grid25': v21.encode_terrain_grid25(g['elev'], None, g['x0'], g['y0'])
                                                   if hasattr(v21, 'encode_terrain_grid25') else None}}, **kw)
    if hasattr(v21, 'encode_terrain_grid25'):
        rep = v2_verify.Report()
        v2_verify.check_neighbour_registration('A', doc('A', A5), rep, fetch=lambda c: doc('B', B), cand=['B'])
        assert rep['ok'] and rep['warnings'] and 'shifted' in rep['warnings'][0], rep
        rep = v2_verify.Report()
        v2_verify.check_neighbour_registration('A', doc('A', A), rep, fetch=lambda c: doc('B', B), cand=['B'])
        assert not rep['warnings'], rep
        # a neighbour with a measured offset is compared on its corrected origin
        Bs = grid(1500, 2700, 70, 80, dx=5.0, dy=-5.0)
        nr._offsets = lambda: {'offsets': {'B': [-5.0, 5.0]}}
        rep = v2_verify.Report()
        v2_verify.check_neighbour_registration('A', doc('A', A), rep,
                                               fetch=lambda c: doc('B', Bs, upgraded_from={'x': 1}), cand=['B'])
        assert not rep['warnings'], rep
    print('ok neighbour_registration')


if __name__ == '__main__':
    test_neighbour_registration()
    print('ALL OK')


def test_linear_noise_flag():
    """The processing-time flag marks what the read-time detector marks."""
    import importlib.util, v21_products as v21, ne_linear as nl
    spec = importlib.util.spec_from_file_location('t_nl', Path(__file__).resolve().parent / 'test_ne_linear.py')
    t = importlib.util.module_from_spec(spec); spec.loader.exec_module(t)
    base = (4_700_000, 2_650_000)
    ln = t.line(base[0], base[1], 0.3, 300)
    forest = t.trees(base[0] - 400, base[1] - 400, 200, 200, 600)
    x, y, h, cr = t.cat(ln, forest)
    rows = [{'e': float(a) + 0.5, 'n': float(b) + 0.5, 'h_m': float(c), 'crown_area_m2': float(d)}
            for a, b, c, d in zip(x, y, h, cr)]
    di = {}
    n = v21.flag_linear_noise(rows, di)
    k = ln[0].size
    assert n >= 0.9 * k and all(r.get('noise') == 'linear' for r in rows[:k] if 'noise' in r)
    assert not any(r.get('noise') for r in rows[k:]), 'a real tree was flagged'
    assert di['linear_noise']['runs'] == 1 and di['linear_noise']['n_apices'] == n and di['linear_noise']['len_m'] > 200
    assert ('noise', 'str') in v21.TREE_APICES_SCHEMA['properties']
    # layer round trip: the column exists, NULL for ordinary trees
    import tempfile, fiona
    with tempfile.TemporaryDirectory() as td:
        p = str(Path(td) / 'a.gpkg')
        for i, r in enumerate(rows):
            r['tree_id'] = f't{i}'
        assert v21.write_tree_apices(p, rows) == len(rows)
        with fiona.open(p, layer='tree_apices') as src:
            got = [f['properties']['noise'] for f in src]
        assert got.count('linear') == n and got.count(None) == len(rows) - n
    assert v21.flag_linear_noise([], {}) == 0
    print('ok linear_noise_flag', n, k)


if __name__ == '__main__':
    test_linear_noise_flag()
    print('ALL OK')


def test_cell_attribution():
    """merge_blocks records the source product per cell (NEA1 trailer): a sweep
    unit's cells are the unit's, also through a re-merge and when the parent is
    an older merge that already holds them."""
    import tempfile, ne_h3, ne_ingest as ni
    sw = sorted(Path('data/ne/sweeps').glob('*-sw*.h3b'), key=lambda p: p.stat().st_size)
    sw = [u for u in sw if Path(f'data/ne/{u.stem.split("-")[0]}.h3b').exists()]
    if not sw:
        print('skip cell_attribution (no sweep units on disk)'); return
    u = sw[0]; kg = u.stem.split('-')[0]; par = Path(f'data/ne/{kg}.h3b')
    keep_index = ni._index_cells; ni._index_cells = lambda p: None
    try:
        with tempfile.TemporaryDirectory() as td:
            td = Path(td); out = td / f'{kg}.h3b'
            h = ni.merge_blocks(kg, [par, u], td / '.m1.h3b', complete=True)
            (td / '.m1.h3b').rename(out)
            names, idx = ne_h3.read_attribution(out)
            P = ni._read_compact(out, want_rows=False); U = ni._read_compact(u, want_rows=False)
            pid = ni._lu_ids(P['lu'], idx.size); uid = ni._lu_ids(U['lu'], U['obs'].shape[0])
            pos = np.searchsorted(pid, uid); pos[pos >= pid.size] = 0
            same = (pid[pos] == uid) & ni.row_observed(U['obs']) & (P['obs'][pos] == U['obs']).all(axis=1)
            assert int((idx == 0).sum()) == int((~ni.row_observed(P['obs'])).sum())
            if same.any():
                k = names.index(u.stem) + 1
                assert set(pid[idx == k].tolist()) == set(uid[same].tolist())
            h2 = ni.merge_blocks(kg, [out, u], td / '.m2.h3b', complete=True)
            n2, i2 = ne_h3.read_attribution(td / '.m2.h3b')
            assert [n2[j - 1] if j else None for j in i2] == [names[j - 1] if j else None for j in idx]
            assert ne_h3.verify_h3b(td / '.m2.h3b')['ok'] and h2['neo1']['digest'] == h['neo1']['digest']
            print('ok cell_attribution', dict(zip(names, h['attribution']['cells'])))
    finally:
        ni._index_cells = keep_index


if __name__ == '__main__':
    test_cell_attribution()
    print('ALL OK')


def test_fetch_shim_signature():
    """The v2-upgrade Copernicus shim replaces the fresh-run fetcher: it must
    accept every keyword that one takes (a TypeError = all layers lost)."""
    import inspect, austria_processor as ap, v2_source as vs
    a = inspect.signature(ap._fetch_copernicus_for_tile).parameters
    b = inspect.signature(vs._gpkg_fetch_copernicus).parameters
    assert any(p.kind == p.VAR_KEYWORD for p in b.values()) or not (set(a) - set(b)), set(a) - set(b)
    print('ok fetch_shim_signature')


if __name__ == '__main__':
    test_fetch_shim_signature()
    print('ALL OK')


def test_border_loss_waiver():
    """A fresh run of a border KG covers less than its v1 (BEV withdrew the
    cross-border elevation, the processor clips at the outline): the
    v1-comparison gates must not reject it — but an inland hole, a border
    tile that lost more than the outline explains, or an upstream failure
    still must fail."""
    import copy, austria_mask, v2_verify as vv, tile_index as ti
    if not austria_mask.available():
        print('skip border_loss_waiver (no outline)'); return
    from pyproj import Transformer
    from shapely.geometry import box
    st = austria_mask._load()
    inv = Transformer.from_crs(3035, 4326, always_xy=True)
    def tile(i, x0, y0, px):
        w, s = inv.transform(x0, y0); e, n = inv.transform(x0 + 1500, y0 + 1500)
        return {'tile_index': i, 'bbox_wgs': [w, s, e, n], 'valid_pixels': px, 'dtm': px > 0}
    # walk the outline for a 1.5 km square that is roughly half inside
    bx = None
    for k in range(0, 4000, 7):
        p = st['line'].interpolate(k * 500.0)
        m = austria_mask.grid_mask(p.x - 750, p.y + 750, 300, 300, 5.0, 0.0)
        if 0.3 < float(m.mean()) < 0.6:
            bx = (p.x - 750, p.y - 750, float(m.mean())); break
    assert bx, 'no half-inside square found on the outline'
    c = st['line'].centroid                      # deep inland
    full = 2250000
    v1 = {'data_quality': {'tiles': [tile(1, c.x, c.y, full), tile(2, bx[0], bx[1], full)]}}
    v2 = copy.deepcopy(v1); v2['data_quality']['tiles'][1]['valid_pixels'] = int(full * bx[2])
    assert vv.border_loss_explained(v2, v1), 'border-only loss must be explained'
    assert vv.border_loss_explained(v1, v1) is None
    x = copy.deepcopy(v2); x['data_quality']['tiles'][0]['valid_pixels'] = full // 2
    assert vv.border_loss_explained(x, v1) is None, 'inland hole'
    x = copy.deepcopy(v2); x['data_quality']['tiles'][1]['valid_pixels'] = int(full * bx[2] * 0.5)
    assert vv.border_loss_explained(x, v1) is None, 'lost more than the outline explains'
    x = copy.deepcopy(v2); x['data_quality']['n_upstream_failed_tiles'] = 1
    assert vv.border_loss_explained(x, v1) is None, 'upstream failure'
    x = copy.deepcopy(v2); x['data_quality']['tiles'].pop()
    assert vv.border_loss_explained(x, v1) is None, 'different grid'
    print('ok border_loss_waiver frac=%.2f' % bx[2])


def test_bev_read_waiver():
    """91109 (2026-11-30): an inland-by-outline tile lost px vs v1; accepted only when a direct
    BEV read returns what the product holds."""
    import copy
    import v2_ingest as vi
    T = lambda i, px, **kw: dict({'tile_index': i, 'bbox_wgs': [9.0 + i, 47.0, 9.1 + i, 47.1], 'valid_pixels': px}, **kw)
    v1 = {'data_quality': {'tiles': [T(1, 2000000), T(2, 2100000)]}}
    v2 = {'data_quality': {'tiles': [T(1, 2000000), T(2, 915000)]}}
    rep = {'errors': ['segmented_area_ge_v1: v2=1 v1=2 m²']}
    saved = vi.failed, vi.store
    vi.failed = lambda: {}
    try:
        calls = []
        rd = lambda px: (lambda bb: calls.append(bb) or px)
        assert 'tile 2' in vi._bev_read_confirmed('00050', rep, v2, v1, read=rd(916000)) and len(calls) == 1
        assert vi._bev_read_confirmed('00050', rep, v2, v1, read=rd(2100000)) is None, 'BEV has more: a real hole'
        assert vi._bev_read_confirmed('00050', {'errors': ['segments_count: x']}, v2, v1, read=rd(916000)) is None
        x = copy.deepcopy(v2); x['data_quality']['n_upstream_failed_tiles'] = 1
        assert vi._bev_read_confirmed('00050', rep, x, v1, read=rd(916000)) is None, 'upstream failure'
        x = copy.deepcopy(v2); x['data_quality']['tiles'][1]['bbox_wgs'] = [1, 2, 3, 4]
        assert vi._bev_read_confirmed('00050', rep, x, v1, read=rd(916000)) is None, 'different grid'
        assert vi._bev_read_confirmed('00050', rep, v1, v1, read=rd(916000)) is None, 'no losing tile'
    finally:
        vi.failed, vi.store = saved
    print('ok bev_read_waiver')


if __name__ == '__main__':
    test_border_loss_waiver()
    test_bev_read_waiver()
    print('ALL OK')

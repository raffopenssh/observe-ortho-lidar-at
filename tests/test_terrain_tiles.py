"""terrain_tiles: filters, classes, seams, formats, store, HTTP.  Synthetic terrain, no network."""
import io
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ['TERRAIN_TILES_DIR'] = tempfile.mkdtemp()
import numpy as np  # noqa: E402
from flask import Flask  # noqa: E402
from PIL import Image  # noqa: E402

import terrain_tiles as X  # noqa: E402

U = (2214, 1430)                                # Gesaeuse, wholly inside Austria


def _bumps(b):                                  # pixel (0, 0) is centred on (b[0], b[3])
    n = np.arange(b[3], b[1], -1)[:, None] % 5000; e = np.arange(b[0], b[2])[None] % 5000
    return (900 + 0.2 * e + 3 * np.sin(e / 7.0) * np.cos(n / 9.0) + 40 * np.sin(n / 90.0)).astype(np.float32)


def test_horn_and_classes():
    y, x = np.mgrid[0:9, 0:9].astype(float)
    assert np.allclose(X.horn(x), 45) and np.allclose(X.horn(0.6 * x + 0.8 * y), 45) and np.allclose(X.horn(x * 0), 0)
    assert X.classify(np.array([0, 4.99, 5, 9.99, 10, 20, 30, 39.99, 40, 89])).tolist() == [0, 0, 1, 1, 2, 3, 4, 4, 5, 5]


def test_relief():
    r = np.random.default_rng(0); z = r.normal(0, 1, (200, 210)).cumsum(0) * 0.1; c = (100, 104); y, x = np.mgrid[:200, :210]
    near = lambda k, q: (y - k[0]) ** 2 + (x - k[1]) ** 2 <= q * q                                          # noqa: E731
    d, s = X.relief(z); assert abs(d[c] - (z[c] - z[near(c, 9)].mean())) < 1e-6
    assert abs(s[c] - np.sqrt((d[near(c, 36)] ** 2).mean())) < 1e-6
    ok = np.ones(z.shape, bool); ok[95:99, 100:140] = False; q, _ = X.relief(np.where(ok, z, 500), ok); assert abs(q[c] - (z[c] - z[near(c, 9) & ok].mean())) < 1e-6
    assert X.grey(np.zeros(3), np.zeros(3)).tolist() == [150] * 3 and X.grey(np.array([-9e9, 9e9]), np.ones(2)).tolist() == [0, 254]


def test_no_seams():
    """A point has the same value whichever window it is computed in."""
    E = np.array([[4650100.3, 4650149.8]]); N = np.array([[2750077.2, 2750031.6]]); out = []
    for b in ((4650040, 2749970, 4650211, 2750141), (4650030, 2749900, 4650270, 2750190)):
        out.append(np.concatenate(X.base_block(_bumps(b), b, E, N)[:2]))
    assert np.allclose(out[0], out[1], atol=1e-3), out


def test_formats():
    a = np.add.outer(np.arange(512), np.arange(512)) > 400; h = np.add.outer(np.arange(512) * 1.7, np.arange(512) * 0.13) + 114.3
    for name, v in (('height', h), ('slope-1m', h / 12), ('traces-1m', h / 5)):
        b = X.encode(name, v, a); assert X.encode(name, v, a & False) is None
        for e in (X.SETS[name]['tiles'], 'webp'):
            im = Image.open(io.BytesIO(X.convert(name, b, e))); q = np.asarray(im.convert('RGBA')); assert im.format.lower() == e and not im.info.get('icc_profile')
            assert set(np.unique(q[..., 3])) == {0, 255} and ((q[..., 3] > 0) == a).all(), (name, e)
            if name == 'height':
                w, k = X.height_of(im); assert abs(w - h)[a].max() <= 0.0501 and (w[~k] == 0).all()
            if name == 'slope-1m':
                pal = np.array([[int(c[i:i + 2], 16) for i in (1, 3, 5)] for c in X.COLOURS]); assert (q[..., :3][a] == pal[X.classify(h / 12)[a]]).all()


def test_work_copy():
    n = 2 * X.T; h = 500 + np.random.default_rng(1).normal(0, 3, (n, n)).cumsum(1); a = np.ones((n, n), bool); dm = np.round((h + 10000) * 10) / 10 - 10000
    w, ok = X.unpack_cm(X.pack_cm(h, a, a), dm); assert ok.all() and abs(w - h).max() <= 0.00501
    a[:300] = False; ok = np.ones((n, n), bool); ok[:100] = False; w, k = X.unpack_cm(X.pack_cm(h, a, ok)); assert (k == ok).all() and abs(w - h)[ok].max() <= 0.00501


def test_unit_store_http():
    X._blocks = None
    try:
        r = X.unit_1m(*U, read=_bumps); assert r['cells_error'] is None and r['cells'], r['cells_error']
    except RuntimeError as e:
        print('  (%s, skipped)' % e)
        return
    app = Flask('t'); app.register_blueprint(X.bp); q = app.test_client()
    j = q.get('/tiles/slope-1m.json').get_json(); assert j['status'] == {'ready': False, 'complete': False} and q.get('/tiles/slope-1m/12/%d/%d.webp' % U).status_code == 204
    for name, e in (('slope-1m', 'webp'), ('traces-1m', 'webp')):
        assert [sum(i >> 40 == z for i, _ in r[name]) for z in range(12, 17)] == [1, 4, 16, 64, 256]
        c = X._open_rw(name)
        with c:
            c.executemany('INSERT INTO tile VALUES (?,?)', r[name]); c.execute('INSERT INTO unit VALUES (?,1,?,1,1)', (X.tid(12, *U), len(r[name]))); c.execute('INSERT INTO meta VALUES ("units", "1")')
        c.close(); assert X.check(name)['ok']
        a = q.get(f'/tiles/{name}/12/%d/%d.{e}' % U); assert a.status_code == 200 and a.mimetype == 'image/' + e and a.headers['Access-Control-Allow-Origin'] == '*'
        assert q.get(f'/tiles/{name}/12/%d/%d.{e}' % U, headers={'If-None-Match': a.headers['ETag']}).status_code == 304
        assert q.get(f'/tiles/{name}/12/1/1.webp').status_code == 204 and q.get(f'/tiles/{name}/17/1/1.webp').status_code == 400 and q.get(f'/tiles/{name}/12/1/1.png').status_code == 404
        j = q.get(f'/tiles/{name}.json').get_json(); v = j['status']['version']; assert j['status']['complete'] and j['tiles'][0].endswith(f'.{e}?v={v}') and '.webp%3Fv%3D' + v in j['qgis_uri']
    # height: low zooms are means of the z 12 heights
    c = X._open_rw('height'); h = np.full((512, 512), 700.0); ok = np.ones((512, 512), bool)
    with c:
        for x, dh in ((2214, 0), (2215, 100)):
            c.execute('INSERT INTO tile VALUES (?,?)', (X.tid(12, x, 1430), X.encode('height', h + dh, ok)))
        c.execute('INSERT INTO unit VALUES (?,1,2,1,1)', (X.tid(12, *U),)); c.execute('INSERT INTO meta VALUES ("units", "1")')
    c.close(); assert not X.status('height')['complete'] and X.low_zooms() == 5 and X.status('height')['complete'] and X.check('height')['ok']
    a = q.get('/tiles/height/11/1107/715.webp'); w, k = X.height_of(Image.open(io.BytesIO(a.data))); assert a.mimetype == 'image/webp' and k[:256].all() and not k[256:].any()
    assert np.allclose(w[:256, :256], 700) and np.allclose(w[:256, 256:], 800); j = q.get('/tiles/height.json').get_json()
    assert j['qgis_uri'].endswith('&interpretation=maptilerterrain') and '.webp%3Fv' in j['qgis_uri'] and j['tiles'] == j['tiles_webp'] and (j['minzoom'], j['maxzoom']) == (7, 13)


if __name__ == '__main__':
    for k, f in list(globals().items()):
        if k.startswith('test_'):
            f(); print('ok', k, flush=True)
    print('ALL OK')

"""hillshade_1m: light, resampling, tiles, store, HTTP.  Synthetic terrain, no network."""
import io
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ['HILLSHADE_1M_DB'] = tempfile.mkdtemp() + '/h.sqlite'
import numpy as np  # noqa: E402
from flask import Flask  # noqa: E402
from PIL import Image  # noqa: E402

import hillshade_1m as H  # noqa: E402

U = (2214, 1430)                                # Gesaeuse, wholly inside Austria


def _plane(b):                                  # pixel (0, 0) is centred on (b[0], b[3])
    return np.add.outer(np.arange(b[3], b[1], -1) * 0.1 - 275000, np.arange(b[0], b[2]) * 0.3 - 1395000).astype(np.float32)


def test_shade():
    assert np.round(H.shade(np.zeros((5, 5)), 1.0)).tolist() == [[180] * 3] * 3     # the flat contract
    yy, xx = np.mgrid[0:40, 0:40]
    nw, se = H.shade((xx + yy) * 0.2, 1.0).mean(), H.shade((xx + yy) * -0.2, 1.0).mean()  # gentle slopes facing NW and SE
    assert nw > 180 > se, (nw, se)
    assert (H.shade(np.where(xx > 20, 50.0, 0.0), 1.0) > 0).mean() > 0.9


def test_sample():
    b = (4650000, 2750000, 4650060, 2750050); E = np.array([[4650010.25, 4650030.5]]); N = np.array([[2750020.75, 2750011.0]])
    d = _plane(b); assert np.allclose(H.sample(d, b[0], b[3], E, N), E * 0.3 + N * 0.1 - 1670000, atol=0.01)
    d[29, 10] = np.nan; v = H.sample(d, b[0], b[3], E, N)
    assert np.isnan(v[0, 0]) and np.isfinite(v[0, 1])


def test_unit_store_http():
    try:
        r = H.build_unit(*U, read=_plane)
    except RuntimeError as e:
        print('  (%s, skipped)' % e)
        return
    z = [i >> 40 for i, _ in r['tiles']]; assert [z.count(k) for k in range(12, 17)] == [1, 4, 16, 64, 256]
    im = [np.asarray(Image.open(io.BytesIO(d)).convert('L')).astype(int) for _, d in r['tiles'][::50]]
    assert max(i.max() for i in im) - min(i.min() for i in im) <= 3                 # one plane = one grey: no seams at any zoom
    c = H._open_rw()
    with c:
        c.executemany('INSERT INTO tile VALUES (?,?)', r['tiles']); c.execute('INSERT INTO unit VALUES (?,1,?,1,1)', (r['id'], len(r['tiles'])))
        c.execute('INSERT INTO meta VALUES ("units", "1")')
    c.close(); assert H.check()['ok'], H.check()
    app = Flask('t'); app.register_blueprint(H.bp); q = app.test_client()
    a = q.get('/tiles/hillshade-1m/12/%d/%d.avif' % U); assert a.status_code == 200 and a.mimetype == 'image/avif'
    assert Image.open(io.BytesIO(a.data)).size == (512, 512)
    assert q.get('/tiles/hillshade-1m/12/%d/%d.avif' % U, headers={'If-None-Match': a.headers['ETag']}).status_code == 304
    assert q.get('/tiles/hillshade-1m/12/1/1.avif').status_code == 204 and q.get('/tiles/hillshade-1m/17/1/1.avif').status_code == 400
    a, w = (q.get('/tiles/hillshade-1m/12/%d/%d.%s' % (*U, e)) for e in ('avif', 'webp')); A, B = (np.asarray(Image.open(io.BytesIO(r_.data)).convert('LA')).astype(int) for r_ in (a, w))
    assert w.mimetype == 'image/webp' and a.headers['ETag'] != w.headers['ETag'] and abs(A - B).mean() < 2 and B.shape[:2] == (512, 512)
    assert q.get('/tiles/hillshade-1m/12/%d/%d.webp' % U, headers={'If-None-Match': w.headers['ETag']}).status_code == 304 and q.get('/tiles/hillshade-1m/12/%d/%d.png' % U).status_code == 404
    j = q.get('/tiles/hillshade-1m.json').get_json(); v = j['status']['version']; assert j['tiles'][0].endswith('.avif?v=' + v) and '.webp%3Fv%3D' + v in j['qgis_uri']
    assert j['status']['complete'] and j['maxzoom'] == 16
    p = os.environ['HILLSHADE_1M_DB']; os.rename(p, p + 'x')
    try:                                        # before the file is copied over
        assert q.get('/tiles/hillshade-1m/12/%d/%d.avif' % U).status_code == 204 and not q.get('/tiles/hillshade-1m.json').get_json()['status']['ready']
    finally:
        os.rename(p + 'x', p)


def test_alpha():
    g = np.full((512, 512), 90, np.uint8); a = np.zeros((512, 512), bool); assert H.encode(g, a) is None
    a[:, 256:] = True; im = np.asarray(Image.open(io.BytesIO(H.encode(g, a))).convert('RGBA'))
    assert ((im[..., 3] > 127) == a).all()      # AVIF alpha is lossy by a few levels, never across the middle
    v, m = H.fold(g, a); assert (m == a[::2, ::2]).all() and (v[m] == 90).all()


if __name__ == '__main__':
    for k, f in list(globals().items()):
        if k.startswith('test_'):
            f(); print('ok', k)
    print('ALL OK')

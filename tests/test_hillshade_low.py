"""hillshade_low on synthetic heights: level = 180, no seams, enlarged zooms, HTTP switch.  No network."""
import io
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

D = Path(tempfile.mkdtemp()); os.environ['HILLSHADE_LOW_DB'] = str(D / 'low.sqlite'); os.environ['TILE_DISK_CACHE_DIR'] = str(D / 'cache'); sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

import hillshade_low as L  # noqa: E402

L.X0, L.Y0, L.NX, L.NY = 2214, 1430, 2, 2             # 2 x 2 units in Styria, all inside Austria
yy, xx = np.mgrid[:1024, :1024]; HILL = (1500 + 300 * np.sin(xx / 40) * np.cos(yy / 55)).astype('f4')


def test_level_and_seams():
    G = {13: np.full((1024, 1024), 1500, 'f4')}; g, a = L.tile_pixels(G, 13, 4429, 2861, 3.0); assert (g == 180).all() and a.all()
    G = {13: HILL}; W = np.block([[L.tile_pixels(G, 13, 4428 + i, 2860 + j, 1.0)[0] for i in range(4)] for j in range(4)]).astype(int)
    whole = np.round(L.grey(L.window(G, 13, 0, 0, 1024, 1024), L.metres(13, 2860 * 256, 1024), 1.0)); assert (W == whole).all() and W.std() > 10


def test_rim():
    z = HILL.copy(); z[:, :300] = 0; z[:, 300] = -9000                       # no data left of column 300, a skewed partial column at 300
    g = L.grey(L.window({13: z}, 13, 256, 256, 256, 256), L.metres(13, 2861 * 256, 256), 1.0); t = L.grey(L.window({13: HILL}, 13, 256, 256, 256, 256), L.metres(13, 2861 * 256, 256), 1.0)
    assert (g[:, 46:] == t[:, 46:]).all() and (g[:, 44] == g[:, 45]).all() and abs(g[:, 45] - t[:, 45]).mean() < 6 and (g[:, :40] == 180).all()


def test_enlarged_and_http():
    G = {13: HILL}; c = sqlite3.connect(L.db_path()); c.execute('CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)'); c.execute('CREATE TABLE tile (id INTEGER PRIMARY KEY, data BLOB NOT NULL)')
    for x in range(4428, 4432):
        for y in range(2860, 2864):
            c.execute('INSERT INTO tile VALUES (?,?)', (L.tid(13, x, y), L.png(*L.tile_pixels(G, 13, x, y, 1.0))))
    c.commit(); assert L.doc() is None
    import flask
    import hillshade_tiles as hs
    app = flask.Flask(__name__); app.register_blueprint(hs.bp); w = app.test_client(); u = '/tiles/hillshade/13/4429/2861.png?v=t1'
    c.execute('INSERT INTO meta VALUES (?,?)', ('doc', json.dumps({'complete': True, 'version': 't1', 'built_at': 0, 'exaggeration': {'13': 1.0}, 'zooms': {'13': {'tiles': 16}}}))); c.commit(); c.close(); os.utime(L.db_path(), (1, 1)); L._doc.cache_clear()
    r = w.get(u); assert r.status_code == 200 and 'immutable' in r.headers['Cache-Control']; j = w.get('/tiles/hillshade.json').get_json(); assert 'azimuths' in j['encoding']['light']; assert j['status']['complete'] and j['tiles'][0].endswith('?v=t1') and j['encoding']['exaggeration'] == {'13': 1.0}
    im = lambda z, x, y: np.asarray(Image.open(io.BytesIO(w.get(f'/tiles/hillshade/{z}/{x}/{y}.png').data)).convert('L')).astype(int)             # noqa: E731
    for z in (14, 17):
        f = 1 << (z - 13); x, y = 4430 * f, 2862 * f; a, b, e, d = im(z, x - 1, y), im(z, x, y), im(z, x, y - 1), im(z, x, y)                      # across a z 13 tile corner
        s, i = abs(a[:, -1] - b[:, 0]), abs(np.diff(b, axis=1)); assert s.mean() <= i.mean() * 1.6 + 0.3 and abs(e[-1] - d[0]).mean() <= abs(np.diff(d, axis=0)).mean() * 1.6 + 0.3, (z, s.mean(), i.mean())
    o = np.asarray(Image.open(io.BytesIO(w.get(u).data)).convert('L')).astype(float); q = im(14, 8858, 5722).reshape(128, 2, 128, 2).mean((1, 3)); assert abs(q - o[:128, :128]).mean() < 1.5
    assert w.get('/tiles/hillshade/18/1/1.png').status_code == 400 and w.get('/tiles/hillshade/13/1/1.png').status_code == 204
    L.db_path().unlink(); assert w.get('/tiles/hillshade.json').status_code != 200 or w.get('/tiles/hillshade.json').get_json()['version'] != 't1'


if __name__ == '__main__':
    for k_, f_ in list(globals().items()):
        if k_.startswith('test_'):
            f_(); print('ok', k_, flush=True)
    print('ALL OK')

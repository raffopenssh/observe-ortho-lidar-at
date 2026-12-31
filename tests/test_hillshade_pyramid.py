#!/usr/bin/env python3
"""Prebuilt hillshade z 7-9 (hillshade_pyramid.py) — synthetic, offline.

    python3 tests/test_hillshade_pyramid.py
"""
import hashlib, os, sys, tempfile, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
T = tempfile.mkdtemp()
os.environ.update(HILLSHADE_LOW_DB=T + '/none.sqlite', HILLSHADE_PYRAMID_DIR=T + '/pyr', TILE_DISK_CACHE_DIR=T + '/tc', GRID25_REGISTRATION=T + '/none',
                  AUSTRIA_OUTLINE=T + '/nomask', GRID25_PATCH_DIR=T + '/patches')
import numpy as np
sys.modules['search_index'] = types.SimpleNamespace(
    get_index=lambda: types.SimpleNamespace(kgs_in_bbox=lambda *b: ['A']))
import hillshade_pyramid as hp, hillshade_tiles as hs
from flask import Flask

full = np.full((256, 256), 255, np.uint8)
assert hp.FLAT == hs.FLAT_GREY and hp.SRC_Z == hs.ZMIN and hp.TILE == hs.TILE

# 1) flat → exactly 180 at every zoom, also next to nodata; clamp 1..255
for z, gain in hp.GAIN.items():
    f = 1 << (10 - z)
    a = full.copy(); a[:, :f // 2] = 0
    g, al = hp.fold(np.where(a > 0, 180, 0).astype(np.uint8), a, f, gain)
    assert (g == 180).all() and (al == 255).all()          # exactly half opaque counts, hidden 0s never bleed in
    a[0, f // 2] = 0                                       # one source px fewer → transparent
    assert hp.fold(full, a, f, gain)[1][0, 0] == 0
    assert hp.fold(np.zeros_like(full), full, f, gain)[0].min() == 1
    assert hp.fold(full, full, f, gain)[0].max() == 255

# 2) a country: four z 10 children with noise, one of them half empty
rng = np.random.default_rng(1)
X, Y = 548, 356                                            # NW child of z 9 274/178
src = {}
for i in range(2):
    for j in range(2):
        a = full.copy()
        if (i, j) == (1, 1):
            a[:, 129:] = 0
        src[X + i, Y + j] = (np.where(a > 0, rng.integers(0, 256, (256, 256)), 0).astype(np.uint8), a)
png = {k: hp.encode(*v) for k, v in src.items()}
ver = {'v': hs.tileset_version()}
want = lambda: (ver['v'], 'stamp-' + ver['v'])
r = hp.build(source=lambda x, y: png.get((x, y), b''), wanted=want)
assert r['state'] == 'built' and r['count'] == {'7': 1, '8': 1, '9': 1} and r['z10_tiles'] == 4, r
assert hp.build(source=None, wanted=want)['state'] == 'current'

app = Flask('t'); app.register_blueprint(hs.bp); c = app.test_client()
get = lambda p, **k: c.get(f'/tiles/{p}.png', **k)

# z 9 = fold of its four z 10 children
r9 = get('hillshade/9/274/178')
assert r9.status_code == 200 and r9.mimetype == 'image/png'
g9, a9 = hp.decode(r9.data)
assert g9.shape == (256, 256)
for (x, y), (g, a) in src.items():
    at = np.s_[(y - Y) * 128:(y - Y + 1) * 128, (x - X) * 128:(x - X + 1) * 128]
    for r_, c_ in ((0, 0), (17, 40), (127, 63), (90, 64), (90, 65), (127, 127)):
        G, A = g[2 * r_:2 * r_ + 2, 2 * c_:2 * c_ + 2], a[2 * r_:2 * r_ + 2, 2 * c_:2 * c_ + 2]
        ok = (A > 0).sum() >= 2
        v = np.clip(np.rint(180 + (G[A > 0].mean() - 180) * 1.2), 1, 255) if ok else 0
        assert (g9[at][r_, c_], a9[at][r_, c_]) == (v, 255 if ok else 0)

# half-empty tile: the border is hard and at the same place at every zoom
assert set(np.unique(a9)) == {0, 255}
assert (a9[128:, 128 + 65:] == 0).all() and (a9[128:, 128:128 + 65] == 255).all()   # px 128 alone = half → opaque
for p in ('hillshade/8/137/89', 'hillshade/7/68/44'):
    r = get(p); assert r.status_code == 200, p
    assert set(np.unique(hp.decode(r.data)[1])) == {0, 255}

# 3) HTTP contract
h = r9.headers
assert h['Cache-Control'] == 'public, max-age=31536000, immutable' and h['Access-Control-Allow-Origin'] == '*'
assert h['X-Tileset-Version'] == hs.tileset_version() and h['X-Tile-Source'] == 'prebuilt'
assert get('hillshade/9/274/178', headers={'If-None-Match': h['ETag']}).status_code == 304
for p, code in (('hillshade/9/0/0', 204), ('hillshade/8/100/89', 204), ('hillshade/7/1/1', 204), ('hillshade/6/34/22', 400),
                ('hillshade/18/0/0', 400), ('hillshade/7/128/0', 400), ('slope/9/274/178', 400)):
    assert get(p).status_code == code, p
assert c.get('/tiles/hillshade.json').json['minzoom'] == 7 and c.get('/tiles/slope.json').json['minzoom'] == 10

# 4) version change: old build served short-lived, then rebuilt; a failed build keeps the old one
real = hs.tileset_version
hs.tileset_version = lambda: 'new'
r = get('hillshade/9/274/178')
assert r.headers['Cache-Control'] == 'public, max-age=300' and r.headers['X-Tileset-Version'] == ver['v']
ver['v'] = 'new'
try:
    hp.build(source=lambda x, y: b'', wanted=want); raise SystemExit('empty country must not publish')
except RuntimeError:
    pass
assert get('hillshade/9/274/178').status_code == 200 and len([d for d in hp.DIR.iterdir() if d.is_dir()]) == 1
assert hp.build(source=lambda x, y: png.get((x, y), b''), wanted=want)['state'] == 'built'
assert get('hillshade/9/274/178').headers['Cache-Control'].endswith('immutable')
hs.tileset_version = real

# 5) no build → 503, never cached
os.rename(hp.DIR / 'current.json', hp.DIR / 'off')
r = get('hillshade/9/274/178')
assert r.status_code == 503 and r.headers['Cache-Control'] == 'no-store'

# 6) z 10 unchanged: decoded pixels of a synthetic render, pinned before z 7-9 existed (39b8f3e),
#    and the route + the pyramid source hand out exactly the renderer's bytes
E, N = hs.tile_lattice(10, 550, 356, 1)
x0, y0 = round(E.min() / 25) * 25 - 100.0, round(N.max() / 25) * 25 + 100.0
rows, cols = int((y0 - N.min()) // 25 + 8), int((E.max() - x0) // 25 * 0.7)
yy, xx = np.mgrid[:rows, :cols]
grid = {'elev': (900 + (xx * 7 % 400) * 0.5 + (yy * 3 % 500) * 0.4).astype(np.float32),
        'x0': x0, 'y0': y0, 'cell_m': 25.0, 'rows': rows, 'cols': cols}
hs._grids = lambda kg: [grid]
z10 = hs.render(10, 550, 356, kgs=['A'])
g, a = hp.decode(z10)
sha = hashlib.sha256(g.tobytes() + a.tobytes()).hexdigest()[:16]
if '--golden' in sys.argv:
    print(sha, hashlib.sha256(z10).hexdigest())
else:
    assert sha == 'db7c523c59d702a6', sha
assert get('hillshade/10/550/356').data == z10 == hp._source(550, 356)
print('ok')

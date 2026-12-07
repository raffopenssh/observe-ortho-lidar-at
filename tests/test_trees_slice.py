#!/usr/bin/env python3
"""/trees/bbox cache key normalisation + small boxes sliced from cached 0.025° tiles + friend token.
Needs the NE corpus (primary).  Run: python3 tests/test_trees_slice.py"""
import json, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ['TREES_DISK_DIR'] = tempfile.mkdtemp(prefix='trees_body_')
os.environ.setdefault('PUBLIC_WATCHDOG', '0')
import public_api as pa
import service_guard as sg

P = '&min_height=3&format=columns&fields=lon,lat,h_m,crown_m2,species,vitality,kg_code'
c = pa.app.test_client()


def get(bbox, extra=P, **h):
    return c.get(f'/api/v1/trees/bbox?bbox={bbox}{extra}', headers=h)


def rows(r):
    d = json.loads(r.data); k = d['fields']
    return sorted(zip(*[d['columns'][f] for f in k])), d


def test_key_normalised():
    a = get('15.3500,47.6000,15.3750,47.6250')
    assert a.status_code == 200 and a.headers.get('X-Cache') is None
    for v in ('15.35,47.6,15.375,47.625', '15.350000,47.600000,15.375000,47.625000'):
        b = get(v)
        assert b.headers['ETag'] == a.headers['ETag'] and b.headers['X-Cache'] == 'HIT', (v, dict(b.headers))
    # parameter order, spelled-out defaults, unknown parameters
    b = c.get('/api/v1/trees/bbox?fields=lon,lat,h_m,crown_m2,species,vitality,kg_code&format=columns'
              '&_=123&limit=100000&realistic=1&min_height=3.0&bbox=15.35,47.6,15.375,47.625')
    assert b.headers['ETag'] == a.headers['ETag'] and b.headers['X-Cache'] == 'HIT'
    assert get('15.35,47.6,15.375,47.625', P.replace('=3', '=4')).headers['ETag'] != a.headers['ETag']
    assert get('15.35,47.6,15.375,47.625', If_None_Match=a.headers['ETag']).status_code == 304


def test_slice_equals_scan():
    for t in ('15.3750,47.6000,15.4000,47.6250', '15.3500,47.6250,15.3750,47.6500', '15.3750,47.6250,15.4000,47.6500'):
        assert get(t).status_code == 200                       # 4 tiles warm (first one from the test above)
    n_edge = 0
    for box in ('15.3600,47.6100,15.3700,47.6200',             # inside one tile
                '15.3700,47.6100,15.3800,47.6200',             # straddles two
                '15.3700,47.6200,15.3800,47.6300'):            # straddles four
        r = get(box)
        assert r.headers.get('X-Cache') == 'HIT-SLICE', (box, r.headers.get('X-Cache'))
        got, d = rows(r)
        assert d['meta']['sliced_from'] and d['ready'] and not d['truncated'] and d['count'] == len(got) > 100
        assert d['columns']['h_m'] == sorted(d['columns']['h_m'], reverse=True)
        assert get(box).headers['X-Cache'] == 'HIT'            # the slice itself is cached (memory)
        pa._TREES_BODY.clear() if hasattr(pa._TREES_BODY, 'clear') else None
        import ne_trees
        w, s, e, n = map(float, box.split(','))
        ref = ne_trees.columns_bbox(w, s, e, n, 'trees', fields=tuple(d['fields']), min_height=3.0)
        want = sorted(zip(*[ref['columns'][f] for f in d['fields']]))
        diff = set(map(tuple, got)) ^ set(map(tuple, want))
        # only apices within the 1e-6° rounding of the box edge may differ
        if os.environ.get("DBG"): print(box, sorted(diff))
        for x in diff:
            assert min(abs(x[0] - w), abs(x[0] - e), abs(x[1] - s), abs(x[1] - n)) <= 1.01e-6, x
        n_edge += len(diff)
        assert d['kgs'] == ref['kgs']
    print('  slice == scan on 3 boxes, edge-rounding differences:', n_edge)
    # a box whose tiles are not warm is scanned as before
    r = get('15.4100,47.6100,15.4200,47.6200')
    assert r.status_code == 200 and r.headers.get('X-Cache') is None


def test_friend_token():
    import flask
    with tempfile.NamedTemporaryFile('w', suffix='.tok', delete=False) as f:
        f.write('# c\n' + 'A' * 32 + '  # x\nshort\n')
    sg.FRIEND_TOKENS_PATH = f.name; sg._FT['t'] = 0.0
    with pa.app.test_request_context('/', headers={'X-Friend-Token': 'A' * 32}, environ_base={'REMOTE_ADDR': '10.1.2.3'}):
        k = sg.client_key(flask.request)
    assert k.startswith('tok:') and sg.CLIENTS.is_friend(k)
    for bad in ('B' * 32, 'short'):
        with pa.app.test_request_context('/', headers={'X-Friend-Token': bad}, environ_base={'REMOTE_ADDR': '10.1.2.3'}):
            assert sg.client_key(flask.request) == '10.1.2.3'
    assert not sg.CLIENTS.is_friend('10.1.2.3')


if __name__ == '__main__':
    for k, v in sorted(globals().items()):
        if k.startswith('test_') and callable(v):
            v(); print('ok', k)

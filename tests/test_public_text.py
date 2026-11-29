"""public_text: the one gate for client-written text on the public tier.
Banned samples are refused (400, nothing stored, per item in batches), allowed
samples pass, and a row written around the gate is absent from every public
read and count.  Temp DB only."""
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import public_text as pt  # noqa: E402
import public_flags as pf  # noqa: E402

BANNED = ['Parzelle 12 am Bach', 'GST 104/2', 'EZ 77', 'GB 63334', 'Grundstück des Nachbarn', 'grundstueck', 'Grundbuch',
          'GNR 5', 'Einlagezahl 12', 'Eigentümer unbekannt', 'eigentuemer', 'Benützungsart Wald', 'benuetzungsart',
          'building footprint', 'see the cadastre', 'laut Kataster', 'Flurstück', 'parcel boundary',
          '63334-235', '63334-1551/1', '63334-.12', 'tree on 12105-1551/1 is gone']
ALLOWED = ['Katastralgemeinde Wilhelmsburg', 'KG 63334', 'kg 63334 and 63349', '8c1e3328e6405ff', '2026-11-29',
           '2026-11-29T10:15:00Z', 't_47092875_26831275', '15.521, 48.3905', 'Bezirk Melk, 30 m Fichte',
           'height 31.5 m - looks like a mast', '3f2b8c1e-12ab-4cde-9f00-123456789abc', 'KGs 63330 to 63349']
POS = {'lon': 15.0857, 'lat': 47.0665, 'layer': 'cells.cover', 'claim': 'wrong_type'}


def _client():
    from flask import Flask
    app = Flask(__name__)
    app.register_blueprint(pf.flags_bp)
    tmp = Path(tempfile.mkdtemp())
    pf.DB_PATH = tmp / 'f.sqlite'; pf.SALT_PATH = tmp / 'salt'
    pf._TLS.c = None; pf._DICT.clear(); pf._DICT_REV.clear(); pf._DICT_HIT.clear(); pf._daily.clear(); pf._heat_cache.clear()
    pf._post_limit = pf.sg.RateLimiter('t', 1000, 1000); pf._get_limit = pf.sg.RateLimiter('g', 1000, 1000)
    import tree_user as tu
    tu._note_hidden[:] = [0, 0]
    return app.test_client()


def _rows():
    return pf._conn().execute('SELECT COUNT(*) FROM report').fetchone()[0]


def test_rule():
    for s in BANNED:
        assert pt.hits(s), s
        assert pt.pt_hit(None, s) == 1, s
        assert pt.clean(s) is None
    for s in ALLOWED:
        assert not pt.hits(s), (s, pt.hits(s))
        assert pt.pt_hit(s) == 0 and pt.clean(s) == s
    assert pt.hits({'gst': 1}) == ['gst'] and pt.hits({'a': ['x', {'b': 'EZ 5'}]}) == ['ez']      # keys + nested values
    assert pt.hits('63330-63349')            # documented false positive: a KG range written with a hyphen
    assert 'found: gst, 63334-12' in pt.refusal(pt.hits('Gst 63334-12'))
    r = pt.refusal(pt.hits('KGs 63330-63349 look shifted'))      # KG range: refused, but says how to write it
    assert 'found: 63330-63349' in r and '"63330 to 63349"' in r and '63330..63349' in r, r
    assert not pt.hits('63330 to 63349', '63330..63349')
    assert 'range' not in pt.refusal(pt.hits('Gst 63334-12')) and 'range' not in pt.refusal(pt.hits('63334-1234/5'))
    assert pt.hits('', None, 5) == []


def test_write_refused_nothing_stored():
    c = _client()
    for field, val in (('note', 'Parzelle 63334-235'), ('observed', {'gst': '12/3'}), ('expected', {'group': 'wald', 'why': 'EZ 12'}),
                       ('source', 'grundbuch-app'), ('epoch', '63334-12'), ('client_id', '63334-235/1x')):
        r = c.post('/api/v1/flags', json={**POS, field: val, 'reporter': 'u1'})
        assert r.status_code == 400, (field, r.data)
        e = r.get_json()['error']
        assert e.startswith('not stored — this list is public.') and '(found: ' in e, e
    # tree reports (versioned store) go through the same gate before anything is matched or written
    r = c.post('/api/v1/flags', json={'lon': 15.0857, 'lat': 47.0665, 'layer': 'trees', 'claim': 'species',
                                      'species': 'Picea abies', 'note': 'steht auf Gst 104/2'})
    assert r.status_code == 400 and 'gst' in r.get_json()['error'], r.data
    assert c.post('/api/v1/flags/token', json={'name': 'Kataster App'}).status_code == 400
    assert _rows() == 0
    import tree_user as tu
    assert tu._conn().execute('SELECT COUNT(*) FROM tree_ver').fetchone()[0] == 0
    assert not [k for k in pf._DICT if k[0] == 'source']
    # batch: per item, the clean one is stored
    r = c.post('/api/v1/flags', json={'reports': [{**POS, 'note': 'Eigentümer sagt nein'}, {**POS, 'note': 'this is forest'}]})
    res = r.get_json()['results']
    assert r.status_code == 201 and res[0]['http'] == 400 and res[0]['error'].startswith('not stored') and res[1]['http'] == 201
    assert _rows() == 1


def test_allowed_pass():
    c = _client()
    for i, s in enumerate(ALLOWED):
        r = c.post('/api/v1/flags', json={**POS, 'note': s, 'reporter': f'r{i}', 'source': 'test-app',
                                          'expected': {'group': 'wald', 'where': s}})
        assert r.status_code == 201, (s, r.data)
    assert _rows() == len(ALLOWED)
    d = c.get('/api/v1/flags?lon=15.0857&lat=47.0665&group=report').get_json()
    assert {x['note'] for x in d['reports']} == set(ALLOWED)


def test_status_note_gate(monkeypatch=None):
    try:                              # operator channel: the token tier, or config.operator_token where that is absent
        import api_tiers as mod
        name, fake, hdr = 'token_valid', (lambda t: True), {}
    except ImportError:
        import config as mod
        name, fake, hdr = 'operator_token', (lambda: 'op'), {'X-Operator-Token': 'op'}
    c = _client()
    rid = c.post('/api/v1/flags', json={**POS, 'note': 'ok'}).get_json()['id']
    old = getattr(mod, name)
    setattr(mod, name, fake)
    try:
        r = c.post(f'/api/v1/flags/{rid}/status', headers=hdr, json={'status': 'confirmed', 'note': 'checked against Grundbuch EZ 12'})
        assert r.status_code == 400 and r.get_json()['error'].startswith('not stored'), r.data
        assert c.get(f'/api/v1/flags/{rid}').get_json()['status'] == 'open'
        r = c.post(f'/api/v1/flags/{rid}/status', headers=hdr, json={'status': 'confirmed', 'note': 'mast, KG 63334'})
        assert r.status_code == 200 and r.get_json()['status_note'] == 'mast, KG 63334'
    finally:
        setattr(mod, name, old)


def test_read_path_skips_rows_around_the_gate():
    c = _client()
    good = c.post('/api/v1/flags', json={**POS, 'note': 'this is forest', 'reporter': 'a'}).get_json()
    cell = good['subject']['cell']; cid = int(cell, 16)
    db = pf._conn()
    lid, clm = pf._DICT[('layer', 'cells.cover')], pf._DICT[('claim', 'wrong_type')]
    now = int(time.time())
    bad_src = pf._dict_id(db, 'source', 'kataster-tool')
    ids = []
    for i, (note, obs, exp, src) in enumerate((('Gst 104/2 gehört dazu', None, None, None), (None, '{"ez":"12"}', None, None),
                                               (None, None, '{"id":"63334-235"}', None), ('fine', None, None, bad_src))):
        ids.append(db.execute('INSERT INTO report(ts, ts_last, n, skey, cell, kg, lon_e6, lat_e6, layer, claim, source, reporter, '
                              'observed, expected, note, status) VALUES (?,?,3,?,?,?,?,?,?,?,?,?,?,?,?,0) RETURNING id',
                              (now, now, cid, cid, '63334', 15085700, 47066500, lid, clm, src, b'bad%d' % i, obs, exp, note)).fetchone()[0])
    # operator text written around the gate is blanked, the row stays
    db.execute("UPDATE report SET status=1, status_note='laut Grundbuch' WHERE id=?", (good['id'],))
    pf._heat_cache.clear()
    assert _rows() == 5
    rep = c.get(f'/api/v1/flags?cell={cell}&group=report&status=all').get_json()
    assert rep['count'] == 1 and rep['reports'][0]['id'] == good['id'] and 'status_note' not in rep['reports'][0]
    sub = c.get(f'/api/v1/flags?cell={cell}&status=all').get_json()
    assert sub['count'] == 1 and sub['subjects'][0]['n'] == 1 and sub['subjects'][0]['reporters'] == 1
    assert c.get('/api/v1/flags?kg=63334&status=all&group=report').get_json()['count'] == 0
    for i in ids:
        assert c.get(f'/api/v1/flags/{i}').status_code == 404
    one = c.get(f'/api/v1/flags/{good["id"]}').get_json()
    assert one['tally'] == {'n': 1, 'reporters': 1, 'open': 0, 'claims': {'wrong_type': 1}}
    st = c.get('/api/v1/flags/stats').get_json()
    assert st['reports'] == 1 and st['n'] == 1 and st['by']['status'] == {'confirmed': 1} and st['recent']['24h'] == 1
    assert 'kataster-tool' not in json.dumps(st) and all(k['kg'] != '63334' for k in st['top_kgs'])
    ht = c.get('/api/v1/flags/heat?res=12&status=all').get_json()
    assert ht['n'] == [1] and ht['reporters'] == [1]
    assert pf.tally_for_cell(cid)['n'] == 1
    # private / admin readers are unaffected
    assert pf.get_one(ids[0], public=False)['note'].startswith('Gst')


def test_tree_note_read_path():
    import tree_user as tu
    c = _client()
    db = tu._conn()
    rep = b'12345678'
    for note in ('gute Fichte', 'steht auf Parzelle 63334-235'):
        db.execute('INSERT INTO tree_ver(ts, x, y, kg, op, reporter, note, e_dm, n_dm) VALUES (?,?,?,?,?,?,?,?,?)',
                   (int(time.time()), 4709287, 2683127, 63334, 0, rep, note, 47092875, 26831275))
    rows = db.execute(f'SELECT {tu._PUB_NOTE} FROM tree_ver ORDER BY rev').fetchall()
    assert [r['note'] for r in rows] == ['gute Fichte', None]
    assert tu._load(db, 63334)['note'] == ['gute Fichte']            # the older clean note stands
    assert tu.stats()['note_versions'] == 1
    db.execute('INSERT INTO tree_ver(ts, x, y, kg, op, reporter, note) VALUES (?,?,?,?,?,?,?)', (1, 1, 1, 63334, 0, rep, 'EZ 5'))
    assert tu.stats()['note_versions'] == 1                           # incremental count follows new rows
    bad = pf._dict_id(db, 'taxon', 'Gst 12')
    assert tu._taxon(bad) is None and pf._dict_pub(bad) is None and pf._dict_val(bad) == 'Gst 12'
    assert c.get('/api/v1/flags/stats').get_json()['trees']['note_versions'] == 1


def test_shares():
    import public_segmentation as ps
    assert ps.share_text_hits(json.dumps({'name': 'Gst 104-2', 'state': {}}).encode()) == ['gst']
    assert ps.share_text_hits(json.dumps({'new_id': '63334-235'}).encode()) == ['63334-235']
    assert ps.share_text_hits(json.dumps({'state': {'geometry': '{"properties":{"owner":"x","EZ":"12"}}'}}).encode()) == ['ez']
    assert ps.share_text_hits(json.dumps({'name': 'Wilhelmsburg KG 63334', 'state': {'geometry': 'POLYGON((15.1 48.2,15.2 48.2,15.2 48.3,15.1 48.2))'},
                                          'result': {'meta': {'x': 'footprint'}}}).encode()) == []
    lst = json.dumps([{'id': 'ok-share', 'name': 'ok-share'}, {'id': 'abc', 'name': 'Parzelle 12'}, {'id': '63334-235', 'name': 'x'}]).encode()
    assert [x['id'] for x in json.loads(ps.scrub_json_bytes(lst, client_text=True))] == ['ok-share']
    one = json.loads(ps.scrub_json_bytes(json.dumps({'name': 'n', 'state': {'geometry': 'Gst 63334-235 here', 'gnr': 1}}).encode(), client_text=True))
    assert one['state'] == {'geometry': '… … here'}, one


if __name__ == '__main__':
    for name, fn in sorted(globals().items()):
        if name.startswith('test_') and callable(fn):
            fn()
            print('ok', name)
    print('ok')

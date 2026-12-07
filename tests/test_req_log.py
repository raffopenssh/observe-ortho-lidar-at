"""req_log: memory attribution lines carry no location, identifier or client data."""
import json, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import req_log
from flask import Flask, request

req_log.PATH = os.path.join(tempfile.mkdtemp(), 'r.jsonl')
req_log.MIN_MB, req_log.MIN_S = -1e9, 0          # log everything
app = Flask(__name__)
ids = []

@app.route('/api/v1/trees/bbox')
@app.route('/api/v1/cells/<h3>')
@app.route('/tiles/hillshade/<int:z>/<int:x>/<int:y>.png')
@app.route('/k/<path:rest>')
@app.route('/api/v1/flags', methods=['POST'])
def v(**kw):
    rid = req_log.begin(request, '/k'); req_log.on_watchdog('soft', 900, 880); req_log.end(rid, 200, 5)
    return 'ok'

c = app.test_client()
H = {'X-Forwarded-For': '203.0.113.77', 'User-Agent': 'SecretAgent/1'}
c.get('/api/v1/trees/bbox?bbox=15.125,47.3,15.15,47.325&min_height=3&format=columns&note=Hofstatt+12&token=abc', headers=H)
c.get('/api/v1/cells/8c1e15a2b4c6dff', headers=H)
c.get('/tiles/hillshade/16/35522/22963.png?v=7', headers=H)
c.get('/k/api/v1/director/status?token=SEKRIT&peer=at3', headers=H)
c.post('/api/v1/flags?kg=61047', data='{"report":"Mustermann"}', headers=H)
raw = open(req_log.PATH).read()
for bad in ('15.125', '47.3', '203.0.113', 'SecretAgent', 'Hofstatt', 'abc', '8c1e15a2b4c6dff', '35522', '22963',
            'SEKRIT', 'at3', 'director', '61047', 'Mustermann'):
    assert bad not in raw, bad
rows = [json.loads(x) for x in raw.splitlines()]
t = [r['t'] for r in rows if r['ev'] == 'req']
assert t[0] == '/api/v1/trees/bbox bbox_km2=5.22 min_height=3 format=columns +2p', t[0]
assert t[1] == '/api/v1/cells/<h3>' and t[2] == '/tiles/hillshade/<int:z>/<int:x>/<int:y>.png z=16 +1p', t
assert t[3] == '/k/<path:rest>' and t[4] == 'POST /api/v1/flags +1p', t
assert all(set(r) <= {'ts', 'pid', 'ev', 't', 'status', 'bytes', 's', 'rss0', 'rss1', 'd_mb', 'with', 'kind',
                      'rss_mb', 'after_mb', 'from_mb', 'inflight'} for r in rows)
assert [r for r in rows if r['ev'] == 'watchdog'][0]['inflight'][0]['t'] == t[0]
assert oct(os.stat(req_log.PATH).st_mode & 0o777) == '0o600'
assert not req_log._inflight
print('ok', len(rows), 'rows')
import service_guard as sg
assert req_log.on_watchdog in sg.WATCHDOG.hooks
n = len(open(req_log.PATH).read().splitlines()); sg.WATCHDOG._notify('hard', 1500)
assert len(open(req_log.PATH).read().splitlines()) == n + 1
print('hook ok')

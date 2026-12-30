"""public_api — the public read-only tier.

Runs as its own gunicorn (``systemd/srv_public.service``, ``config.PUBLIC_PORT``).

    PUBLIC   /api/v1/…  /llm.txt  /tiles/…    landscape_query.py — bbox / point /
                                              KG-code keyed, index + grid25 fast
                                              path only (no Zenodo in the request path)
    /segmentation                             public_segmentation.py — UI + an
                                              explicit allow-list relay of analysis
                                              routes to app.py (config.APP_URL)

Never imports ``app.py`` (that would start a second director / sync / index
thread set). ``hillshade_tiles`` is reused as-is.
"""
from __future__ import annotations

import email.utils
import gzip
import hashlib
import json
import logging
import math
import os
import time

from flask import Flask, Response, g, jsonify, request

import config
import landscape_query as lq
import mem_lru
import public_docs as docs
import service_guard as sg
import req_log

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(name)s %(levelname)s %(message)s')
log = logging.getLogger('public_api')

app = Flask(__name__, static_folder=None)
# Body-size cap: the biggest legitimate public body is a /parse-geometry upload
# (relayed to app.py, which applies its own cap) — 32 MiB is generous.
app.config['MAX_CONTENT_LENGTH'] = config.env_int('SRTM_PUBLIC_MAX_BODY_MB', 32) * 1024 * 1024
try:
    import hillshade_tiles as _hs
    app.register_blueprint(_hs.bp)              # /tiles/hillshade|slope/z/x/y.png
except Exception as e:  # noqa: BLE001
    log.warning('hillshade tiles unavailable: %s', e)
try:
    import hillshade_1m as _h1m
    app.register_blueprint(_h1m.bp)             # /tiles/hillshade-1m/z/x/y.avif: finished bytes from one SQLite file
    import terrain_tiles as _ttiles
    app.register_blueprint(_ttiles.bp)          # /tiles/height, slope-1m, traces-1m: finished bytes, one SQLite file each
except Exception as e:  # noqa: BLE001
    log.warning('hillshade 1 m unavailable: %s', e)
try:
    import cells_api as _cells                   # /api/v1/cells*, /api/v1/kg/<code>/cells (docs/ne-public-api.md)
    app.register_blueprint(_cells.cells_bp)
except Exception as e:  # noqa: BLE001
    _cells = None
    log.warning('cells api unavailable: %s', e)
try:
    import stats_unit as _stats                  # /api/v1/stats/unit (stats-envelope/1)
    app.register_blueprint(_stats.stats_bp)
except Exception as e:  # noqa: BLE001
    _stats = None
    log.warning('stats unit api unavailable: %s', e)
try:
    import public_flags as _flags                # /api/v1/flags* (docs/public-flags.md)
    app.register_blueprint(_flags.flags_bp)
except Exception as e:  # noqa: BLE001
    _flags = None
    log.warning('flags api unavailable: %s', e)

try:
    import public_segmentation as _seg           # /segmentation UI + allow-listed relay to app.py
    app.register_blueprint(_seg.bp)
except Exception as e:  # noqa: BLE001
    _seg = None
    log.warning('segmentation ui unavailable: %s', e)

import attributions as _attr
ATTRIBUTION = _attr.attribution_short() + ' · Derived landscape segmentation (c) srtm-lidar-at, CC BY 4.0.'
LICENSE_URL = _attr.OUTPUT_LICENSE_URL
# HTTP headers must be latin-1: fold the typographic characters.
ATTRIBUTION_HDR = ATTRIBUTION.replace('–', '-').replace('·', ';').replace('©', '(c)').encode('latin-1', 'replace').decode('latin-1')
MAX_AGE = 120

# --------------------------------------------------------------------------
# response helpers
# --------------------------------------------------------------------------
def _json(payload, status=200, max_age=MAX_AGE, etag=None):
    body = json.dumps(payload, separators=(',', ':'), ensure_ascii=False,
                      indent=1 if request.args.get('pretty') else None).encode()
    resp = Response(body, status=status, mimetype='application/json')
    uh = payload.get('universe_hash') if isinstance(payload, dict) else None
    if uh:
        resp.headers['X-KG-Universe-Hash'] = uh
    if status == 200 and request.method == 'GET':
        etag = etag or ('W/"' + hashlib.md5(body).hexdigest()[:20] + '"')
        resp.headers['ETag'] = etag
        resp.headers['Cache-Control'] = f'public, max-age={max_age}'
        if request.headers.get('If-None-Match') == etag:
            return Response(status=304, headers={'ETag': etag})
    else:
        resp.headers['Cache-Control'] = 'no-store'
    return resp


def _err(msg, status=400, **extra):
    return _json(dict({'error': msg}, **extra), status)


def _not_found():
    r = _json({'error': 'not_found', 'docs': '/api/v1/docs/llm.txt'}, 404)
    return r


@app.after_request
def _common_headers(resp):
    p = request.path or ''
    # header value hygiene: never emit a literal None/null/empty on any X-* header
    # (downstream consumers hash X-Cells-Epoch into cache state; str(None) churned it)
    for k in [k for k, v in resp.headers.items() if k.startswith('X-') and (v or '').strip().lower() in ('', 'none', 'null')]:
        del resp.headers[k]
    if True:
        # CORS: wildcard origin only for read-only requests; the relayed
        # /segmentation POSTs are same-origin (served from this host).
        if request.method in ('GET', 'HEAD', 'OPTIONS'):
            resp.headers['Access-Control-Allow-Origin'] = '*'
            resp.headers['Access-Control-Allow-Headers'] = 'Content-Type, If-None-Match, Authorization, X-Reporter-Key'
            resp.headers['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
            resp.headers['Access-Control-Expose-Headers'] = ('ETag, Last-Modified, Cache-Control, Content-Encoding, Retry-After, '
                                                             'X-Cells-Gen, X-Cells-Epoch, X-Cells-Source, X-KG-Universe-Hash, X-Data-Attribution')
        resp.headers.setdefault('X-Data-Attribution', ATTRIBUTION_HDR)
        resp.headers.setdefault('Link', f'<{LICENSE_URL}>; rel="license"')
        # gzip JSON/text/binary ≥ 1 KiB (not h3b — already deflated)
        try:
            ct = (resp.content_type or '').split(';')[0]
            if (request.method in ('GET', 'POST') and resp.status_code == 200 and not resp.direct_passthrough
                    and ct in ('application/json', 'text/plain', 'text/html', 'text/csv',
                               'application/geo+json', 'application/octet-stream')
                    and 'gzip' in (request.headers.get('Accept-Encoding') or '')
                    and not resp.headers.get('Content-Encoding')):
                data = resp.get_data()
                if len(data) >= 1024:
                    # level 6 for the usual small bodies; level 1 past 512 KiB (cells
                    # JSON / columns): ~3× faster, ~10 % larger, CPU is the budget here
                    resp.set_data(gzip.compress(data, 6 if len(data) < 512 * 1024 else 1))
                    resp.headers['Content-Encoding'] = 'gzip'
                    resp.headers.add('Vary', 'Accept-Encoding')
        except Exception:  # noqa: BLE001
            pass
    _tier = sg.token_tier(request)      # only for callers that sent X-Friend-Token: lets them verify it took
    if _tier:
        resp.headers['X-Client-Tier'] = _tier
    g._rl_out = (resp.status_code, resp.content_length)
    return resp


@app.before_request
def _preflight():
    if request.method == 'OPTIONS':
        return Response(status=204)
    g.t0 = time.time()
    g._rl = req_log.begin(request)   # memory attribution (req_log.py)
    sg.WATCHDOG.check()          # ≤ 1 RSS sample / 5 s / worker; sheds caches or recycles (service_guard)
    # whole-tier fairness (service_guard.ClientGuard): generous per-client rate +
    # in-flight cap.  /k is token-gated fleet traffic, on-box probes are exempt;
    # tiles count for rate only (own render gate bounds their thread use).
    p = request.path or ''
    # /api/v1/health must never answer 429: it is how a client tells "limited" from "down"
    if p != '/api/v1/health' and not sg.is_local(request):
        key = sg.client_key(request)
        count = not p.startswith('/tiles/')
        ok, retry, why = sg.CLIENTS.enter(key, count_inflight=count)
        if not ok:
            r = _json({'error': why, 'retry_after_s': round(retry, 1),
                       'detail': 'per-client fair-use limit; honour Retry-After'}, 429)
            r.headers['Retry-After'] = str(max(1, int(retry + 0.999)))
            r.headers['Cache-Control'] = 'no-store'
            return r
        if count:
            g._guard_key = key
    return None


@app.teardown_request
def _guard_leave(_exc):
    key = g.pop('_guard_key', None)
    if key is not None:
        sg.CLIENTS.leave(key)
    req_log.end(g.pop('_rl', None), *g.pop('_rl_out', (500 if _exc is not None else None, None)))


@app.errorhandler(sg.Overloaded)
def _overloaded(e):
    st = getattr(e, 'status', 503)
    r = _json({'error': e.kind if st == 429 else 'overloaded', 'reason': e.kind, 'retry_after_s': e.retry_after,
               'detail': ('per-client limit on heavy requests in flight; honour Retry-After' if st == 429
                          else 'retry after the indicated delay')}, st)
    r.headers['Retry-After'] = str(e.retry_after)
    r.headers['Cache-Control'] = 'no-store'
    return r


def _guard_dict() -> dict:
    """Per-worker resource picture (this is one of two gunicorn workers)."""
    d = {'watchdog': sg.WATCHDOG.stats(), 'cgroup': sg.cgroup_memory(),
         'caches': mem_lru.stats_all(), 'caches_total_mb': mem_lru.total_mb(),
         'clients': sg.CLIENTS.stats(),
         'trees': {'gate': TREES_GATE.stats(), 'single_flight_followers': _TREES_SF.followers,
                   'body_mem': _TREES_BODY.stats() if hasattr(_TREES_BODY, 'stats') else None,
                   'body_disk': _TREES_DISK.stats(),
                   'slice': {'n': _TREES_SLICE['n'], 'ms_avg': round(_TREES_SLICE['ms'] / max(1, _TREES_SLICE['n']), 1)}}}
    try:
        import hillshade_tiles as _hs
        d['tiles'] = _hs.stats()
    except Exception:  # noqa: BLE001
        pass
    return d


@app.route('/api/v1/health')
def health():
    """Cheap liveness/readiness probe — no index or store access. 200 while the
    worker is healthy, 503 once the memory watchdog has flagged it for recycle
    (so the healthcheck timer / any LB stops routing to it)."""
    wd = sg.WATCHDOG
    wd.check(force=True)
    body = {'ok': not wd.recycling, 'rss_mb': round(wd.last_rss_mb), 'pid': os.getpid(),
            'caches_mb': mem_lru.total_mb(), 'ts': int(time.time())}
    r = _json(body, 200 if body['ok'] else 503, max_age=0)
    r.headers['Cache-Control'] = 'no-store'
    return r


# --------------------------------------------------------------------------
# PUBLIC tier
# --------------------------------------------------------------------------
_DOCS_TTL_S = 600
_docs_cache: dict = {}   # kind -> (rendered_at, body)


def _status_dict() -> dict:
    """Same payload /api/v1/status serves; lq.status() is itself 5-min cached."""
    st = dict(lq.status())
    if _cells is not None:
        try:
            st['cells'] = _cells.index_status()
        except Exception as e:  # noqa: BLE001
            st['cells'] = {'ready': False, 'error': str(e)}
    return st


def render_docs(kind: str) -> str:
    """LLM_TXT / INDEX_HTML with the live coverage block substituted.

    Rendered once per worker per _DOCS_TTL_S (10 min); on a status failure the
    marker is dropped and the previous render (if any) is kept, so the docs
    never 5xx and never cost more than one cheap SQL count per 10 min."""
    now = time.time()
    hit = _docs_cache.get(kind)
    if hit and now - hit[0] < _DOCS_TTL_S:
        return hit[1]
    tmpl = docs.LLM_TXT if kind == 'txt' else docs.INDEX_HTML
    try:
        st = _status_dict()
        block = docs.coverage_txt(st) if kind == 'txt' else docs.coverage_html(st)
    except Exception as e:  # noqa: BLE001
        log.warning('docs coverage block: %s', e)
        if hit:
            _docs_cache[kind] = (now, hit[1])
            return hit[1]
        block = ''
    body = tmpl.replace(docs.COVERAGE_MARK, block)
    try:                                        # tree figures = /api/v1/trees/stats, never hand-typed
        import tree_stats
        ts = tree_stats.national()
    except Exception as e:  # noqa: BLE001
        log.warning('docs tree figures: %s', e)
        ts = None
    body = body.replace(docs.TREES_MARK, docs.trees_txt(ts) if kind == 'txt' else docs.trees_headline(ts))
    _docs_cache[kind] = (now, body)
    return body


@app.route('/')
def root():
    r = Response(render_docs('html'), mimetype='text/html')
    r.headers['Cache-Control'] = 'public, max-age=600'
    return r


@app.route('/llm.txt')
@app.route('/api/v1/docs/llm.txt')
@app.route('/api/v1/docs')
def llm_txt():
    r = Response(render_docs('txt'), mimetype='text/plain; charset=utf-8')
    r.headers['Cache-Control'] = 'public, max-age=600'
    return r


@app.route('/api/v1/docs/method')
def docs_method():
    """Stable link target: the "How the data was made" section alone (HTML twin /#how-made)."""
    r = Response(docs.method_txt(render_docs('txt')), content_type='text/plain; charset=utf-8')
    r.headers['Cache-Control'] = 'public, max-age=600'
    return r


@app.route('/api/v1/license')
def license_():
    return _json(docs.license_block(), max_age=3600)


@app.route('/api/v1/status')
def status():
    try:
        st = dict(lq.status())
    except Exception as e:  # noqa: BLE001
        return _err(str(e), 503)
    if _cells is not None:
        try:
            st['cells'] = _cells.index_status()
        except Exception as e:  # noqa: BLE001
            st['cells'] = {'ready': False, 'error': str(e)}
        try:
            st['als'] = _als_status()
        except Exception as e:  # noqa: BLE001
            st['als'] = {'error': str(e)}
    if request.args.get('guard'):
        st['guard'] = _guard_dict()
    return _json(st, max_age=60)


_als_cache: dict = {}


def _als_status() -> dict:
    """``als`` summary for /status (als_years.status_summary), 5-min cached per worker."""
    now = time.time()
    hit = _als_cache.get('v')
    if hit and now - hit[0] < 300:
        return hit[1]
    import als_years
    v = als_years.status_summary()
    _als_cache['v'] = (now, v)
    return v


def _bbox_or_err():
    try:
        bb = lq.parse_bbox(request.args)
    except ValueError as e:
        return None, _err(str(e))
    if bb is None:
        return None, _err('bbox=west,south,east,north (or west/south/east/north, or lon/lat[&radius_m]) required')
    return bb, None


@app.route('/api/v1/landscape')
@app.route('/api/v1/context')
def landscape():
    """THE call: what did the LiDAR / satellite segmentation learn about this
    bbox (or point)?  Terrain, land cover, trees, built-up heights, forest
    loss, KG coverage + readiness."""
    bb, err = _bbox_or_err()
    if err:
        return err
    inc = {x.strip() for x in (request.args.get('include') or '').split(',') if x.strip()}
    try:
        d = lq.landscape_bbox(*bb,
                              want_trees=not inc or 'trees' in inc,
                              want_buildings=not inc or 'buildings' in inc,
                              want_landmarks='landmarks' in inc,
                              tree_limit=int(request.args.get('tree_limit', 25)),
                              include_high_risk=_flag_arg('include_high_risk', False))
    except Exception as e:  # noqa: BLE001
        log.exception('landscape %s', bb)
        return _err(str(e), 500)
    if 'cells' in inc and _cells is not None:
        try:
            d['cells'] = _cells.landscape_cells_block(*bb)
        except Exception as e:  # noqa: BLE001
            log.warning('landscape cells block %s: %s', bb, e)
            d['cells'] = {'ready': False, 'error': str(e)}
    d['meta'] = _meta()
    if not d.get('ready'):
        d['retry_after_s'] = 1800
    return _json(d)


@app.route('/api/v1/heightfield')
def heightfield():
    bb, err = _bbox_or_err()
    if err:
        return err
    try:
        payload, st = lq.heightfield_bbox(*bb, cell=int(request.args.get('cell', 25)),
                                          want_landcover=request.args.get('landcover', '') in ('1', 'true', 'yes'))
    except Exception as e:  # noqa: BLE001
        log.exception('heightfield %s', bb)
        return _err(str(e), 500)
    if st == 200:
        payload['meta'] = _meta()
    return _json(payload, st, max_age=3600)


TREES_REV = 'trees-c5'          # bump when the /trees/bbox body layout or QA rules change (part of the ETag)
TREES_USER_MAX_AGE = 300       # KGs with user-reported taxa or reader flags: revalidate (304, index-only) every 5 min
TREES_MAX_AGE = 86400          # answers change only when a KG is reprocessed; ETag revalidation is index-only


def _flag_arg(name: str, default: bool) -> bool:
    v = request.args.get(name)
    if v is None or v == '':
        return default
    return str(v).strip().lower() not in ('0', 'false', 'no', 'off')


try:
    import orjson as _orjson
except Exception:  # noqa: BLE001
    _orjson = None
_TREES_BODY = mem_lru.ByteLRU('trees_body', 24, sizer=lambda v: len(v[1]) + 96, env='TREES_BODY_MB')
_TREES_BODY_TTL = 600.0
# Cold tiles are ~1 s of GIL-bound CPU each: admit 2 at a time per worker, queue ≤ 10 for ≤ 8 s,
# everything beyond fails fast with Retry-After (service_guard.HeavyGate; docs/public-reliability.md).
TREES_GATE = sg.HeavyGate('trees', 2, 10, 8.0, per_client=6, per_client_friend=10, env='TREES_MAX_CONCURRENT')
_TREES_SF = sg.SingleFlight(wait_s=12.0)
_TREES_SLICE = {'n': 0, 'ms': 0.0}     # small boxes answered from cached grid tiles (X-Cache: HIT-SLICE)
# Finished bodies on disk, shared by both workers and surviving a recycle.  Only tiles whose
# Cache-Control is the day-long one (ready, no reader flags / human reports in its KGs): the
# entry lives exactly as long as a browser may keep the same body under the same ETag.
import body_cache as _body_cache
_TREES_DISK = _body_cache.DiskBodyCache('trees', 384, ttl_s=float(TREES_MAX_AGE), env='TREES_DISK_MB')


TREES_TILE = 0.025              # the grid clients are asked to use; smaller boxes are cut from cached tiles


def _trees_canon(bb, q: dict) -> str:
    return '|'.join(['%.6f,%.6f,%.6f,%.6f' % tuple(bb), q['kind'], q['fmt'], ','.join(q['fields'] or ()),
                     repr(float(q['min_h'])), '' if q['max_h'] is None else repr(float(q['max_h'])),
                     str(int(q['limit'])), str(int(q['realistic'])), ','.join(q['types'] or ()),
                     str(int(q['notes'])), str(int(q['off_file']))] + ([] if q['include_high_risk'] else ['nohigh']))


def _trees_tag(bb, q: dict):
    """→ (etag, bbox_state, urev, hrev, frev).  Strong ETag from the per-KG NE file state
    (neo1_digest changes only when a KG is reprocessed / re-ingested) + the canonical query +
    code revision.  Index-only: computed BEFORE any scan so a matching If-None-Match is free."""
    import ne_trees
    kind = q['kind']
    st = ne_trees.bbox_state(*bb)
    state = '|'.join(st['digests']) + '\np=' + ','.join(st['pending']) + '\nn=' + ','.join(st['not_processed'])
    # user-reported taxa / added trees (tree_user.py): their newest revision in
    # these KGs joins the ETag — only when there is one, so untouched KGs keep
    # their day-long cache entries.
    urev = hrev = 0
    if kind == 'trees':
        try:
            import tree_user
            urev = tree_user.kgs_rev(st['kgs'])
            hrev = tree_user.kgs_rev(st['kgs'], human=True) if urev else 0   # machine-added trees (auto-rebin) keep the day
        except Exception:  # noqa: BLE001
            urev = hrev = 0
    if urev:
        state += f'\nu2={urev}'      # u2: machine-added trees are rows, not an `added` block (2026-11-27)
    if kind == 'trees' and st.get('linear'):
        state += '\nl=' + st['linear']       # linear-noise runs (ne_linear.py) of these KGs changed
    # reader flags (spurious / same-tree …) of these KGs: their state joins the ETag — again only where
    # there is one — so a flag, a retract or a moderation shows on the next revalidation, in every worker.
    frev = ''
    if q['realistic']:
        try:
            frev = ne_trees.flags_token(st['kgs'])
        except Exception:  # noqa: BLE001
            frev = ''
    if frev:
        state += '\nf=' + frev
    etag = '"t-' + hashlib.sha256((state + '\n' + _trees_canon(bb, q) + '\n' + TREES_REV).encode()).hexdigest()[:20] + '"'
    return etag, st, urev, hrev, frev


def _trees_tiles(bb):
    """The ≤ 4 grid tiles covering ``bb``, or None when bb is itself a grid tile / needs more."""
    T = TREES_TILE
    w, s, e, n = bb
    i0, i1 = math.floor(w / T + 1e-6), math.ceil(e / T - 1e-6)
    j0, j1 = math.floor(s / T + 1e-6), math.ceil(n / T - 1e-6)
    if i1 <= i0 or j1 <= j0 or (i1 - i0) * (j1 - j0) > 4:
        return None
    if (i1 - i0, j1 - j0) == (1, 1) and abs(w - i0 * T) < 1e-6 and abs(e - i1 * T) < 1e-6 \
            and abs(s - j0 * T) < 1e-6 and abs(n - j1 * T) < 1e-6:
        return None
    return [(round(i * T, 6), round(j * T, 6), round((i + 1) * T, 6), round((j + 1) * T, 6))
            for j in range(j0, j1) for i in range(i0, i1)]


def _trees_slice(bb, q: dict, st: dict, urev: int):
    """Answer a small ``format=columns`` box from the cached bodies (memory / disk) of the grid
    tiles that cover it — no chunk work, no gate.  None unless EVERY covering tile is warm, complete
    (not truncated) and free of row-indexed blocks.  Rows: w <= lon <= e on the served (1e-6°)
    coordinates, so an apex within 5e-7° (4 cm) of the box edge may differ from a fresh scan."""
    if q['fmt'] != 'columns' or _orjson is None or not st['ready']:
        return None
    f = q['fields']
    if 'lon' not in f or 'lat' not in f:
        return None
    tiles = _trees_tiles(bb)
    if not tiles or (len(tiles) > 1 and 'h_m' not in f):
        return None
    import ne_trees
    import numpy as np
    pq = dict(q, limit=ne_trees.MAX_LIMIT_COLUMNS)
    got = []
    for tb in tiles:
        tag, tst, _u, th, tf = _trees_tag(tb, pq)
        hit = _TREES_BODY.get(tag)
        gz = hit[1] if (hit is not None and time.time() - hit[0] < _TREES_BODY_TTL) else None
        if gz is None and tst['ready'] and not (th or tf):
            gz = _TREES_DISK.get(tag)
            if gz is not None:
                _TREES_BODY.put(tag, (time.time(), gz))
        if gz is None:
            return None
        got.append((tb, gz))
    w, s, e, n = bb
    cols = {k: [] for k in f}
    for tb, gz in got:
        d = _orjson.loads(gzip.decompress(gz))
        if d.get('truncated') or not d.get('ready') or list(d.get('fields') or ()) != list(f) \
                or any(d.get(k) for k in ('user', 'added', 'reported', 'merged')):
            return None
        c = d['columns']
        if not d.get('count'):
            continue
        lon = np.asarray(c['lon'], np.float64); lat = np.asarray(c['lat'], np.float64)
        # every tile body holds exactly the apices whose TRUE position is inside that tile, so tiles
        # never share a row; only the box's own edges are tested (on the served 1e-6° coordinates)
        m = (lon >= w) & (lon <= e) & (lat >= s) & (lat <= n)
        idx = np.flatnonzero(m).tolist()
        for k in f:
            ck = c[k]
            cols[k].extend([ck[i] for i in idx])
    cnt = len(cols['lon'])
    if len(got) > 1 and cnt:
        order = np.argsort(-np.asarray(cols['h_m'], np.float64), kind='stable').tolist()
        cols = {k: [v[i] for i in order] for k, v in cols.items()}
    lim = int(q['limit'])
    truncated = cnt > lim
    if truncated:
        cols = {k: v[:lim] for k, v in cols.items()}; cnt = lim
    kind = q['kind']
    meta = dict(docs.TREES_META if kind == 'trees' else docs.STRUCTURES_META, realistic=q['realistic'],
                min_height=q['min_h'], max_height=q['max_h'], limit=lim, max_limit=ne_trees.MAX_LIMIT_COLUMNS,
                chunks_scanned=0, ms=0, sliced_from=[list(tb) for tb, _g in got],
                columns_note=docs.TREES_COLUMNS_NOTE)
    body = {'bbox': list(bb), 'objects': kind, 'format': 'columns', 'fields': list(f), 'order': 'height_desc',
            'columns': cols, 'count': cnt, 'truncated': truncated, 'dropped_qa': None,
            **({'rev': urev} if urev else {}), 'kgs': st['kgs'], 'ready': True, 'meta': _meta(**meta)}
    return _orjson.dumps(body)



def _trees_hit(body_gz: bytes, hdrs: dict, gz_ok: bool, how: str):
    resp = Response(body_gz if gz_ok else gzip.decompress(body_gz), mimetype='application/json')
    for k, v in hdrs.items():
        resp.headers[k] = v
    if gz_ok:
        resp.headers['Content-Encoding'] = 'gzip'
        resp.headers.add('Vary', 'Accept-Encoding')
    resp.headers['X-Cache'] = how
    return resp


def _trees_cached(etag: str, hdrs: dict, gz_ok: bool, disk: bool):
    hit = _TREES_BODY.get(etag)
    if hit is not None and time.time() - hit[0] < _TREES_BODY_TTL:
        return _trees_hit(hit[1], hdrs, gz_ok, 'HIT')
    if disk:
        b = _TREES_DISK.get(etag)
        if b is not None:
            _TREES_BODY.put(etag, (time.time(), b))
            return _trees_hit(b, hdrs, gz_ok, 'HIT-DISK')
    return None


@app.route('/api/v1/trees/bbox')
def trees_bbox():
    """Tree apices (default) or structures (``objects=structures``) in a bbox,
    tallest first, straight from the NE cells corpus.  ``realistic=0`` turns
    the plausibility / flag filter off.  ``ready`` is honest: false while a KG
    of the bbox is still pending or the cells index is unusable."""
    bb, err = _bbox_or_err()
    if err:
        return err
    kind = (request.args.get('objects') or request.args.get('kind') or 'trees').strip().lower()
    if kind in ('structure', 'structures', 'buildings', 'nontree', 'non_tree'):
        kind = 'structures'
    if kind not in ('trees', 'structures'):
        return _err('objects must be trees | structures', 400)
    types = None
    if request.args.get('types'):
        types = {t.strip().lower() for t in request.args['types'].split(',') if t.strip()}
    realistic = _flag_arg('realistic', True)
    notes = _flag_arg('notes', True)
    off_file = _flag_arg('off_file', True)      # 0 = exactly the apex set of the cell figures (no off-file apices)
    hi_risk = _flag_arg('include_high_risk', True)     # 0 = without trees whose height is unreliable on cliffs
    import ne_trees
    fmt = (request.args.get('format') or 'json').strip().lower()
    if fmt not in ('json', 'geojson', 'columns'):
        return _err('format must be json | geojson | columns', 400)
    max_limit = ne_trees.MAX_LIMIT_COLUMNS if fmt == 'columns' else ne_trees.MAX_LIMIT
    try:
        min_h = float(request.args.get('min_height') or 0)
        max_h = request.args.get('max_height')
        max_h = float(max_h) if max_h not in (None, '') else None
        limit = int(request.args.get('limit') or (max_limit if fmt == 'columns' else ne_trees.DEFAULT_LIMIT))
    except ValueError:
        return _err('min_height / max_height / limit must be numbers', 400)
    if max_h is not None and max_h <= min_h:
        return _err('max_height must be greater than min_height (window is min_height <= h < max_height)', 400)
    if limit > max_limit:
        return _err(f'limit must be <= {max_limit} for format={fmt}', 400)
    fields = None
    if request.args.get('fields'):
        fields = tuple(f.strip() for f in request.args['fields'].split(',') if f.strip())
        bad = [f for f in fields if f not in ne_trees.COLUMN_FIELDS[kind]]
        if bad:
            return _err(f'unknown fields: {",".join(bad)}', 400, allowed=list(ne_trees.COLUMN_FIELDS[kind]))
    if fmt == 'columns' and fields is None:
        fields = tuple(ne_trees.DEFAULT_COLUMNS[kind])
    min_h = max(0.0, min_h)
    # Canonical query = the PARSED values in a fixed order (2026-12-07): '14.1250', '14.125' and
    # '14.125000', any parameter order, spelled-out defaults and unknown parameters (cache busters)
    # all share one ETag and one cache entry.
    q = {'kind': kind, 'fmt': fmt, 'fields': fields if fmt == 'columns' else None, 'min_h': min_h, 'max_h': max_h,
         'limit': limit, 'realistic': realistic, 'types': tuple(sorted(types)) if types else None,
         'notes': notes, 'off_file': off_file, 'include_high_risk': hi_risk}
    etag, st, urev, hrev, frev = _trees_tag(bb, q)
    cacheable = st['ready']
    # Ready → a day of freshness. Not ready (a KG of the bbox still pending) →
    # *no-cache*, not no-store: the browser keeps the body and revalidates with
    # If-None-Match on every use (304 is index-only here, and the ETag covers the
    # pending/not_processed lists so it flips the moment the KG lands).
    cc = f'public, max-age={TREES_USER_MAX_AGE if (hrev or frev) else TREES_MAX_AGE}' if cacheable else 'public, no-cache'
    lm = email.utils.formatdate(st['mtime'], usegmt=True) if st['mtime'] else None
    hdrs = {'ETag': etag, 'Cache-Control': cc}
    if lm:
        hdrs['Last-Modified'] = lm
    inm = request.headers.get('If-None-Match') or ''
    if etag in [x.strip() for x in inm.split(',')] or inm.strip() == '*':
        return Response(status=304, headers=hdrs)
    # Finished bodies (gzipped) of ready tiles, keyed by the ETag (= data state + query):
    # the next reader of the same tile band costs a dict lookup.  Short TTL = the flag caches'.
    gz_ok = 'gzip' in (request.headers.get('Accept-Encoding') or '')
    pretty = bool(request.args.get('pretty'))
    disk_ok = cacheable and not (hrev or frev)       # day-long Cache-Control only (see _TREES_DISK)
    if not pretty:
        r = _trees_cached(etag, hdrs, gz_ok, disk_ok)
        if r is not None:
            return r
        t0 = time.time()
        try:
            raw = _trees_slice(bb, q, st, urev)
        except Exception:  # noqa: BLE001
            log.exception('trees slice %s', bb); raw = None
        if raw is not None:
            gzd = gzip.compress(raw, 6 if len(raw) < 512 * 1024 else 1)
            if len(gzd) <= 2 * 2 ** 20:
                _TREES_BODY.put(etag, (time.time(), gzd))       # memory only: the tile on disk is the durable copy
            _TREES_SLICE['n'] += 1; _TREES_SLICE['ms'] += (time.time() - t0) * 1000
            return _trees_hit(gzd, hdrs, gz_ok, 'HIT-SLICE')
    # Cold: same tile asked N times at once → one computes (single flight), and at most
    # TREES_GATE.max_concurrent tiles compute per worker; the rest queue briefly or get
    # 503/429 + Retry-After in a millisecond.  On-box callers (CLI, tests) skip the gate.
    with _TREES_SF.key(etag) as first:
        if not first and not pretty:
            r = _trees_cached(etag, hdrs, gz_ok, disk_ok)
            if r is not None:
                return r
        if sg.is_local(request):
            return _trees_compute(bb, kind, fmt, fields, min_h, max_h, limit, realistic, types, notes, off_file,
                                  max_limit, urev, etag, hdrs, gz_ok, pretty, disk_ok, hi_risk)
        ck = sg.client_key(request)
        with TREES_GATE.slot(ck, sg.CLIENTS.is_friend(ck)):
            return _trees_compute(bb, kind, fmt, fields, min_h, max_h, limit, realistic, types, notes, off_file,
                                  max_limit, urev, etag, hdrs, gz_ok, pretty, disk_ok, hi_risk)


def _trees_compute(bb, kind, fmt, fields, min_h, max_h, limit, realistic, types, notes, off_file,
                   max_limit, urev, etag, hdrs, gz_ok, pretty, disk_ok, hi_risk=True):
    import ne_trees
    try:
        if fmt == 'columns':
            t = ne_trees.columns_bbox(*bb, kind, fields=fields, min_height=min_h, max_height=max_h, limit=limit,
                                      realistic=realistic, types=types, notes=notes, off_file=off_file,
                                      include_high_risk=hi_risk)
        else:
            t = lq.trees_bbox(*bb, min_height=min_h, max_height=max_h, limit=limit,
                              realistic=realistic, kind=kind, types=types, notes=notes, off_file=off_file,
                              include_high_risk=hi_risk)
    except ValueError as e:
        return _err(str(e), 400)
    except Exception as e:  # noqa: BLE001
        log.exception('trees_bbox %s', bb)
        return _err(str(e), 500)
    key = 'trees' if kind == 'trees' else 'structures'
    ready = bool(t['ready'])
    n_out = t['n'] if fmt == 'columns' else len(t['trees'])
    extra = {}
    if not n_out:
        sti = ne_trees.status()
        if not sti['ok']:
            ready = False
            extra['error'] = sti.get('error') or 'cells index unusable'
            extra['retry_after_s'] = 600
    if t['pending_kgs']:
        extra['pending_kgs'] = t['pending_kgs']; extra['retry_after_s'] = 300
    if t['not_processed']:
        extra['not_processed'] = t['not_processed']
    if not t['kgs'] and not t['pending_kgs'] and not t['not_processed']:
        extra['note'] = 'bbox intersects no Austrian KG'
    if extra.get('error'):
        hdrs['Cache-Control'] = 'no-store'     # transient index trouble only
    elif not ready:
        hdrs['Cache-Control'] = 'public, no-cache'
    meta = dict(docs.TREES_META if kind == 'trees' else docs.STRUCTURES_META, realistic=realistic,
                min_height=t['min_height'], max_height=t['max_height'], limit=t['limit'],
                max_limit=max_limit, chunks_scanned=t['chunks_scanned'], ms=t['ms'])
    if not hi_risk:
        meta['left_out_high_risk'] = t['left_out_high_risk']
    if fmt == 'columns':
        meta['columns_note'] = docs.TREES_COLUMNS_NOTE
        body = {'bbox': list(bb), 'objects': kind, 'format': 'columns', 'fields': t['fields'], 'order': t['order'],
                'columns': t['columns'], 'count': n_out, 'truncated': t['truncated'], 'dropped_qa': t['dropped_qa'],
                **({'rev': urev} if urev else {}),
                **{k: t[k] for k in ('user', 'added', 'reported', 'merged') if t.get(k)},
                'kgs': t['kgs'], 'ready': ready, **extra, 'meta': _meta(**meta)}
    elif fmt == 'geojson':
        body = {'type': 'FeatureCollection',
                'features': [{'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': [x['lon'], x['lat']]},
                              'properties': {k: v for k, v in x.items() if k not in ('lon', 'lat')}}
                             for x in t['trees']],
                **{k: t[k] for k in ('added', 'reported', 'merged') if t.get(k)},
                'meta': _meta(count=n_out, truncated=t['truncated'], dropped_qa=t['dropped_qa'],
                              kgs=t['kgs'], ready=ready, **extra, **meta)}
    else:
        body = {'bbox': list(bb), 'objects': kind, key: t['trees'], 'count': n_out,
                **({'rev': urev} if urev else {}),
                **{k: t[k] for k in ('added', 'reported', 'merged') if t.get(k)},
                'truncated': t['truncated'], 'dropped_qa': t['dropped_qa'], 'kgs': t['kgs'],
                'ready': ready, **extra, 'meta': _meta(**meta)}
    raw = None
    if not pretty and _orjson is not None:
        try:
            raw = _orjson.dumps(body)           # ~8x faster than json on 100k-row column bodies
        except Exception:  # noqa: BLE001
            raw = None
    if raw is None:
        raw = json.dumps(body, separators=(',', ':'), ensure_ascii=False, indent=1 if pretty else None).encode()
    gzd = None
    if len(raw) >= 1024 and (gz_ok or (ready and not extra.get('error'))) and not pretty:
        gzd = gzip.compress(raw, 6 if len(raw) < 512 * 1024 else 1)
        if ready and not extra.get('error') and len(gzd) <= 2 * 2 ** 20:
            _TREES_BODY.put(etag, (time.time(), gzd))
            if disk_ok and hdrs.get('Cache-Control', '').startswith('public, max-age'):
                _TREES_DISK.put(etag, gzd)
    resp = Response(gzd if (gzd is not None and gz_ok) else raw, mimetype='application/json')
    for k, v in hdrs.items():
        resp.headers[k] = v
    if gzd is not None and gz_ok:
        resp.headers['Content-Encoding'] = 'gzip'
        resp.headers.add('Vary', 'Accept-Encoding')
    return resp


@app.route('/api/v1/trees/stats')
def trees_stats():
    """National tree statistics (realistic apices h >= 3 m, height bands, by elevation / state) from the
    national cells rollup (/cells/national) — a summary of that table, no store of its own, a few KB.
    Per KG: ``vegetation.tree_apices`` on /api/v1/kg/<code>; any other area: the cells bins."""
    import tree_stats
    try:
        st = tree_stats.national(_flag_arg('include_high_risk', False))
    except Exception as e:  # noqa: BLE001
        return _err(str(e), 500)
    if st is None:
        return _err('national aggregate not built yet', 404, retry_after_s=3600)
    etag = 'W/"ts-' + hashlib.md5(json.dumps(st, sort_keys=True).encode()).hexdigest()[:20] + '"'
    st['meta'] = _meta()
    return _json(st, max_age=3600, etag=etag)


@app.route('/api/v1/trees/slope-risk')
def trees_slope_risk():
    """Rule + measured exceptions of the tree height risk, for consumers of bins / blocks / cell rows."""
    import tree_slope
    d = tree_slope.consumer()
    etag = 'W/"sr-' + hashlib.md5(json.dumps(d, sort_keys=True).encode()).hexdigest()[:20] + '"'
    d['meta'] = _meta()
    return _json(d, max_age=3600, etag=etag)


# === SECTION: tree stands (national res-10 index, tree_stands.py) ===

def _stands_area(src) -> dict:
    """Area spec from query args / a JSON object: h3 (comma list or array), bbox, kg, state, geometry."""
    a = {}
    h = src.get('h3')
    if h:
        a['h3'] = [x.strip() for x in h.split(',') if x.strip()] if isinstance(h, str) else list(h)
    b = src.get('bbox')
    if b:
        try:
            bb = [float(x) for x in (b.split(',') if isinstance(b, str) else b)]
        except (TypeError, ValueError):
            bb = []
        if len(bb) != 4 or bb[0] >= bb[2] or bb[1] >= bb[3]:
            raise ValueError('bbox=west,south,east,north')
        a['bbox'] = bb
    for k in ('kg', 'state', 'geometry'):
        if src.get(k) not in (None, ''):
            a[k] = src[k]
    return a


def _stands_args():
    """Merged GET args + optional POST JSON body (body wins)."""
    src = dict(request.args.items())
    if request.method == 'POST':
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ValueError('POST body must be a JSON object')
        src.update(body)
    return src


def _num(src, k, cast=float):
    v = src.get(k)
    return None if v in (None, '') else cast(v)


def _truthy(v) -> bool:
    return str(v).strip().lower() in ('1', 'true', 'yes', 'on')


def _stands_reply(fn):
    import tree_stands as ts
    try:
        src = _stands_args()
        out = fn(ts, src)
    except (ts.BadQuery, ValueError, TypeError) as e:
        return _err(str(e), 400, docs='/api/v1/docs/llm.txt')
    if out is None:
        return _err('tree stand index not built yet', 503, retry_after_s=3600)
    out = dict(out, meta=_meta())
    # ETag = store generation + request (the body carries duration_ms): revalidation is free until a rebuild
    tag = 'W/"st-%s-%s"' % (out.get('gen'), hashlib.md5(request.full_path.encode()).hexdigest()[:12])
    r = _json(out, max_age=3600, etag=tag) if request.method == 'GET' else _json(out)
    r.headers['X-Stands-Gen'] = out.get('gen') or ''
    return r


@app.route('/api/v1/trees/stands', methods=['GET', 'POST'])
def trees_stands():
    """Ranked tree stands (H3 res-10 hexagons, ~1.5 ha): densest / tallest for a height window, anywhere
    in Austria or inside an area (h3 cells, bbox, kg, state, POSTed polygon)."""
    return _stands_reply(lambda ts, s: ts.stands(
        min_height=_num(s, 'min_height') or 3, max_height=_num(s, 'max_height'), area=_stands_area(s),
        elev_min=_num(s, 'elev_min'), elev_max=_num(s, 'elev_max'), sort=str(s.get('sort') or 'density'),
        limit=_num(s, 'limit', int) or ts.DEFAULT_LIMIT, separation_m=_num(s, 'separation_m'),
        min_trees=_num(s, 'min_trees', int), bands=_truthy(s.get('bands', '')), geometry=_truthy(s.get('boundary', '')),
        include_high_risk=_truthy(s.get('include_high_risk', ''))))


@app.route('/api/v1/trees/summary', methods=['GET', 'POST'])
def trees_summary():
    """Height-band tree summary for one area (GET) or up to 500 areas in one call (POST {areas: [...]}):
    H3 cell sets of any resolution, polygons (Natura 2000 sites, municipalities), bbox, kg, state."""
    def run(ts, s):
        areas = s.get('areas')
        if areas is None:
            a = _stands_area(s)
            areas = [a] if a else None
        elif not isinstance(areas, list) or len(areas) > 500:
            raise ValueError('areas must be a list of at most 500 area objects')
        else:
            areas = [dict(a, **_stands_area(a)) if isinstance(a, dict) else a for a in areas]
        return ts.summary(areas, top=_num(s, 'top', int) or 0, min_height=_num(s, 'min_height') or 3,
                          sort=str(s.get('sort') or 'density'), include_high_risk=_truthy(s.get('include_high_risk', '')))
    return _stands_reply(run)


def _trees_hexes_national():
    """All of Austria in one NEX1 body (res 9): the file the national build wrote, served as is."""
    import tree_stands as ts
    if request.method != 'GET' or any(request.args.get(k) for k in ('h3', 'bbox', 'kg', 'state', 'min_height', 'max_height')):
        return _err('format=bin is the national table: GET, res=9, no area / height filter '
                    '(filter client-side on the bands; areas → JSON form)', 400, docs='/api/v1/docs/llm.txt')
    try:
        res = int(request.args.get('res') or 9)
    except ValueError:
        res = 0
    if res not in ts.HEX_RESES:
        return _err(f'format=bin: res must be one of {list(ts.HEX_RESES)}', 400)
    m = ts.read_meta()
    if not m or str(res) not in (m.get('hex') or {}):
        return _err('national tree hexagon table not built yet', 503, retry_after_s=3600)
    etag = ts.hex_etag(m, res)
    hx = {'ETag': etag, 'Cache-Control': 'public, max-age=3600', 'X-Stands-Gen': m.get('gen') or '',
          'Access-Control-Expose-Headers': 'ETag, X-Stands-Gen', 'Vary': 'Accept-Encoding'}
    inm = request.headers.get('If-None-Match') or ''
    if etag in [x.strip() for x in inm.split(',')] or inm.strip() == '*':
        return Response(status=304, headers=hx)
    got = ts.hex_blob(res)
    if got is None:
        return _err('national tree hexagon table not built yet', 503, retry_after_s=3600)
    body = got[0]
    if 'gzip' in (request.headers.get('Accept-Encoding') or ''):
        hx['Content-Encoding'] = 'gzip'
    else:
        import gzip as _gz
        body = _gz.decompress(body)
    hx['Content-Disposition'] = f'inline; filename="tree-hexes-r{res}.nex"'
    return Response(body, mimetype='application/octet-stream', headers=hx)


@app.route('/api/v1/trees/hexes', methods=['GET', 'POST'])
def trees_hexes():
    """Tree columns per H3 hexagon (res 5..10, coarser = roll-up) for an area — the map / join form."""
    if (request.args.get('format') or '').lower() == 'bin':
        return _trees_hexes_national()
    return _stands_reply(lambda ts, s: ts.hexes(
        _stands_area(s), res=_num(s, 'res', int) or ts.RES, min_height=_num(s, 'min_height') or 3,
        max_height=_num(s, 'max_height'), bands=_truthy(s.get('bands', '')),
        include_high_risk=_truthy(s.get('include_high_risk', ''))))


def _bin_reply(etag: str, gen: str, body_gz, name: str):
    """gzip'd NEX1 with ETag / 304; ``body_gz`` = callable, only run when the client has no current copy."""
    hx = {'ETag': etag, 'Cache-Control': 'public, max-age=3600', 'X-Mosaic-Gen': gen,
          'Access-Control-Expose-Headers': 'ETag, X-Mosaic-Gen', 'Vary': 'Accept-Encoding'}
    inm = request.headers.get('If-None-Match') or ''
    if request.method == 'GET' and (etag in [x.strip() for x in inm.split(',')] or inm.strip() == '*'):
        return Response(status=304, headers=hx)
    body = body_gz()
    if 'gzip' in (request.headers.get('Accept-Encoding') or ''):
        hx['Content-Encoding'] = 'gzip'
    else:
        import gzip as _gz
        body = _gz.decompress(body)
    hx['Content-Disposition'] = f'inline; filename="{name}"'
    return Response(body, mimetype='application/octet-stream', headers=hx)


@app.route('/api/v1/trees/mosaic', methods=['GET', 'POST'])
def trees_mosaic():
    """Height mosaic + stand height (height_mosaic.py): res 11 for an area, res 8..10 for an area or all of Austria."""
    import gzip as _gz
    import height_mosaic as hm
    import tree_stands as ts
    try:
        src = _stands_args(); area = _stands_area(src); res = _num(src, 'res', int) or hm.RES
        t = hm.table()
        if t is None:
            return _err('height mosaic not built yet', 503, retry_after_s=3600)
        m = t['meta']; gen = m['gen']; rep = hashlib.md5((request.full_path + (json.dumps(src, sort_keys=True) if request.method == 'POST' else '')).encode()).hexdigest()[:12]
        if str(src.get('format') or '').lower() == 'bin':
            if not area:
                if res not in hm.HEX_RESES:
                    raise ValueError('all of Austria: res=8|9|10&format=bin; res 11 needs an area')
                return _bin_reply(hm.etag(m, f'r{res}'), gen, (hm._dir() / f'hex{res}.nex.gz').read_bytes, f'height-mosaic-r{res}.nex')
            return _bin_reply(hm.etag(m, rep), gen, lambda: _gz.compress(hm.query(area, res, True), 6), f'height-mosaic-area-r{res}.nex')
        tag = 'W/' + hm.etag(m, rep)
        if request.method == 'GET' and tag in [x.strip() for x in (request.headers.get('If-None-Match') or '').split(',')]:
            return Response(status=304, headers={'ETag': tag, 'Cache-Control': 'public, max-age=3600', 'X-Mosaic-Gen': gen})
        out = dict(hm.query(area, res), meta=_meta())
    except (ts.BadQuery, ValueError, TypeError) as e:
        return _err(str(e), 400, docs='/api/v1/docs/llm.txt')
    r = _json(out, max_age=3600, etag=tag) if request.method == 'GET' else _json(out)
    r.headers['X-Mosaic-Gen'] = gen
    return r


@app.route('/api/v1/landmarks/bbox')
def landmarks_bbox():
    bb, err = _bbox_or_err()
    if err:
        return err
    try:
        t = lq.landmarks_bbox(*bb)
    except Exception as e:  # noqa: BLE001
        return _err(str(e), 500)
    return _json({'bbox': list(bb), 'landmarks': t['landmarks'], 'count': len(t['landmarks']),
                  'kgs': t['kgs'], 'ready': bool(t['kgs']),
                  'meta': _meta(note='tall man-made verticals from the per-KG top-N-by-type table; '
                                     'QA flags (high/critical) and implausible heights removed',
                                types={k: {'min_h': a, 'max_h': b} for k, (a, b) in lq.LANDMARK_TYPES.items()})})


@app.route('/api/v1/buildings/bbox')
def buildings_bbox():
    bb, err = _bbox_or_err()
    if err:
        return err
    try:
        b = lq.buildings_bbox(*bb, limit=int(request.args.get('limit', 3000)))
    except Exception as e:  # noqa: BLE001
        return _err(str(e), 500)
    return _json({'bbox': list(bb), 'buildings': b['buildings'], 'count': len(b['buildings']),
                  'truncated': b['truncated'], 'kgs': b['kgs'], 'ready': bool(b['kgs']),
                  'meta': _meta(note='LiDAR nDSM heights at the centroid of each built-up object we '
                                     'segmented. No ids, outlines or areas — join to your own '
                                     'building outlines by point-in-polygon (centroids agree to ~0.2 m).')})


@app.route('/api/v1/kgs')
@app.route('/llm/kgs')
@app.route('/llm/manifest.json')
def kgs():
    """KG coverage: which Katastralgemeinden are processed (bbox or whole
    country, paginated). Codes/names only — a register."""
    try:
        bb = lq.parse_bbox(request.args) if any(k in request.args for k in ('bbox', 'west', 'lon')) else None
    except ValueError as e:
        return _err(str(e))
    processed_only = request.args.get('processed_only', '1') not in ('0', 'false', 'no')
    codes = request.args.get('codes')
    st = lq.status()
    fields = {f.strip() for f in (request.args.get('fields') or '').split(',') if f.strip()}
    if fields == {'codes'}:
        # Universe check for downstream consumers: codes only, enough to
        # recompute universe_hash. Hash is the ETag so If-None-Match → 304.
        try:
            cl = lq.kg_codes(processed_only=processed_only)
        except Exception as e:  # noqa: BLE001
            return _err(str(e), 500)
        return _json({'codes': cl, 'count': len(cl), 'kgs_total': st['kgs_total'],
                      'universe_hash': st['universe_hash'],
                      'universe_hash_recipe': st['universe_hash_recipe'],
                      'meta': _meta()}, max_age=3600,
                     etag=f'"{st["universe_hash"]}"' if not processed_only else None)
    if fields == {'codes', 'als'}:
        # Bulk ALS flight-year block (one GET instead of 6 500):
        # per KG {kg_code, als:{newest, oldest, dominant, dominant_share,
        # precision, reflown_share}}; als=null where no cells product /
        # backfill pending.  Served straight from the als_kg cache.
        # Strong ETag + Last-Modified from the als_kg cache fingerprint
        # (row count / newest computed_at / content hash) x universe_hash,
        # so a daily If-None-Match costs a COUNT() instead of 944 KB.
        try:
            import als_years
            fp = als_years.bulk_fingerprint()
        except Exception:  # noqa: BLE001
            fp = None
        etag = None
        last_mod = None
        if fp:
            etag = f'"{hashlib.md5((fp[0] + "|" + str(st["universe_hash"]) + "|" + str(int(processed_only))).encode()).hexdigest()[:24]}"'
            last_mod = fp[1]
            if request.headers.get('If-None-Match') == etag:
                return Response(status=304, headers=_als_hdrs(etag, last_mod))
        try:
            cl = lq.kg_codes(processed_only=processed_only)
            blocks = als_years.bulk_slim(cl)
        except Exception as e:  # noqa: BLE001
            return _err(str(e), 500)
        rows = [{'kg_code': c, 'als': blocks.get(c)} for c in cl]
        resp = _json({'kgs': rows, 'count': len(rows), 'als_count': len(blocks),
                      'kgs_total': st['kgs_total'], 'universe_hash': st['universe_hash'],
                      'cells_generation': st.get('cells_generation'),
                      'meta': _meta(note='slim als block, no histograms; full block with years/'
                                         'coverage/newest_hist/oldest_hist at /api/v1/kg/<code>. '
                                         'dominant = flight year covering the largest cell share '
                                         '(dominant_share); newest = max year present, may be a sliver '
                                         '(share in coverage at /api/v1/kg/<code>).')},
                     max_age=1800, etag=etag)
        if etag:
            resp.headers.update(_als_hdrs(etag, last_mod))
        return resp
    try:
        if codes:
            want = [c.strip() for c in codes.split(',') if c.strip()][:200]
            rows = [r_ for c in want if (r_ := lq.kg_row(c))]
            total = len(rows)
        elif bb:
            rows = lq.kgs_in_bbox(*bb, processed_only=processed_only); total = len(rows)
        else:
            limit = max(1, min(int(request.args.get('limit', 1000)), 5000))
            offset = max(0, int(request.args.get('offset', 0)))
            rows, total = lq.kgs_list(processed_only=processed_only, limit=limit, offset=offset)
    except Exception as e:  # noqa: BLE001
        return _err(str(e), 500)
    out = [lq.kg_public(r_) for r_ in rows]
    for d in out:
        d['url'] = f'/api/v1/kg/{d["kg_code"]}'
    return _json({'kgs': out, 'total': total, 'count': len(out),
                  'offset': int(request.args.get('offset', 0)) if not (codes or bb) else 0,
                  'kgs_processed': st['kgs_processed'], 'kgs_total': st['kgs_total'],
                  'kgs_ne_served': st.get('kgs_ne_served'),
                  'universe_hash': st['universe_hash'],
                  'universe_hash_recipe': st['universe_hash_recipe'],
                  'manifest_generation': st.get('manifest_generation'),
                  'cells_generation': st.get('cells_generation'),
                  'meta': _meta()}, max_age=300)


@app.route('/api/v1/kg/<code>')
@app.route('/llm/kg/<code>')
@app.route('/llm/kg/<code>.json')
def kg(code):
    code = code.strip()
    if not (code.isdigit() and len(code) == 5):
        return _err('kg code must be 5 digits', 400)
    try:
        d = lq.kg_summary(code)
    except Exception as e:  # noqa: BLE001
        return _err(str(e), 500)
    if d is None:
        return _err(f'unknown KG {code}', 404)
    d['meta'] = _meta()
    if not d.get('ready'):
        d['retry_after_s'] = 3600
        return _json(d, 202, max_age=0)
    d['links'] = {
        'landscape': f'/api/v1/landscape?bbox={",".join(str(x) for x in d["bbox"])}',
        'trees': f'/api/v1/trees/bbox?bbox={",".join(str(x) for x in d["bbox"])}&min_height=20',
        'heightfield': f'/api/v1/heightfield?bbox={",".join(str(x) for x in d["bbox"])}&cell=50',
        'cells': f'/api/v1/kg/{code}/cells',
    }
    if _cells is not None:
        try:
            d['cells'] = _cells.kg_cells_block(code)
        except Exception as e:  # noqa: BLE001
            d['cells'] = {'ready': False, 'error': str(e)}
        try:
            d['als'] = _cells.kg_als_block(code)     # real ALS flight years (als_years.py)
        except Exception as e:  # noqa: BLE001
            d['als'] = {'error': str(e)}
    return _json(d, max_age=600)


def _als_hdrs(etag, last_mod):
    h = {'ETag': etag, 'Cache-Control': 'public, max-age=1800'}
    if last_mod:
        h['Last-Modified'] = time.strftime('%a, %d %b %Y %H:%M:%S GMT', time.gmtime(last_mod))
    return h


def _meta(**extra):
    m = {'service': 'srtm-lidar-at', 'license': 'CC-BY-4.0', 'license_url': LICENSE_URL,
         'attribution': ATTRIBUTION, 'docs': '/api/v1/docs/llm.txt'}
    t0 = getattr(g, 't0', None)
    if t0:
        m['duration_ms'] = int((time.time() - t0) * 1000)
    m.update(extra)
    return m


@app.errorhandler(404)
def _404(_e):
    # unmatched /api/v1/* may be one of the analysis endpoints the public
    # /segmentation UI relays to app.py (explicit allow-list, public_segmentation.ROUTES)
    if _seg is not None and (request.path or '').startswith(_seg.RELAY_PREFIXES):
        try:
            r = _seg.relay()
        except sg.Overloaded as e:
            return _overloaded(e)
        if r is not None:
            return r
    return _not_found()


@app.errorhandler(405)
def _405(_e):
    return _err('method not allowed', 405)


if __name__ == '__main__':
    app.run(host=config.PUBLIC_BIND, port=config.PUBLIC_PORT, threaded=True)

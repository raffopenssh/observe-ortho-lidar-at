"""Austrian LIDAR & Orthophoto Analysis API.

Endpoints:
  1. POST /api/v1/elevation        — Enrich features with DSM/DTM elevation
  2. POST /api/v1/terrain          — Terrain characterisation (slope, ruggedness, …)
  3. POST /api/v1/changes          — Temporal change detection between ALS dates
  6. POST /api/v1/changes/trees    — Per-tree growth / felling analysis
  6b. POST /api/v1/trees           — Single-date per-tree inventory (forestry)
  7. POST /api/v1/changes/summary  — Multi-epoch change summary
  8. GET  /api/v1/info             — Datasets, object types, event types
  9. GET  /api/v1/docs/llm.txt     — Machine-readable API reference
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import io
import kg_universe as _kg_universe
import json
import logging
import os
import contextlib
import pickle
import sys
import re
import tempfile
import threading
import time
import math as _math
import traceback
import uuid
from dataclasses import asdict
from pathlib import Path

import numpy as np
import rasterio
from rasterio.transform import from_origin
from flask import Flask, request, jsonify, send_file, send_from_directory, Response, redirect, g
from shapely.geometry import mapping, shape, Point, LineString as SLineString

import tile_index as ti
import raster_io
import terrain_analysis as ta
import object_segmentation as seg  # watershed-based segmentation
import hansen  # Hansen Global Forest Change calibration
import temporal_analysis as tca
import geo_parse
from zenodo_fetch import FetchInProgress
import search_index as si
import config as _config
import public_segmentation as _ps   # ROUTES allow-list shared with the public tier


import feedback_db
import quality_flags

# === SECTION: background-thread guard ===
# app.py is imported as a *library* by side processes (ne-viewfill.timer via
# ``ne_ingest._coverage_complete`` → ``_kg_coverage_complete``, CLI tools).
# Without this guard every such import also started the peer-sync fanout,
# search-index init, ingest loops, director bootstrap … in that process
# (2026-11-04: the hourly viewfill walk pushed cache manifests to 50 peers
# from a nice-15 side job).  ``SRTM_APP_LIB_ONLY=1`` keeps the module pure.
_APP_LIB_ONLY = os.environ.get('SRTM_APP_LIB_ONLY') == '1'


def _start_bg(target, name=None):
    """Start a daemon thread unless this process only wants app.py as a library."""
    if _APP_LIB_ONLY:
        return None
    t = threading.Thread(target=target, daemon=True, name=name)
    t.start()
    return t

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(name)s %(levelname)s %(message)s')
log = logging.getLogger(__name__)

app = Flask(__name__, static_folder='static', static_url_path='')
# Body-size cap (geometry uploads, peer status pushes, manifest PUTs).
app.config['MAX_CONTENT_LENGTH'] = _config.env_int('SRTM_APP_MAX_BODY_MB', 256) * 1024 * 1024
import llm_api as _llm_api  # read-only sibling-service contract (prewarm, trees/bbox)
app.register_blueprint(_llm_api.bp)
import hillshade_tiles as _hs_tiles  # /tiles/hillshade|slope/z/x/y.png from grid25
app.register_blueprint(_hs_tiles.bp)
import hillshade_1m as _h1m  # /tiles/hillshade-1m/z/x/y.avif, prebuilt (docs/hillshade-1m.md)
app.register_blueprint(_h1m.bp)
import terrain_tiles as _ttiles  # /tiles/height, /tiles/slope-1m, /tiles/traces-1m, prebuilt (docs/terrain-tiles.md)
app.register_blueprint(_ttiles.bp)

# Per-endpoint byte accounting (inbound Flask + outbound requests) —
# feeds /api/v1/net_stats. Installed first so every hook/call is metered.
try:
    import net_meter as _net_meter
    _net_meter.install_requests_meter()
    _net_meter.install_flask_meter(app)
except Exception:  # pragma: no cover — never block startup on telemetry
    _net_meter = None
try:
    import http_pool as _http_pool
    _http_pool.install()   # keep-alive pool for module-level requests.*
except Exception:
    pass


@app.before_request
def _inflate_gzip_request_body():
    """Transparently decompress ``Content-Encoding: gzip`` request bodies.

    Cluster-internal PUT/POST bodies (cache manifest, director snapshot,
    kg_strikes, queue …) are JSON that shrinks 5-10× under gzip, and the
    primary's metered egress is dominated by exactly these pushes. The
    inflated bytes replace ``wsgi.input`` and the encoding header is
    dropped so every handler (including ones that already special-case
    gzip, e.g. /director/peer_status) sees a plain body.
    """
    try:
        if (request.headers.get('Content-Encoding') or '').lower() != 'gzip':
            return None
        if request.method not in ('POST', 'PUT', 'PATCH'):
            return None
        raw = request.get_data(cache=False)
        if not raw:
            return None
        data = gzip.decompress(raw)
        env = request.environ
        # net_meter reads this so metered inbound bytes stay the *wire*
        # size (the inflated CONTENT_LENGTH below over-counted gzipped
        # peer pushes ~4x, e.g. peer_status 63 vs 16 MB/h, Oct 2026).
        env['srtm.wire_content_length'] = len(raw)
        env['wsgi.input'] = io.BytesIO(data)
        env['CONTENT_LENGTH'] = str(len(data))
        env.pop('HTTP_CONTENT_ENCODING', None)
        # Werkzeug caches the parsed stream/length on first access;
        # reset so get_json()/get_data() re-read the inflated bytes.
        for attr in ('_cached_data', 'stream', '_stream'):
            try:
                request.__dict__.pop(attr, None)
            except Exception:
                pass
        request.headers.environ.pop('HTTP_CONTENT_ENCODING', None)
    except Exception as e:
        log.debug('gzip request inflate failed: %s', e)
    return None


@app.route('/api/v1/net_stats')
def net_stats():
    """Per-endpoint bandwidth attribution for this VM (all gunicorn
    workers merged). ``?fmt=txt`` for a plain-text table, ``?top=N``.
    Operator-only (loopback / X-Operator-Token)."""
    if _net_meter is None:
        return jsonify({'error': 'net_meter unavailable'}), 503
    top = min(200, max(5, int(request.args.get('top', 40) or 40)))
    if request.args.get('fmt') == 'txt':
        return Response(_net_meter.snapshot_text(top), mimetype='text/plain')
    return jsonify(_net_meter.snapshot(top))

# === Operator gate ===
# ONE rule for every state-mutating route (processing / director / admin /
# credentials / zenodo lock / index rebuild / classifier training and any
# POST, PUT, PATCH or DELETE that is not part of the public analysis
# allow-list): allowed from loopback (127.0.0.1 / ::1 without
# X-Forwarded-For) or with ``X-Operator-Token == config.operator_token()``
# when that is configured; otherwise 403.  The public tier
# (``public_api.py``) never relays these paths and always sets
# X-Forwarded-For, so a relayed request can never pass as loopback.  Peers
# in multi-VM mode authenticate with the same header
# (``peer_director._admin_headers``).

_OPERATOR_PREFIXES = (
    '/api/v1/admin/',
    '/api/v1/director/',
    '/api/v1/processing/',
    '/api/v1/credentials',
    '/api/v1/zenodo/lock',
    '/api/v1/manifest/',
    '/api/v1/bev_probe',
    '/api/v1/net_stats',
    '/api/v1/index/rebuild',
    '/api/v1/flags/rebuild',
    '/api/v1/feedback/resolve',
)

# Read-only inspection GETs under the operator prefixes that the dashboard
# and the public tier (/api/v1/director/status, /process.txt) may read.
_OPERATOR_GET_OPEN = (
    '/api/v1/director/status',
    '/api/v1/director/log/history',
    '/api/v1/director/peers/status',
    '/api/v1/director/barren_cells',
    '/api/v1/director/throttle',
    '/api/v1/director/config',
    '/api/v1/director/v2/priority',
    '/api/v1/director/proxy/',
    '/api/v1/director/sweep',
    '/api/v1/director/vct_reported',
    '/api/v1/director/identity',
    '/api/v1/processing/status',
    '/api/v1/processing/throttle',
    '/api/v1/processing/peers',
    '/api/v1/processing/product',
    '/api/v1/processing/kg_strikes',
    '/api/v1/processing/cache_manifest',
    '/api/v1/processing/completed_recent',
    '/api/v1/processing/queue',
    '/api/v1/processing/partial_kgs',
    '/api/v1/processing/log',
    '/api/v1/processing/tiles',
    '/api/v1/processing/manifest',
    '/api/v1/processing/kg_outlines',
    '/api/v1/processing/kg_search',
    '/api/v1/processing/cache_misses',
    '/api/v1/processing/sweep_spec',
    '/api/v1/credentials',
)


def _is_operator_path(path: str, method: str) -> bool:
    if method in ('GET', 'HEAD', 'OPTIONS'):
        if any(path.startswith(p) for p in _OPERATOR_GET_OPEN):
            return False
        return any(path.startswith(p) for p in _OPERATOR_PREFIXES)
    # Every other method mutates: only the public analysis allow-list is open.
    if _public_request() and _ps.route_kind(method, path) is not None:
        return False
    return True


def _operator_token_ok() -> bool:
    tok = _config.operator_token()
    sent = request.headers.get('X-Operator-Token') or ''
    return bool(tok) and hmac.compare_digest(sent, tok)


@app.before_request
def _enforce_operator_gate():
    path = request.path or ''
    if request.method == 'OPTIONS':
        return None
    if not _is_operator_path(path, request.method):
        return None
    if _public_request():
        return jsonify({'error': 'not_found'}), 404      # defence in depth: never via the relay
    if _request_is_loopback() or _operator_token_ok():
        return None
    return jsonify({'error': 'forbidden',
                    'hint': 'operator routes are loopback-only or need X-Operator-Token'}), 403


def _request_is_loopback() -> bool:
    """True for requests originating on this host.

    Behind a reverse proxy (or the public tier's relay) remote_addr is
    127.0.0.1 for forwarded traffic too, so X-Forwarded-For must be absent
    for the loopback bypass to apply.
    """
    try:
        if request.remote_addr not in ('127.0.0.1', '::1'):
            return False
        if request.headers.get('X-Forwarded-For'):
            return False
        # Hardening (private peers, 2026-12-25): anything the exe.dev edge
        # delivered -- public proxy or an integration -- carries one of
        # these; never treat it as local even if X-Forwarded-For were
        # missing.  Deliberately NOT keyed on X-Forwarded-Host: the public
        # relay sets that on its own loopback hop (public_segmentation) and
        # _public_request() relies on that hop counting as loopback.
        if request.headers.get('X-Exedev-Source-Vm') \
                or request.headers.get('X-ExeDev-UserID'):
            return False
        return True
    except Exception:
        return False


def _invalidate_zip_indices(entries: dict) -> int:
    """Drop the on-disk ``ZipIndex`` cache for exactly the ``.zip`` entries
    in *entries* (``{name: manifest_entry}``) — keyed like ``ZipIndex`` by
    md5(url)[:12].  2026-10-27: both manifest merge paths wiped the WHOLE
    index dir whenever any non-tile entry changed, and ``chkpt_*``
    registry rows change every few minutes → 48 central directories
    re-fetched from Zenodo per sync (15-50 s each when Zenodo is slow,
    stalling the director tick and ``/process.txt``)."""
    import hashlib as _hl
    zip_idx_dir = Path('data/austria_processor/zenodo_zip_index')
    n = 0
    for zn, e in (entries or {}).items():
        if not str(zn).endswith('.zip') or not isinstance(e, dict):
            continue
        url = e.get('url') or ''
        if not url:
            continue
        f = zip_idx_dir / f"{_hl.md5(url.encode()).hexdigest()[:12]}.json"
        try:
            if f.exists():
                f.unlink()
                n += 1
        except OSError:
            pass
    return n


# === SECTION: public-tier relay (``/segmentation`` on srv_public) ===
#
# ``public_api.py`` forwards a whitelisted set of analysis endpoints
# (segment / overlays / exports / shares / parse-geometry) from the tokenless
# public UI at ``/segmentation``.  Those requests arrive from the public tier
# on loopback *with* ``X-Srtm-Public: 1`` and the client's address in
# X-Forwarded-For (so the loopback operator bypass never applies).
# Everything below treats them as untrusted: no model-context layers,
# ``source=auto`` (the frozen v2.x products first, live BEV only as fallback),
# a smaller area cap, a separate share namespace, and every operator path
# answers 404.
PUBLIC_HDR = 'X-Srtm-Public'
PUBLIC_MAX_AREA_SQM = int(_config.PUBLIC_MAX_AREA_KM2 * 1e6)


def _public_request() -> bool:
    """True when this request was relayed by the public tier (header set by
    ``public_segmentation.relay`` — clients cannot inject it through the relay,
    and claiming it directly only *removes* rights)."""
    try:
        v = getattr(g, '_public_tier', None)
        if v is None:
            v = request.headers.get(PUBLIC_HDR) == '1'
            g._public_tier = v
        return v
    except RuntimeError:          # outside a request context (async workers)
        return False


# Cross-worker cap on *public* heavy work.  The relay's own gate is per
# srv_public worker (2 × 2) and srv's ``_TASK_SEMAPHORE`` is per srv worker, so
# a burst could still run 4–8 product / live builds at once on srv — on
# 2026-10-19 that pushed the cgroup over MemoryHigh (3.8 G), stalled the
# director for 3 min and got srv restarted by the watchdog.  ``flock`` slot
# files are shared by every gunicorn worker: sync heavy relays take one for the
# request (503 after a short wait), async public workers hold one for the build.
PUBLIC_MAX_HEAVY = max(1, int(os.environ.get('PUBLIC_MAX_HEAVY', '2')))
_PUBLIC_SLOT_DIR = _config.RUNTIME_DIR / 'public_slots'
_PUBLIC_HEAVY_RE = re.compile(
    r'^/api/v1/(segment|elevation|terrain|segment/overlay|(dtm|lidar|ortho|cir|hansen)/overlay'
    r'|export/(geopackage|kml|mbtiles)|share/[A-Za-z0-9_\-]+/download\.gpkg)$'
    r'|^/api/v[23]/(changes/)?trees(/by-polygons)?$')
# Keyed public clients (operator-assigned reporter key, checked by the relay —
# ``public_segmentation.keyed_holder``): the forestry tree service.  Same
# untrusted treatment as every public relay, but the owner's area cap.
PUBLIC_KEYED_HDR = 'X-Srtm-Keyed'
PUBLIC_KEYED_MAX_AREA_SQM = int(float(os.environ.get('PUBLIC_KEYED_MAX_AREA_KM2', '25')) * 1e6)


def _public_keyed() -> str:
    try:
        return (request.headers.get(PUBLIC_KEYED_HDR) or '') if _public_request() else ''
    except RuntimeError:
        return ''


class _PublicSlot:
    """One of ``PUBLIC_MAX_HEAVY`` flock'ed slot files (closing the fd releases it)."""

    def __init__(self):
        self.fd = None

    def acquire(self, timeout: float = 0.0) -> bool:
        import fcntl
        _PUBLIC_SLOT_DIR.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout
        while True:
            for i in range(PUBLIC_MAX_HEAVY):
                fd = os.open(_PUBLIC_SLOT_DIR / f'slot{i}', os.O_RDWR | os.O_CREAT, 0o644)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.fd = fd
                    return True
                except OSError:
                    os.close(fd)
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)

    def release(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


@contextlib.contextmanager
def _public_slot_ctx(params: dict, timeout: float = 300.0):
    """Async workers: hold a public slot for the whole build when the task
    came through the public tier (``params['_public']``); no-op otherwise."""
    if not params.get('_public'):
        yield
        return
    slot = _PublicSlot()
    if not slot.acquire(timeout):
        raise RuntimeError('Server busy — timed out waiting for a public analysis slot. Try again later.')
    try:
        yield
    finally:
        slot.release()


@app.before_request
def _public_heavy_gate():
    if request.method not in ('POST', 'GET') or not _PUBLIC_HEAVY_RE.match(request.path or ''):
        return None
    if request.method == 'GET' and not request.path.endswith('/download.gpkg'):
        return None
    if not _public_request():
        return None
    slot = _PublicSlot()
    if not slot.acquire(timeout=3.0):
        resp = jsonify({'error': 'Server busy — too many public analyses running. Try again in a moment.'})
        resp.status_code = 503
        resp.headers['Retry-After'] = '5'
        return resp
    g._public_slot = slot
    return None


@app.teardown_request
def _public_heavy_release(_exc=None):
    slot = getattr(g, '_public_slot', None)
    if slot is not None:
        slot.release()
        g._public_slot = None


def _public_params(params: dict) -> dict:
    """Pin the public-tier constraints into a params dict (also consumed by
    the async workers, which run outside the request context)."""
    params['_public'] = True
    if str(params.get('source', '')).lower() not in ('auto', 'product', 'bev'):
        params['source'] = 'auto'
    return params


# KG codes reach file paths (``data/austria_processor/json/<kg>.json`` etc.).
# Accept only ``NNNNN`` or a split block ``NNNNN-<suffix>``; anything else is
# rejected before a view can build a path from it.
_KG_CODE_RE = re.compile(r'^[0-9]{5}(-[a-z]+[0-9]*)?$')
_KG_QUERY_RE = re.compile(r'^[A-Za-z0-9_-]{0,40}$')   # ``?kg=`` may be a partial filter


@app.before_request
def _validate_kg_codes():
    try:
        for k, v in (request.view_args or {}).items():
            if k in ('kg', 'kg_code', 'code') and not _KG_CODE_RE.match(str(v)):
                return jsonify({'error': 'invalid KG code (expected NNNNN or NNNNN-block)'}), 400
        q = request.args.get('kg')
        if q and not _KG_QUERY_RE.match(q):
            return jsonify({'error': 'invalid kg parameter'}), 400
    except Exception:  # noqa: BLE001
        return None
    return None


@app.before_request
def _cors_preflight():
    # Browser cross-origin preflight for the public read endpoints.
    # Answered before the operator gate.
    if request.method == 'OPTIONS' and _llm_api.cors_path(request.path or ''):
        return _llm_api.add_cors(Response(status=204))
    return None


@app.after_request
def _cors_public(resp):
    try:
        if _llm_api.cors_path(request.path or ''):
            _llm_api.add_cors(resp)
            # Small (<1 KiB) bodies skip _compress_and_etag; the sibling
            # contract wants an ETag on every CORS answer.
            if (request.method == 'GET' and resp.status_code in (200, 404)
                    and 'ETag' not in resp.headers and not resp.direct_passthrough
                    and not resp.is_streamed):
                resp.headers['ETag'] = 'W/"' + hashlib.md5(resp.get_data()).hexdigest()[:20] + '"'
    except Exception:
        pass
    return resp


import safe_load as _safe_load
_safe_load.install()          # whitelist unpickler for np.load(allow_pickle=True) (safe_load.py)


def _peer_of_request() -> str:
    # last hop = appended by the exe.dev proxy; earlier hops are client-supplied
    xff = (request.headers.get('X-Forwarded-For') or '').split(',')[-1].strip()
    return xff or request.remote_addr or '?'


# === SECTION: response compression + conditional GET ===
# process.html polls a handful of JSON endpoints every 5-15 s; before this
# hook they went out uncompressed (director/status alone was 1.6 MB/15 s,
# proxy/status 1.6 MB/5 s → hundreds of MB/h per open tab). We gzip any
# text/JSON body ≥ 1 KiB when the client accepts it, and answer
# If-None-Match with 304 so unchanged polls cost ~0 bytes. Static files
# are handled by Flask's send_file (already conditional); streamed /
# passthrough responses are left alone.
_GZIP_MIN_BYTES = 1024
_GZIP_TYPES = ('application/json', 'text/plain', 'text/html', 'text/csv',
               'application/javascript', 'text/css', 'application/geo+json')


@app.after_request
def _compress_and_etag(resp):
    try:
        if request.method != 'GET' or resp.status_code != 200:
            return resp
        if resp.direct_passthrough or resp.is_streamed:
            return resp
        ct = (resp.content_type or '').split(';')[0].strip().lower()
        if ct not in _GZIP_TYPES:
            return resp
        if resp.headers.get('Content-Encoding'):
            return resp
        body = resp.get_data()
        if not body or len(body) < _GZIP_MIN_BYTES:
            return resp
        # Weak ETag over the *uncompressed* body — same value whether or
        # not the client negotiated gzip.
        etag = 'W/"' + hashlib.md5(body).hexdigest()[:20] + '"'
        inm = request.headers.get('If-None-Match', '')
        if inm and etag in [t.strip() for t in inm.split(',')]:
            resp.status_code = 304
            resp.set_data(b'')
            resp.headers['ETag'] = etag
            resp.headers.pop('Content-Length', None)
            return resp
        resp.headers['ETag'] = etag
        resp.headers.add('Vary', 'Accept-Encoding')
        # Explicit revalidate-always so browsers send If-None-Match on
        # every dashboard poll (304 = ~0 bytes when nothing changed).
        resp.headers.setdefault('Cache-Control', 'no-cache')
        ae = request.headers.get('Accept-Encoding', '')
        if 'gzip' in ae.lower():
            gz = gzip.compress(body, compresslevel=5)
            if len(gz) < len(body):
                resp.set_data(gz)
                resp.headers['Content-Encoding'] = 'gzip'
                resp.headers['Content-Length'] = str(len(gz))
        return resp
    except Exception:
        return resp


_NE_STAGE_TS: dict[str, float] = {}
_NE_STAGE_LAST = [0.0]
_NE_STAGE_FLEET_INTERVAL_S = 600     # ≤1 peer / 10 min: binary is ~9 MB of metered primary egress
_NE_STAGE_PEER_INTERVAL_S = 6 * 3600


def _maybe_stage_ne_tooling(peer_id: str, nt) -> None:
    """Director-side pre-staging of the bevdirect tooling: a peer on new code
    reports ``status.ne_tooling`` (full pushes); if binary/package are
    missing we POST its ``/api/v1/admin/ne_tooling`` so the switch to
    ``ne_source=bevdirect`` is instant later.  Paced for the primary's
    bandwidth budget (one peer per 10 min fleet-wide, 6 h per peer)."""
    try:
        if not isinstance(nt, dict) or (nt.get('binary') and nt.get('package')):
            return
        if nt.get('tag') and nt.get('tag') != __import__('ne_h3').BEVDIRECT_TAG:
            return   # peer still on an older pin; wait for the rollout
        now = time.time()
        if now - _NE_STAGE_LAST[0] < _NE_STAGE_FLEET_INTERVAL_S:
            return
        if now - _NE_STAGE_TS.get(peer_id, 0) < _NE_STAGE_PEER_INTERVAL_S:
            return
        url = None
        for p in pd.load_peers_config().get('peers', []):
            if p.get('id') == peer_id and p.get('url'):
                url = p['url'].rstrip('/')
                break
        if not url:
            return
        _NE_STAGE_LAST[0] = now
        _NE_STAGE_TS[peer_id] = now

        def _go():
            try:
                import requests
                r = requests.post(url + '/api/v1/admin/ne_tooling', headers=pd._admin_headers(),
                                  timeout=(3, 10))
                log.info('ne_tooling: staging on %s -> HTTP %s %s', peer_id, r.status_code,
                         (r.json() if r.ok else r.text[:80]))
            except Exception as e:
                log.debug('ne_tooling staging on %s failed: %s', peer_id, e)
        threading.Thread(target=_go, daemon=True, name=f'ne-stage-{peer_id}').start()
    except Exception as e:
        log.debug('_maybe_stage_ne_tooling %s: %s', peer_id, e)


_GIT_PUSH_TS: dict = {}


_PRIVATE_PUSH_TS: dict = {}


# === SECTION: Copernicus credentials API ===

@app.route('/api/v1/credentials', methods=['GET'])
def credentials_list():
    """List Copernicus credentials known to this peer (no secrets).

    GET is allowed without admin token to support read-only dashboards;
    the response never includes client_secret.
    """
    try:
        import copernicus as _cop
        return jsonify({'credentials': _cop.list_credentials()})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# Header set on inter-peer credential fan-out so the receiving peer
# does NOT itself re-fan out (would create a O(N²) storm).
_CRED_FANOUT_HEADER = 'X-Cred-Fanout'


def _fanout_credentials(op: str, cid: str, csec: str | None = None,
                         label: str = '', notes: str = '',
                         timeout: float = 8.0) -> dict:
    """Push a credential add/delete to every peer in parallel.

    Only meaningful when this VM is the director; the caller checks.
    Each peer call sets ``X-Cred-Fanout: 1`` so the recipient skips
    its own fan-out (no second-order broadcast). Bounded thread pool
    so 59 peers don't burn 59 connections at once.

    Returns ``{ok: int, failed: [{url, error}], skipped: int}``.
    """
    peer_urls = _get_peer_urls() or []
    if not peer_urls:
        return {'ok': 0, 'failed': [], 'skipped': 0, 'targets': 0}
    headers = {_CRED_FANOUT_HEADER: '1', **pd._admin_headers()}
    body = {'client_id': cid}
    if op == 'add':
        body.update({'client_secret': csec, 'label': label,
                      'notes': notes, 'validate': False})

    import requests as _req
    def _push(url: str) -> tuple[str, dict | None, str | None]:
        u = url.rstrip('/')
        try:
            if op == 'add':
                r = _req.post(u + '/api/v1/credentials',
                                    json=body, headers=headers,
                                    timeout=timeout)
            else:
                r = _req.delete(
                    u + '/api/v1/credentials/' + cid,
                    headers=headers, timeout=timeout)
            if 200 <= r.status_code < 300:
                return (u, r.json() if r.content else {}, None)
            return (u, None, f'HTTP {r.status_code}: '
                    f'{(r.text or "")[:200]}')
        except Exception as e:
            return (u, None, str(e)[:200])

    from concurrent.futures import ThreadPoolExecutor, as_completed
    ok = 0
    failed: list[dict] = []
    # 59-peer fleet → cap parallelism at 20 to avoid socket storms
    # while still finishing in <2 ticks (8s timeout × ⌈3 batches⌉).
    max_workers = min(20, len(peer_urls))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_push, u) for u in peer_urls]
        for fut in as_completed(futs):
            try:
                url, _resp, err = fut.result()
            except Exception as e:
                url, err = '?', str(e)[:200]
            if err:
                failed.append({'url': url, 'error': err})
            else:
                ok += 1
    return {'ok': ok, 'failed': failed, 'skipped': 0,
            'targets': len(peer_urls)}


def _is_cred_fanout_request() -> bool:
    """True when this request is a director→peer credential push."""
    return bool(request.headers.get(_CRED_FANOUT_HEADER))


def _is_director_local() -> bool:
    return _config.is_director()


@app.route('/api/v1/credentials', methods=['POST'])
def credentials_add():
    """Add a Copernicus credential pair, validate, and persist.

    Body JSON: {"client_id":"sh-...","client_secret":"...",
                "label":"optional","notes":"optional",
                "validate": true|false}

    When called on the director (and not from another peer's
    fan-out), the new credential is pushed to every peer in
    ``peer_urls.txt`` so the whole fleet shares the same store.
    Peers store the cred locally without re-validating (the
    director already did) and without re-fanning out.
    """
    data = request.get_json(silent=True) or {}
    cid = (data.get('client_id') or '').strip()
    csec = (data.get('client_secret') or '').strip()
    if not cid or not csec:
        return jsonify({'error': 'client_id and client_secret required'}), 400
    fanout = _is_cred_fanout_request()
    import copernicus as _cop
    # Peers receiving a fan-out must NOT validate — the director did,
    # and 59 simultaneous OIDC probes would just hammer Copernicus.
    do_validate = bool(data.get('validate', True)) and not fanout
    res = _cop.add_credential(
        cid, csec,
        label=(data.get('label') or '').strip(),
        notes=(data.get('notes') or '').strip(),
        validate=do_validate,
    )
    if not res.get('ok'):
        return jsonify(res), 400
    if not fanout and _is_director_local():
        try:
            res['fanout'] = _fanout_credentials(
                'add', cid, csec=csec,
                label=(data.get('label') or '').strip(),
                notes=(data.get('notes') or '').strip())
        except Exception as e:
            res['fanout'] = {'error': str(e)[:200]}
        try:
            director_event('cred added: '
                           + (data.get('label') or cid[:12]) + '…'
                           + ' (validated=' + ('y' if do_validate else 'n')
                           + ')')
        except Exception:
            pass
    return jsonify(res)


@app.route('/api/v1/credentials/<client_id>', methods=['DELETE'])
def credentials_remove(client_id):
    import copernicus as _cop
    res = _cop.remove_credential(client_id)
    if not res.get('ok'):
        return jsonify(res), 404
    if not _is_cred_fanout_request() and _is_director_local():
        try:
            res['fanout'] = _fanout_credentials('delete', client_id)
        except Exception as e:
            res['fanout'] = {'error': str(e)[:200]}
        try:
            director_event('cred removed: ' + client_id[:12] + '…')
        except Exception:
            pass
    return jsonify(res)


@app.route('/api/v1/credentials/validate', methods=['POST'])
def credentials_validate():
    """Probe one credential pair without storing. Body: client_id, client_secret.
    Or POST with no body to revalidate all known credentials."""
    data = request.get_json(silent=True) or {}
    import copernicus as _cop
    if data.get('client_id') and data.get('client_secret'):
        return jsonify(_cop.validate_credential(
            data['client_id'], data['client_secret']))
    # No body — revalidate all
    return jsonify({'results': _cop.revalidate_all_credentials()})


# Initialize search index + watch for new KG JSON files




_config.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
_INDEX_WATCH_LOCK_PATH = str(_config.RUNTIME_DIR / 'index_watch.lock')


def _init_search_index():
    import fcntl as _fcntl, os as _os
    # Demoted peers (not primary/director) skip the index build. Instead
    # of exiting permanently, WAIT for a possible promotion: as of Jul 2026
    # the shadow is non-keep-role, so every director takeover happens on a
    # peer that booted demoted. If this thread exited, the promoted
    # director would have no index (and no watcher) until its next srv
    # restart — peer_director's cache-only backfill processed=1 guard
    # would silently degrade. Poll cheaply until keep-role flips.
    _waited = False
    while True:
        # Phase A: wait until we're keep-role.
        try:
            if not _is_keep_role_data():
                if not _waited:
                    log.info('🔍 Search index idle on demoted peer (not '
                             'primary/director); will build if promoted')
                    _waited = True
                time.sleep(300)
                continue
        except Exception:
            break
        # Phase B: defer initial build on freshly-promoted non-primary
        # peers until the cluster has settled (ROLE_INDEX_BUILD_DELAY_S)
        # so the build's memory + CPU spike doesn't pile onto
        # director-takeover load. If we get demoted mid-deferral (likely:
        # auto-handback often lands within the 30-min window), fall back
        # to phase A instead of exiting — a later re-promotion must still
        # find a live thread.
        try:
            if not _is_keep_role_data():
                log.info('🔍 Search index: demoted while waiting; back to idle')
                _waited = False
                continue
            deferred, remaining = _index_build_deferred()
            if not deferred:
                break
            log.info('🔍 Search index: deferring build for %ds (cluster settling)',
                     remaining)
        except Exception:
            break
        time.sleep(30)
    try:
        idx = si.get_index()
        feedback_db.ensure_schema()
        json_dir = Path('data/austria_processor/json')

        # Acquire single-worker lock for the watcher loop. The other gunicorn
        # worker exits this function early so we don't double-build.
        lock_fd = _os.open(_INDEX_WATCH_LOCK_PATH,
                           _os.O_CREAT | _os.O_RDWR, 0o644)
        try:
            _fcntl.flock(lock_fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except BlockingIOError:
            log.info('🔍 Search index watcher already running in another worker; skipping')
            try: _os.close(lock_fd)
            except Exception: pass
            return

        # Initial build (only the lock-holder does this)
        idx.build()

        # Initial quality_flags sweep — incremental via mtime watermark.
        # Without this guard a srv restart re-scans every JSON
        # (~8000 files at boot), which floods the journal and burns
        # CPU/memory for no benefit when nothing has changed since last
        # boot. The watermark file lives next to search_index.db so it
        # follows the same role-data lifecycle.
        qf_mark_path = Path('data/quality_flags_sweep_at.txt')
        try:
            qf_last = float(qf_mark_path.read_text().strip())
        except Exception:
            qf_last = 0.0
        try:
            scanned = 0
            high_water = qf_last
            for jp in json_dir.glob('*.json'):
                try:
                    mt = jp.stat().st_mtime
                except OSError:
                    continue
                if mt > high_water:
                    high_water = mt
                if mt <= qf_last:
                    continue
                try:
                    quality_flags.scan_json(jp)
                    scanned += 1
                except Exception as e:
                    log.warning('quality_flags initial scan %s: %s', jp.name, e)
            try:
                qf_mark_path.write_text(str(high_water))
            except Exception:
                pass
            if scanned:
                log.info('quality_flags initial sweep: scanned %d new/changed KG JSON(s)',
                         scanned)
            else:
                log.info('quality_flags initial sweep: no new JSONs since %.0f — skipped',
                         qf_last)
        except Exception as e:
            log.warning('quality_flags initial sweep: %s', e)

        # Watch for new/updated JSON files every 60s. Use mtime tracking so
        # that re-uploaded JSONs (e.g. after backfill) get re-enriched.
        def _snapshot():
            if not json_dir.exists():
                return {}
            out = {}
            for f in json_dir.glob('*.json'):
                try: out[f.stem] = f.stat().st_mtime
                except OSError: pass
            return out

        known = _snapshot()
        _mf_path = Path('data/austria_processor/zenodo_manifest.json')
        _mf_seen = None
        while True:
            time.sleep(60)
            # Manifest changed (peer upload / v2.x re-upgrade / requeue
            # tombstone) → re-derive product_version + upload timestamps
            # for every processed parent. ~0.1 s for 2.5k rows; keeps the
            # index (the progress source of truth) v2.1/v2.2-aware even
            # when no local JSON changes.
            try:
                _mt = _mf_path.stat().st_mtime if _mf_path.exists() else None
                if _mt and _mt != _mf_seen:
                    _md = json.loads(_mf_path.read_text())
                    idx.sync_manifest_links(_md.get('entries', _md))
                    _mf_seen = _mt
            except Exception as e:
                log.debug('manifest link sync: %s', e)
            try:
                current = _snapshot()
                changed = [code for code, mt in current.items()
                           if known.get(code) != mt]
                if not changed:
                    continue
                preview = changed[:10] + (['...'] if len(changed) > 10 else [])
                log.info('🔍 %d new/updated KG JSON(s): %s',
                         len(changed), preview)
                # Incremental update -- no full rebuild
                manifest = {}
                mp = Path('data/austria_processor/zenodo_manifest.json')
                if mp.exists():
                    try:
                        md = json.loads(mp.read_text())
                        manifest = md.get('entries', md)
                    except Exception:
                        pass
                for code in changed:
                    jp = json_dir / f'{code}.json'
                    try:
                        idx.update_kg(code, json_path=str(jp), manifest=manifest)
                    except Exception as e:
                        log.warning('index update %s: %s', code, e)
                    try: quality_flags.scan_json(jp)
                    except Exception as e: log.warning('quality_flags scan %s: %s', code, e)
                known = current
            except Exception as e:
                log.warning('Search index watch: %s', e)
    except Exception as e:
        log.warning('Search index init failed: %s', e)
_start_bg(_init_search_index)


def _get_peer_urls():
    """Peer base URLs for multi-VM mode (``config.peers()``); ``[]`` single-VM."""
    return list(_config.peers())


# Manifest keys deleted intentionally — don't re-merge from peers
# Dict of key -> ISO timestamp when tombstoned. Entries newer than tombstone are allowed.
_MANIFEST_TOMBSTONES: dict = {}
_tombstone_path = Path('data/austria_processor/manifest_tombstones.json')
if _tombstone_path.exists():
    try:
        raw = json.loads(_tombstone_path.read_text())
        if isinstance(raw, list):
            # Migrate old format (list of keys) → dict with current timestamp
            from datetime import datetime as _dt_tomb
            _MANIFEST_TOMBSTONES = {k: _dt_tomb.utcnow().isoformat() for k in raw}
            _tombstone_path.write_text(json.dumps(_MANIFEST_TOMBSTONES, indent=2))
        elif isinstance(raw, dict):
            _MANIFEST_TOMBSTONES = raw
    except Exception: pass

_TOMBSTONE_LOCK = threading.Lock()

# --- Tombstone DROP journal (negative tombstones) ---------------------
# Dropping a tombstone is only durable if the drop itself is recorded.
# Three independent resurrection paths otherwise undo it within seconds:
#   1. the *other* gunicorn worker's in-memory ``_MANIFEST_TOMBSTONES``
#      re-persists the key via ``_persist_tombstones_merged``;
#   2. the local peer-sync thread re-merges it from any peer that still
#      holds it (``/processing/peers`` -> ``tombstones``);
#   3. peers run the same sync against each other, so one dirty peer
#      re-poisons the whole fleet -- including a primary swept clean.
# That is exactly what happened to the 117 Soelden/80110 product
# tombstones (Aug 2026): ``/admin/drop_tombstones`` reported success on
# every peer, yet 114 keys were back on all 7 peers minutes later, and
# the peers' processors then dropped those blocks from ``completed_codes``
# and started re-running ~40 already-finished blocks (~9 h each) whose
# products were still perfectly intact on Zenodo.
#
# The journal records ``{key: dropped_at_iso}``. A tombstone is honoured
# only when its own timestamp is STRICTLY NEWER than the recorded drop,
# so a genuine later force-requeue (ts = now) still works while any stale
# copy of a dropped tombstone is filtered out -- no matter which worker,
# peer, or sync direction it arrives from. Entries are TTL-pruned after
# ``_TOMBSTONE_DROP_TTL_S``.
_tombstone_drop_path = Path(
    'data/austria_processor/manifest_tombstone_drops.json')
_TOMBSTONE_DROP_TTL_S = 30 * 86400


def _load_tombstone_drops() -> dict:
    """Read the drop journal from disk (TTL-pruned, never raises)."""
    try:
        if not _tombstone_drop_path.exists():
            return {}
        d = json.loads(_tombstone_drop_path.read_text())
    except Exception:
        return {}
    if not isinstance(d, dict):
        return {}
    # Local import: the module-level ``from datetime import ...`` lives
    # further down the file, but every caller here runs post-import.
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    cutoff = (_dt.now(_tz.utc)
              - _td(seconds=_TOMBSTONE_DROP_TTL_S)).isoformat()
    return {k: str(v) for k, v in d.items()
            if isinstance(v, str) and str(v) >= cutoff}


def _write_tombstone_drops(j: dict) -> None:
    try:
        _tombstone_drop_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = _tombstone_drop_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(j, indent=2, sort_keys=True))
        tmp.replace(_tombstone_drop_path)
    except Exception:
        pass


def _record_tombstone_drops(keys, ts: str | None = None) -> dict:
    """Merge ``keys`` into the drop journal (newest drop wins)."""
    from datetime import datetime as _dt, timezone as _tz
    ts = ts or _dt.now(_tz.utc).isoformat()
    j = _load_tombstone_drops()
    for k in keys:
        if str(ts) > str(j.get(k, '')):
            j[k] = str(ts)
    _write_tombstone_drops(j)
    return j


def _filter_dropped(d: dict, drops: dict | None = None) -> dict:
    """Return ``d`` minus every tombstone superseded by a recorded drop."""
    drops = _load_tombstone_drops() if drops is None else drops
    if not drops or not d:
        return d
    return {k: v for k, v in d.items()
            if not (k in drops and not str(v) > str(drops[k]))}


def _merge_tombstone_drops(incoming: dict) -> int:
    """Union a peer's drop journal into ours and evict any live tombstone
    the (possibly newer) drop now supersedes.

    This is what makes a sweep converge fleet-wide: the node the operator
    swept propagates the *drops*, so peers stop re-broadcasting the
    tombstones -- instead of the sweep having to out-race them forever.
    Returns the number of live tombstones evicted.
    """
    if not isinstance(incoming, dict) or not incoming:
        return 0
    with _TOMBSTONE_LOCK:
        merged = _load_tombstone_drops()
        changed = False
        for k, v in incoming.items():
            if isinstance(v, str) and str(v) > str(merged.get(k, '')):
                merged[k] = str(v)
                changed = True
        if changed:
            _write_tombstone_drops(merged)
        evicted = [k for k, dts in merged.items()
                   if k in _MANIFEST_TOMBSTONES
                   and not str(_MANIFEST_TOMBSTONES[k]) > str(dts)]
    if evicted:
        # Outside the lock: _drop_tombstone_keys takes it (non-reentrant).
        _drop_tombstone_keys(evicted, record=False)
        log.info('Tombstone drops merged from peer: evicted %d live '
                 'tombstone(s) (journal now %d)', len(evicted), len(merged))
    return len(evicted)


def _persist_tombstones_merged() -> None:
    """Persist ``_MANIFEST_TOMBSTONES`` to disk, MERGING with whatever is
    already on disk first.

    gunicorn runs 2 workers, each with its own in-memory
    ``_MANIFEST_TOMBSTONES`` and its own peer-sync thread. A naive
    ``write_text(json.dumps(_MANIFEST_TOMBSTONES))`` from worker A blindly
    overwrites tombstones that worker B just wrote — exactly what wiped
    the 57-KG ortho-requeue tombstones moments after the operator POST
    (the other worker's sync thread rewrote the file from stale memory).
    Merge-on-write (newest ISO ts wins per key) makes the file a
    cross-worker union instead of a last-writer-wins race.
    """
    with _TOMBSTONE_LOCK:
        disk: dict = {}
        try:
            if _tombstone_path.exists():
                d = json.loads(_tombstone_path.read_text())
                if isinstance(d, dict):
                    disk = d
        except Exception:
            disk = {}
        for k, v in disk.items():
            cur = _MANIFEST_TOMBSTONES.get(k, '')
            if str(v) > str(cur):
                _MANIFEST_TOMBSTONES[k] = v
        # Honour the drop journal on every persist: the sibling worker (or
        # a peer sync that ran before the journal was merged) may still
        # hold keys the operator dropped. Filtering here is what makes a
        # drop survive a restart instead of being resurrected on the
        # first write after it.
        _dropped = _filter_dropped(dict(_MANIFEST_TOMBSTONES))
        if len(_dropped) != len(_MANIFEST_TOMBSTONES):
            _MANIFEST_TOMBSTONES.clear()
            _MANIFEST_TOMBSTONES.update(_dropped)
        try:
            tmp = _tombstone_path.with_suffix('.tmp')
            tmp.write_text(json.dumps(_MANIFEST_TOMBSTONES, indent=2))
            tmp.replace(_tombstone_path)
        except Exception:
            pass


def _drop_tombstone_keys(keys, record: bool = True) -> int:
    """Hard-delete tombstone keys from BOTH the in-memory dict and disk.

    ``_persist_tombstones_merged`` unions disk back in (newest-wins), so a
    plain ``pop`` from memory is silently resurrected on the next persist.
    This helper removes the keys under the lock from the on-disk file too,
    so a satisfied ``_requeue`` tombstone actually disappears fleet-wide.
    Returns the number of keys removed.
    """
    keys = set(keys)
    if not keys:
        return 0
    removed = 0
    with _TOMBSTONE_LOCK:
        if record:
            # Durable negative tombstone: without this the key comes back
            # from the sibling gunicorn worker or from any peer that still
            # holds it (see the DROP journal comment above).
            _record_tombstone_drops(keys)
        for k in keys:
            if _MANIFEST_TOMBSTONES.pop(k, None) is not None:
                removed += 1
        disk = {}
        try:
            if _tombstone_path.exists():
                d = json.loads(_tombstone_path.read_text())
                if isinstance(d, dict):
                    disk = d
        except Exception:
            disk = {}
        for k in keys:
            disk.pop(k, None)
        try:
            tmp = _tombstone_path.with_suffix('.tmp')
            tmp.write_text(json.dumps(disk, indent=2))
            tmp.replace(_tombstone_path)
        except Exception:
            pass
    return removed


def _mf_lock():
    """Cross-process lock every writer of ``zenodo_manifest.json`` holds
    across its read -> modify -> replace (``zenodo_client.manifest_write_lock``:
    re-entrant per thread, fail-open after a bounded wait)."""
    from zenodo_client import manifest_write_lock
    return manifest_write_lock('data/austria_processor/zenodo_manifest.json')


def _manifest_entry_newer(cur, entry) -> bool:
    """Timestamp-aware manifest merge rule shared by ``/manifest/push`` and
    the two peer-sync merges: *entry* replaces *cur* when strictly newer, OR
    when the stamps are equal and *entry* carries a ``status`` that *cur*
    lacks.  The 2.4 writers save the record once from ``upload_stream``
    (no status) and again a moment later with ``status=cf``
    (``_mark_context_free``) under the SAME ``uploaded_at``; a peer-sync
    GET landing in that window pinned the flag-less copy on the primary
    for good (41 ``legacy: suspect`` files on clean v2.4 uploads,
    2026-10-30)."""
    if not isinstance(entry, dict):
        return False
    new_ts = entry.get('uploaded_at') or ''
    if not isinstance(cur, dict):
        return bool(new_ts)
    cur_ts = cur.get('uploaded_at') or ''
    if not new_ts:
        return False
    if new_ts > cur_ts:
        return True
    return (new_ts == cur_ts and bool(entry.get('status'))
            and not cur.get('status'))


def _reload_tombstones_from_disk() -> None:
    """Union on-disk tombstones into the in-memory ``_MANIFEST_TOMBSTONES``.

    gunicorn runs 2 workers, each with its own in-memory tombstone dict.
    A DELETE / requeue served by worker A writes a tombstone to disk, but
    worker B's in-memory dict never learns about it — so worker B's manifest
    re-merge gates (``api_manifest_push`` peer fast-path, ``api_manifest_
    reconcile``, and the periodic peer-sync loop) would happily re-import a
    peer's still-present orphan entry, undoing the operator's deletion within
    a minute. Re-reading disk (union, newest ISO ts wins) at the top of every
    re-merge gate makes the gate cross-worker-correct without any shared
    memory. Cheap (~few KB JSON) and union-only, so it can never drop a
    tombstone this worker added but hasn't persisted.
    """
    with _TOMBSTONE_LOCK:
        try:
            if not _tombstone_path.exists():
                return
            d = json.loads(_tombstone_path.read_text())
        except Exception:
            return
        if not isinstance(d, dict):
            return
        # Union-only, but never re-admit a key the drop journal supersedes.
        for k, v in _filter_dropped(d).items():
            if str(v) > str(_MANIFEST_TOMBSTONES.get(k, '')):
                _MANIFEST_TOMBSTONES[k] = v


# Peer-sync bandwidth discipline (Sep 2026). The 5-min cycle used to pull
# every peer's *full* manifest (~0.9 MB gz × 30 peers) and PUT the full
# cache manifest (~0.5 MB × 30) — from BOTH gunicorn workers — which was
# ~60 % of the primary's metered egress. Now: single-flight (fcntl), the
# manifest pull is incremental (``since=`` = newest uploaded_at seen from
# that peer minus an overlap margin; a full reconcile every
# PEER_SYNC_FULL_INTERVAL_S), the cache-manifest GET is conditional
# (ETag → 304) and the PUT only goes out when our manifest changed since
# the last successful push to that peer, gzipped.
PEER_SYNC_INTERVAL_S = 300
PEER_SYNC_FULL_INTERVAL_S = 6 * 3600
PEER_SYNC_SINCE_MARGIN_S = 3600
_PEER_SYNC_DL_FAIL: dict = {}  # kg code -> ts of last failed JSON download
_PEER_SYNC_STATE: dict = {}   # peer_url -> {'max_ts': str, 'full_ts': float,
                              #              'cm_etag': str, 'cm_pushed_hash': str}
# Persisted across srv restarts so a rollout / restart doesn't cost a
# full 0.9 MB manifest pull + full cache-manifest push per peer
# (~30 MB per restart at 30 peers). Ignored when older than
# PEER_SYNC_STATE_MAX_AGE_S (long downtime → do a full reconcile).
_PEER_SYNC_STATE_PATH = Path('data/austria_processor/peer_sync_state.json')
PEER_SYNC_STATE_MAX_AGE_S = 2 * 3600


def _peer_sync_state_load() -> None:
    try:
        d = json.loads(_PEER_SYNC_STATE_PATH.read_text())
        if time.time() - float(d.get('saved_at') or 0) > PEER_SYNC_STATE_MAX_AGE_S:
            return
        st = d.get('peers') or {}
        if isinstance(st, dict):
            _PEER_SYNC_STATE.update({k: dict(v) for k, v in st.items()
                                     if isinstance(v, dict)})
    except Exception:
        pass


def _peer_sync_state_save() -> None:
    try:
        _PEER_SYNC_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _PEER_SYNC_STATE_PATH.with_suffix('.tmp')
        tmp.write_text(json.dumps({'saved_at': time.time(),
                                   'peers': _PEER_SYNC_STATE}, default=str))
        os.replace(tmp, _PEER_SYNC_STATE_PATH)
    except Exception:
        pass


_PRODUCT_STATUS_RIDER_STATES = ('removed', 'stripped')


def _product_status_rider() -> dict:
    """Compact ``{manifest_key: [status, uploaded_at, size]}`` of every
    product record the primary marked ``removed`` / ``stripped`` (legacy
    clean-up, stale_blocks, operator DELETEs). These edits originate on the
    primary and have no other primary->peer path (peers only peer-sync
    among themselves). Rides the 5-min cache_manifest delta PUT; the peer
    merges it into its ``zenodo_manifest.json`` (``_apply_product_status``).
    """
    try:
        import json_cache
        m = json_cache.load(Path('data/austria_processor/zenodo_manifest.json')) or {}
        ents = m.get('entries', m) or {}
    except Exception:
        return {}
    out = {}
    for k, v in ents.items():
        if not isinstance(v, dict):
            continue
        st = str(v.get('status') or '')
        if st in _PRODUCT_STATUS_RIDER_STATES and v.get('uploaded_at'):
            out[k] = [st, str(v['uploaded_at']), int(v.get('size') or 0)]
    return out


def _apply_product_status(incoming: dict) -> int:
    """Peer side of ``_product_status_rider``: overwrite status / size /
    uploaded_at of local product records when the rider is strictly newer
    (``_manifest_entry_newer``). Unknown keys get a minimal record so
    ``_get_completed_kgs`` / the processor see the removal. Returns the
    number of records changed."""
    if not isinstance(incoming, dict) or not incoming:
        return 0
    mp = Path('data/austria_processor/zenodo_manifest.json')
    with _mf_lock():
        try:
            md = json.loads(mp.read_text()) if mp.exists() else {}
        except Exception:
            md = {}
        ents = md.get('entries') if isinstance(md.get('entries'), dict) else None
        if ents is None:
            ents = {}
            md = {'entries': ents}
        n = 0
        for k, v in incoming.items():
            if not (isinstance(v, (list, tuple)) and len(v) >= 2):
                continue
            st, ts = str(v[0]), str(v[1])
            if st not in _PRODUCT_STATUS_RIDER_STATES or not ts:
                continue
            cur = ents.get(k)
            new = dict(cur) if isinstance(cur, dict) else {'key': k}
            new['status'] = st
            new['uploaded_at'] = ts
            new['size'] = int(v[2]) if len(v) > 2 else 0
            if st == 'removed':
                new['size'] = 0
                new.setdefault('removed_at', ts)
            if _manifest_entry_newer(cur, new):
                ents[k] = new
                n += 1
        if n:
            import tempfile as _tf
            mp.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = _tf.mkstemp(dir=mp.parent, suffix='.tmp', prefix='.manifest_')
            try:
                with os.fdopen(fd, 'w') as f:
                    json.dump(md, f, indent=2, sort_keys=True)
                os.replace(tmp, mp)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
    return n


def _gzip_put_json(req, url: str, obj: dict, timeout, headers=None):
    """PUT ``obj`` as gzipped JSON; fall back to plain JSON once if the
    peer can't inflate it (pre-rollout code)."""
    raw = json.dumps(obj).encode('utf-8')
    h = dict(headers or {})
    h['Content-Type'] = 'application/json'
    h['Content-Encoding'] = 'gzip'
    r = req.put(url, data=gzip.compress(raw, compresslevel=6), headers=h,
                timeout=timeout)
    if r.status_code in (400, 415, 500):
        h.pop('Content-Encoding', None)
        r = req.put(url, data=raw, headers=h, timeout=timeout)
    return r


def _sync_peer_data():
    """Background thread: sync KG JSONs and manifest entries from peers."""
    import requests as req
    import fcntl as _fcntl
    time.sleep(30)  # Wait for startup

    # Single-flight across gunicorn workers: the sibling simply idles.
    _lock_path = Path('data/austria_processor/peer_sync.lock')
    _lock_path.parent.mkdir(parents=True, exist_ok=True)
    _lock_fh = open(_lock_path, 'w')
    while True:
        try:
            _fcntl.flock(_lock_fh, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            break
        except OSError:
            time.sleep(60)

    json_dir = Path('data/austria_processor/json')
    json_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = Path('data/austria_processor/zenodo_manifest.json')
    _peer_sync_state_load()

    while True:
        try:
            # Demoted peers (not primary/director) skip the heavy bits
            # (JSON downloads, search-index update) but still merge peer
            # manifests. Manifest is ~370KB and is the catch-up substrate:
            # keeping it fresh means a promoted peer has an instantly-correct
            # view of what's already on Zenodo with no discovery lag.
            try:
                _keep_role = _is_keep_role_data()
            except Exception:
                _keep_role = True   # fail-safe
            # During the post-promotion settle window, treat ourselves as
            # NOT keep-role for the JSON download phase. We still merge
            # peer manifests (cheap, ~370 KB) so we have an instantly
            # correct view of Zenodo, but skip the heavy 8000-file fetch
            # until the index is allowed to build.
            try:
                _deferred, _remaining = _index_build_deferred()
                if _keep_role and _deferred:
                    _keep_role = False
            except Exception:
                pass
            peer_urls = _get_peer_urls()
            if not peer_urls:
                time.sleep(300)
                continue

            # Fleet-dormant hold (director decided every remote peer is
            # unreachable — e.g. exe.dev powered off the fleet). Skip
            # the whole peer fanout: 100+ dead URLs × 15 s timeouts is
            # pure log noise + wasted cycles. The director's dormant
            # probe / peer push heartbeats handle wake-up; we resume on
            # the next 5-min tick after the flag clears.
            try:
                _ds = json.loads(Path(
                    'data/austria_processor/director_state.json'
                ).read_text())
                if (_ds.get('fleet_dormant') or {}).get('active') \
                        or (_ds.get('run_complete') or {}).get('active'):
                    # run_complete: whole run finished (director hold) —
                    # the 5-min cache_manifest/peers fanout was ~35 MB/h
                    # of the metered primary for nothing.
                    time.sleep(300)
                    continue
            except Exception:
                pass

            # Cross-worker correctness: pick up tombstones the *other*
            # gunicorn worker wrote to disk (DELETE / requeue) before we
            # gate this cycle's peer manifest re-merge. Without this, a
            # just-deleted orphan entry that peers still hold gets
            # re-imported here within ~1 sync tick.
            _reload_tombstones_from_disk()

            new_count = 0
            merged_manifest_entries = {}

            for peer_url in peer_urls:
                _pst = _PEER_SYNC_STATE.setdefault(peer_url, {})
                _now_s = time.time()
                if _now_s < float(_pst.get('legacy_backoff_until') or 0.0):
                    continue
                _full = (_now_s - float(_pst.get('full_ts') or 0.0)
                         >= PEER_SYNC_FULL_INTERVAL_S) or not _pst.get('max_ts')
                _params = {'completed': '0'}
                if not _full:
                    try:
                        from datetime import datetime as _dt0, timedelta as _td0
                        _since_dt = (_dt0.fromisoformat(_pst['max_ts'].replace('Z', '+00:00'))
                                     - _td0(seconds=PEER_SYNC_SINCE_MARGIN_S))
                        _params['since'] = _since_dt.isoformat()
                    except Exception:
                        _full = True
                try:
                    r = req.get(peer_url.rstrip('/') + '/api/v1/processing/peers',
                                params=_params, timeout=15)
                    r.raise_for_status()
                    peer_data = r.json()
                except Exception as e:
                    log.debug('Peer sync: %s unreachable: %s', peer_url, e)
                    continue
                if _full:
                    _pst['full_ts'] = _now_s
                elif 'manifest_since' not in peer_data:
                    # Peer predates the since= filter and just sent the
                    # full ~0.9 MB table: don't ask it again for 30 min
                    # (it gets a full pull anyway on the 12 h cadence;
                    # new uploads reach us via /manifest/push).
                    _pst['legacy_backoff_until'] = _now_s + 1800

                peer_manifest = peer_data.get('manifest', {}) or {}
                # Advance the incremental watermark to the newest
                # uploaded_at this peer reported.
                try:
                    _mx = max((v.get('uploaded_at') or '' for v in peer_manifest.values()
                               if isinstance(v, dict)), default='')
                    if _mx and _mx > (_pst.get('max_ts') or ''):
                        _pst['max_ts'] = _mx
                except Exception:
                    pass
                peer_tombstones = peer_data.get('tombstones', {}) or {}
                # Negative tombstones first: adopt the peer's drop journal
                # so a sweep performed anywhere converges everywhere, then
                # filter this peer's live tombstones through the merged
                # journal. Without this the merge below happily re-imports
                # tombstones we deliberately dropped (Soelden/80110).
                try:
                    _merge_tombstone_drops(
                        peer_data.get('tombstone_drops') or {})
                    peer_tombstones = _filter_dropped(peer_tombstones)
                except Exception:
                    pass

                # --- Fleet-wide permanent-failure union ---------------
                # ``failed_kgs.json`` is a *deterministic* verdict (bad
                # source data / unprocessable geometry), so a block that
                # is permanently failed on one peer is failed for the
                # whole fleet. Until now the registry never flowed at
                # all: each peer wrote its own file and the primary's
                # stayed empty.
                #
                # That divergence is load-bearing for scheduling. The
                # director derives "which cells still have pending
                # work" from the primary's view; a peer derives "what
                # to process" from its own. With the primary blind to
                # the failures it hands a peer a cell whose only
                # survivors are permanently-failed blocks → the peer
                # starts, logs ``Expanded 8 large KGs into blocks: 8 →
                # 0 items`` / ``Processing complete ... 0.0 hours``,
                # exits in <1 s, and the director re-issues the same
                # dead plan every tick. Aug 2026: at106 restart-looped
                # for hours on cells 46-47/10-12 + 46-47/16-18 whose
                # only remaining work was ``80110-southeast-3`` and
                # ``80110-southeast-6`` — while pinning a Copernicus
                # credential no other peer could use.
                try:
                    _pf_list = peer_data.get('failed') or []
                    if isinstance(_pf_list, list) and _pf_list:
                        _fpath = Path(
                            'data/austria_processor/failed_kgs.json')
                        _cur_failed = []
                        if _fpath.exists():
                            try:
                                _cur_failed = json.loads(
                                    _fpath.read_text()) or []
                            except Exception:
                                _cur_failed = []
                        _merged = set(_cur_failed) | {
                            str(c) for c in _pf_list if c}
                        # Never resurrect a code that has since been
                        # completed (a re-queue may have fixed it).
                        try:
                            _done_now = _get_completed_kgs()
                        except Exception:
                            _done_now = set()
                        _merged -= _done_now
                        # Sweep units have no ``_json`` marker, so the line
                        # above can never clear them: keep them out
                        # (sliver_sweep owns their retry state).
                        from kg_splitter import is_sweep_code as _isw_f
                        _merged = {c for c in _merged if not _isw_f(c)}
                        if _merged != set(_cur_failed):
                            _fpath.parent.mkdir(parents=True, exist_ok=True)
                            _fpath.write_text(json.dumps(
                                sorted(_merged), indent=2))
                            log.info(
                                'Peer sync: merged permanent-failure '
                                'registry from %s (%d → %d codes)',
                                peer_url, len(set(_cur_failed)),
                                len(_merged))
                except Exception as e:
                    log.debug('Peer sync: failed_kgs merge skipped: %s', e)

                # Merge peer tombstones into ours (newest timestamp wins).
                # Propagates force-requeue requests across the fleet so
                # peers with stale local JSONs don't silently skip a
                # re-queued KG.
                #
                # IMPORTANT: skip tombstones that are already satisfied by
                # a newer _json manifest entry. Without this guard, the
                # primary's stale-tombstone sweep clears a tombstone, and
                # the very next peer-sync re-merges it (peers still hold
                # it because the propagation flows are independent).
                # Result: 'merged tombstones (now 147)' / 'Cleared 25 stale
                # tombstone(s)' ping-pong every few seconds, with disk
                # writes and log spam.
                if isinstance(peer_tombstones, dict) and peer_tombstones:
                    # Build a quick lookup of our local _json manifest
                    # timestamps so the staleness check is O(1) per
                    # tombstone.
                    _local_json_ts: dict = {}
                    try:
                        _mf_path = Path('data/austria_processor/zenodo_manifest.json')
                        if _mf_path.exists():
                            _mf_data = json.loads(_mf_path.read_text())
                            _mf_entries = _mf_data.get('entries', _mf_data) or {}
                            for _ek, _ev in _mf_entries.items():
                                if _ek.endswith('_json') and isinstance(_ev, dict):
                                    _local_json_ts[_ek[:-5]] = _ev.get('uploaded_at', '') or ''
                    except Exception:
                        _local_json_ts = {}
                    import re as _re_tomb
                    changed_tomb = False
                    for tk, tv in peer_tombstones.items():
                        if not isinstance(tv, str):
                            continue
                        # Drop already-satisfied tombstones: KG has a
                        # _json manifest entry strictly newer than the
                        # tombstone timestamp.
                        _m = _re_tomb.match(r'^(\d+(?:-[a-z][-a-z0-9]*)?)_', tk)
                        if _m:
                            _kg_code = _m.group(1)
                            _json_ts = _local_json_ts.get(_kg_code, '')
                            if _json_ts and _json_ts > tv:
                                continue
                        cur = _MANIFEST_TOMBSTONES.get(tk, '')
                        if tv > cur:
                            _MANIFEST_TOMBSTONES[tk] = tv
                            changed_tomb = True
                    if changed_tomb:
                        try:
                            _persist_tombstones_merged()
                            log.info('Peer sync: merged tombstones from peer (now %d entries)',
                                     len(_MANIFEST_TOMBSTONES))
                        except Exception:
                            pass

                # Download KG JSONs we don't have, OR re-download when the
                # peer's manifest entry is newer/larger than our local copy
                # (e.g. after a backfill rewrite on a peer).
                # Demoted peers skip the JSON download phase entirely — they
                # would just be evicted again. Manifest merge below still runs.
                for key, entry in (peer_manifest.items() if _keep_role else ()):
                    if not key.endswith('_json'):
                        continue
                    # Skip entries that are tombstoned locally — the file
                    # was deliberately deleted (e.g. split-KG replaced by
                    # unsplit parent).  Without this check we hammer
                    # Zenodo with 404s every sync cycle.
                    tombstone_ts = _MANIFEST_TOMBSTONES.get(key)
                    if tombstone_ts:
                        entry_ts = entry.get('uploaded_at', '') or ''
                        if not entry_ts or entry_ts <= tombstone_ts:
                            continue
                    # 2.4 legacy clean-up: ``status=removed`` (size 0) records
                    # are kept as markers only — the file is gone on Zenodo
                    # for good. They are not tombstoned and (old splits) have
                    # no v2 blob, so every director wake re-requested ~200 of
                    # them and collected ~200 404s (Dec 2026).
                    if entry.get('status') == 'removed':
                        continue
                    code = key.replace('_json', '')
                    # v2 rollout: once the code's v2 blob is in the primary
                    # store the v1 file is gone on purpose — never re-fetch.
                    try:
                        import kg_v2_store as _kvs
                        if _kvs.has(code):
                            continue
                    except Exception:
                        pass
                    local_path = json_dir / f'{code}.json'
                    # Negative cache: a JSON that 404'd (deleted on
                    # Zenodo, stale manifest entry on some peer) is not
                    # retried for 6 h — previously every peer's copy of
                    # the entry triggered a fresh 404 every 5 min.
                    _dl_fail_ts = _PEER_SYNC_DL_FAIL.get(code)
                    if _dl_fail_ts and (time.time() - _dl_fail_ts) < 6 * 3600:
                        continue
                    needs_dl = True
                    if local_path.exists():
                        try:
                            local_size = local_path.stat().st_size
                            local_mtime = local_path.stat().st_mtime
                            remote_size = int(entry.get('size') or 0)
                            remote_ts = entry.get('uploaded_at') or ''
                            # Compare mtime vs uploaded_at if both available
                            from datetime import datetime as _dt2
                            remote_mtime = 0.0
                            if remote_ts:
                                try:
                                    remote_mtime = _dt2.fromisoformat(
                                        remote_ts.replace('Z', '+00:00')).timestamp()
                                except Exception:
                                    pass
                            # Skip only if local is up-to-date AND same size
                            if remote_mtime and local_mtime >= remote_mtime - 5:
                                needs_dl = False
                            elif remote_size and abs(remote_size - local_size) < 32:
                                needs_dl = False
                        except Exception:
                            pass
                    if not needs_dl:
                        continue

                    # Construct download URL – prefer explicit link, then draft API, then bucket
                    from zenodo_client import auth_headers as _zc_auth, is_zenodo_url as _zc_is_zenodo
                    link = entry.get('link', '')
                    if not link and entry.get('depo_id') and entry.get('filename'):
                        link = f"https://zenodo.org/api/records/{entry['depo_id']}/draft/files/{entry['filename']}/content"
                    if not link and entry.get('bucket_url') and entry.get('filename'):
                        link = f"{entry['bucket_url']}/{entry['filename']}"
                    if not link or not _zc_is_zenodo(link):   # manifest is peer-supplied: Zenodo only
                        continue

                    try:
                        jr = req.get(link, timeout=120, stream=True, headers=_zc_auth(link))
                        jr.raise_for_status()
                        # Atomic write: temp file then rename
                        tmp_path = local_path.with_suffix('.tmp')
                        with open(tmp_path, 'wb') as f:
                            for chunk in jr.iter_content(chunk_size=65536):
                                f.write(chunk)
                        tmp_path.rename(local_path)
                        new_count += 1
                        action = 're-downloaded' if local_path.exists() else 'downloaded'
                        log.info('Peer sync: %s %s.json (%s bytes) from peer',
                                 action, code, local_path.stat().st_size)
                    except Exception as e:
                        # Clean up partial download
                        local_path.with_suffix('.tmp').unlink(missing_ok=True)
                        _PEER_SYNC_DL_FAIL[code] = time.time()
                        log.warning('Peer sync: failed to download %s from %s: %s', code, link, e)

                # Collect manifest entries to merge (skip tombstoned keys unless newer)
                # Re-read tombstones from disk NOW, not just at cycle start:
                # this cycle may have been in flight for minutes (one HTTP
                # round-trip per peer) while the sibling worker served a
                # force-requeue POST that deleted manifest entries + stamped
                # fresh tombstones. Gating on the cycle-start snapshot
                # re-imported the peer's stale ``_json`` entries and reverted
                # the requeue (Aug 2026 orphan* incident). Union-only + a few
                # KB, so per-peer cost is negligible.
                _reload_tombstones_from_disk()
                for key, entry in peer_manifest.items():
                    if key in merged_manifest_entries:
                        continue
                    tombstone_ts = _MANIFEST_TOMBSTONES.get(key)
                    if tombstone_ts:
                        # Allow if peer entry was uploaded after tombstone was created
                        entry_ts = entry.get('uploaded_at', '')
                        if entry_ts <= tombstone_ts:
                            continue
                        # Newer entry — clear the tombstone
                        del _MANIFEST_TOMBSTONES[key]
                        _tombstone_path.write_text(json.dumps(_MANIFEST_TOMBSTONES, indent=2))
                        log.info('Peer sync: tombstone cleared for %s (peer entry %s > tombstone %s)',
                                 key, entry_ts, tombstone_ts)
                    if True:  # always collect (guard above skips stale)
                        merged_manifest_entries[key] = entry

            # Merge into local manifest (atomic read-modify-write)
            if merged_manifest_entries:
                with _mf_lock():
                    try:
                        local_manifest = {}
                        if manifest_path.exists():
                            md = json.loads(manifest_path.read_text())
                            local_manifest = md.get('entries', md)

                        added = 0
                        updated = 0
                        for key, entry in merged_manifest_entries.items():
                            cur = local_manifest.get(key)
                            if cur is None:
                                local_manifest[key] = entry
                                added += 1
                                continue
                            # Overwrite when peer entry is strictly newer.
                            if _manifest_entry_newer(cur, entry):
                                local_manifest[key] = entry
                                updated += 1

                        if added > 0 or updated > 0:
                            # Atomic write: temp file then rename (same pattern as Manifest.save())
                            import tempfile as _tf
                            manifest_path.parent.mkdir(parents=True, exist_ok=True)
                            fd, tmp = _tf.mkstemp(dir=manifest_path.parent, suffix='.tmp', prefix='.manifest_')
                            try:
                                with os.fdopen(fd, 'w') as f:
                                    json.dump({'entries': local_manifest}, f, indent=2, sort_keys=True)
                                os.replace(tmp, manifest_path)
                            except BaseException:
                                try: os.unlink(tmp)
                                except OSError: pass
                                raise
                            log.info('Peer sync: merged %d new + %d refreshed manifest entries from peers', added, updated)
                    except Exception as e:
                        log.warning('Peer sync: manifest merge failed: %s', e)

            if new_count > 0:
                log.info('Peer sync: %d new KG JSONs downloaded; the index watcher will pick them up incrementally', new_count)
                # No build()/update_kg() here -- the _init_search_index
                # watcher (single-worker, fcntl-locked) detects mtime
                # changes within ~60s and incrementally updates each
                # changed KG row. Calling build() on every peer sync
                # caused thrashing (14-30s rebuild every minute).
                # Bump last_kg_code in our local progress.json to the most
                # recently arrived JSON so the dashboard's "Last Completed
                # KG" card updates as cache-only peers complete work.
                try:
                    pf = Path('data/austria_processor/progress.json')
                    if pf.exists():
                        pdata = json.loads(pf.read_text())
                        latest = max(json_dir.glob('*.json'),
                                     key=lambda p: p.stat().st_mtime, default=None)
                        if latest is not None:
                            new_code = latest.stem
                            if pdata.get('last_kg_code') != new_code:
                                pdata['last_kg_code'] = new_code
                                tmp = pf.with_suffix('.tmp')
                                tmp.write_text(json.dumps(pdata, indent=2, default=str))
                                tmp.replace(pf)
                                log.info('Peer sync: bumped last_kg_code to %s', new_code)
                except Exception as e:
                    log.debug('Peer sync: last_kg_code bump failed: %s', e)

            # --- Sync Zenodo tile-cache manifest across peers ---
            # Read our local cache_manifest, push to each peer, pull theirs.
            # This ensures all peers share the same Zenodo cache deposit.
            try:
                cache_manifest_path = Path('data/austria_processor/cache_manifest.json')
                local_cm = {}
                if cache_manifest_path.exists():
                    local_cm = json.loads(cache_manifest_path.read_text())

                # Collect all peer manifests + merge incoming
                incoming_merged = {}
                cm_shards_added = 0
                for peer_url in peer_urls:
                    try:
                        _pst = _PEER_SYNC_STATE.setdefault(peer_url, {})
                        _h = {}
                        _cm_params = {}
                        _cm_full = (time.time() - float(_pst.get('cm_full_ts') or 0.0)
                                    >= PEER_SYNC_FULL_INTERVAL_S) or not _pst.get('cm_max')
                        if not _cm_full:
                            try:
                                from datetime import datetime as _dt1, timedelta as _td1
                                _cm_params['since'] = (
                                    _dt1.fromisoformat(_pst['cm_max'].replace('Z', '+00:00'))
                                    - _td1(seconds=600)).isoformat()
                                # peer omits its shard registry when ours
                                # is at least as large (union-only set)
                                _cm_params['shards_n'] = len(local_cm.get('shards') or {})
                            except Exception:
                                _cm_full = True
                        if _pst.get('cm_etag') and _cm_full:
                            _h['If-None-Match'] = _pst['cm_etag']
                        r = req.get(peer_url.rstrip('/') + '/api/v1/processing/cache_manifest',
                                    params=_cm_params, headers=_h, timeout=15)
                        if r.status_code == 304:
                            continue
                        if r.status_code == 200:
                            if _cm_full:
                                _pst['cm_full_ts'] = time.time()
                                if r.headers.get('ETag'):
                                    _pst['cm_etag'] = r.headers['ETag']
                            peer_cm = r.json()
                            try:
                                _cmx = max((v.get('updated_at') or '' for v in
                                            (peer_cm.get('files') or {}).values()
                                            if isinstance(v, dict)), default='')
                                if _cmx and _cmx > (_pst.get('cm_max') or ''):
                                    _pst['cm_max'] = _cmx
                            except Exception:
                                pass
                            # Only merge file entries from peers — never adopt their depo_id.
                            # The primary's depo_id is authoritative; peers get it via PUT.
                            for zn, entry in peer_cm.get('files', {}).items():
                                existing = incoming_merged.get(zn)
                                if existing is None or entry.get('updated_at', '') > existing.get('updated_at', ''):
                                    incoming_merged[zn] = entry
                            # Tile store v2 shard registry: union (first
                            # writer wins; entries carry their own depo_id).
                            if isinstance(peer_cm.get('shards'), dict):
                                _lsh = local_cm.setdefault('shards', {})
                                for _k, _v in peer_cm['shards'].items():
                                    if isinstance(_v, dict) and _v.get('depo_id') and _k not in _lsh:
                                        _lsh[_k] = _v
                                        cm_shards_added += 1
                    except Exception as e:
                        log.debug('Peer sync: cache manifest fetch from %s failed: %s', peer_url, e)

                # Merge into local — re-read the file *now*, under the
                # shared write lock: the copy read before the ~50 peer
                # GETs above is seconds stale and writing it back dropped
                # everything saved in between (at214 shard loss, 09-23).
                from zenodo_cache import cache_manifest_write_lock as _cmwl
                _pending_shards = dict(local_cm.get('shards') or {})
                _cm_lock = _cmwl()
                _cm_lock.__enter__()
                try:
                  if cache_manifest_path.exists():
                    try:
                        _fresh = json.loads(cache_manifest_path.read_text())
                        if isinstance(_fresh, dict) and _fresh.get('files') is not None:
                            local_cm = _fresh
                            _lsh = local_cm.setdefault('shards', {})
                            for _k, _v in _pending_shards.items():
                                if _k not in _lsh and isinstance(_v, dict) and _v.get('depo_id'):
                                    _lsh[_k] = _v
                    except Exception as _e:
                        log.debug('Peer sync: cache manifest re-read failed: %s', _e)
                  import re as _re
                  local_files = local_cm.get('files', {})
                  local_depo = local_cm.get('depo_id')
                  cm_updated = 0
                  cm_updated_zip = 0
                  cm_changed_zips = {}
                  for zn, entry in incoming_merged.items():
                      loc = local_files.get(zn)
                      if loc is None or entry.get('updated_at', '') > loc.get('updated_at', ''):
                          # Rewrite URL to point at our deposit (not for
                          # tile-store objects — they live in shard deposits)
                          if local_depo and entry.get('url') and entry.get('kind') != 'tile':
                              entry = dict(entry)
                              entry['url'] = _re.sub(
                                  r'/api/records/\d+/draft/files/',
                                  f'/api/records/{local_depo}/draft/files/',
                                  entry['url'])
                          local_files[zn] = entry
                          cm_updated += 1
                          cm_updated_zip += int(entry.get('kind') != 'tile')
                          if str(zn).endswith('.zip'):
                              cm_changed_zips[zn] = entry
                  if cm_updated > 0 or cm_shards_added:
                      local_cm['files'] = local_files
                      import tempfile as _tf2
                      cache_manifest_path.parent.mkdir(parents=True, exist_ok=True)
                      fd2, tmp2 = _tf2.mkstemp(dir=cache_manifest_path.parent, suffix='.tmp', prefix='.cache_manifest_')
                      try:
                          with os.fdopen(fd2, 'w') as f:
                              json.dump(local_cm, f, indent=2, sort_keys=True)
                          os.replace(tmp2, cache_manifest_path)
                      except BaseException:
                          try: os.unlink(tmp2)
                          except OSError: pass
                          raise
                      # Invalidate only the changed ZIPs' index cache
                      _n_inv = _invalidate_zip_indices(cm_changed_zips)
                      log.info('Peer sync: merged %d cache manifest entries from peers (%d ZIP, %d index invalidated)',
                               cm_updated, cm_updated_zip, _n_inv)
                finally:
                    _cm_lock.__exit__(None, None, None)

                # Push our (now merged) manifest to peers whose last
                # successful push predates the current content (hash
                # gate), gzipped. Peers also GET this from us
                # conditionally, so a skipped push is not a lost update.
                # Delta push: the PUT handler merges by updated_at, so we
                # only ship files newer than the watermark of the last
                # successful push to that peer (+ the small top-level
                # directives, always). Full push on first contact / every
                # PEER_SYNC_FULL_INTERVAL_S.
                if local_cm.get('files'):
                    _lf = local_cm.get('files') or {}
                    _local_max = max((v.get('updated_at') or '' for v in _lf.values()
                                      if isinstance(v, dict)), default='')
                    _top = {k: local_cm[k] for k in
                            ('depo_id', 'record_id', 'prewarm', 'zenodo_circuit', 'shards')
                            if k in local_cm}
                    _top_hash = hashlib.md5(
                        json.dumps(_top, sort_keys=True, default=str).encode()).hexdigest()
                    # Product-manifest status rider (primary only): the
                    # primary's removed/stripped product records never
                    # reached the fleet (peers don't peer-sync from the
                    # primary), so every peer kept e.g. ``12362_json`` as
                    # a live v1 product and advertised it ``completed`` --
                    # the hole was unschedulable fleet-wide (2026-11-07).
                    # Compact ``{key: [status, uploaded_at, size]}``,
                    # delta by uploaded_at per peer, full set only on the
                    # 6-h full push (~9k entries, ~100 KB gz).
                    _ps_all = _product_status_rider() if _is_director_local() else {}
                    _ps_max = max((v[1] for v in _ps_all.values()), default='')
                    _pushed_n = 0
                    _pushed_files = 0
                    _pushed_ps = 0
                    for peer_url in peer_urls:
                        _pst = _PEER_SYNC_STATE.setdefault(peer_url, {})
                        _wm = _pst.get('cm_pushed_max')
                        _pfull = (not _wm or time.time() - float(_pst.get('cm_push_full_ts') or 0.0)
                                  >= PEER_SYNC_FULL_INTERVAL_S)
                        if _pfull:
                            _delta = _lf
                        else:
                            _delta = {k: v for k, v in _lf.items()
                                      if isinstance(v, dict) and (v.get('updated_at') or '') >= _wm}
                        _ps_wm = _pst.get('ps_pushed_max')
                        if _pfull or not _ps_wm:
                            _ps_delta = _ps_all
                        else:
                            _ps_delta = {k: v for k, v in _ps_all.items() if v[1] >= _ps_wm}
                        _top_same = _pst.get('cm_pushed_top') == _top_hash
                        if not _delta and _top_same and not _ps_delta:
                            continue
                        # Ship the top block (prewarm / circuit / 35 KB
                        # shard registry) only when it changed for this
                        # peer or on a full push; the PUT handler treats
                        # every top-level key as optional. depo_id /
                        # record_id always ride (tiny, authoritative).
                        if _top_same and not _pfull:
                            _body = {k: _top[k] for k in ('depo_id', 'record_id') if k in _top}
                        else:
                            _body = dict(_top)
                        _body['files'] = _delta
                        if _ps_delta:
                            _body['product_status'] = _ps_delta
                        try:
                            # PUT is admin-token protected on peers: without
                            # the header every push 401'd silently, the
                            # watermark never advanced and the full 44 KB
                            # body went to every peer each cycle (~20 MB/h).
                            rr = _gzip_put_json(
                                req,
                                peer_url.rstrip('/') + '/api/v1/processing/cache_manifest',
                                _body, timeout=15,
                                headers=(pd._admin_headers() or None))
                            if not rr.ok:
                                log.warning('Peer sync: cache manifest push to %s -> HTTP %s',
                                            peer_url, rr.status_code)
                            if rr.ok:
                                _pst['cm_pushed_top'] = _top_hash
                                if _local_max:
                                    _pst['cm_pushed_max'] = _local_max
                                if _pfull:
                                    _pst['cm_push_full_ts'] = time.time()
                                if _ps_max and _ps_delta:
                                    try:
                                        _ack = rr.json().get('product_status_applied')
                                    except Exception:
                                        _ack = None
                                    if _ack is not None:
                                        _pst['ps_pushed_max'] = _ps_max
                                    else:
                                        _pst.pop('ps_pushed_max', None)
                                        _pushed_ps -= len(_ps_delta)
                                _pushed_n += 1
                                _pushed_files += len(_delta)
                                _pushed_ps += len(_ps_delta)
                        except Exception as e:
                            log.debug('Peer sync: cache manifest push to %s failed: %s', peer_url, e)
                    if _pushed_n:
                        log.info('Peer sync: cache manifest delta pushed to %d peer(s), %d file entries, '
                                 '%d product-status entries', _pushed_n, _pushed_files, _pushed_ps)

            except Exception as e:
                log.warning('Peer sync: cache manifest sync failed: %s', e)

        except Exception as e:
            log.warning('Peer sync error: %s', e)

        _peer_sync_state_save()
        time.sleep(PEER_SYNC_INTERVAL_S)

_start_bg(_sync_peer_data, name='peer-sync')


# --- v2 ingest: fleet _json_v2 products → data/kg_v2_store.db (primary only) ---
# Single-flight across the two gunicorn workers via an fcntl lock on the
# store's sidecar; see v2_ingest.py for the per-tick contract.
def _v2_ingest_thread():
    import fcntl as _fcntl
    import v2_ingest as _v2i
    lock_path = Path('data/kg_v2_store.ingest.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, 'w')
    try:
        _fcntl.flock(fh, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    except OSError:
        return   # sibling worker owns the ingest loop
    def _should_run():
        if os.environ.get('V2_INGEST', '') == '0':
            return False
        try:
            return _is_primary_self() or os.environ.get('V2_INGEST') == '1'
        except Exception:
            return False
    _v2i.loop(_should_run)
_start_bg(_v2_ingest_thread, name='v2-ingest')


# --- NE ingest: fleet <code>_ne.h3b products → data/ne/ (primary only) ---
# Peer-first pulls under the primary inbound budget, split-parent merge +
# NEO1 POST.  Same single-flight pattern as v2_ingest.
def _ne_ingest_thread():
    import fcntl as _fcntl
    import ne_ingest as _nei
    lock_path = Path('data/ne/.ingest.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, 'w')
    try:
        _fcntl.flock(fh, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    except OSError:
        return   # sibling worker owns the ingest loop
    def _should_run():
        if os.environ.get('NE_INGEST', '') == '0':
            return False
        try:
            return _is_primary_self() or os.environ.get('NE_INGEST') == '1'
        except Exception:
            return False
    _nei.loop(_should_run)
_start_bg(_ne_ingest_thread, name='ne-ingest')


# --- ALS acquisition years: per-KG block cache backfill (primary only, als_years.py) ---
def _als_years_thread():
    try:
        import als_years as _aly
        def _should_run():
            try:
                return _is_primary_self() and Path('data/ne/cells.sqlite').exists()
            except Exception:
                return False
        _aly.start_backfill_thread(_should_run)
    except Exception as _e:  # noqa: BLE001
        log.debug('als_years thread: %s', _e)
_start_bg(_als_years_thread, name='als-years')


def _host_patch_startup_thread():
    """One-shot per srv start on *peers*: apply pending apt upgrades +
    requirements.txt ``==`` pin drift (``tools/host_patch.sh`` in a transient
    root unit ``srtm-hostpatch``, ends with a restart of ``srv``).
    Runs from the *new* code right after a rollout restart, so the
    director's wave pacing paces it too; plus a 0-10 min jitter. Never on
    the director / in single-VM mode (the operator patches that machine by
    hand). Loop guard: at most one launch per 6 h. Off switch:
    ``data/host_patch_off``. Audit: ``python3 tools/fleet_pkgstat.py``
    (``host_patch`` field). See ``docs/host-maintenance.md -> Host patch``."""
    import random as _rnd, fcntl as _fc, subprocess as _sp
    time.sleep(120 + _rnd.uniform(0, 600))
    repo = Path(__file__).resolve().parent
    try:
        if (_config.single_vm() or _is_director_local()
                or (repo / 'data/host_patch_off').exists()):
            return
        stamp = repo / 'data/host_patch_launch'
        lockf = open(repo / 'data/host_patch.lock', 'w')
        try:
            _fc.flock(lockf, _fc.LOCK_EX | _fc.LOCK_NB)  # one gunicorn worker only
        except OSError:
            return
        if stamp.exists() and time.time() - stamp.stat().st_mtime < 6 * 3600:
            return
        if _sp.run(['systemctl', 'is-active', '--quiet', 'srtm-hostpatch'],
                   timeout=10).returncode == 0:
            return
        st = _pkgstat_collect()
        drift = st.get('pip_drift') or {}
        need = (st.get('security_pending') or 0) > 0 or bool(drift) \
            or (st.get('apt_lists_age_h') or 0) > 72
        if not need:
            return
        import shutil as _sh
        if _sh.disk_usage(str(repo)).free < 2 * 1024 ** 3:
            log.warning('host_patch: skipped, <2 GB free')
            return
        pins = [f"{k}=={v['want']}" for k, v in sorted(drift.items()) if v.get('want')]
        stamp.write_text(json.dumps({'at': time.time(), 'pins': pins,
                                     'security_pending': st.get('security_pending')}))
        import getpass as _gp
        svc_user = _gp.getuser()   # the service user: pip --user + state file owner
        r = _sp.run(['sudo', '-n', 'systemd-run', '--unit=srtm-hostpatch', '--collect',
                     '--quiet', '/bin/bash', str(repo / 'tools/host_patch.sh'),
                     str(repo), svc_user, *pins], capture_output=True, text=True, timeout=30)
        log.info('host_patch: launched rc=%s sec_pending=%s pins=%s %s', r.returncode,
                 st.get('security_pending'), pins, (r.stderr or '')[-200:])
    except Exception as e:
        log.warning('host_patch startup: %s', e)
_start_bg(_host_patch_startup_thread, name='host-patch')


# === SECTION: Host reboot (peers only, graceful) ===
_HOST_REBOOT_PENDING = Path('data/host_reboot_pending')   # JSON; touched while draining
_HOST_REBOOT_LAST = Path('data/host_reboot_last')         # JSON stamp of last reboot
_HOST_REBOOT_PENDING_TTL = 30 * 60   # stale pending file (thread died) no longer gates starts


def _host_reboot_pending_active() -> bool:
    """True while the host-reboot drainer holds the processor-start gate
    (file refreshed every loop; ignored once older than 30 min)."""
    try:
        return time.time() - _HOST_REBOOT_PENDING.stat().st_mtime < _HOST_REBOOT_PENDING_TTL
    except Exception:
        return False


def _host_reboot_is_peer() -> bool:
    """Only a worker pointed at a remote director (``SRTM_PRIMARY_URL``)
    ever reboots itself; the director / the single VM never does."""
    try:
        if _config.single_vm() or _is_director_local() or _config.self_id() == 'primary':
            return False
    except Exception:
        return False
    return True


def _host_reboot_busy(sp) -> str:
    """Reason a reboot must wait right now ('' = clear)."""
    if _processor_python_pids():
        return 'processor running'
    if sp.run(['systemctl', 'is-active', '--quiet', 'srtm-hostpatch'],
              timeout=10).returncode == 0:
        return 'host_patch running'
    if sp.run(['pgrep', '-x', 'apt-get|apt|dpkg|unattended-upgr'],
              capture_output=True, timeout=5).returncode == 0:
        return 'apt/dpkg running'
    return ''


def _host_reboot_request_slot(reason: str) -> dict:
    """Ask the director (``SRTM_PRIMARY_URL``) for one of the fleet-wide
    reboot slots; authenticated like every peer→director call
    (``peer_director._admin_headers`` = ``X-Operator-Token``)."""
    import requests as _rq
    import peer_director as _pdr
    url = (_config.PRIMARY_URL or '').strip()
    if not url:
        return {'granted': False, 'error': 'no director url'}
    r = _rq.post(url.rstrip('/') + '/api/v1/director/reboot_slot',
                 json={'peer_id': _config.self_id(), 'reason': reason},
                 headers=_pdr._admin_headers(), timeout=30)
    if r.status_code != 200:
        return {'granted': False, 'error': f'HTTP {r.status_code}'}
    return r.json()


def _host_reboot_thread():
    """Peers only: reboot when ``/var/run/reboot-required`` is set (kernel /
    libc from ``tools/host_patch.sh``), but only *gracefully*:

    1. hold the processor-start gate (``data/host_reboot_pending`` →
       ``processing/start`` answers 503 retry) and SIGTERM the processor
       python parent once = "exit after the current KG" (never a hard stop;
       a frontier KG may take many hours — we just wait);
    2. once no processor / host_patch / apt / git sync is running, ask the
       director for a fleet-wide reboot slot (``/director/reboot_slot``,
       default 2 concurrent, 20 min lease) so peers reboot a couple at a
       time, never as a herd;
    3. ``systemctl reboot``. srv is enabled → comes back, the director
       restarts the processor on its next tick (resume from checkpoints).

    Guards: never on the primary / director; ≤1 reboot per 24 h per peer;
    uptime ≥30 min; off switch ``data/host_reboot_off`` (also clears the
    gate). See ``docs/host-maintenance.md -> Host reboot``."""
    import random as _rnd, fcntl as _fc, subprocess as _sp
    time.sleep(900 + _rnd.uniform(0, 300))
    try:
        lockf = open('data/host_reboot.lock', 'w')
        _fc.flock(lockf, _fc.LOCK_EX | _fc.LOCK_NB)   # one gunicorn worker only
    except Exception:
        return
    signalled: set = set()
    slot_wait_since = None
    while True:
        nap = 600
        try:
            need = (_host_reboot_is_peer()
                    and Path('/var/run/reboot-required').exists()
                    and not Path('data/host_reboot_off').exists())
            try:
                last = time.time() - _HOST_REBOOT_LAST.stat().st_mtime
            except Exception:
                last = 1e9
            try:
                uptime = float(Path('/proc/uptime').read_text().split()[0])
            except Exception:
                uptime = 0.0
            if not need or last < 24 * 3600 or uptime < 1800:
                if _HOST_REBOOT_PENDING.exists():
                    _HOST_REBOOT_PENDING.unlink(missing_ok=True)
                    log.info('host_reboot: gate released (need=%s last=%.0fs uptime=%.0fs)',
                             need, last, uptime)
                signalled.clear()
                slot_wait_since = None
            else:
                nap = 60
                pend = {}
                try:
                    pend = json.loads(_HOST_REBOOT_PENDING.read_text())
                except Exception:
                    pend = {'since': time.time()}
                    log.info('host_reboot: reboot-required → draining (graceful)')
                pend['touched'] = time.time()
                # Processor: SIGTERM each python parent once (exit after KG).
                pids = _processor_python_pids()
                fresh = [p for p in pids if p not in signalled
                         and p not in (pend.get('signalled') or [])]
                if fresh:
                    _signal_processor_graceful()
                    signalled.update(fresh)
                    log.info('host_reboot: graceful stop sent to processor %s', fresh)
                pend['signalled'] = sorted(set(pend.get('signalled') or []) | signalled)[-20:]
                busy = _host_reboot_busy(_sp)
                pend['waiting_for'] = busy or 'reboot slot'
                _HOST_REBOOT_PENDING.write_text(json.dumps(pend))
                if not busy:
                    slot_wait_since = slot_wait_since or time.time()
                    try:
                        res = _host_reboot_request_slot('reboot-required')
                    except Exception as e:
                        res = {'granted': False, 'error': str(e)[:120]}
                    if res.get('granted') and not _host_reboot_busy(_sp):
                        _HOST_REBOOT_LAST.write_text(json.dumps(
                            {'at': time.time(), 'drain_s': round(time.time() - pend.get('since', time.time()))}))
                        log.warning('host_reboot: slot granted (%s) → systemctl reboot', res)
                        _HOST_REBOOT_PENDING.unlink(missing_ok=True)
                        time.sleep(2)
                        _sp.run(['sudo', '-n', 'systemctl', 'reboot'], timeout=60)
                        time.sleep(300)
                    elif time.time() - slot_wait_since > 3 * 3600:
                        # Director unreachable / slots never free: resume
                        # work, try again later (24 h stamp = backoff).
                        _HOST_REBOOT_LAST.write_text(json.dumps(
                            {'at': time.time(), 'gave_up': res}))
                        _HOST_REBOOT_PENDING.unlink(missing_ok=True)
                        log.warning('host_reboot: no slot in 3 h (%s) — gate released, retry in 24 h', res)
                else:
                    slot_wait_since = None
        except Exception as e:
            log.warning('host_reboot: %s', e)
        time.sleep(nap)


_start_bg(_host_reboot_thread, name='host-reboot')


# === SECTION: Status push to director ===
#
# Every peer pushes its /processing/status payload to the director
# every PEER_PUSH_INTERVAL_S seconds. The director consults this cache
# instead of polling 50 peers on every tick. Cuts director outbound
# traffic by ~50x at fleet scale and isolates the director from peer
# slowdowns (a wedged peer no longer blocks the director loop).
#
# Skipped on the director itself — it reads its own progress.json
# directly. Skipped when director_url is null (single-instance mode).

PEER_PUSH_INTERVAL_S = 30
PEER_PUSH_TIMEOUT_S = 5
# When the peer's processing state is steady (idle/stopped/parked) and
# the previous push succeeded, slow pushes down to this interval.
# Saves ~80 % of inbound bytes on the director from a fleet that's
# mostly parked (e.g. during a bandwidth-wall renewal week). Director
# treats a push as fresh for PEER_PUSH_FRESH_S=75s, so an idle peer
# pushing every 240s will be flagged stale — we override that
# locally by sending a tiny heartbeat every PEER_PUSH_INTERVAL_S as
# well (see ``mini`` below).
PEER_PUSH_INTERVAL_IDLE_S = 240
# Running cache-only peers push every 60 s (the director only needs
# their state at tick granularity; the frontier peer keeps 30 s so the
# dashboard's live step_detail stays snappy). Director freshness window
# (peer_director.PEER_PUSH_FRESH_S) is sized for this.
PEER_PUSH_INTERVAL_CACHE_S = 60
_PEER_PUSH_LAST_FULL_TS = 0.0
_PEER_PUSH_LAST_STATE = ''
# Newest recent_log ts the director acked holding for us. When set, the
# next full push ships only newer log lines (``recent_log_delta``);
# None (director restart / failover / old director) → full ring.
_PEER_PUSH_ACK_LOG_WM: str | None = None
_PEER_PUSH_LAST_CACHE_ONLY = False


def _acquire_single_flight(name: str, poll_s: float = 30.0):
    """Block until this process holds the fcntl lock ``name`` (one holder
    across gunicorn workers; released automatically if the holder dies).
    Returns the open file handle — keep it referenced."""
    import fcntl as _fcntl
    lp = Path('data/austria_processor') / f'{name}.lock'
    lp.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lp, 'w')
    while True:
        try:
            _fcntl.flock(fh, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            return fh
        except OSError:
            time.sleep(poll_s)


_FLEET_PUT_LAST: dict = {}


def _store_fleet_put(zp: dict) -> None:
    """Mirror the director's fleet PUT floor (peer_status ack ``zput``)
    into ``zenodo_client.FLEET_PUT_FILE`` for the processor's watchdog.
    Rewritten only when a value changed or the file is > 5 min old."""
    global _FLEET_PUT_LAST
    try:
        import zenodo_client as _zc
        p = _zc.FLEET_PUT_FILE
        same = {k: zp.get(k) for k in ('med', 'floor', 'abs', 'frac')} == \
            {k: _FLEET_PUT_LAST.get(k) for k in ('med', 'floor', 'abs', 'frac')}
        if same and p.exists() and time.time() - p.stat().st_mtime < 300:
            return
        v = {'ts': time.time(), 'fleet_med_bps': zp.get('med'), 'n': zp.get('n'),
             'floor_bps': zp.get('floor'), 'abs_min_bps': zp.get('abs'), 'frac': zp.get('frac')}
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix('.tmp')
        tmp.write_text(json.dumps(v))
        os.replace(tmp, p)
        _FLEET_PUT_LAST = dict(zp)
    except Exception as e:
        log.debug('fleet put mirror failed: %s', e)


def _peer_status_push_loop():
    import requests as _req
    import peer_director as _pd
    import gzip as _gz
    global _PEER_PUSH_LAST_FULL_TS, _PEER_PUSH_LAST_STATE, _PEER_PUSH_ACK_LOG_WM
    global _PEER_PUSH_LAST_CACHE_ONLY
    # Workers only: the director itself (single-VM mode) never pushes.
    if _config.is_director():
        return
    # One pusher per VM (both gunicorn workers used to push → 2× the
    # director's inbound peer_status traffic for no extra freshness).
    _sf = _acquire_single_flight('peer_status_push')
    _last_push_ts = 0.0
    self_info = {'id': _config.self_id(), 'director_url': _config.PRIMARY_URL}
    director_url = _config.PRIMARY_URL
    while True:
        try:
            time.sleep(PEER_PUSH_INTERVAL_S)
            # Cache-only running peers: 60 s cadence (skip alternate ticks).
            if (_PEER_PUSH_LAST_STATE in ('running', 'processing')
                    and _PEER_PUSH_LAST_CACHE_ONLY
                    and (time.time() - _last_push_ts) < PEER_PUSH_INTERVAL_CACHE_S - 2):
                continue
            # Build payload from local progress.json + bandwidth.
            try:
                pf = Path('data/austria_processor/progress.json')
                status = json.loads(pf.read_text()) if pf.exists() else {}
            except Exception:
                status = {}
            # Mirror the /processing/status route's liveness override:
            # if the processor isn't actually running, flip state to
            # 'stopped' AND blank out warning_rates. Without this, the
            # last-saved sliding-window rates from before the processor
            # exited keep getting pushed to the director, which counts
            # them in the fleet capacity factor and pins capacity off
            # 100% even after the underlying processor is long gone.
            try:
                import subprocess as _sp_chk
                _alive = _sp_chk.run(
                    ['pgrep', '-f', 'austria_processor.py'],
                    capture_output=True, timeout=2,
                ).returncode == 0
            except Exception:
                _alive = True  # fail-safe: don't lie about state
            if not _alive:
                # Any non-terminal state (running, processing, or any of
                # the paused_* states) implies a live processor. If the
                # processor is gone, the pause-probe loop is also gone —
                # so the peer can never recover on its own. Flip to
                # 'stopped' so the director knows the peer needs a kick.
                _live_states = ('running', 'processing',
                                'paused_zenodo', 'paused_copernicus',
                                'paused_disk')
                if status.get('state') in _live_states:
                    status['state'] = 'stopped'
                # Blank rates so the director's fleet-max stops
                # counting a dead processor.
                status['warning_rates'] = {
                    'bev': {'1m': 0.0, '5m': 0.0, '10m': 0.0},
                    'zenodo': {'1m': 0.0, '5m': 0.0, '10m': 0.0},
                    'copernicus': {'1m': 0.0, '5m': 0.0, '10m': 0.0},
                }
            # Enrich the pushed status so the director gets fields that
            # /api/v1/processing/status normally synthesises but which are
            # never written into progress.json by the processor.
            #   - git_commit: required for the dashboard versions: line
            #     and rollout tracking; without it the director only
            #     recovers commits via the merged-log fallback (which
            #     misses peers that haven't received a graceful/hard
            #     update event in the last 24h).
            #   - region / instance: handy for at-a-glance peer
            #     identification on the fleet view.
            try:
                if not (status.get('git_commit') or '').strip():
                    status['git_commit'] = _GIT_COMMIT
                status.setdefault('region', _REGION)
                status.setdefault('instance',
                                  os.environ.get('INSTANCE_ID', _config.self_id()))
            except Exception:
                pass
            # Fresh host CPU/steal/iowait telemetry on every push. The
            # processor only writes system.* while it's running; idle
            # peers would otherwise show stale or no perf signal at
            # all. This costs ~200 bytes per push and gives the
            # director a continuous fleet-wide view of which exe.dev
            # resource pool each peer landed on. See host_telemetry.py.
            try:
                import host_telemetry as _ht
                _snap = _ht.cpu_snapshot('push')
                _summ = _ht.perf_summary('push')
                # host_profile is static, but cheap (~110 B) — we now
                # ship it on every *full* push (heartbeats still omit it
                # via the slim payload path below). The previous
                # send-once-per-process gate broke the director
                # resource-pool view whenever the primary restarted: its
                # push cache was empty but peers thought they'd already
                # sent, so the fleet_cpu pool histogram rendered '?'
                # until each peer's gunicorn was bounced. Sending every
                # full push (≤ every PEER_PUSH_INTERVAL_IDLE_S for idle
                # peers, every 30 s for busy peers) costs ~250 B/peer/min
                # at steady state and self-heals after any director
                # failover.
                _host = _ht.host_profile()
                _sysd = dict(status.get('system') or {})
                # Disk is only written into progress.json while the
                # processor runs, so an idle peer would push the value
                # frozen at its last KG (at123 showed 3.0 GB "disk
                # pressure" for days while actually at 14.9 GB). Refresh
                # it live on every push; statvfs is ~free.
                try:
                    _st = os.statvfs('/')
                    _fg = (_st.f_bavail * _st.f_frsize) / (1024 ** 3)
                    _tg = (_st.f_blocks * _st.f_frsize) / (1024 ** 3)
                    _sysd['disk_free_gb'] = round(_fg, 1)
                    if _tg:
                        _sysd['disk_used_pct'] = round(100 * (1 - _fg / _tg), 1)
                except Exception:
                    pass
                if _snap:
                    _sysd.setdefault('cpu_user', _snap['user'])
                    _sysd.setdefault('cpu_system', _snap['system'])
                    _sysd.setdefault('cpu_iowait', _snap['iowait'])
                    _sysd.setdefault('cpu_steal', _snap['steal'])
                    _sysd.setdefault('cpu_total', _snap['total_pct'])
                if _summ:
                    # Push-channel perf summary is *always* fresher than
                    # the processor-channel one (push runs every 30 s
                    # regardless of KG state). Prefer it.
                    _sysd['perf'] = _summ
                if _host:
                    _sysd['host'] = _host
                if _sysd:
                    status['system'] = _sysd
            except Exception:
                pass
            try:
                bw = _pd.get_local_bandwidth()
            except Exception:
                bw = None
            # BEV proxy-pool slim summary (~200 B). Shipped on every
            # push (full + slim heartbeat) so the director can render a
            # fleet_proxy: line in /process.txt without a separate
            # /api/v1/info poll. summary() excludes the per-entry list
            # (kept for /api/v1/info) to bound payload size.
            try:
                import bev_proxy as _bp
                status['proxy_pool'] = _bp.summary()
            except Exception:
                pass
            # v2.4 bevdirect tooling readiness (binary + ne_cells package;
            # no server probe — cheap).  Director counts fleet readiness
            # before/while switching ``ne_source`` to ``bevdirect``.
            try:
                import ne_h3 as _neh
                _bd = _neh.bevdirect_ready(probe_server=False)
                status['ne_tooling'] = {'binary': bool(_bd.get('binary')),
                                        'package': bool(_bd.get('package')),
                                        'tag': _bd.get('tag'), 'bin': _bd.get('binary_version')}
            except Exception:
                pass
            # VTC pilot telemetry (docs/vct-pilot.md): ~250 B, only when the
            # peer has ever run the pilot or is switched on, so the other
            # 50 peers' pushes don't grow.
            try:
                import vct_pilot as _vct
                if _vct.enabled() or _vct.LOG_FILE.exists():
                    status['vct_pilot'] = _vct.summary()
                else:
                    # ~40 B stub: ``ne_source`` present == this code knows
                    # the NEC1+NEO1 path (the director keys peer
                    # eligibility on it).
                    import ne_h3 as _neh2
                    status['vct_pilot'] = {'enabled': False, 'n_24h': 0, 'ok_24h': 0,
                                           'ne_source': _neh2.ne_source(),
                                           'tooling': bool((status.get('ne_tooling') or {}).get('binary')
                                                           and (status.get('ne_tooling') or {}).get('package'))}
            except Exception:
                pass
            # v2 upgrade strikes (peer-local v2_upgrade_failed.json) so the
            # director can union them fleet-wide — otherwise a code that
            # failed verify on peer A is re-dispatched to peer B. Full
            # pushes only (dropped from the slim heartbeat below); ~40 B
            # per struck code, capped.
            try:
                _vf = Path('data/austria_processor/v2_upgrade_failed.json')
                if _vf.exists():
                    _vd = json.loads(_vf.read_text())
                    if isinstance(_vd, dict):
                        status['v2_strikes'] = {
                            str(c): int((e or {}).get('n', 0))
                            for c, e in list(_vd.items())[:500]
                            if int((e or {}).get('n', 0)) > 0}
                        # Codes whose v1 full GPKG a v2 upgrade found *gone*
                        # (deposition alive, file missing / 404). Director
                        # verifies + auto-requeues (v2_regen). ~60 B each.
                        _gone = {}
                        for c, e in _vd.items():
                            _rs = str((e or {}).get('reason') or '')
                            # ``… 404 during Zenodo-degraded circuit`` = the
                            # deferred (no-strike) flavour. Lossy is the
                            # steady state since Oct 2026, so without this
                            # a gone _full_gpkg never became a candidate
                            # and the code was re-dispatched + deferred
                            # every ~2 h forever (67105: 9×/48 h). The
                            # director verifies against the deposition
                            # API before acting, so a transient 404 is
                            # just dismissed there.
                            if 'gone from Zenodo' in _rs:
                                _sep = ' gone from Zenodo'
                            elif ' 404 during Zenodo-degraded circuit' in _rs:
                                _sep = ' 404 during Zenodo-degraded circuit'
                            else:
                                continue
                            # ``<code>_json gone …`` or ``<code>_full_gpkg gone …``
                            _key = _rs.split(_sep, 1)[0].strip()
                            if not _key.startswith(str(c)):
                                _key = f'{c}_full_gpkg'
                            _gone[str(c)] = {'ts': str((e or {}).get('ts') or ''), 'key': _key}
                        if _gone:
                            status['v2_gone'] = dict(list(_gone.items())[:100])
            except Exception:
                pass
            try:
                peer_id = (self_info or {}).get('id') or ''
            except Exception:
                peer_id = ''
            if not peer_id:
                continue
            hdrs = _pd._admin_headers()
            # Bandwidth-saver: if the peer is steady-state idle and
            # we sent a full push recently, skip this tick. A peer in
            # active processing always pushes (state churns every few
            # seconds via current_kg.step_detail).
            _state_now = (status.get('state') or '').strip().lower()
            _idle_states = (
                'idle', 'stopped', 'parked', 'complete',
                'paused_zenodo', 'paused_copernicus', 'paused_disk',
            )
            _now = time.time()
            _force_full = (
                _state_now != _PEER_PUSH_LAST_STATE
                or (_now - _PEER_PUSH_LAST_FULL_TS)
                >= PEER_PUSH_INTERVAL_IDLE_S
                or _state_now not in _idle_states
            )
            if not _force_full and _state_now in _idle_states:
                # Send a tiny heartbeat-only payload (no recent_log,
                # no manifest fields) so the director's freshness
                # window doesn't mark us stale. This keeps us under
                # ~400 bytes per tick instead of ~3.6 KB.
                # Slim heartbeat: keep only the perf fields that are
                # *cheap* and *useful* for the resource-pool view, drop
                # the rest. ~300 B vs ~3.6 KB for a full status.
                # 'host' is excluded — sent once per process via the
                # host_profile_if_unsent() gate above; resending it on
                # every idle heartbeat would defeat the gate.
                _slim = {
                    'state': status.get('state'),
                    'cache_only': status.get('cache_only'),
                    'model_version': status.get('model_version'),
                    'v2_upgrade': status.get('v2_upgrade'),
                    'v2_upgraded': status.get('v2_upgraded'),
                    'v2_fast': status.get('v2_fast'),
                    'git_commit': status.get('git_commit'),
                    'region': status.get('region'),
                    'instance': status.get('instance'),
                    'warning_rates': status.get('warning_rates'),
                    'proxy_pool': status.get('proxy_pool'),
                    # ~60 B: idle peers (HA shadow, parked, between KGs)
                    # otherwise vanish from the ``ne:`` bevdirect_ready
                    # denominator for as long as they stay idle (at202
                    # made the fleet read 49, not 50, Oct 2026).
                    'ne_tooling': status.get('ne_tooling'),
                    # repair probe report (director finalises the probe
                    # from it; ~200 B, only present after a probe run)
                    'repair_probe': status.get('repair_probe'),
                    # ~40 B stub (ne_source marker) so idle peers stay eligible
                    'vct_pilot': ({k: (status.get('vct_pilot') or {}).get(k)
                                   for k in ('enabled', 'ne_source', 'tooling')}
                                  if status.get('vct_pilot') else None),
                    '_heartbeat': True,
                    'system': {
                        k: (status.get('system') or {}).get(k)
                        for k in ('cpu_steal', 'cpu_iowait', 'cpu_total',
                                  'perf', 'load_1m', 'cpu_pct', 'ram_pct',
                                  'disk_free_gb')
                        if (status.get('system') or {}).get(k) is not None
                    },
                }
                payload = {'peer_id': peer_id, 'status': _slim,
                           'bandwidth': bw}
            else:
                # recent_log delta: only lines newer than what the
                # director acked holding for us (~70 % of a full push
                # was the 200-line ring re-sent every 30 s).
                _wm = _PEER_PUSH_ACK_LOG_WM
                _rl = status.get('recent_log')
                if _wm and isinstance(_rl, list):
                    _new_rl = [e for e in _rl
                               if isinstance(e, dict) and (e.get('ts') or '') >= _wm]
                    if len(_new_rl) < len(_rl):
                        status = dict(status)
                        status['recent_log'] = _new_rl
                        status['recent_log_delta'] = _wm
                payload = {'peer_id': peer_id, 'status': status,
                           'bandwidth': bw}
                _PEER_PUSH_LAST_FULL_TS = _now
                _PEER_PUSH_LAST_STATE = _state_now
            _PEER_PUSH_LAST_CACHE_ONLY = bool(status.get('cache_only'))
            # Gzip the body unconditionally — status payloads
            # compress to ~25 % of source. Director endpoint
            # transparently handles Content-Encoding: gzip
            # (Flask/Werkzeug auto-decompress when content-encoding
            # header set).
            try:
                raw = json.dumps(payload).encode('utf-8')
                body = _gz.compress(raw)
                hdrs2 = dict(hdrs)
                hdrs2['Content-Encoding'] = 'gzip'
                hdrs2['Content-Type'] = 'application/json'
                _resp = _req.post(
                    director_url.rstrip('/') + '/api/v1/director/peer_status',
                    data=body,
                    timeout=PEER_PUSH_TIMEOUT_S,
                    headers=hdrs2,
                )
                _last_push_ts = time.time()
                try:
                    _ack = _resp.json() if _resp.ok else {}
                    _PEER_PUSH_ACK_LOG_WM = (_ack or {}).get('recent_log_wm') or None
                    _zp = (_ack or {}).get('zput')
                    if isinstance(_zp, dict) and 'floor' in _zp:
                        _store_fleet_put(_zp)
                except Exception:
                    _PEER_PUSH_ACK_LOG_WM = None
                if not _resp.ok:
                    _PEER_PUSH_ACK_LOG_WM = None
            except Exception as e:
                _PEER_PUSH_ACK_LOG_WM = None
                log.debug('peer status push failed: %s', e)
        except Exception as e:
            log.debug('peer status push loop: %s', e)
            time.sleep(PEER_PUSH_INTERVAL_S)


_start_bg(_peer_status_push_loop, name='peer-status-push')


# === SECTION: Role-data eviction (free disk on demoted peers) ===
#
# The per-KG JSON corpus and search_index.db are only needed by:
#   - the **primary** (canonical home for search/dashboard)
#   - the **current director** (peer_director consults the index for
#     cache-ready KGs, KG splits, etc.)
#
# NOT the shadow (as of Jul 2026, commit 84a123c): the shadow only stages
# the small snapshot state; replicating the ~5-7 GB corpus filled its
# 24.5 GB disk and caused the shadow-election <-> disk-eviction death
# loop. See _is_keep_role_data() for the full story.
#
# A peer that *was* director (e.g. at17 after handback) accumulates the
# full JSON corpus + search_index.db (~5–10 GB on a fully-built fleet).
# When such a peer is demoted, that data becomes dead weight and triggers
# disk-pressure eviction of expensive Copernicus tile caches.
#
# Policy:
#   1. Every tick, classify our role (primary / director / other).
#   2. If "other", record the demotion timestamp in role_demoted_at.
#   3. After ROLE_EVICT_GRACE_SECONDS (1h) of continuous demotion, delete
#      data/austria_processor/json/*.json and data/search_index.db*.
#   4. Skip the JSON peer-sync download and the index rebuild on demoted
#      peers (so we don't immediately re-fetch what we just freed).
#   5. Promotion clears the timestamp; data starts replenishing via
#      _sync_peer_data on the next tick.
#
# The primary (id=='primary') is *always* kept-role, even when it is not
# currently the director. This guarantees the search index has a stable
# home that survives any failover.

ROLE_EVICT_GRACE_SECONDS = 3600        # 1h grace before purging
ROLE_EVICT_TICK_SECONDS = 600          # check every 10 min
# Never purge a JSON younger than this. The processor writes
# ``json/<code>.json`` (the v1-shaped completion marker) BEFORE it streams
# light_v2 → ne_h3b → json_v2 → json to Zenodo, so on a demoted peer the
# 10-min purge tick landed inside that multi-minute window and deleted the
# marker before upload on ~half of all fresh v2.4 KGs (Oct 2026: 413 codes
# with light_v2+json_v2+full but no ``_json`` → re-run from scratch).
# Eviction is about the role-era corpus (thousands of old files), not the
# handful written by the running KG.
ROLE_EVICT_JSON_MIN_AGE_S = 24 * 3600
_ROLE_DEMOTED_AT_FILE = Path('data/austria_processor/role_demoted_at')
# Non-primary peers that get promoted (become director) defer building
# the search index for this long. The index build pulls ~8000 KG JSONs into
# memory and a freshly-promoted director under load (already churning on
# director-loop work, peer fan-out, snapshot PUTs) is the worst possible
# moment to also rebuild a 5 GB FTS+R-tree index. Without this delay we
# observed a 3.4 GB worker on at40 + load avg 6.87 + every non-heartbeat
# request timing out for ~30 minutes (the at40 wedge of 2026-05-07).
# Primary is unaffected (it always keeps the index).
ROLE_INDEX_BUILD_DELAY_S = 1800        # 30 min after non-primary promotion
_ROLE_PROMOTED_AT_FILE = Path('data/austria_processor/role_promoted_at')


def _is_primary_self() -> bool:
    """Cheap check: are we the primary / director instance (``config``)?"""
    return _config.is_director()


_is_primary_self_cached = _is_primary_self


def _record_promotion_if_needed() -> None:
    """Stamp ``role_promoted_at`` when a non-primary peer first becomes
    keep-role (becomes director). Cleared on demotion. Used to defer
    the search-index build by ``ROLE_INDEX_BUILD_DELAY_S`` so the spike
    in memory + CPU doesn't land on top of director-takeover load.
    """
    if _is_primary_self():
        # Primary always keeps the index; no promotion concept applies.
        try:
            if _ROLE_PROMOTED_AT_FILE.exists():
                _ROLE_PROMOTED_AT_FILE.unlink()
        except Exception:
            pass
        return
    try:
        keep = _is_keep_role_data()
    except Exception:
        return
    if keep:
        try:
            if not _ROLE_PROMOTED_AT_FILE.exists():
                _ROLE_PROMOTED_AT_FILE.parent.mkdir(parents=True, exist_ok=True)
                _ROLE_PROMOTED_AT_FILE.write_text(str(int(time.time())))
                log.info('Role: promoted to keep-role; deferring search-index '
                         'build for %ds', ROLE_INDEX_BUILD_DELAY_S)
        except Exception as e:
            log.debug('record_promotion: %s', e)
    else:
        # Demoted: clear the promotion stamp.
        try:
            if _ROLE_PROMOTED_AT_FILE.exists():
                _ROLE_PROMOTED_AT_FILE.unlink()
        except Exception:
            pass


def _index_build_deferred() -> tuple[bool, int]:
    """Return (deferred, seconds_remaining).

    Deferred when:
      - we are NOT primary, AND
      - we have a ``role_promoted_at`` stamp younger than
        ``ROLE_INDEX_BUILD_DELAY_S``.

    Primary always returns (False, 0). Demoted peers (no promotion stamp)
    also return (False, 0) — they're handled by ``_is_keep_role_data``
    upstream.
    """
    if _is_primary_self():
        return False, 0
    try:
        if not _ROLE_PROMOTED_AT_FILE.exists():
            return False, 0
        promoted_at = int(_ROLE_PROMOTED_AT_FILE.read_text().strip() or 0)
    except Exception:
        return False, 0
    age = int(time.time()) - promoted_at
    if age < ROLE_INDEX_BUILD_DELAY_S:
        return True, ROLE_INDEX_BUILD_DELAY_S - age
    return False, 0


def _is_keep_role_data() -> bool:
    """Return True iff this VM should retain the FULL JSON corpus + index.

    Keep (full-corpus role) when:
      - we are the primary (canonical home, regardless of director state)
      - we are the current director (running peer_director loop — it serves
        the search index / dashboard and must be able to answer queries)

    NOT the shadow. As of Jul 2026 the designated shadow deliberately does
    **not** replicate the ~5–7 GB JSON corpus. The fleet's VMs all have
    24.5 GB disks with only ~5–7 GB free steady-state, and the corpus has
    grown to fill that headroom. When the shadow downloaded the full corpus
    it filled its own disk to 0 GB, aborting the in-flight KG mid-copernicus
    (burning credentials), failing GPKG writes and returning srv 500s (the
    shadow-push http_500). That, combined with the shadow election
    ping-ponging between two peers as each one filled its disk and got
    rejected by the low-disk gate, produced a shadow-election ↔
    disk-eviction death loop that stalled fleet progress for ~28 h
    (Jul 1–3 2026).

    A shadow only needs the small snapshot state (director snapshot files,
    pushed every ~30 s independently of this function) plus the manifest
    merge (~370 KB, which _sync_peer_data does regardless of keep-role).
    On a REAL promotion the ex-shadow becomes director → keep-role here →
    _sync_peer_data replenishes the corpus and the deferred index build
    (ROLE_INDEX_BUILD_DELAY_S) runs; the Zenodo manifest backfill (admin/backfill_jsons_from_manifest) fills
    any gap. The manifest is the catch-up substrate, so a promoted shadow
    has an instantly-correct view of what's already on Zenodo.
    """
    try:
        if _config.is_director():
            return True
        if False:
            # Interim director on a small disk (2026-09-30: at240, 24.5 GB,
            # died disk-full after pulling the 9-12 GB JSON corpus as
            # director). The corpus is only a *guard* input for the
            # director (search-index processed flags; every consumer is
            # try/except-degradable) — never pull it onto a disk that
            # can't hold it. Gate on TOTAL disk size, not free space:
            # a free-space gate flips as the corpus grows and recreates
            # the eviction death loop.
            return _disk_total_gb() >= ROLE_CORPUS_MIN_DISK_GB
    except Exception as e:
        log.debug('keep-role check failed (assuming keep): %s', e)
        return True   # fail-safe: never delete on uncertainty
    return False


ROLE_CORPUS_MIN_DISK_GB = 40.0   # director keeps JSON corpus only on disks ≥ this


def _disk_total_gb(path: str = '/') -> float:
    try:
        import shutil as _sh
        return _sh.disk_usage(path).total / (1024 ** 3)
    except Exception:
        return 0.0


def _shrink_feedback_db_after_purge() -> dict:
    """Drop the *derived* bulk of ``data/feedback.sqlite`` on a peer that
    just lost keep-role.

    The flags table (and, on legacy v1 files, the fat ``objects`` mirror)
    is regenerable from the KG JSONs — which we have just deleted — so
    keeping it on a 24.5 GB peer disk is pure waste. Sep 2026: at117
    (shadow) carried an 11 GB legacy feedback.sqlite from an earlier
    director stint and hit ``Disk critically low`` while the eviction
    policy reported it clean. ``feedback`` / ``feedback_events`` are the
    only primary rows; ``feedback_db.rebuild`` carries them over into a
    fresh slim file (json dir is empty → instant), and we drop the
    ``.v1.bak`` it leaves behind because the whole point is disk.
    """
    out = {'feedback_db_before_mb': 0.0, 'feedback_db_after_mb': 0.0}
    try:
        p = feedback_db.DB_PATH
        if not p.exists():
            return out
        before = p.stat().st_size
        out['feedback_db_before_mb'] = round(before / (1024 ** 2), 1)
        if before < 64 * 1024 ** 2:
            out['feedback_db_after_mb'] = out['feedback_db_before_mb']
            return out
        feedback_db.rebuild()
        for bak in (p.with_suffix('.sqlite.v1.bak'),
                    Path(str(p.with_suffix('.sqlite.v1.bak')) + '-wal'),
                    Path(str(p.with_suffix('.sqlite.v1.bak')) + '-shm')):
            bak.unlink(missing_ok=True)
        out['feedback_db_after_mb'] = round(p.stat().st_size / (1024 ** 2), 1)
        log.warning('Role-data eviction: feedback.sqlite shrunk %.1f → %.1f MB',
                    out['feedback_db_before_mb'], out['feedback_db_after_mb'])
    except Exception as e:
        log.warning('Role-data eviction: feedback.sqlite shrink failed: %s', e)
        out['feedback_db_err'] = str(e)
    return out


def _role_data_eviction_tick() -> dict:
    """Single tick of the role-data eviction policy. Returns a status dict."""
    # Keep promotion stamp current FIRST so _index_build_deferred() reflects
    # state before any other consumer reads it this tick.
    try:
        _record_promotion_if_needed()
    except Exception:
        pass
    keep = _is_keep_role_data()
    now = time.time()
    json_dir = Path('data/austria_processor/json')
    idx_path = Path('data/search_index.db')
    status = {
        'keep_role': keep,
        'demoted_at': None,
        'grace_remaining_s': None,
        'purged': False,
        'json_count': 0,
        'index_size_mb': 0.0,
    }
    try:
        if json_dir.exists():
            status['json_count'] = sum(1 for _ in json_dir.glob('*.json'))
        if idx_path.exists():
            status['index_size_mb'] = round(idx_path.stat().st_size / (1024 ** 2), 1)
    except Exception:
        pass
    if keep:
        # Clear any stale demotion marker.
        try:
            if _ROLE_DEMOTED_AT_FILE.exists():
                _ROLE_DEMOTED_AT_FILE.unlink()
                log.info('Role-data eviction: cleared demotion marker (we are keep-role again)')
        except Exception:
            pass
        return status
    # Demoted. Stamp timestamp on first observation.
    try:
        if not _ROLE_DEMOTED_AT_FILE.exists():
            _ROLE_DEMOTED_AT_FILE.parent.mkdir(parents=True, exist_ok=True)
            _ROLE_DEMOTED_AT_FILE.write_text(str(int(now)))
            log.info('Role-data eviction: demoted; will purge JSON+index after %ds grace',
                     ROLE_EVICT_GRACE_SECONDS)
        demoted_at = int(_ROLE_DEMOTED_AT_FILE.read_text().strip() or now)
    except Exception:
        demoted_at = int(now)
    status['demoted_at'] = demoted_at
    status['grace_remaining_s'] = max(0, ROLE_EVICT_GRACE_SECONDS - int(now - demoted_at))
    if now - demoted_at < ROLE_EVICT_GRACE_SECONDS:
        return status
    # Grace expired — purge.
    n_purged = 0
    purged_bytes = 0
    n_kept_fresh = 0
    try:
        if json_dir.exists():
            for f in list(json_dir.glob('*.json')):
                try:
                    st = f.stat()
                    if now - st.st_mtime < ROLE_EVICT_JSON_MIN_AGE_S:
                        n_kept_fresh += 1   # in-flight completion marker
                        continue
                    purged_bytes += st.st_size
                    f.unlink()
                    n_purged += 1
                except Exception:
                    pass
    except Exception as e:
        log.warning('Role-data eviction: JSON purge failed: %s', e)
    for sfx in ('', '-wal', '-shm', '-journal'):
        p = Path(f'{idx_path}{sfx}')
        try:
            if p.exists():
                purged_bytes += p.stat().st_size
                p.unlink()
        except Exception as e:
            log.warning('Role-data eviction: %s purge failed: %s', p, e)
    if n_purged or purged_bytes:
        log.warning('Role-data eviction: purged %d JSONs + index (%.1f MB freed, %d fresh kept)',
                    n_purged, purged_bytes / (1024 ** 2), n_kept_fresh)
    status['purged'] = True
    status.update(_shrink_feedback_db_after_purge())
    status['purged_count'] = n_purged
    status['purged_mb'] = round(purged_bytes / (1024 ** 2), 1)
    return status


def _role_data_eviction_loop():
    time.sleep(60)   # let role/identity settle after boot
    while True:
        try:
            _role_data_eviction_tick()
        except Exception as e:
            log.warning('Role-data eviction tick failed: %s', e)
        time.sleep(ROLE_EVICT_TICK_SECONDS)


_start_bg(_role_data_eviction_loop, name='role-data-evict')


MAX_AREA_SQM = 25_000_000  # 25 km²
MAX_INPUT_FEATURES = 5_000        # features per request geometry (before union)
MAX_INPUT_VERTICES = 500_000      # total vertices per request geometry

# === SECTION: Processing queue (semaphore for concurrent heavy tasks) ===
_TASK_SEMAPHORE = threading.Semaphore(2)   # max 2 concurrent heavy tasks
_TASK_QUEUE_LOCK = threading.Lock()
_TASK_QUEUE_SIZE = 0  # current waiting count
MAX_QUEUE_SIZE = 4    # reject if more than 4 waiting


def _height_class(h):
    """Classify height (m) into a forestry-relevant height class string."""
    if h is None or h < 0.5:
        return 'ground'
    if h < 2:
        return 'low (<2m)'
    if h < 5:
        return 'shrub (2-5m)'
    if h < 10:
        return 'young (5-10m)'
    if h < 15:
        return 'pole (10-15m)'
    if h < 20:
        return 'mid (15-20m)'
    if h < 25:
        return 'mature (20-25m)'
    if h < 30:
        return 'tall (25-30m)'
    if h < 35:
        return 'very tall (30-35m)'
    if h < 40:
        return 'old growth (35-40m)'
    return 'old growth (40m+)'

def _parse_height_filter(params: dict):
    """Parse height filter params. Returns a filter function or None.

    Supports:
      height_min=X          → height >= X  (shorthand: height_op=gt)
      height_max=X          → height <= X  (shorthand: height_op=lt)
      height_min=X&height_max=Y → X <= height <= Y  (shorthand: height_op=between)
      height_op=gt&height_min=X   → height > X  (alias for consistency)
      height_op=lt&height_max=X   → height < X
      height_op=between&height_min=X&height_max=Y
    """
    h_min = params.get('height_min')
    h_max = params.get('height_max')
    h_op = (params.get('height_op') or '').lower().strip()

    if h_min is not None:
        try:
            h_min = float(h_min)
        except (ValueError, TypeError):
            h_min = None
    if h_max is not None:
        try:
            h_max = float(h_max)
        except (ValueError, TypeError):
            h_max = None

    if h_min is None and h_max is None:
        return None

    # Infer operator from which params are present
    if not h_op:
        if h_min is not None and h_max is not None:
            h_op = 'between'
        elif h_min is not None:
            h_op = 'gt'
        elif h_max is not None:
            h_op = 'lt'

    if h_op == 'gt' and h_min is not None:
        return lambda h: (h or 0) >= h_min
    elif h_op == 'lt' and h_max is not None:
        return lambda h: (h or 0) <= h_max
    elif h_op == 'between' and h_min is not None and h_max is not None:
        return lambda h: h_min <= (h or 0) <= h_max
    return None


def _apply_height_filter_features(features: list, params: dict) -> list:
    """Apply height filter to a list of GeoJSON feature dicts."""
    hf = _parse_height_filter(params)
    if not hf:
        return features
    return [f for f in features
            if hf(f.get('properties', {}).get('height_max_m')
                  or f.get('properties', {}).get('height_after_m') or 0)]


def _apply_height_filter_objects(objects: list, params: dict) -> list:
    """Apply height filter to a list of segment objects (with .height_max)."""
    hf = _parse_height_filter(params)
    if not hf:
        return objects
    return [o for o in objects if hf(o.height_max)]


# === SECTION: Async task system (file-backed progress + result storage) ===
_PROGRESS_DIR = _config.RUNTIME_DIR / 'segment_progress'
_PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
_RESULTS_DIR = _config.RUNTIME_DIR / 'segment_results'
_RESULTS_DIR.mkdir(parents=True, exist_ok=True)


def _safe_child(root, name: str, suffix: str = '') -> Path:
    """``root/<secure_filename(name)><suffix>`` with a resolved-prefix check.
    Raises ValueError when the name is empty after sanitising or the resolved
    path escapes ``root`` (symlinks included)."""
    from werkzeug.utils import secure_filename
    safe = secure_filename(str(name or ''))
    if not safe or safe != str(name):
        raise ValueError('invalid name')
    root_r = Path(root).resolve()
    p = (root_r / f'{safe}{suffix}').resolve()
    if p.parent != root_r:
        raise ValueError('path escapes root')
    return p


def _outbound_url_ok(url: str, allow_private: bool = False, allow_list=None) -> tuple[bool, str]:
    """SSRF guard for URLs that come from request parameters: http(s) only,
    hostname on ``allow_list`` (default ``config.OUTBOUND_ALLOWED_HOSTS``;
    ``None`` → any public host), and every resolved address must be global
    (no loopback / private / link-local / multicast).  ``allow_private``
    permits RFC1918 addresses (LAN peers) but never loopback.
    Returns ``(ok, reason)``."""
    import ipaddress as _ipa
    import socket as _socket
    from urllib.parse import urlsplit
    try:
        u = urlsplit(url)
    except Exception:
        return False, 'unparseable url'
    if u.scheme not in ('http', 'https') or not u.hostname:
        return False, 'scheme must be http(s)'
    host = u.hostname.lower().rstrip('.')
    if allow_list is not None and host not in {h.lower() for h in allow_list}:
        return False, f'host {host} not allowed'
    try:
        infos = _socket.getaddrinfo(host, u.port or (443 if u.scheme == 'https' else 80),
                                    proto=_socket.IPPROTO_TCP)
    except Exception:
        return False, f'cannot resolve {host}'
    if not infos:
        return False, f'cannot resolve {host}'
    for info in infos:
        ip = _ipa.ip_address(info[4][0])
        if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
            return False, f'{host} resolves to a forbidden address'
        if ip.is_private and not allow_private:
            return False, f'{host} resolves to a private address'
    return True, ''


def _safe_send_file(path, root, **kw):
    """send_file() restricted to files below ``root`` (resolved-prefix check)."""
    root_r = Path(root).resolve()
    p = Path(path).resolve()
    if root_r not in p.parents:
        return jsonify({'error': 'not_found'}), 404
    return send_file(str(p), **kw)

def _progress_set(task_id: str, step: str, detail: str = "", fetch: dict | None = None,
                  progress: float | None = None):
    """Update progress for a running segment task.

    ``fetch`` — structured ``zenodo_fetch`` state (bytes_done/total, pct,
    rate_mbps, eta_s, files_done/total, …) while the step is waiting on a
    Zenodo download; surfaced verbatim by ``/api/v1/segment/progress`` so
    clients can draw a real bar instead of a spinner.  ``progress`` — an
    explicit 0..1 fraction for the step (defaults to fetch.pct/100).
    """
    if not task_id:
        return
    p = _PROGRESS_DIR / f"{task_id}.json"
    try:
        t0, pid = 0.0, os.getpid()
        if p.exists():
            try:
                _old = json.loads(p.read_text())
                t0 = _old.get('t0', 0.0)
                pid = _old.get('pid') or pid
            except Exception:
                pass
        d = dict(step=step, detail=detail, t0=t0, updated=time.time(), pid=pid)
        if fetch:
            keep = ('status', 'label', 'file', 'bytes_done', 'bytes_total', 'pct', 'rate_mbps',
                    'eta_s', 'elapsed_s', 'attempt', 'files_done', 'files_total', 'files_failed',
                    'active', 'error', 'source')
            d['fetch'] = {k: fetch[k] for k in keep if k in fetch}
            if progress is None and fetch.get('pct') is not None:
                progress = float(fetch['pct']) / 100.0
        if progress is not None:
            d['progress'] = round(max(0.0, min(1.0, float(progress))), 4)
        tmp = p.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(d))
        tmp.replace(p)
    except Exception:
        pass


def _bind_fetch_progress(task_id: str, step: str = 'download'):
    """Route every ``zenodo_fetch`` download on the current thread into the
    task's progress file (call at the top of an async task worker)."""
    import zenodo_fetch
    if not task_id:
        zenodo_fetch.set_hook(None)
        return
    zenodo_fetch.set_hook(lambda st: _progress_set(task_id, step, st.get('detail', ''), fetch=st))

def _progress_start(task_id: str, keep_t0: bool = False):
    if not task_id:
        return
    p = _PROGRESS_DIR / f"{task_id}.json"
    t0 = time.time()
    if p.exists():
        try:
            _old = json.loads(p.read_text())
            if keep_t0 or _old.get('step') == 'resuming':   # worker re-entry after a resume
                t0 = _old.get('t0') or t0
        except Exception:
            pass
    p.write_text(json.dumps(dict(step='starting', detail='', t0=t0, updated=time.time(),
                                 pid=os.getpid())))


# --- Orphaned-task recovery -------------------------------------------------
# Async workers are daemon threads inside a gunicorn worker: a ``systemctl
# restart srv`` (deploys!) or an OOM kill leaves the progress file frozen on
# its last step and the client polling forever ("stuck at 147 s").  The
# request is therefore persisted as ``<task>.req.json`` and a task whose
# recorded ``pid`` is no longer a live gunicorn worker is re-run (same task
# id, so the client's poll loop / localStorage resume just keeps working) —
# lazily on the next progress poll and once on srv start-up.
_TASK_RESUME_MAX = 2


def _save_task_request(task_id: str, kind: str, features: list, params: dict,
                       geometry_text: str = ''):
    if not task_id:
        return
    try:
        from shapely.geometry import mapping
        feats = []
        for f in features:
            g = f.get('geometry')
            feats.append({'geometry': mapping(g) if hasattr(g, 'geom_type') else g,
                          'properties': f.get('properties') or {}})
        clean = {k: v for k, v in params.items() if isinstance(v, (str, int, float, bool, list, dict, type(None)))}
        d = {'task_id': task_id, 'kind': kind, 'features': feats, 'params': clean,
             'geometry_text': geometry_text, 'created': time.time(), 'resumes': 0}
        p = _PROGRESS_DIR / f"{task_id}.req.json"
        tmp = p.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(d))
        tmp.replace(p)
    except Exception as e:
        log.warning('task %s: request not persisted (%s)', task_id, e)


def _pid_is_worker(pid) -> bool:
    try:
        pid = int(pid or 0)
        if pid <= 0:
            return False
        cmd = Path(f'/proc/{pid}/cmdline').read_bytes()
        return b'gunicorn' in cmd or b'app:app' in cmd or pid == os.getpid()
    except Exception:
        return False


def _task_orphaned(info: dict) -> bool:
    step = info.get('step', '')
    if step in ('done', 'error', ''):
        return False
    return not _pid_is_worker(info.get('pid'))


def _resume_task(task_id: str, info: dict | None = None) -> bool:
    """Re-run an orphaned async task in this process.  Returns True when a
    worker thread was started (or the task is already being resumed)."""
    import fcntl
    rp = _PROGRESS_DIR / f"{task_id}.req.json"
    if not rp.exists():
        _progress_error(task_id, 'Server restarted while this analysis was running — please run it again.')
        return False
    try:
        with open(rp, 'r+') as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            req = json.load(fh)
            # re-read progress under the lock: another worker may have resumed it already
            try:
                cur = json.loads((_PROGRESS_DIR / f"{task_id}.json").read_text())
            except Exception:
                cur = info or {}
            if not _task_orphaned(cur):
                return True
            if req.get('resumes', 0) >= _TASK_RESUME_MAX:
                _progress_error(task_id, 'Server restarted repeatedly while this analysis was running — please run it again.')
                return False
            req['resumes'] = req.get('resumes', 0) + 1
            fh.seek(0); fh.truncate(); json.dump(req, fh)
            _progress_start(task_id, keep_t0=True)
            _progress_set(task_id, 'resuming', f"server restarted — re-running (attempt {req['resumes']})")
    except Exception as e:
        log.warning('task %s: resume failed: %s', task_id, e)
        return False
    from shapely.geometry import shape as _shp
    features = [{'geometry': _shp(f['geometry']), 'properties': f.get('properties') or {}}
                for f in req['features']]
    params = req.get('params') or {}
    kind = req.get('kind', 'segment')
    log.warning('task %s (%s): orphaned by pid %s → resuming in pid %d (attempt %d)',
                task_id, kind, (info or {}).get('pid'), os.getpid(), req['resumes'])
    if kind == 'segment':
        target, args = _segment_worker, (task_id, features, params, req.get('geometry_text', ''))
    else:
        return False
    threading.Thread(target=target, args=args, daemon=True).start()
    return True


def _resume_orphaned_tasks_once():
    """Start-up sweep (one per process; the req-file lock dedupes workers)."""
    try:
        for p in _PROGRESS_DIR.glob('*.json'):
            if p.name.endswith('.req.json') or p.name.endswith('.onestop.json'):
                continue
            try:
                info = json.loads(p.read_text())
            except Exception:
                continue
            if time.time() - p.stat().st_mtime > 7200:
                continue
            if _task_orphaned(info):
                _resume_task(p.stem, info)
    except Exception as e:
        log.warning('orphan sweep failed: %s', e)

def _mark_public_task(task_id: str):
    """Tag an async task as created through the public tier (``X-Srtm-Public``)."""
    if task_id and _public_request():
        try:
            (_PROGRESS_DIR / f"{task_id}.public").write_text('1')
        except OSError:
            pass


def _accept_task_id(task_id: str) -> str:
    """Task id for a new async task.  The owner may pick anything; a public
    relay may propose a uuid-shaped id (the UI generates one client-side so it
    can resume polling after a page refresh) but **never one that already
    exists** on this server — ``_mark_public_task`` would otherwise tag the
    owner's task as public and expose its progress / result / downloads."""
    if not _public_request():
        return task_id or str(uuid.uuid4())
    if (task_id and re.fullmatch(r'[a-f0-9\-]{20,40}', task_id)
            and not any(_PROGRESS_DIR.glob(f'{task_id}.*'))
            and not any(_RESULTS_DIR.glob(f'{task_id}.*'))):
        return task_id
    return str(uuid.uuid4())


def _task_visible(task_id: str) -> bool:
    """Public relays may only read tasks they created; the owner sees all."""
    if not _public_request():
        return True
    return bool(task_id) and (_PROGRESS_DIR / f"{task_id}.public").exists()


def _progress_done(task_id: str, auto_share_id: str = None):
    """Mark task as completed (keeps file so polling sees 'done')."""
    if not task_id:
        return
    p = _PROGRESS_DIR / f"{task_id}.json"
    try:
        t0 = 0.0
        if p.exists():
            try:
                t0 = json.loads(p.read_text()).get('t0', 0.0)
            except Exception:
                pass
        d = dict(step='done', detail='', t0=t0, updated=time.time())
        if auto_share_id:
            d['auto_share_id'] = auto_share_id
        p.write_text(json.dumps(d))
    except Exception:
        pass

def _progress_error(task_id: str, error: str):
    """Mark task as failed."""
    if not task_id:
        return
    p = _PROGRESS_DIR / f"{task_id}.json"
    try:
        t0 = 0.0
        if p.exists():
            try:
                t0 = json.loads(p.read_text()).get('t0', 0.0)
            except Exception:
                pass
        p.write_text(json.dumps(dict(step='error', detail=error,
                                     t0=t0, updated=time.time())))
    except Exception:
        pass

def _progress_end(task_id: str):
    """Clean up progress file (legacy, used for non-async)."""
    if not task_id:
        return
    p = _PROGRESS_DIR / f"{task_id}.json"
    try:
        p.unlink(missing_ok=True)
    except Exception:
        pass

def _store_result(task_id: str, result: dict):
    """Store JSON result for async retrieval."""
    p = _RESULTS_DIR / f"{task_id}.json.gz"
    data = json.dumps(result).encode()
    with gzip.open(str(p), 'wb') as f:
        f.write(data)

def _get_result(task_id: str) -> dict | None:
    """Retrieve stored result, or None."""
    p = _RESULTS_DIR / f"{task_id}.json.gz"
    if not p.exists():
        return None
    with gzip.open(str(p), 'rb') as f:
        return json.loads(f.read())

def _cleanup_old_results(max_age_s: int = 14400):
    """Remove results older than max_age_s."""
    try:
        cutoff = time.time() - max_age_s
        for f in _RESULTS_DIR.glob('*.json.gz'):
            if f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
        for f in _RESULTS_DIR.glob('*.gpkg'):
            if f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
        for f in _PROGRESS_DIR.glob('*.json'):
            if f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
                f.with_name(f.stem + '.public').unlink(missing_ok=True)
    except Exception:
        pass

@app.route('/api/v1/segment/progress')
def segment_progress():
    """Poll progress of a running segment task.

    Returns {active, step, detail, elapsed, done, error}.
    When step=='done', the result is available at /api/v1/segment/result?task_id=...
    When step=='error', detail contains the error message.
    """
    task_id = request.args.get('task_id', '')
    if not _task_visible(task_id):
        return jsonify(dict(active=False, step='', detail='', elapsed=0, done=False, error=None))
    p = _PROGRESS_DIR / f"{task_id}.json"
    if not task_id or not p.exists():
        # Check if result already exists (progress file cleaned up)
        if task_id and (_RESULTS_DIR / f"{task_id}.json.gz").exists():
            return jsonify(dict(active=False, step='done', detail='', elapsed=0, done=True, error=None))
        return jsonify(dict(active=False, step='', detail='', elapsed=0, done=False, error=None))
    try:
        info = json.loads(p.read_text())
        if _task_orphaned(info):
            _resume_task(task_id, info)
            info = json.loads(p.read_text())
        step = info.get('step', '')
        elapsed = round(time.time() - info.get('t0', time.time()), 1)
        is_done = step == 'done'
        is_error = step == 'error'
        out = dict(
            active=not is_done and not is_error,
            step=step,
            detail=info.get('detail', ''),
            elapsed=elapsed,
            done=is_done,
            error=info.get('detail', '') if is_error else None,
            auto_share_id=info.get('auto_share_id'),
            updated_ago=round(time.time() - info.get('updated', time.time()), 1),
        )
        if info.get('fetch'):
            out['fetch'] = info['fetch']       # zenodo_fetch state: bytes/pct/rate/eta/files
        if info.get('progress') is not None:
            out['progress'] = info['progress']  # 0..1 for the current step
        return jsonify(out)
    except Exception:
        return jsonify(dict(active=False, step='', detail='', elapsed=0, done=False, error=None))


@app.route('/api/v1/segment/abort', methods=['POST'])
def segment_abort():
    """Abort a running segment task. Marks it as cancelled."""
    task_id = request.args.get('task_id', '') or (request.get_json(silent=True) or {}).get('task_id', '')
    if not task_id:
        return _error('task_id required')
    if not _task_visible(task_id):
        return _error('Task not found', 404)
    p = _PROGRESS_DIR / f"{task_id}.json"
    if p.exists():
        try:
            info = json.loads(p.read_text())
            if info.get('step') not in ('done', 'error'):
                _progress_error(task_id, 'Cancelled by user')
        except Exception:
            _progress_error(task_id, 'Cancelled by user')
    return jsonify({"ok": True, "task_id": task_id})


@app.route('/api/v1/segment/result')
def segment_result():
    """Retrieve the result of an async segment task."""
    task_id = request.args.get('task_id', '')
    if not task_id:
        return _error('task_id required')
    if not _task_visible(task_id):
        return _error('Result not found or not ready', 404)
    result = _get_result(task_id)
    if result is None:
        return _error('Result not found or not ready', 404)
    # Don't delete after retrieval — let _cleanup_old_results() handle it
    return jsonify(result)


# === SECTION: Austria Processor endpoints (proxy to processor state) ===

_processor_process = None  # subprocess.Popen for the processor

def _is_processor_running() -> bool:
    """Check if Austria processor is actively running (systemd or subprocess)."""
    try:
        p = Path('data/austria_processor/progress.json')
        if p.exists():
            d = json.loads(p.read_text())
            if d.get('state') == 'running':
                return True
    except Exception:
        pass
    return False

# Git commit hash (read once at startup)
try:
    import subprocess as _sp
    _GIT_COMMIT = _sp.check_output(
        ['git', 'rev-parse', '--short', 'HEAD'],
        cwd=str(Path(__file__).parent), stderr=_sp.DEVNULL
    ).decode().strip()
except Exception:
    _GIT_COMMIT = 'unknown'

# Region lookup (once at startup via ipinfo.io)
def _detect_region() -> str:
    """Detect exe.dev region by geolocating the first public NAT gateway hop."""
    _TZ_TO_REGION = {
        'America/Los_Angeles': 'PDX',
        'America/Vancouver':   'PDX',
        'America/New_York':    'NYC',
        'America/Toronto':     'NYC',
        'Europe/Berlin':       'FRA',
        'Europe/Frankfurt':    'FRA',
        'Europe/London':       'LON',
        'Asia/Tokyo':          'TYO',
        'Australia/Sydney':    'SYD',
        'Asia/Singapore':      'SGP',
    }
    try:
        import subprocess as _sp, urllib.request as _ur
        # Geolocate the first public (non-RFC1918) NAT hop instead of the VM's
        # own outbound IP, which may be NAT'd through a US gateway regardless of
        # actual datacenter location.
        public_ip = None
        import re as _re, ipaddress as _ipa
        # Try traceroute to find first globally-routable NAT hop (more accurate than own IP)
        try:
            tr = _sp.run(
                ['traceroute', '-m', '5', '-q', '1', '-w', '1', '8.8.8.8'],
                capture_output=True, text=True, timeout=12)
            for line in tr.stdout.splitlines():
                if not _re.match(r'^\s*\d+\s', line):  # skip header line
                    continue
                for part in line.split():
                    segs = part.split('.')
                    if len(segs) != 4 or not all(s.isdigit() for s in segs):
                        continue
                    try:
                        if _ipa.ip_address(part).is_global:
                            public_ip = part
                            break
                    except ValueError:
                        continue
                if public_ip:
                    break
        except Exception:
            pass  # fall back to own IP below
        url = f'https://ipinfo.io/{public_ip}/json' if public_ip else 'https://ipinfo.io/json'
        d = json.loads(_ur.urlopen(url, timeout=5).read())
        tz = d.get('timezone', '')
        if tz in _TZ_TO_REGION:
            return _TZ_TO_REGION[tz]
        city = (d.get('city') or '').lower()
        if 'frankfurt' in city or 'berlin' in city: return 'FRA'
        if 'london' in city: return 'LON'
        if 'tokyo' in city: return 'TYO'
        if 'sydney' in city: return 'SYD'
        if 'singapore' in city: return 'SGP'
        if 'new york' in city: return 'NYC'
        return tz or '???'
    except Exception:
        return '???'
try:
    _REGION = _detect_region()
except Exception:
    _REGION = '???'

# Tiny TTL cache so concurrent dashboard polls (2-3 fetches per tick,
# plus director loop probes) share a single computation. The route is
# read-heavy and rebuilds ~1 MB of JSON every call (manifest scan twice,
# search-index aggregate, tile-history file, /proc lookups). Under heavy
# load — e.g. two threads competing on the GIL while the director
# loop holds it for a long manifest read — the dashboard would freeze
# on "Connecting…" for the *first* fetch even though the worker was
# fine. A 3 s shared cache eliminates the cliff without changing
# refresh feel (UI polls every 5 s).
_STATUS_CACHE = {'ts': 0.0, 'payload': None, 'lock': None}
_STATUS_TTL_S = 3.0

def _status_cache_lock():
    if _STATUS_CACHE['lock'] is None:
        import threading as _th
        _STATUS_CACHE['lock'] = _th.Lock()
    return _STATUS_CACHE['lock']

@app.route('/api/v1/processing/status')
def processing_status():
    """Return Austria processor progress (read from progress.json)."""
    # Fast path: serve recent cached payload to all callers.
    _now = time.time()
    _cached = _STATUS_CACHE.get('payload')
    if _cached is not None and (_now - _STATUS_CACHE.get('ts', 0)) < _STATUS_TTL_S:
        return jsonify(_cached)
    # Single-flight: first thread computes, others wait briefly then
    # serve whatever it produced (or fall through if it took too long).
    _lk = _status_cache_lock()
    if not _lk.acquire(timeout=0.05):
        _cached = _STATUS_CACHE.get('payload')
        if _cached is not None:
            return jsonify(_cached)
        _lk.acquire()
    try:
        _now2 = time.time()
        _cached2 = _STATUS_CACHE.get('payload')
        if _cached2 is not None and (_now2 - _STATUS_CACHE.get('ts', 0)) < _STATUS_TTL_S:
            return jsonify(_cached2)
        resp = _processing_status_compute()
        try:
            payload = resp.get_json() if hasattr(resp, 'get_json') else None
        except Exception:
            payload = None
        if payload is not None:
            _STATUS_CACHE['payload'] = payload
            _STATUS_CACHE['ts'] = time.time()
        return resp
    finally:
        try:
            _lk.release()
        except Exception:
            pass

def _processing_status_compute():
    progress_file = Path('data/austria_processor/progress.json')
    if not progress_file.exists():
        return jsonify({
            'state': 'idle', 'total_kgs': 0, 'completed': 0,
            'success': 0, 'failed': 0, 'uploaded': 0,
            'upload_size_bytes': 0, 'current_kg': None,
            'rate_kgs_per_hour': 0, 'avg_seconds_per_kg': 0,
            'elapsed_seconds': 0, 'eta_seconds': 0,
            'recent_log': [], 'failed_kgs': [],
            'buildings_total': 0, 'started_at': None,
            'git_commit': _GIT_COMMIT,
            'region': _REGION,
            'instance': os.environ.get('INSTANCE_ID', 'primary'),
        })
    try:
        data = json.loads(progress_file.read_text())
        # Check if processor is actually running
        global _processor_process
        if _processor_process is not None and _processor_process.poll() is not None:
            data['state'] = 'stopped'
            _processor_process = None
        # Always add fresh system metrics (even if processor writes them too)
        if 'system' not in data:
            data['system'] = {}
        try:
            import pathlib as _pl
            # Live RAM
            mi = open('/proc/meminfo').read()
            mt = ma = 0
            for line in mi.splitlines():
                if line.startswith('MemTotal:'):
                    mt = int(line.split()[1]) // 1024
                elif line.startswith('MemAvailable:'):
                    ma = int(line.split()[1]) // 1024
            if mt:
                data['system']['ram_total_mb'] = mt
                data['system']['ram_used_mb'] = mt - ma
                data['system']['ram_pct'] = round(100 * (mt - ma) / mt, 1)
            # Disk
            st = os.statvfs('/')
            fg = (st.f_bavail * st.f_frsize) / (1024**3)
            tg = (st.f_blocks * st.f_frsize) / (1024**3)
            data['system']['disk_free_gb'] = round(fg, 1)
            data['system']['disk_used_pct'] = round(100*(1 - fg/tg), 1)
            # CPU
            data['system']['cpu_pct'] = round(100 * os.getloadavg()[0] / max(os.cpu_count() or 1, 1), 1)
            # Processor PID check — try managed process first, then find via systemd/pidfile
            _proc_pid = None
            if _processor_process and _processor_process.poll() is None:
                _proc_pid = _processor_process.pid
            else:
                # Find processor started via systemd
                try:
                    import subprocess as _sp
                    _pids = _sp.check_output(
                        ['pgrep', '-f', 'austria_processor.py'],
                        text=True, timeout=2
                    ).strip().split('\n')
                    if _pids and _pids[0]:
                        _proc_pid = int(_pids[0])
                except Exception:
                    pass
            if _proc_pid:
                data['system']['proc_pid'] = _proc_pid
                try:
                    rss_kb = int(open(f'/proc/{_proc_pid}/status').read().split('VmRSS:')[1].split()[0])
                    data['system']['proc_ram_mb'] = rss_kb // 1024
                except Exception:
                    pass
            elif data.get('state') in ('running', 'processing',
                                        'paused_zenodo', 'paused_copernicus',
                                        'paused_disk'):
                # No processor PID found but progress.json says running
                # / paused → stale. paused_* states must be flipped too:
                # those resume-probe loops only run inside a live
                # processor, so a dead processor in paused_zenodo never
                # recovers on its own. Reporting 'stopped' lets the
                # director kick it.
                data['state'] = 'stopped'
            # Tile caches
            try:
                from tile_cache import cache_summary
                data['system']['tile_caches'] = cache_summary()
            except Exception:
                pass
            # Zenodo persistent cache
            try:
                from zenodo_cache import ZenodoCache
                data['system']['zenodo_cache'] = ZenodoCache().status()
            except Exception:
                pass
            # Zenodo / Copernicus pause flags
            for _flag, _key in (('zenodo_paused', 'zenodo_pause'),
                                ('copernicus_paused', 'copernicus_pause')):
                _fp = _pl.Path(f'data/austria_processor/{_flag}')
                if _fp.exists():
                    try:
                        data[_key] = json.loads(_fp.read_text())
                    except Exception:
                        try:
                            data[_key] = {'raw': _fp.read_text()[:500]}
                        except Exception:
                            data[_key] = {'present': True}
            # Manifest summary
            mf = _pl.Path('data/austria_processor/zenodo_manifest.json')
            if mf.exists():
                md = json.loads(mf.read_text())
                ents = md.get('entries', {})
                data['manifest'] = {
                    'count': len(ents),
                    'total_size_bytes': sum(e.get('size', 0) for e in ents.values()),
                }
                # Completion rate / ETA — from the search index (one row
                # per PARENT KG, fresh ``_json`` upload timestamps only) so
                # split blocks and v2.x upgrade re-uploads don't inflate the
                # fresh-KG rate.  Falls back to manifest ``_json`` timestamps
                # when the index has none yet (see progress_summary).
                try:
                    _ps = si.get_index().progress_summary(ents)
                    data['progress_summary'] = _ps
                    if _ps.get('window_n'):
                        data['manifest_rate_kgs_per_hour'] = _ps['rate_per_h']
                        data['manifest_avg_seconds_per_kg'] = _ps['avg_s_per_kg']
                        data['manifest_window_kgs'] = _ps['window_n']
                        data['manifest_window_seconds'] = _ps['window_s']
                    data['manifest_completion_count'] = _ps['done']
                    if _ps.get('last_completion_ts'):
                        data['manifest_last_completion_ts'] = _ps['last_completion_ts']
                    data['manifest_daily_completions'] = _ps['daily_completions']
                except Exception as _ex:
                    log.debug('progress summary failed: %s', _ex)
        except Exception:
            pass
        data['git_commit'] = _GIT_COMMIT
        # Surface assignment env so the director/dashboard see what this
        # processor is dedicated to.
        try:
            _ci = os.environ.get('COPERNICUS_CRED_INDICES', '').strip()
            if not _ci:
                # Read from running processor's environ if possible.
                if data.get('system', {}).get('proc_pid'):
                    try:
                        with open(f"/proc/{data['system']['proc_pid']}/environ", 'rb') as _f:
                            envs = _f.read().split(b'\0')
                        for kv in envs:
                            if kv.startswith(b'COPERNICUS_CRED_INDICES='):
                                _ci = kv.split(b'=', 1)[1].decode('utf-8', 'ignore')
                            elif kv.startswith(b'KG_LAT_STRIP_FILTER='):
                                try:
                                    data['lat_strip_filter'] = json.loads(
                                        kv.split(b'=', 1)[1].decode('utf-8', 'ignore'))
                                except Exception:
                                    pass
                            elif kv.startswith(b'KG_CELL_FILTER='):
                                try:
                                    data['cell_filter'] = json.loads(
                                        kv.split(b'=', 1)[1].decode('utf-8', 'ignore'))
                                except Exception:
                                    pass
                    except Exception:
                        pass
            if _ci:
                data['cred_indices'] = [int(x) for x in _ci.split(',') if x.strip()]
            # Fallback: /proc/<pid>/environ is unreadable when the
            # visible pid is the root-owned sudo/systemd-run wrapper
            # (EACCES for the service-user gunicorn). Use the sidecar
            # written by the start route — authoritative for the
            # current run since it's rewritten/cleared on every start.
            if not data.get('cred_indices') and data.get('state') in (
                    'running', 'processing', 'paused_zenodo',
                    'paused_copernicus', 'paused_disk'):
                try:
                    _asn = json.loads(Path(
                        'data/austria_processor/proc_assignment.json'
                    ).read_text())
                    if _asn.get('cred_indices'):
                        data['cred_indices'] = [
                            int(i) for i in _asn['cred_indices']]
                    if _asn.get('cell_filter') and not data.get('cell_filter'):
                        data['cell_filter'] = _asn['cell_filter']
                    if (_asn.get('lat_strip_filter')
                            and not data.get('lat_strip_filter')):
                        data['lat_strip_filter'] = _asn['lat_strip_filter']
                except Exception:
                    pass
        except Exception:
            pass
        # DB-sourced processed count (authoritative: counts all peers via Zenodo manifest sync)
        try:
            _row = si.get_index()._conn().execute(
                'SELECT COUNT(*), 0, COALESCE(SUM(total_area_sqm),0)/1e6, '
                'COALESCE(SUM(building_count),0), COALESCE(SUM(new_building_count),0), '
                'COALESCE(SUM(tree_count),0), COALESCE(SUM(infrastructure_count),0) '
                'FROM kg WHERE processed=1'
            ).fetchone()
            data['db_processed'] = _row[0]
            data['db_area_km2'] = round(float(_row[2] or 0), 2)
            data['db_buildings_total'] = int(_row[3] or 0)
            data['db_new_buildings_total'] = int(_row[4] or 0)
            data['db_trees_total'] = int(_row[5] or 0)
            data['db_infrastructure_total'] = int(_row[6] or 0)
            # Total Austria area for area-based progress (denominator).
            _row2 = si.get_index()._conn().execute(
                'SELECT COALESCE(SUM(total_area_sqm),0)/1e6 FROM kg'
            ).fetchone()
            data['db_area_km2_total'] = round(float(_row2[0] or 0), 2)
        except Exception:
            pass
        # Include persisted tile history for all completed/failed KGs
        try:
            th_path = Path('data/austria_processor/tile_history.json')
            if th_path.exists():
                data['tile_history'] = json.loads(th_path.read_text())
        except Exception:
            pass
        data['throttle'] = Path('data/austria_processor/upload_throttle').exists()
        data['region'] = _REGION
        data['instance'] = os.environ.get('INSTANCE_ID', 'primary')
        return jsonify(data)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/v1/processing/throttle', methods=['GET', 'POST'])
def processing_throttle():
    """Toggle bandwidth throttle mode (skip GPKG uploads to Zenodo)."""
    throttle_file = Path('data/austria_processor/upload_throttle')
    if request.method == 'GET':
        return jsonify({'throttle': throttle_file.exists()})
    # POST toggles
    if throttle_file.exists():
        throttle_file.unlink()
        return jsonify({'throttle': False, 'message': 'Throttle disabled \u2014 full uploads resume'})
    else:
        throttle_file.write_text(time.strftime('%Y-%m-%dT%H:%M:%SZ'))
        return jsonify({'throttle': True, 'message': 'Throttle enabled \u2014 skipping GPKG uploads'})


# Processor states under which progress.json's ``current_kg`` /
# ``in_progress_kg.txt`` count as a cross-peer claim (keep in sync with
# ``peer_director`` cache-only ``active_states``).
_CLAIM_ACTIVE_STATES = ('running', 'processing', 'paused', 'paused_zenodo')


@app.route('/api/v1/processing/peers', methods=['GET'])
def processing_peers_status():
    """Return compact state for peer coordination.

    Returns completed KG codes, current KG, priority queue, and failed KGs
    so a peer instance can avoid duplicate work.
    """
    data_dir = Path('data/austria_processor')
    result = {'instance': os.environ.get('INSTANCE_ID', 'primary')}

    # Completed KGs (~40 KB). The primary's peer-sync loop never reads
    # it (it merges the manifest instead) and passes ``completed=0``.
    if (request.args.get('completed', '1') or '1') in ('0', 'false', 'no'):
        result['completed'] = []
    else:
        result['completed'] = sorted(_get_completed_kgs())

    # Current KG being processed. Only a *live* processor holds a claim:
    # ``current_kg`` lingers in progress.json after SIGTERM / a silent
    # death with state='stopped' (2026-11-09: at218 died mid-tile during
    # a graceful update; its stale ``current=81206-south`` made every
    # fresh frontier see "no work" in the last cell with pending blocks,
    # loop-restart 6×/30 min and quarantine the cell — the KG sat
    # unclaimed for hours). Mirrors the director's ``active_states``
    # gate in the cache-only whitelist builder.
    current = None
    proc_state = None
    pf = data_dir / 'progress.json'
    if pf.exists():
        try:
            pd = json.loads(pf.read_text())
            proc_state = pd.get('state')
            if proc_state in _CLAIM_ACTIVE_STATES:
                ckg = pd.get('current_kg') or {}
                current = ckg.get('code')
        except Exception:
            pass
    result['current'] = current
    result['processor_state'] = proc_state
    # Parent code for split-KG awareness. Older peers (pre-kg_splitter)
    # don't know that ``60336-northwest`` is a sub-block of ``60336``;
    # exposing the parent code lets them de-dupe correctly.
    try:
        from kg_splitter import is_block_code, parent_kg_code
        if current and is_block_code(current):
            result['current_parent'] = parent_kg_code(current)
    except Exception:
        pass

    # In-progress marker (crash recovery file). Same rule: a stopped
    # processor does not claim it — if it resumes while another peer
    # has picked the code up, the director's dup-KG reconciler keeps the
    # furthest-along copy.
    ipf = data_dir / 'in_progress_kg.txt'
    if ipf.exists() and proc_state in _CLAIM_ACTIVE_STATES:
        try:
            ip = ipf.read_text().strip()
            if ip and ip != current:
                result['in_progress'] = ip
        except Exception:
            pass

    # Priority queue
    retry_path = data_dir / 'retry_queue.json'
    if retry_path.exists():
        try:
            result['priority'] = json.loads(retry_path.read_text())
        except Exception:
            result['priority'] = []
    else:
        result['priority'] = []

    # Failed KGs (permanent)
    failed_path = data_dir / 'failed_kgs.json'
    if failed_path.exists():
        try:
            from kg_splitter import is_sweep_code as _isw_f
            result['failed'] = [c for c in (json.loads(failed_path.read_text()) or [])
                                if not _isw_f(str(c))]   # sweep units: sliver_sweep owns their retries
        except Exception:
            result['failed'] = []
    else:
        result['failed'] = []

    # Manifest entries (Zenodo URLs) — so peers can discover our uploads.
    # The full table is ~11k entries / ~0.9 MB gzipped, which made this
    # the single largest bandwidth item on the primary (every peer +
    # both gunicorn workers pulled it every 5 min). Callers that only
    # need claims pass ``manifest=0``; the peer-sync loop passes
    # ``since=<iso>`` to receive just entries uploaded after that stamp
    # (merge is "strictly newer uploaded_at wins", so older entries
    # can never change the receiver's state anyway).
    _want_manifest = (request.args.get('manifest', '1') or '1') not in ('0', 'false', 'no')
    _since = (request.args.get('since') or '').strip()
    manifest_path = data_dir / 'zenodo_manifest.json'
    result['manifest'] = {}
    if _want_manifest and manifest_path.exists():
        try:
            md = json.loads(manifest_path.read_text())
            ents = md.get('entries', md)
            result['manifest_total'] = len(ents)
            if _since:
                ents = {k: v for k, v in ents.items()
                        if not isinstance(v, dict)
                        or (v.get('uploaded_at') or '') >= _since}
                result['manifest_since'] = _since
            result['manifest'] = ents
        except Exception:
            result['manifest'] = {}

    # Tombstones: KG keys that have been force-requeued.  Peers must
    # honor these when computing completed_codes so they don't skip a
    # re-queued KG just because they have an old local JSON.
    tomb_path = data_dir / 'manifest_tombstones.json'
    if tomb_path.exists():
        try:
            result['tombstones'] = _filter_dropped(
                json.loads(tomb_path.read_text()))
        except Exception:
            result['tombstones'] = {}
    else:
        result['tombstones'] = {}

    # Negative tombstones (drop journal). Consumers must merge this BEFORE
    # merging ``tombstones`` — it is the only thing that stops a dropped
    # tombstone from ping-ponging back around the fleet forever.
    try:
        result['tombstone_drops'] = _load_tombstone_drops()
    except Exception:
        result['tombstone_drops'] = {}
    # Incremental callers (``since=``, the primary's 5-min sync) only
    # need tombstones / drops *stamped* after the watermark: both merge
    # as timestamped unions, and the 6-h full reconcile (no ``since``)
    # still ships everything. The two tables (~16 KB raw) were most of
    # every delta reply (~8 KB gz x 50 peers / 5 min).
    if _since:
        for _tk in ('tombstones', 'tombstone_drops'):
            _tv = result.get(_tk)
            if isinstance(_tv, dict):
                result[_tk] = {k: v for k, v in _tv.items()
                               if not isinstance(v, str) or v >= _since}

    return jsonify(result)


@app.route('/api/v1/processing/product', methods=['GET'])
def processing_product():
    """Serve a locally parked product file to the primary (admin token).

    v2.4: peers keep every uploaded ``<code>_ne.h3b`` for ``NE_KEEP_DAYS``
    under ``data/austria_processor/ne_products/`` so the primary's
    ``ne_ingest`` can pull it peer-first (no Zenodo API quota burned);
    Zenodo is its fallback.  ``?key=<code>_ne_h3b`` (manifest key) or
    ``?key=<code>_ne.h3b``.  404 when gone (GC'd / never here).
    """
    import re as _re
    key = (request.args.get('key') or '').strip()
    m = _re.fullmatch(r'([0-9]{5}(?:-[a-z]+[0-9]*)?)_(ne(?:_h3b|\.h3b)|json_v2)', key)
    if not m:
        return jsonify({'error': 'key must be <code>_ne_h3b or <code>_json_v2'}), 400
    code, kind = m.group(1), m.group(2)
    if kind == 'json_v2':
        cands = [Path('data/austria_processor/json') / f'{code}_v2.json.gz']
        pkey, mt = f'{code}_json_v2', 'application/gzip'
    else:
        cands = [Path('data/austria_processor/ne_products') / f'{code}_ne.h3b',
                 Path('data/austria_processor/gpkg') / f'{code}_ne.h3b']
        pkey, mt = f'{code}_ne_h3b', 'application/octet-stream'
    p = next((c for c in cands if c.exists()), None)
    if p is None:
        return jsonify({'error': 'not_found', 'code': code}), 404
    resp = _safe_send_file(p, 'data/austria_processor', mimetype=mt, conditional=True)
    resp.headers['X-Product-Key'] = pkey
    resp.headers['X-Product-Size'] = str(p.stat().st_size)
    return resp


@app.route('/api/v1/processing/kg_strikes', methods=['GET', 'PUT'])
def processing_kg_strikes():
    """GET/PUT the adaptive-split strike counter (kg_strikes.json).

    GET: returns {kg_code: strike_count}.
    PUT: merges (max(local, incoming) per KG) so we never undo a peer's
         observed strikes.  A NEGATIVE value is a reset: the code and all
         its block children (``<code>-*``) are dropped, un-splitting a KG
         whose strikes were inflated by non-KG causes (e.g. the May–Sep
         2026 runuser SIGKILL-on-graceful-stop bug).  Peers on older code
         treat negatives as a no-op (not > local), so a fleet-wide reset
         must be re-pushed after they have rolled forward.
    """
    p = Path('data/austria_processor/kg_strikes.json')
    if request.method == 'GET':
        if not p.exists():
            return jsonify({})
        try:
            return jsonify(json.loads(p.read_text()))
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    incoming = request.get_json(force=True) or {}
    if not isinstance(incoming, dict):
        return jsonify({'error': 'expected object'}), 400
    try:
        local = {}
        if p.exists():
            try:
                local = json.loads(p.read_text())
            except Exception:
                local = {}
        merged = dict(local)
        updated = 0
        reset = []
        for k, v in incoming.items():
            try:
                v_int = int(v)
            except Exception:
                continue
            if v_int < 0:
                drop = [m for m in merged if m == k or m.startswith(k + '-')]
                for m in drop:
                    merged.pop(m, None)
                if drop:
                    reset.append(k)
                    updated += 1
                continue
            if v_int > int(merged.get(k, 0)):
                merged[k] = v_int
                updated += 1
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix('.tmp')
        tmp.write_text(json.dumps(merged, indent=2))
        tmp.replace(p)
        if reset:
            log.info('kg_strikes: reset %s', reset)
        return jsonify({'updated': updated, 'total': len(merged), 'reset': reset})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/v1/processing/cache_manifest', methods=['GET', 'PUT'])
def processing_cache_manifest():
    """GET/PUT the Zenodo tile-cache manifest (cache_manifest.json).

    GET: returns the full manifest (depo_id, record_id, files).
    PUT: merges incoming manifest data — only updates files whose
         updated_at is newer than the local version.
    """
    manifest_path = Path('data/austria_processor/cache_manifest.json')

    if request.method == 'GET':
        if not manifest_path.exists():
            return jsonify({})
        try:
            cm = json.loads(manifest_path.read_text())
            # ``since=<iso>``: only files with updated_at >= since (the
            # primary's 5-min fleet sync pulls deltas; ~3 KB instead of
            # ~45 KB gz per peer per cycle). Top-level keys always ride.
            _since = (request.args.get('since') or '').strip()
            if _since and isinstance(cm.get('files'), dict):
                cm = dict(cm)
                cm['files'] = {k: v for k, v in cm['files'].items()
                               if isinstance(v, dict)
                               and (v.get('updated_at') or '') >= _since}
                cm['since'] = _since
                # ``shards_n=<count>``: the shard registry is union-only
                # (keys never change or vanish), so when the caller already
                # holds as many entries as we do it is byte-identical and
                # we drop it from the delta reply. It was ~95 % of every
                # 5-min since= reply (35 KB raw / 8 KB gz x 50 peers).
                _sn = request.args.get('shards_n')
                if _sn is not None and isinstance(cm.get('shards'), dict):
                    try:
                        if int(_sn) >= len(cm['shards']):
                            cm.pop('shards', None)
                    except Exception:
                        pass
            return jsonify(cm)
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    # PUT — merge incoming manifest
    incoming = request.get_json(force=True)
    if not incoming:
        return jsonify({'error': 'empty body'}), 400

    try:
      from zenodo_cache import cache_manifest_write_lock as _cmwl
      with _cmwl():
        local = {}
        if manifest_path.exists():
            local = json.loads(manifest_path.read_text())

        # Adopt the frontier cell pre-warm directive from the incoming
        # manifest. Only the director writes it (Fix #2); it rides this
        # sync to every peer so the processor can read it with no restart.
        # Newest updated_at wins so a stale push can't revert it.
        if isinstance(incoming.get('prewarm'), dict):
            inc_pw = incoming['prewarm']
            loc_pw = local.get('prewarm') if isinstance(
                local.get('prewarm'), dict) else {}
            if inc_pw.get('updated_at', '') >= loc_pw.get('updated_at', ''):
                local['prewarm'] = inc_pw
        # Same transport for the director's Zenodo-degraded circuit flag
        # (read by zenodo_cache.zenodo_degraded() on every peer).
        if isinstance(incoming.get('zenodo_circuit'), dict):
            inc_zc = incoming['zenodo_circuit']
            loc_zc = local.get('zenodo_circuit') if isinstance(
                local.get('zenodo_circuit'), dict) else {}
            if inc_zc.get('updated_at', '') >= loc_zc.get('updated_at', ''):
                local['zenodo_circuit'] = inc_zc
        # Same transport for the tombstone DROP journal (negative
        # tombstones). Peers only peer-sync among themselves (the primary
        # has ``url: None`` in peers.json and is absent from every peer's
        # peer_urls.txt), so a sweep performed on the primary never reached
        # the fleet: every peer kept the live tombstones, dropped the KG
        # from ``completed_codes`` and re-ran it from scratch (63330,
        # Sep 2026 — v2.2-complete KG bounced through 12 cache-only peers
        # as a v1 rerun). ~330 B gzipped; merged into the journal (not
        # stored in cache_manifest.json) and evicts superseded live
        # tombstones in-process + on disk.
        if isinstance(incoming.get('tombstone_drops'), dict):
            try:
                _n_ev = _merge_tombstone_drops(incoming['tombstone_drops'])
                if _n_ev:
                    log.info('cache_manifest sync: drop journal evicted %d '
                             'live tombstone(s)', _n_ev)
            except Exception as _e:
                log.debug('cache_manifest sync: drop-journal merge failed: %s', _e)
        # Same transport for the primary's removed/stripped product records
        # (``_product_status_rider``) -> our zenodo_manifest.json.
        _ps_ack = None
        if isinstance(incoming.get('product_status'), dict):
            try:
                _n_ps = _apply_product_status(incoming['product_status'])
                _ps_ack = int(_n_ps)
                if _n_ps:
                    log.info('cache_manifest sync: %d product record(s) marked '
                             'removed/stripped from the primary', _n_ps)
            except Exception as _e:
                log.warning('cache_manifest sync: product-status merge failed: %s', _e)

        # Tile store v2 shard registry (zenodo_tiles): union, first writer wins.
        if isinstance(incoming.get('shards'), dict):
            _lsh = local.setdefault('shards', {})
            for _k, _v in incoming['shards'].items():
                if isinstance(_v, dict) and _v.get('depo_id') and _k not in _lsh:
                    _lsh[_k] = _v
                elif isinstance(_v, dict) and _k in _lsh and _v.get('checked_at', '') > (_lsh[_k].get('checked_at') or ''):
                    _lsh[_k] = _v
        # Always adopt depo_id / record_id from the incoming manifest.
        # The primary is the authority — peers must use the shared deposit.
        if incoming.get('depo_id'):
            local['depo_id'] = incoming['depo_id']
        if incoming.get('record_id'):
            local['record_id'] = incoming['record_id']

        # Rewrite file URLs to point at the correct deposit
        target_depo = local['depo_id']

        def _rewrite_url(url, depo_id):
            """Rewrite a Zenodo draft file URL to use the given deposit ID."""
            if not url or not depo_id:
                return url
            import re
            return re.sub(r'/api/records/\d+/draft/files/', f'/api/records/{depo_id}/draft/files/', url)

        # Merge files — keep the entry with the newer updated_at
        local_files = local.get('files', {})
        incoming_files = incoming.get('files', {})
        updated = 0
        updated_zip = 0
        changed_zips = {}
        for zip_name, inc_entry in incoming_files.items():
            # Rewrite URL to target deposit (tile-store objects excluded)
            if inc_entry.get('url') and target_depo and inc_entry.get('kind') != 'tile':
                inc_entry = dict(inc_entry)
                inc_entry['url'] = _rewrite_url(inc_entry['url'], target_depo)
            loc_entry = local_files.get(zip_name)
            if loc_entry is None:
                local_files[zip_name] = inc_entry
                updated += 1
                updated_zip += int(inc_entry.get('kind') != 'tile')
                changed_zips[zip_name] = inc_entry
            else:
                # Compare updated_at timestamps
                loc_ts = loc_entry.get('updated_at', '')
                inc_ts = inc_entry.get('updated_at', '')
                if inc_ts > loc_ts:
                    local_files[zip_name] = inc_entry
                    updated += 1
                    updated_zip += int(inc_entry.get('kind') != 'tile')
                    changed_zips[zip_name] = inc_entry
        # Also rewrite existing file URLs in case depo_id changed
        if target_depo:
            for zn, entry in local_files.items():
                if entry.get('url') and entry.get('kind') != 'tile':
                    local_files[zn] = dict(entry)
                    local_files[zn]['url'] = _rewrite_url(entry['url'], target_depo)
        local['files'] = local_files

        # Atomic write
        import tempfile as _tf
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = _tf.mkstemp(dir=manifest_path.parent, suffix='.tmp', prefix='.cache_manifest_')
        try:
            with os.fdopen(fd, 'w') as f:
                json.dump(local, f, indent=2, sort_keys=True)
            os.replace(tmp, manifest_path)
        except BaseException:
            try: os.unlink(tmp)
            except OSError: pass
            raise

      # Invalidate cached ZipIndex entries so next fetch picks up new URLs
      # — only when a ZIP (non-tile) entry changed; tile-store objects
      # never touch a ZIP index, and with ~10 tiles/h landing fleet-wide
      # every 5-min sync was wiping every peer's index cache for nothing.
      if updated_zip > 0:
          _n_inv = _invalidate_zip_indices(changed_zips)
          log.info('Cache manifest: merged %d entries (%d ZIP), %d zip index invalidated',
                   updated, updated_zip, _n_inv)

      # ``product_status_applied`` is the rider ack: the primary only
      # advances its per-peer ``ps_pushed_max`` watermark when it sees
      # the key (2026-11-07: the full rider went out before the peers
      # had the merge code, the watermark advanced anyway and the fleet
      # never got the removals until the next 6-h full push).
      _resp = {'updated': updated, 'total_files': len(local_files)}
      if _ps_ack is not None:
          _resp['product_status_applied'] = _ps_ack
      return jsonify(_resp)
    except Exception as e:
        log.warning('Cache manifest PUT failed: %s', e)
        return jsonify({'error': str(e)}), 500


@app.route('/api/v1/processing/peers/status')
def processing_peers_combined():
    """Combined processing status across all peers + this instance."""
    import requests as req

    peer_urls = _get_peer_urls()

    instances = []

    # This instance
    local_completed = _get_completed_kgs()
    progress_file = Path('data/austria_processor/progress.json')
    local_state = 'idle'
    local_current = None
    local_rate = 0
    if progress_file.exists():
        try:
            pd = json.loads(progress_file.read_text())
            local_state = pd.get('state', 'idle')
            ckg = pd.get('current_kg') or {}
            local_current = ckg.get('code')
            local_rate = pd.get('rate_kgs_per_hour', 0)
        except Exception:
            pass
    # Detect stale running state (no processor PID found)
    if local_state in ('running', 'processing'):
        _alive = False
        try:
            import subprocess as _sp
            _sp.check_output(['pgrep', '-f', 'austria_processor.py'], text=True, timeout=2)
            _alive = True
        except Exception:
            pass
        if not _alive:
            local_state = 'stopped'
            local_current = None
            local_rate = 0

    instances.append({
        'instance': os.environ.get('INSTANCE_ID', 'primary'),
        'url': None,  # self
        'state': local_state,
        'current': local_current,
        'completed': len(local_completed),
        'completed_codes': sorted(local_completed),
        'rate': local_rate,
        'online': True,
    })

    all_completed = set(local_completed)

    # Peers
    for peer_url in peer_urls:
        entry = {
            'instance': '?',
            'url': peer_url,
            'state': 'unknown',
            'current': None,
            'completed': 0,
            'completed_codes': [],
            'rate': 0,
            'online': False,
        }
        try:
            r = req.get(peer_url.rstrip('/') + '/api/v1/processing/status', timeout=10)
            r.raise_for_status()
            pd = r.json()
            entry['state'] = pd.get('state', 'unknown')
            ckg = pd.get('current_kg') or {}
            entry['current'] = ckg.get('code')
            entry['completed'] = pd.get('completed', 0)
            entry['rate'] = pd.get('rate_kgs_per_hour', 0)
            entry['online'] = True

            # Also get peer identity from /peers
            try:
                r2 = req.get(peer_url.rstrip('/') + '/api/v1/processing/peers?manifest=0', timeout=5)
                r2.raise_for_status()
                pd2 = r2.json()
                entry['instance'] = pd2.get('instance', peer_url)
                entry['completed_codes'] = pd2.get('completed', [])
                all_completed.update(entry['completed_codes'])
            except Exception:
                pass
        except Exception as e:
            entry['error'] = str(e)

        instances.append(entry)

    return jsonify({
        'instances': instances,
        'total_kgs': _kg_universe.expected_total(),
        'combined_completed': len(all_completed),
        'combined_completed_codes': sorted(all_completed),
        'combined_rate': sum(i.get('rate', 0) for i in instances if i.get('online')),
    })


@app.route('/api/v1/processing/start', methods=['POST'])
def processing_start():
    """Start the Austria processor as a background process."""
    global _processor_process
    # Multi-VM only: the director host serves the dashboard / search index /
    # Zenodo lock broker and should not also run the processor unless asked
    # (?force_primary=1).  In single-VM mode the local processor is the
    # only one, so the gate does not apply.
    try:
        _force = request.args.get('force_primary', '').lower() in ('1', 'true', 'yes')
        if _config.peers() and _config.is_director() and not _force:
            return jsonify({
                'error': 'Refusing to start processor on the director host '
                         'while SRTM_PEERS is set. Pass ?force_primary=1 to '
                         'override deliberately.'}), 403
    except Exception:
        pass
    # Host-reboot drain (peers only): the processor was asked to exit at the
    # KG boundary so the VM can reboot — don't let the director restart it
    # in between. 503 + retry = the director simply tries again next tick.
    if _host_reboot_pending_active() and not _is_director_local():
        return jsonify({'error': 'host reboot pending (graceful drain) — retry',
                        'retry': True, 'host_reboot': True}), 503
    if _processor_process is not None and _processor_process.poll() is None:
        return jsonify({'error': 'Processor already running', 'pid': _processor_process.pid}), 409
    # Also check if processor is running externally (e.g. via systemd or another start)
    import subprocess as _sp
    try:
        _sp.check_output(['pgrep', '-f', 'austria_processor.py'], text=True, timeout=2)
        return jsonify({'error': 'Processor already running (external)'}), 409
    except Exception:
        pass

    args = [sys.executable, 'austria_processor.py']
    state = request.args.get('state') or request.json.get('state', '') if request.is_json else ''
    kg = request.args.get('kg') or (request.json.get('kg', '') if request.is_json else '')
    no_cop = request.args.get('no_copernicus', 'false').lower() in ('true', '1')
    body = request.get_json(silent=True) or {}
    cache_only = (
        request.args.get('cache_only', '').lower() in ('1', 'true', 'yes')
        or bool(body.get('cache_only'))
    )
    # Per-peer assignments from the director:
    #   cred_indices: list[int] of credentials this process may use
    #   lat_strips:   list[[south,north]] of lat strips this peer is
    #                 dedicated to (cache-only orchestration)
    cred_indices = body.get('cred_indices')
    lat_strips = body.get('lat_strips')
    # Director repair probe (docs/product-repair.md → Repair probe):
    # {cells:[{w,s,e,n,products}], year, max_seconds}. The processor
    # fetches those cells into the tile store and exits — no KG run.
    repair_cells = body.get('repair_cells')
    _probe_spec = Path('data/austria_processor/repair_probe_cells.json')
    if isinstance(repair_cells, dict) and repair_cells.get('cells'):
        try:
            _probe_spec.write_text(json.dumps(repair_cells))
        except Exception as _pe:
            return jsonify({'error': f'repair_cells spec write failed: {_pe}'}), 500
        args.extend(['--repair-cells', str(_probe_spec)])
        kg = state = None
        cache_only = False
    else:
        _probe_spec.unlink(missing_ok=True)

    if kg:
        args.extend(['--kg', kg])
    elif state:
        args.extend(['--state', state])
    if no_cop:
        args.append('--no-copernicus')
    if cache_only:
        args.append('--cache-only')
    # v2 upgrade: whitelisted codes that are v1-complete on Zenodo are
    # re-classified from their own full GPKG (no BEV / openEO).  The
    # director sets this for cache-only peers it fills with upgrade
    # candidates; harmless when the whitelist has none.
    v2_upgrade = (
        request.args.get('v2_upgrade', '').lower() in ('1', 'true', 'yes')
        or bool(body.get('v2_upgrade'))
    )
    # v2.4: NE declared-layer source, pushed by the director (``bevdirect``
    # = local bevdirect-serve + pinned ne_cells; the only source in this
    # build).  Sidecar read by ne_h3.ne_source() on every fetch.
    _ne_src = str(body.get('ne_source') or request.args.get('ne_source') or '').strip().lower()
    if _ne_src == 'bevdirect':
        # Gate: never point a running processor at bevdirect unless the
        # binary + ne_cells package are present — kick the installer in
        # the background and refuse the start until then.
        try:
            import ne_h3 as _neh
            _bd = _neh.bevdirect_ready(probe_server=False)
            if not (_bd.get('binary') and _bd.get('package')):
                # Refuse the start; the director retries next tick, by
                # which time the install (minutes) is done.
                _started = _ne_tooling_install_async()
                app.logger.warning('ne_source=bevdirect requested but tooling not ready '
                                   '(%s) — refusing start, installing (started=%s)', _bd, _started)
                return jsonify({'error': 'bevdirect tooling not ready — installing; retry',
                                'ne_tooling': {k: _bd.get(k) for k in ('binary', 'binary_version', 'package',
                                                                      'package_stale', 'tag')},
                                'install_started': _started, 'retry': True}), 503
        except Exception as e:
            app.logger.warning('ne_source=bevdirect gate failed: %s — refusing start', e)
            return jsonify({'error': f'bevdirect tooling gate failed: {e}', 'retry': True}), 503
    if _ne_src == 'bevdirect':
        try:
            Path('data/austria_processor/ne_source').write_text(_ne_src)
        except Exception:
            pass
    # VTC pilot (docs/vct-pilot.md): per-peer flag in the start payload →
    # sidecar read by vct_pilot.enabled() at every KG's NE step.  Absent /
    # false clears it, so a peer leaving the pilot stops at its next start.
    # Tooling gate like ne_source=bevdirect: missing binary/package → stage
    # it in the background and stay off until the next start.
    try:
        import vct_pilot as _vct
        _want = str(body.get('vct_pilot') if body.get('vct_pilot') is not None
                    else request.args.get('vct_pilot', '')).strip().lower() in ('1', 'true', 'yes', 'on')
        if _want:
            import ne_h3 as _neh
            _bd = _neh.bevdirect_ready(probe_server=False)
            if not (_bd.get('binary') and _bd.get('package')):
                app.logger.warning('vct_pilot requested but tooling not ready (%s) — installing, staying off', _bd)
                _ne_tooling_install_async()
                _want = False
        if _want != _vct.enabled():
            app.logger.info('vct_pilot flag %s requested but the switch is SRTM_BEV_VECTOR_CONTEXT (currently %s)',
                            'ON' if _want else 'OFF', 'ON' if _vct.enabled() else 'OFF')
    except Exception as e:
        app.logger.warning('vct_pilot start flag: %s', e)
    _v2_marker = Path('data/austria_processor/v2_upgrade_mode')
    if v2_upgrade:
        args.append('--v2-upgrade')
        # Marker read by processing_queue_get: upgrade codes are "complete"
        # by every v1 oracle and would otherwise be pruned from the
        # whitelist the director just PUT, before the processor reads it.
        try:
            _v2_marker.write_text(time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
        except Exception:
            pass
    else:
        _v2_marker.unlink(missing_ok=True)

    # Pass peer URLs so the subprocess can de-dup against peers' current
    # KGs (block-aware via parent_kg_code). Without this, two cache-only
    # peers can race the same KG when their whitelist slices overlap or
    # they fall through to nearest-neighbour scanning. Self-URL is
    # filtered out so we don't claim work against ourselves.
    try:
        peer_urls_for_proc = _get_peer_urls() or []
        # Drop our own URL — match by host
        import socket as _sock
        _self_host = _sock.gethostname()
        peer_urls_for_proc = [u for u in peer_urls_for_proc if _self_host not in u]
        if peer_urls_for_proc:
            args.append('--peers')
            args.extend(peer_urls_for_proc)
    except Exception as _pe:
        log.warning('Could not enumerate peer URLs for subprocess: %s', _pe)

    log_file = Path('data/austria_processor/logs/processor.log')
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_fd = open(log_file, 'a')

    # Zenodo upload-mutex broker URL for the processor (config.ZENODO_LOCK_URL,
    # else the local broker / app route on the director, else the primary).
    proc_env = os.environ.copy()
    if cred_indices:
        try:
            cs = ','.join(str(int(i)) for i in cred_indices if int(i) >= 0)
            if cs:
                proc_env['COPERNICUS_CRED_INDICES'] = cs
        except Exception:
            pass
    if lat_strips:
        try:
            # Cells are 4-tuples [south, north, west, east]; legacy
            # strips are 2-tuples [south, north]. Route to the right
            # env var so the processor can apply the correct filter.
            tuples = [list(t) for t in lat_strips]
            if tuples and len(tuples[0]) == 4:
                proc_env['KG_CELL_FILTER'] = json.dumps(tuples)
            else:
                proc_env['KG_LAT_STRIP_FILTER'] = json.dumps(tuples)
        except Exception:
            pass
    # Persist the director-issued assignment to a sidecar. The status
    # route reports cred_indices / cell_filter by scanning
    # /proc/<pid>/environ — but the visible pid is the root-owned sudo/
    # systemd-run wrapper, so the environ read fails with EACCES and
    # the peer reports cred_indices=None even while running a frontier
    # with creds. The director then sees an empty held plan and hard-
    # restarts the peer (Jul 2026 plan-drift loop). The sidecar is the
    # authoritative fallback: written on EVERY start (cleared when the
    # start carries no assignment) so it can never go stale across runs.
    try:
        _asn = Path('data/austria_processor/proc_assignment.json')
        _payload = {}
        if proc_env.get('COPERNICUS_CRED_INDICES'):
            _payload['cred_indices'] = [
                int(x) for x in
                proc_env['COPERNICUS_CRED_INDICES'].split(',') if x.strip()]
        if proc_env.get('KG_CELL_FILTER'):
            _payload['cell_filter'] = json.loads(proc_env['KG_CELL_FILTER'])
        if proc_env.get('KG_LAT_STRIP_FILTER'):
            _payload['lat_strip_filter'] = json.loads(
                proc_env['KG_LAT_STRIP_FILTER'])
        if '--repair-cells' in args:
            _payload['repair_probe'] = True
        if _payload:
            _payload['ts'] = time.time()
            _asn.write_text(json.dumps(_payload))
        elif _asn.exists():
            _asn.unlink()
    except Exception as _ae:
        log.warning('proc_assignment sidecar write failed: %s', _ae)
    if 'ZENODO_LOCK_URL' not in proc_env:
        if _config.ZENODO_LOCK_URL:
            proc_env['ZENODO_LOCK_URL'] = _config.ZENODO_LOCK_URL
        elif _config.is_director():
            # Prefer the standalone broker (zenodo_lock_broker.py) when it
            # is running; fall back to the in-app route on config.APP_URL.
            broker = f'http://127.0.0.1:{_config.APP_PORT + 1}'
            try:
                import requests as _req
                _r = _req.get(broker + '/api/v1/zenodo/lock', timeout=1.0)
                proc_env['ZENODO_LOCK_URL'] = broker if _r.status_code == 200 else _config.APP_URL
            except Exception:
                proc_env['ZENODO_LOCK_URL'] = _config.APP_URL
        else:
            proc_env['ZENODO_LOCK_URL'] = _config.PRIMARY_URL

    import subprocess
    # Launch inside a transient systemd scope so the processor lives in its
    # own cgroup with proper memory limits (8G/7G), instead of inheriting
    # srv.service's 5G/4G limits.  Without this, heavy KGs trigger memory
    # throttling (mem_cgroup_handle_over_high — observed 3-hour Felzenszwalb
    # stalls on at2).  We use --scope (not --service) so:
    #   * lifecycle stays with the director (no Restart=, no autostart)
    #   * _processor_process Popen handle still works for stop/pause/resume
    #   * subprocess survives srv.service restarts (start_new_session)
    #   * single source of truth: only the director starts processors
    unit_name = f'austria-processor-{int(time.time())}'
    # Probe which -p properties this systemd accepts. systemd 255 (Ubuntu
    # 24.04) rejects OOMScoreAdjust as a transient property and aborts
    # systemd-run with rc=1 — which silently kills the processor at start.
    # Probe each property with a tiny /bin/true and only keep the ones
    # that are accepted.
    def _probe_prop(prop):
        try:
            r = subprocess.run(
                ['sudo', '-n', 'systemd-run', '--scope', '--quiet',
                 '--unit', f'srtm-probe-{int(time.time()*1000)}',
                 '-p', prop, '--', '/bin/true'],
                capture_output=True, timeout=5,
            )
            return r.returncode == 0
        except Exception:
            return False
    cgroup_props = []
    for p in ('MemoryMax=8G', 'MemoryHigh=7G', 'OOMScoreAdjust=100'):
        if _probe_prop(p):
            cgroup_props += ['-p', p]
        else:
            log.warning('systemd-run does not accept %s on this host — dropping', p)
    # Drop privileges back to the service user so the subprocess can
    # import packages installed under ~/.local (e.g. pyproj). sudo +
    # systemd-run --scope otherwise spawns the processor as root with
    # HOME=/root, which fails to discover user-site packages and dies
    # with `ModuleNotFoundError: No module named 'pyproj'` at the very
    # first import. PYTHONUNBUFFERED keeps the log tail responsive.
    import pwd as _pwd
    try:
        _user = _pwd.getpwuid(os.getuid())
        _user_name = _user.pw_name
        _user_home = _user.pw_dir
    except Exception:
        _user_name, _user_home = os.environ.get('USER', 'nobody'), str(Path.home())
    # NOTE: `-p User=` is silently ignored by systemd-run --scope (it only
    # applies to --service units). The processor was running as root,
    # which made /proc/<pid>/environ unreadable from gunicorn (service uid)
    # and required sudo escalation just to kill it. Fix: drop privileges
    # explicitly inside the scope, so all -E env vars reach the python
    # child but uid is the service user.
    #
    # We use ``setpriv`` (util-linux), NOT ``runuser``/``su``. Both
    # ``runuser`` and ``su`` stay resident as the python's parent and, on
    # receiving SIGTERM, forward it to the child, wait **2 seconds**, then
    # SIGKILL it ("Session terminated, killing shell... ...killed.").
    # Every "graceful" stop/update from 2026-05-03 (37cea2a) until
    # 2026-09-21 therefore killed the processor mid-KG: the python
    # handler logged "will finish current KG then exit" and was SIGKILLed
    # 2 s later, the KG re-ran from tile checkpoints, and each such kill
    # counted a strike (kg_strikes.json) — which is what pushed 63330 to
    # 9 strikes and an adaptive split into 10 blocks during a day of six
    # rolling graceful updates. ``setpriv`` execs the target in place, so
    # the chain is sudo → python and sudo merely relays the signal.
    user_props = [
        '-E', f'HOME={_user_home}',
        '-E', f'USER={_user_name}',
        '-E', 'PYTHONUNBUFFERED=1',
    ]
    # systemd-run --scope with -p User= drops the Popen env=. Only -E
    # values are forwarded into the new user session. Promote our
    # director-set assignment env vars (and a few critical infra ones)
    # into -E flags so they actually reach the subprocess.
    _forward_keys = (
        'COPERNICUS_CRED_INDICES',
        'KG_LAT_STRIP_FILTER',
        'KG_CELL_FILTER',
        'ZENODO_LOCK_URL',
        'COPERNICUS_FORBIDDEN',
        'PATH',
        'LANG',
        'LC_ALL',
    )
    for _k in _forward_keys:
        _v = proc_env.get(_k)
        if _v:
            user_props += ['-E', f'{_k}={_v}']
    scope_args = (
        ['sudo', '-n', 'systemd-run', '--scope', '--quiet',
         '--unit', unit_name]
        + cgroup_props
        + user_props
        + ['--', 'setpriv', f'--reuid={_user_name}', f'--regid={_user_name}',
           '--init-groups', '--']
        + args
    )
    # Verify the scope can actually start by waiting briefly. If systemd-run
    # exits with non-zero (rejected property, sudo failure, ...), fall back
    # to plain Popen instead of letting the processor silently die.
    use_scope = True
    try:
        _processor_process = subprocess.Popen(
            scope_args, stdout=log_fd, stderr=subprocess.STDOUT,
            start_new_session=True, env=proc_env,
        )
        # Brief liveness check: systemd-run --scope keeps the parent alive
        # for the lifetime of the child. If it dies within 2s, the child
        # is gone.
        time.sleep(2)
        if _processor_process.poll() is not None:
            log.warning('systemd-run scope died with rc=%s — falling back to plain Popen',
                        _processor_process.returncode)
            raise RuntimeError(f'scope rc={_processor_process.returncode}')
        log.info('Austria processor started in scope %s: PID %d, args=%s',
                 unit_name, _processor_process.pid, args)
    except Exception as e:
        log.warning('systemd-run scope failed (%s); falling back to plain Popen', e)
        use_scope = False
        _processor_process = subprocess.Popen(
            args, stdout=log_fd, stderr=subprocess.STDOUT,
            start_new_session=True, env=proc_env,
        )
        log.info('Austria processor started (no cgroup): PID %d, args=%s',
                 _processor_process.pid, args)
    return jsonify({
        'status': 'started',
        'pid': _processor_process.pid,
        'method': 'systemd_scope' if use_scope else 'subprocess',
        'scope': unit_name if use_scope else None,
    })


@app.route('/api/v1/processing/pause', methods=['POST'])
def processing_pause():
    """Pause the processor (sends SIGSTOP to its process group)."""
    global _processor_process
    if _processor_process is None or _processor_process.poll() is not None:
        return jsonify({'error': 'Processor not running'}), 404
    import signal as _sig
    # Use killpg: when launched via `sudo systemd-run --scope`, the Popen
    # PID is sudo's, and sudo doesn't forward SIGSTOP to its child.  The
    # whole chain (sudo → systemd-run → python) shares one process group
    # because we set start_new_session=True, so killpg reaches python.
    try:
        os.killpg(os.getpgid(_processor_process.pid), _sig.SIGSTOP)
    except (ProcessLookupError, PermissionError, OSError):
        os.kill(_processor_process.pid, _sig.SIGSTOP)
    # Update progress file
    pf = Path('data/austria_processor/progress.json')
    if pf.exists():
        d = json.loads(pf.read_text())
        d['state'] = 'paused'
        pf.write_text(json.dumps(d, indent=2, default=str))
    return jsonify({'status': 'paused', 'pid': _processor_process.pid})


@app.route('/api/v1/processing/resume', methods=['POST'])
def processing_resume():
    """Resume the processor (sends SIGCONT to its process group)."""
    global _processor_process
    if _processor_process is None or _processor_process.poll() is not None:
        return jsonify({'error': 'Processor not running'}), 404
    import signal as _sig
    try:
        os.killpg(os.getpgid(_processor_process.pid), _sig.SIGCONT)
    except (ProcessLookupError, PermissionError, OSError):
        os.kill(_processor_process.pid, _sig.SIGCONT)
    pf = Path('data/austria_processor/progress.json')
    if pf.exists():
        d = json.loads(pf.read_text())
        d['state'] = 'running'
        pf.write_text(json.dumps(d, indent=2, default=str))
    return jsonify({'status': 'resumed', 'pid': _processor_process.pid})


def _processor_python_pids() -> list:
    """PIDs of the *python* austria_processor parent(s) only — never the
    ``sudo`` / ``systemd-run`` / ``runuser`` wrappers around it.

    Graceful stops must signal exactly this process. ``pkill -TERM -f
    austria_processor.py`` and ``os.killpg`` both also hit the wrappers,
    and ``runuser``/``su`` react to SIGTERM by SIGKILLing their child 2 s
    later — turning every "finish the current KG then exit" into a hard
    mid-KG kill (see the launch code for the full post-mortem). Peers
    still running the legacy runuser chain are covered too, because the
    wrapper never sees a signal when only the python PID is targeted.

    Pool workers (multiprocessing ``spawn``) have a ``-c from
    multiprocessing.spawn`` cmdline and are excluded by construction.
    """
    import subprocess as _sp
    pids = []
    try:
        out = _sp.check_output(['pgrep', '-af', 'austria_processor.py'],
                               text=True, timeout=3)
    except Exception:
        return pids
    for line in out.splitlines():
        try:
            pid_s, cmd = line.split(None, 1)
        except ValueError:
            continue
        argv0 = cmd.split()[0] if cmd.split() else ''
        if os.path.basename(argv0).startswith('python') and ' -c ' not in cmd:
            try:
                pids.append(int(pid_s))
            except ValueError:
                pass
    return pids


def _signal_processor_graceful() -> int:
    """SIGTERM only the python processor parent(s). Returns count signalled."""
    import signal as _sig
    n = 0
    for pid in _processor_python_pids():
        try:
            os.kill(pid, _sig.SIGTERM)
            n += 1
        except (ProcessLookupError, PermissionError, OSError):
            pass
    return n


@app.route('/api/v1/processing/stop', methods=['POST'])
def processing_stop():
    """Stop the processor and ALL its child subprocesses.

    The processor spawns children via multiprocessing.Pool(1) which can
    get stuck in long I/O (e.g. SSL uploads).  We kill the entire
    process group so nothing survives.

    Query/JSON params:
      graceful=1 → send SIGTERM only, don't escalate to SIGKILL. The
        processor sets _shutdown_requested and exits cleanly *after* the
        current KG finishes (can take an hour or more). Used by the
        director when pre-empting between KGs.
      after_kg=1 → alias for graceful, returns immediately.

    Strategy (default = hard stop):
    1. If we have the Popen handle → kill the whole process group
       (parent started with start_new_session=True so its PID == PGID).
    2. Else systemctl stop (sends SIGTERM to the cgroup).
    3. Else pkill SIGTERM all matching processes.
    4. Wait 3 s, then SIGKILL any survivors.
    """
    global _processor_process
    import subprocess as _sp
    import signal as _sig
    method = None

    # Parse graceful flag from query string OR JSON body
    body = request.get_json(silent=True) or {}
    # Optional ``peer_id`` proxies to that peer (same contract as
    # /processing/postpone).  Before 2026-10-04 this was silently ignored:
    # ``stop?peer_id=at205`` ran ``systemctl stop`` on the PRIMARY (no
    # processor → rc 0 → "stopped") while the peer kept uploading.
    peer_id = request.args.get('peer_id') or body.get('peer_id')
    if peer_id:
        cfg = pd.load_peers_config()
        peer_cfg = pd.get_peer_by_id(cfg, peer_id)
        if not peer_cfg:
            return jsonify({'error': f'Peer {peer_id} not found'}), 404
        url = peer_cfg.get('url')
        if url:
            try:
                import requests as _req
                _qs = {k: v for k, v in request.args.items() if k != 'peer_id'}
                _body = {k: v for k, v in body.items() if k != 'peer_id'}
                r = _req.post(url.rstrip('/') + '/api/v1/processing/stop', params=_qs,
                              json=_body or None, timeout=(3, 25), headers=pd._admin_headers())
                return (r.text, r.status_code,
                        {'Content-Type': r.headers.get('Content-Type', 'application/json')})
            except Exception as e:
                return jsonify({'error': f'Proxy to {peer_id} failed: {e}'}), 502
        # else: peer is the local primary, fall through
    graceful = (request.args.get('graceful') in ('1', 'true', 'yes')
                or request.args.get('after_kg') in ('1', 'true', 'yes')
                or body.get('graceful') is True
                or body.get('after_kg') is True)
    if graceful:
        # SIGTERM the python parent ONLY; its handler sets
        # _shutdown_requested and the loop exits at the next KG boundary.
        # We do NOT escalate to SIGKILL, and we deliberately do NOT use
        # killpg / pkill -f here: those also hit the sudo/runuser wrappers
        # and runuser SIGKILLs its child 2 s after a SIGTERM (the bug that
        # made every graceful stop a hard stop from May to Sep 2026).
        sent = _signal_processor_graceful() > 0
        return jsonify({
            'status': 'graceful_stop_requested' if sent else 'no_process',
            'method': 'sigterm_no_escalate',
            'note': 'processor will exit after current KG finishes',
        })

    def _proc_alive():
        try:
            _sp.check_output(['pgrep', '-f', 'austria_processor.py'], text=True, timeout=2)
            return True
        except Exception:
            return False

    def _kill_process_group(pid, sig):
        """Kill the entire process group rooted at *pid*."""
        try:
            os.killpg(os.getpgid(pid), sig)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False

    if _processor_process is not None and _processor_process.poll() is None:
        pid = _processor_process.pid
        # Kill entire process group (parent + multiprocessing children)
        _kill_process_group(pid, _sig.SIGTERM)
        _processor_process = None
        method = 'subprocess_pgkill'
    else:
        # Try systemctl stop — this sends SIGTERM to the whole cgroup
        try:
            r = _sp.run(['sudo', 'systemctl', 'stop', 'austria_processor'],
                        capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                method = 'systemctl'
        except Exception:
            pass
        # Fallback: pkill SIGTERM
        if not method:
            try:
                r = _sp.run(['pkill', '-f', 'austria_processor.py'],
                            capture_output=True, text=True, timeout=5)
                if r.returncode == 0:
                    method = 'pkill'
            except Exception:
                pass

    # Wait briefly, then SIGKILL if still alive
    if method and _proc_alive():
        time.sleep(3)
        if _proc_alive():
            # SIGKILL via process-group first, then pkill as backstop
            killed_pg = False
            if _processor_process is not None:
                killed_pg = _kill_process_group(
                    _processor_process.pid, _sig.SIGKILL)
            if not killed_pg:
                try:
                    _sp.run(['pkill', '-9', '-f', 'austria_processor.py'],
                            capture_output=True, text=True, timeout=5)
                except Exception:
                    pass
            method = method + '+kill9'
    elif not method:
        # Nothing worked with SIGTERM — go straight to SIGKILL
        try:
            r = _sp.run(['pkill', '-9', '-f', 'austria_processor.py'],
                        capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                method = 'kill9'
        except Exception:
            pass
    # Final escalation: processor was launched via `sudo systemd-run
    # --scope`, which puts the python child in its own systemd cgroup
    # owned by root. Plain SIGKILL from the gunicorn user fails with
    # EPERM on a few processes (the scope wrapper) even though the
    # python child is service-user-owned. Killing the entire scope cgroup via
    # sudo systemctl kill is the only thing that reliably reaches
    # everything (parent + multiprocessing children + any sudo wrapper).
    if _proc_alive():
        try:
            scopes = _sp.check_output(
                ['systemctl', 'list-units', '--type=scope', '--no-legend',
                 '--plain', '--all'],
                text=True, timeout=5,
            ).splitlines()
            for ln in scopes:
                name = ln.strip().split(None, 1)[0]
                if name.startswith('austria-processor-') and name.endswith('.scope'):
                    _sp.run(['sudo', '-n', 'systemctl', 'kill',
                             '--signal=SIGKILL', '--kill-whom=all', name],
                            capture_output=True, text=True, timeout=10)
                    _sp.run(['sudo', '-n', 'systemctl', 'stop', name],
                            capture_output=True, text=True, timeout=10)
                    method = (method or '') + '+scope_kill'
        except Exception as _e:
            log.warning('scope-kill failed: %s', _e)
        # Last resort: sudo pkill -9 (matches root-owned wrapper too).
        try:
            _sp.run(['sudo', '-n', 'pkill', '-9', '-f', 'austria_processor.py'],
                    capture_output=True, text=True, timeout=5)
        except Exception:
            pass
        if _proc_alive():
            method = (method or '') + '+still_alive'
    if not method:
        return jsonify({'error': 'Processor not running'}), 404
    pf = Path('data/austria_processor/progress.json')
    if pf.exists():
        try:
            d = json.loads(pf.read_text())
            d['state'] = 'stopped'
            pf.write_text(json.dumps(d, indent=2, default=str))
        except Exception:
            pass
    return jsonify({'status': 'stopped', 'method': method})


@app.route('/api/v1/processing/postpone', methods=['POST'])
def processing_postpone():
    """Postpone current KG — kill subprocess, re-queue 5 KGs later, no fail count bump.

    Optional ``peer_id`` (query or JSON body) proxies the request to that
    peer so the dashboard can postpone whichever peer's KG card is on
    screen, not just the local primary.
    """
    peer_id = request.args.get('peer_id') or (
        (request.get_json(silent=True) or {}).get('peer_id'))
    if peer_id:
        cfg = pd.load_peers_config()
        peer_cfg = pd.get_peer_by_id(cfg, peer_id)
        if not peer_cfg:
            return jsonify({'error': f'Peer {peer_id} not found'}), 404
        url = peer_cfg.get('url')
        if url:
            try:
                import requests as _req
                r = _req.post(url.rstrip('/') + '/api/v1/processing/postpone',
                              timeout=(3, 8), headers=pd._admin_headers())
                return (r.text, r.status_code,
                        {'Content-Type': r.headers.get('Content-Type', 'application/json')})
            except Exception as e:
                return jsonify({'error': f'Proxy to {peer_id} failed: {e}'}), 502
        # else: peer is the local primary, fall through
    postpone_file = Path('data/austria_processor/postpone_signal.json')
    # Read current KG from progress
    pf = Path('data/austria_processor/progress.json')
    kg_code = None
    if pf.exists():
        try:
            d = json.loads(pf.read_text())
            ckg = d.get('current_kg', {})
            kg_code = ckg.get('code')
        except Exception:
            pass
    if not kg_code:
        return jsonify({'error': 'No current KG to postpone'}), 404
    # Write signal file — processor main loop picks this up
    import datetime as _dt
    postpone_file.write_text(json.dumps({
        'kg_code': kg_code,
        'ts': _dt.datetime.now(_dt.timezone.utc).isoformat(),
    }))
    return jsonify({'status': 'postpone_requested', 'kg_code': kg_code})


@app.route('/api/v1/processing/single', methods=['POST'])
def processing_single():
    """Process a single KG (async in background)."""
    kg = request.args.get('kg') or (request.json.get('kg', '') if request.is_json else '')
    if not kg:
        return jsonify({'error': 'kg parameter required'}), 400
    return processing_start()  # reuse start with kg param


@app.route('/api/v1/processing/retry', methods=['POST'])
def processing_retry():
    """Retry a specific failed KG.

    Writes the KG code to ``retry_queue.json``.  The running processor
    picks this up each iteration and inserts the KG as the very next
    item in its processing queue.  Also cleans up the failed/progress
    state so the KG is no longer shown as failed.

    If the processor is NOT running, it is started automatically.
    """
    kg = request.args.get('kg') or (request.json.get('kg', '') if request.is_json else '')
    if not kg:
        return jsonify({'error': 'kg parameter required'}), 400

    data_dir = Path('data/austria_processor')
    actions = []

    # Write to retry queue (processor reads + clears each iteration)
    retry_path = data_dir / 'retry_queue.json'
    try:
        existing = []
        if retry_path.exists():
            existing = json.loads(retry_path.read_text())
        if kg not in existing:
            existing.append(kg)
        retry_path.write_text(json.dumps(existing))
        actions.append('added to retry_queue')
    except Exception as e:
        log.warning('retry: retry_queue.json: %s', e)

    # Remove from failed_kgs.json
    failed_path = data_dir / 'failed_kgs.json'
    if failed_path.exists():
        try:
            codes = set(json.loads(failed_path.read_text()))
            if kg in codes:
                codes.discard(kg)
                failed_path.write_text(json.dumps(sorted(codes), indent=2))
                actions.append('removed from failed_kgs')
        except Exception as e:
            log.warning('retry: failed_kgs.json: %s', e)

    # Remove from retried_kgs.json so it gets a fresh retry pass
    retried_path = data_dir / 'retried_kgs.json'
    if retried_path.exists():
        try:
            codes = set(json.loads(retried_path.read_text()))
            if kg in codes:
                codes.discard(kg)
                retried_path.write_text(json.dumps(sorted(codes), indent=2))
                actions.append('removed from retried_kgs')
        except Exception as e:
            log.warning('retry: retried_kgs.json: %s', e)

    # Reset failure count
    fc_path = data_dir / 'failure_counts.json'
    if fc_path.exists():
        try:
            fc = json.loads(fc_path.read_text())
            if kg in fc:
                del fc[kg]
                fc_path.write_text(json.dumps(fc, indent=2))
                actions.append('reset failure count')
        except Exception as e:
            log.warning('retry: failure_counts.json: %s', e)

    # Remove from progress tracker failed_kgs list
    progress_path = data_dir / 'progress.json'
    if progress_path.exists():
        try:
            d = json.loads(progress_path.read_text())
            flist = d.get('failed_kgs', [])
            d['failed_kgs'] = [f for f in flist if f.get('code') != kg]
            if len(d['failed_kgs']) != len(flist):
                d['failed'] = max(0, d.get('failed', 0) - 1)
                progress_path.write_text(json.dumps(d, indent=2, default=str))
                actions.append('removed from progress')
        except Exception as e:
            log.warning('retry: progress.json: %s', e)

    # Remove error entry from manifest
    manifest_path = data_dir / 'zenodo_manifest.json'
    if manifest_path.exists():
        try:
            from zenodo_client import Manifest
            m = Manifest(str(manifest_path))
            m.delete(f'{kg}_error')
            m.save()
            actions.append('removed from manifest')
        except Exception:
            pass

    # If processor is not running (neither systemd nor subprocess), start it
    processor_running = ((_processor_process is not None
                          and _processor_process.poll() is None)
                         or _is_processor_running())
    if not processor_running:
        return processing_start()

    # Processor is running — it will pick up the retry queue entry
    return jsonify({
        'status': 'queued_for_retry',
        'kg': kg,
        'actions': actions,
        'note': 'KG will be processed next by the running processor.',
    })


@app.route('/api/v1/processing/prioritize', methods=['POST'])
def processing_prioritize():
    """Prioritize KGs for processing — by bbox or explicit codes.

    Accepts JSON body with either:
      - bbox: {west, south, east, north} — resolves to KG codes via the search index
      - kgs: ["63349", "63350", ...] — explicit KG codes

    Filters out already-processed KGs and writes remaining to retry_queue.json.
    The running processor picks these up as next-in-queue.
    """
    data = request.get_json(silent=True) or {}
    # Also accept query params for bbox
    bbox = data.get('bbox')
    kgs = data.get('kgs', [])

    if not bbox and not kgs:
        # Try query params
        try:
            bbox = {
                'west': float(request.args['west']),
                'south': float(request.args['south']),
                'east': float(request.args['east']),
                'north': float(request.args['north']),
            }
        except (KeyError, ValueError):
            pass

    if not bbox and not kgs:
        return jsonify({'error': 'Provide bbox (west/south/east/north) or kgs array'}), 400

    # Resolve bbox to KG codes via the local search index
    if bbox:
        try:
            import search_index as _si
            kgs = _si.get_index().kgs_in_bbox(
                float(bbox['west']), float(bbox['south']),
                float(bbox['east']), float(bbox['north']), processed_only=False)
        except Exception as e:
            return jsonify({'error': f'Failed to resolve bbox to KGs: {e}'}), 502

    if not kgs:
        return jsonify({'error': 'No KGs found in the given area'}), 404

    # Filter out already-processed KGs.
    # `processed` covers direct completion + block codes (e.g. '49006-south').
    # If a parent KG was *split* and all blocks are done, the parent code
    # itself is NOT in `processed` (only its block codes are). Detect that
    # case so we don't requeue '49006' when '49006-south/center/north' are
    # already done. Mirrors the GET handler's `_parent_fully_done` logic.
    data_dir = Path('data/austria_processor')
    processed = _get_completed_kgs()
    try:
        from kg_splitter import maybe_split_kg, all_block_codes_for_parent, is_block_code
        idx = si.get_index()
        _conn = idx._conn()
        def _parent_fully_done(code: str) -> bool:
            if is_block_code(code):
                return False
            row = _conn.execute(
                'SELECT min_lon, min_lat, max_lon, max_lat, kg_name '
                'FROM kg WHERE kg_code=?', (code,)).fetchone()
            if not row or row['min_lon'] is None:
                return False
            fake_kg = {'kg_code': code, 'kg_name': row['kg_name'],
                       'bbox': {'min_lon': row['min_lon'],
                                'min_lat': row['min_lat'],
                                'max_lon': row['max_lon'],
                                'max_lat': row['max_lat']}}
            blocks = maybe_split_kg(fake_kg)
            if len(blocks) <= 1:
                return False
            done = all_block_codes_for_parent(code, processed)
            return len(done) >= len(blocks)
    except Exception:
        def _parent_fully_done(code: str) -> bool:
            return False
    unprocessed = [k for k in kgs
                   if k not in processed and not _parent_fully_done(k)]
    already_done = [k for k in kgs
                    if k in processed or _parent_fully_done(k)]

    # Write unprocessed to front of retry queue (priority = first)
    queued = []
    if unprocessed:
        retry_path = data_dir / 'retry_queue.json'
        try:
            existing = []
            if retry_path.exists():
                existing = json.loads(retry_path.read_text())
            existing_set = set(existing)
            for code in unprocessed:
                if code not in existing_set:
                    queued.append(code)
            # Prepend new KGs to front of queue
            existing = queued + existing
            retry_path.write_text(json.dumps(existing))
        except Exception as e:
            return jsonify({'error': f'Failed to write retry queue: {e}'}), 500

    return jsonify({
        'status': 'prioritized',
        'total_kgs': len(kgs),
        'queued': len(queued),
        'already_processed': len(already_done),
        'already_in_queue': len(unprocessed) - len(queued),
        'queued_codes': queued,
        'already_done_codes': already_done,
        'note': f'{len(queued)} KGs queued for priority processing.' if queued else 'All KGs already processed.',
    })


LOCAL_JSON_ORPHAN_GRACE_S = 24 * 3600


def _get_completed_kgs() -> set:
    """Return set of KG codes that have been successfully processed.

    Tombstoned KGs (force-requeued by an operator) are excluded so they
    aren't silently filtered out of the priority queue or advertised
    as completed to peers.
    """
    data_dir = Path('data/austria_processor')
    completed = set()
    removed_json: set = set()
    entries: dict = {}
    manifest_path = data_dir / 'zenodo_manifest.json'
    if manifest_path.exists():
        try:
            import json_cache
            m = json_cache.load(manifest_path) or {}
            entries = m.get('entries', m)
            for key in entries:
                if not key.endswith('_json'):
                    continue
                _e = entries[key] or {}
                _st = str(_e.get('status') or '')
                if 'error' in _st:
                    continue
                # ``status=removed`` (size 0) = product deleted on Zenodo
                # (same rule as the coverage oracle) — the KG needs a
                # re-run, so it must not be advertised as completed.
                if _st == 'removed' or not int(_e.get('size') or 0):
                    removed_json.add(key.replace('_json', ''))
                    continue
                completed.add(key.replace('_json', ''))
        except Exception:
            pass
    json_dir = data_dir / 'json'
    if json_dir.exists():
        # A local JSON without a committed manifest ``_json`` only counts
        # while it is fresh (the write->upload window). An old orphan is a
        # failed upload that was re-queued (at240 kept 31030.json from a
        # 2026-10-08 Zenodo outage and advertised it ``completed`` to the
        # whole fleet for a month -- nobody could schedule the KG).
        _fresh_before = time.time() - LOCAL_JSON_ORPHAN_GRACE_S
        for jf in json_dir.glob('*.json'):
            if jf.stem in removed_json:
                continue   # stale local copy of a removed product
            if jf.stem not in completed:
                try:
                    if jf.stat().st_mtime < _fresh_before:
                        continue   # orphan: no committed product, not in flight
                except OSError:
                    continue
            completed.add(jf.stem)
    # Split parents covered by blocks of ANY historical layout count as
    # completed too (layout drift, 2026-11-10: 91123 Wolfurt was finished
    # as 7 directional blocks, its strike count later moved the plan to 8
    # doubled blocks; a peer whose pending list only knew block *codes*
    # re-ran the whole parent under the new layout — 8 × ~1.5 h + 5 GB of
    # uploads for nothing). Advertising the parent in ``completed`` makes
    # every consumer (peers' ``peer_claimed`` → skip split, director
    # ``_frontier_cells``, queue pruning) agree with the coverage oracle.
    try:
        completed |= _coverage_complete_parents(json_dir=json_dir)
    except Exception:
        pass
    # Drop tombstoned KGs (force-requeued by operator).
    try:
        if _tombstone_path.exists():
            tdata = json.loads(_tombstone_path.read_text())
            if isinstance(tdata, dict):
                # ... unless the code's own ``_json`` already postdates every
                # tombstone it has (requeue_rule.py): the requested run is
                # done.  Dropping it here made the peer that had just
                # finished a requeue stop advertising it, and the next peer
                # with the tombstone ran it again (84006-southeast-2).
                import requeue_rule as _rr
                completed -= _rr.open_codes(tdata, lambda _c: (entries or {}).get(_c + '_json'))
    except Exception:
        pass
    return completed


# Geometrically complete split parents (no own live ``_json``, blocks of
# some layout cover the bbox). The oracle costs ~14 s over the whole
# manifest (1 354 parents, 2026-11-10), so it is computed in a background
# thread, keyed on the manifest file signature, and persisted so both
# gunicorn workers + a restart reuse it. Until the first pass lands the
# persisted set (or nothing) is returned — a stale answer only means a
# drift parent is advertised a few minutes late, never wrongly.
_COV_PARENTS_FILE = Path('data/austria_processor/coverage_complete_parents.json')
_COV_PARENTS_TTL_S = 600
_cov_parents_lock = threading.Lock()
_cov_parents_state: dict = {'sig': None, 'at': 0.0, 'codes': None, 'busy': False}


def _coverage_complete_parents(json_dir=None) -> set:
    mf = Path('data/austria_processor/zenodo_manifest.json')
    try:
        st = mf.stat()
        sig = (int(st.st_mtime), st.st_size)
    except OSError:
        return set()
    now = time.time()
    with _cov_parents_lock:
        s = _cov_parents_state
        if s['codes'] is None and _COV_PARENTS_FILE.exists():
            try:
                d = json.loads(_COV_PARENTS_FILE.read_text())
                s['codes'] = set(d.get('codes') or [])
                s['sig'] = tuple(d.get('sig') or ()) or None
                s['at'] = float(d.get('at') or 0)
            except Exception:
                s['codes'] = set()
        fresh = (s['sig'] == sig) or (now - s['at'] < _COV_PARENTS_TTL_S)
        if not fresh and not s['busy']:
            s['busy'] = True
            threading.Thread(target=_refresh_coverage_complete_parents,
                             args=(sig, json_dir), daemon=True,
                             name='cov-parents').start()
        return set(s['codes'] or ())


def _refresh_coverage_complete_parents(sig, json_dir=None):
    try:
        from kg_splitter import is_block_code, parent_kg_code
        import json_cache
        m = json_cache.load(Path('data/austria_processor/zenodo_manifest.json')) or {}
        entries = m.get('entries', m)
        live = set()
        for k, e in entries.items():
            if not k.endswith('_json') or not isinstance(e, dict):
                continue
            stt = str(e.get('status') or '')
            if 'error' in stt or stt == 'removed' or not int(e.get('size') or 0):
                continue
            live.add(k[:-5])
        parents = {parent_kg_code(c) for c in live if is_block_code(c)}
        out = set()
        for p in sorted(parents - live):
            try:
                if _kg_coverage_complete(p, entries, json_dir=json_dir)[0]:
                    out.add(p)
            except Exception:
                continue
        with _cov_parents_lock:
            _cov_parents_state.update(sig=sig, at=time.time(), codes=out)
        try:
            tmp = _COV_PARENTS_FILE.with_suffix('.tmp')
            tmp.write_text(json.dumps({'sig': list(sig), 'at': time.time(),
                                       'codes': sorted(out)}))
            os.replace(tmp, _COV_PARENTS_FILE)
        except Exception:
            pass
        log.info('coverage-complete parents: %d split parents covered by '
                 'blocks of a historical layout (advertised as completed)', len(out))
    except Exception as e:
        log.warning('coverage-complete parents refresh failed: %s', e)
    finally:
        with _cov_parents_lock:
            _cov_parents_state['busy'] = False


# === SECTION: KG geographic-coverage completion oracle ===
# A KG is "complete" iff its committed ``_json`` products geographically
# cover the parent bbox. Split KGs are an EXACT axis-aligned grid partition
# of the parent (see ``kg_splitter._split_bbox_grid``: the union of all block
# bboxes equals the parent bbox). Coverage is therefore immune to split-
# layout drift -- unlike re-running ``maybe_split_kg()``, whose block set
# changes as ``kg_strikes.json`` counts change. That drift was mislabelling
# historically-split KGs in BOTH directions: genuinely-complete ones
# (40326/62013 -- east+west tile the parent) were re-dispatched forever
# (double-processing + wasteful multi-GB re-uploads) and never drained from
# the priority queue, while genuinely-incomplete ones (40016 -- only -west;
# 32001 -- north third missing) were only flagged correctly by luck of the
# current strike count. This oracle replaces the ``maybe_split_kg``-based
# check everywhere a "is this KG done?" decision is made (Jun 2026).
import re as _re_cov

_COV_JSON_DIR = Path('data/austria_processor/json')
_COV_BBOX_RE = _re_cov.compile(r'"bbox"\s*:\s*\{(.*?)\}', _re_cov.DOTALL)


def _read_bbox_cheap(code, json_dir=None):
    """``(min_lon, min_lat, max_lon, max_lat)`` from a KG/block JSON without
    parsing the whole multi-MB file -- the ``bbox`` object sits in the first
    few hundred bytes. Returns ``None`` if unreadable / absent."""
    jd = json_dir or _COV_JSON_DIR
    try:
        with open(Path(jd) / f'{code}.json', 'r') as f:
            head = f.read(4096)
    except OSError:
        # v1 file gone after v2 ingest → indexed bbox column in the store.
        try:
            import kg_v2_store as _kvs
            return _kvs.get_bbox(code)
        except Exception:
            return None
    m = _COV_BBOX_RE.search(head)
    if not m:
        return None
    body = m.group(1)

    def _g(key):
        mm = _re_cov.search(r'"' + key + r'"\s*:\s*(-?\d+(?:\.\d+)?)', body)
        return float(mm.group(1)) if mm else None
    vals = [_g('min_lon'), _g('min_lat'), _g('max_lon'), _g('max_lat')]
    return tuple(vals) if all(v is not None for v in vals) else None


def _rects_cover_parent(parent, rects):
    """Exact axis-aligned rectangle coverage via coordinate compression:
    do ``rects`` (committed product bboxes) cover the ``parent`` bbox?
    Every sub-rectangle of the compressed grid must lie inside >=1 rect."""
    plo, pla, phi, pha = parent
    if phi <= plo or pha <= pla or not rects:
        return False
    eps = 1e-9
    xs = sorted({plo, phi} | {r[0] for r in rects} | {r[2] for r in rects})
    ys = sorted({pla, pha} | {r[1] for r in rects} | {r[3] for r in rects})
    xs = [x for x in xs if plo - eps <= x <= phi + eps]
    ys = [y for y in ys if pla - eps <= y <= pha + eps]
    for i in range(len(xs) - 1):
        cx = (xs[i] + xs[i + 1]) / 2.0
        for j in range(len(ys) - 1):
            cy = (ys[j] + ys[j + 1]) / 2.0
            if not any(r[0] - eps <= cx <= r[2] + eps
                       and r[1] - eps <= cy <= r[3] + eps for r in rects):
                return False
    return True


def _parent_bbox_from_index(code):
    try:
        row = si.get_index()._conn().execute(
            'SELECT min_lon, min_lat, max_lon, max_lat FROM kg WHERE kg_code=?',
            (code,)).fetchone()
        if row and row['min_lon'] is not None:
            return (row['min_lon'], row['min_lat'], row['max_lon'], row['max_lat'])
    except Exception:
        pass
    return None


def _kg_coverage_complete(code, mentries, after_ts=None, json_dir=None):
    """``(complete, newest_uploaded_at)`` -- geographic-coverage oracle.

    * Block code: complete iff its own committed ``_json`` exists.
    * Parent code: complete iff committed ``_json`` products (the plain
      parent and/or its blocks, in any historical split layout) cover the
      parent bbox. When ``after_ts`` is given, additionally require the
      newest covering product to postdate it (re-completion semantics for
      force-requeue tombstones).

    Conservative on ambiguity: if a committed block's geometry can't be read
    we fall back to "parent ``_json`` present" rather than guessing coverage,
    so the oracle never claims a KG is done when it might have a hole (worst
    case it is reprocessed, never silently lost)."""
    if not isinstance(mentries, dict):
        return (False, '')
    from kg_splitter import is_block_code as _isb

    def _good_ts(c):
        e = mentries.get(c + '_json')
        if not isinstance(e, dict) or 'error' in (e.get('status', '') or ''):
            return None
        # status=removed records (stale_blocks / legacy clean-up keep the
        # record with size 0 so the removal propagates) are NOT coverage:
        # counting them let the oracle call 56404 complete on its retired
        # unsplit product alone (2026-10-30).
        if str(e.get('status') or '') == 'removed' or not int(e.get('size') or 0):
            return None
        return e.get('uploaded_at') or ''  # '' = committed but timestamp-less

    if _isb(code):
        ua = _good_ts(code)
        if ua is None:
            return (False, '')
        ok = (after_ts is None) or bool(ua and str(ua) > str(after_ts))
        return (ok, ua or '')

    parent_ua = _good_ts(code)
    fam = []  # (block_or_parent_code, uploaded_at)
    pre = code + '-'
    for k in mentries:
        if not k.endswith('_json'):
            continue
        c = k[:-5]
        if c != code and not c.startswith(pre):
            continue
        ua = _good_ts(c)
        if ua is not None:
            fam.append((c, ua))
    if not fam:
        return (False, '')
    newest = max((ua for _, ua in fam if ua), default='')

    pbbox = _parent_bbox_from_index(code)
    if pbbox is None:
        complete = parent_ua is not None
    else:
        rects, ok_geom = [], True
        for c, _ in fam:
            if c == code:
                rects.append(pbbox)
                continue
            bb = _read_bbox_cheap(c, json_dir)
            if bb is None:
                # Unreadable geometry (block JSON not ingested yet / gone):
                # leave it out. Coverage is monotone in the rect set, so
                # the readable blocks can still prove completeness on
                # their own (a fresh drift-layout block landing must not
                # flip a parent already covered by the old layout back to
                # 'pending', 2026-11-10 91123); only when they don't do
                # we fall back to the conservative parent-json rule.
                ok_geom = False
                continue
            rects.append(bb)
        complete = _rects_cover_parent(pbbox, rects) or (
            (parent_ua is not None) if not ok_geom else False)
    if not complete:
        return (False, newest)
    if after_ts is not None:
        return (bool(newest and str(newest) > str(after_ts)), newest)
    return (True, newest)


# === SECTION: split-layout-drift wedge detection & repair ===
# A parent KG can wedge itself permanently in ``retry_queue.json`` when its
# block layout CHANGED between processing runs. ``kg_splitter.maybe_split_kg``
# is a function of ``kg_strikes.json``: as strikes accumulate the adaptive
# split raises the block count (e.g. Egg/91007: 8 blocks at 0-1 strikes -> 15
# blocks at 2 strikes). Labels are reused across layouts but their bboxes are
# NOT the same rectangles. The manifest then holds a mix of old- and
# new-geometry block ``_json`` products whose *label set* happens to cover
# every label of the current layout, while their *geometry* leaves a hole:
#
#   * ``process.html`` renders one pip per label -> 15/15 filled -> "complete"
#   * ``_kg_coverage_complete`` judges geometry -> hole -> never pruned
#   * ``austria_processor`` skips every block of the current layout because
#     all those block CODES are in ``completed_codes`` -> nothing schedulable
#
# Net effect: an immortal queue entry with a real data hole and no peer able
# to make progress on it. The repair is to invalidate the *old-geometry*
# block(s) whose current-layout bbox spans the hole, so they get re-processed
# with today's geometry and the coverage closes.


def _current_block_bboxes(code):
    """``{block_code: (min_lon, min_lat, max_lon, max_lat)}`` for ``code``
    under the CURRENT split layout, or ``{}`` when the KG isn't split (or the
    index has no bbox for it)."""
    pbbox = _parent_bbox_from_index(code)
    if pbbox is None:
        return {}
    try:
        from kg_splitter import maybe_split_kg
        blocks = maybe_split_kg({
            'kg_code': code, 'kg_name': code,
            'bbox': {'min_lon': pbbox[0], 'min_lat': pbbox[1],
                     'max_lon': pbbox[2], 'max_lat': pbbox[3]},
        })
    except Exception:
        return {}
    if len(blocks) < 2:
        return {}
    out = {}
    for b in blocks:
        bb = b.get('bbox') or {}
        try:
            out[b['kg_code']] = (bb['min_lon'], bb['min_lat'],
                                 bb['max_lon'], bb['max_lat'])
        except (KeyError, TypeError):
            return {}
    return out


def _coverage_holes(parent, rects):
    """Sub-rectangles of ``parent`` not covered by any of ``rects``.

    Same coordinate-compression grid as ``_rects_cover_parent`` (which is just
    ``not _coverage_holes(...)``, kept separate so the hot path stays cheap).
    """
    plo, pla, phi, pha = parent
    if phi <= plo or pha <= pla:
        return []
    eps = 1e-9
    xs = sorted({plo, phi} | {r[0] for r in rects} | {r[2] for r in rects})
    ys = sorted({pla, pha} | {r[1] for r in rects} | {r[3] for r in rects})
    xs = [x for x in xs if plo - eps <= x <= phi + eps]
    ys = [y for y in ys if pla - eps <= y <= pha + eps]
    holes = []
    for i in range(len(xs) - 1):
        for j in range(len(ys) - 1):
            cx = (xs[i] + xs[i + 1]) / 2.0
            cy = (ys[j] + ys[j + 1]) / 2.0
            if not any(r[0] - eps <= cx <= r[2] + eps
                       and r[1] - eps <= cy <= r[3] + eps for r in rects):
                holes.append((xs[i], ys[j], xs[i + 1], ys[j + 1]))
    return holes


def _split_drift_plan(code, mentries, json_dir=None, max_rounds=6):
    """``(plan, closes)`` -- minimal set of block codes to re-process so a
    drift-wedged parent's coverage closes.

    ``plan`` is a list of CURRENT-layout block codes; re-processing them
    replaces their committed (old-geometry) bbox with today's bbox.
    ``closes`` says whether the plan is provably sufficient. Empty plan means
    the parent isn't repairable this way (no split layout / no hole / hole not
    reachable by any current block -- e.g. the index bbox itself changed).

    Greedy fixpoint: paint committed bboxes, find holes, adopt every current
    block whose new bbox intersects a hole, repeat. Adopting a block can open
    a *new* hole where its old bbox used to sit, hence the iteration.
    """
    pbbox = _parent_bbox_from_index(code)
    cur = _current_block_bboxes(code)
    if pbbox is None or not cur:
        return ([], False)
    committed = {}
    pre = code + '-'
    for k in mentries or {}:
        if not k.endswith('_json'):
            continue
        c = k[:-5]
        if not c.startswith(pre):
            continue
        e = mentries.get(k)
        if not isinstance(e, dict) or 'error' in (e.get('status', '') or ''):
            continue
        bb = _read_bbox_cheap(c, json_dir)
        if bb is None:
            return ([], False)  # can't reason about geometry -- stay safe
        committed[c] = bb
    if not committed:
        return ([], False)

    def _intersects(a, b):
        return not (a[2] <= b[0] or b[2] <= a[0]
                    or a[3] <= b[1] or b[3] <= a[1])

    plan = []
    for _ in range(max_rounds):
        rects = [cur[c] if c in plan else bb for c, bb in committed.items()]
        rects += [cur[c] for c in plan if c not in committed]
        holes = _coverage_holes(pbbox, rects)
        if not holes:
            return (sorted(plan), True)
        add = [c for c, nb in cur.items()
               if c not in plan and any(_intersects(nb, h) for h in holes)]
        if not add:
            return (sorted(plan), False)
        plan.extend(add)
    return (sorted(plan), False)


def _split_drift_wedged(code, mentries, json_dir=None):
    """``(wedged, plan)`` for a parent code.

    Wedged := coverage-incomplete AND every block of the current layout
    already has a committed ``_json`` (so ``austria_processor`` has nothing
    schedulable and the code can never drain). ``plan`` is the repair set
    from ``_split_drift_plan``.
    """
    try:
        from kg_splitter import is_block_code
    except Exception:
        return (False, [])
    if not code or is_block_code(code):
        return (False, [])
    if not isinstance(mentries, dict):
        return (False, [])
    try:
        done, _ = _kg_coverage_complete(code, mentries, json_dir=json_dir)
    except Exception:
        return (False, [])
    if done:
        return (False, [])
    cur = _current_block_bboxes(code)
    if not cur:
        return (False, [])

    def _committed(c):
        e = mentries.get(c + '_json')
        return isinstance(e, dict) and 'error' not in (e.get('status', '') or '')
    if any(not _committed(c) for c in cur):
        return (False, [])  # normal case: blocks still schedulable
    plan, _closes = _split_drift_plan(code, mentries, json_dir=json_dir)
    return (True, plan)


def _manifest_drop_keys(keys, *, reason=''):
    """Drop manifest ``keys`` (atomic rewrite) + stamp tombstones so the
    peer-sync merge doesn't re-import them. Returns the keys actually
    removed. Shared by the split-drift repair and ``v2_ingest`` (dangling
    ``_json_v2`` whose Zenodo deposit is gone)."""
    manifest_path = Path('data/austria_processor/zenodo_manifest.json')
    with _mf_lock():
        try:
            mdata = json.loads(manifest_path.read_text())
        except Exception:
            return []
        mentries = mdata.get('entries', mdata) or {}
        dropped = [k for k in keys if k in mentries]
        if not dropped:
            return []
        from datetime import datetime as _dt_r, timezone as _tz_r
        ts = _dt_r.now(_tz_r.utc).isoformat()
        for k in dropped:
            mentries.pop(k, None)
            _MANIFEST_TOMBSTONES[k] = ts
        try:
            import tempfile as _tf
            fd, tmp = _tf.mkstemp(dir=manifest_path.parent, suffix='.tmp',
                                  prefix='.manifest_')
            try:
                with os.fdopen(fd, 'w') as f:
                    json.dump({'entries': mentries}, f, indent=2, sort_keys=True)
                os.replace(tmp, manifest_path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except Exception as e:
            log.warning('manifest drop %s (%s): write failed: %s', dropped, reason, e)
            return []
    try:
        _persist_tombstones_merged()
    except Exception:
        pass
    log.info('manifest: dropped %s (%s)', dropped, reason or 'no reason given')
    return dropped


def _repair_split_drift(code, plan, *, dry_run=False):
    """Invalidate ``plan`` blocks so they re-process under today's geometry.

    Deletes each block's ``_json`` / ``_full_gpkg`` / ``_light_gpkg`` manifest
    entry and stamps a tombstone for it, so (a) the coverage oracle sees the
    parent as incomplete for a *reachable* reason, (b) ``austria_processor``
    finds those block codes schedulable again, and (c) the peer-sync thread
    doesn't re-import the stale entries from another peer.

    Returns the list of manifest keys dropped.
    """
    if not plan:
        return []
    manifest_path = Path('data/austria_processor/zenodo_manifest.json')
    with _mf_lock():
        try:
            mdata = json.loads(manifest_path.read_text())
        except Exception:
            return []
        mentries = mdata.get('entries', mdata) or {}
        suffixes = ('_json', '_full_gpkg', '_light_gpkg', '_json_v2', '_light_gpkg_v2')
        dropped = [b + s for b in plan for s in suffixes if (b + s) in mentries]
        if not dropped or dry_run:
            return dropped
        from datetime import datetime as _dt_r, timezone as _tz_r
        ts = _dt_r.now(_tz_r.utc).isoformat()
        for k in dropped:
            mentries.pop(k, None)
            _MANIFEST_TOMBSTONES[k] = ts
        try:
            import tempfile as _tf
            fd, tmp = _tf.mkstemp(dir=manifest_path.parent, suffix='.tmp',
                                  prefix='.manifest_')
            try:
                with os.fdopen(fd, 'w') as f:
                    json.dump({'entries': mentries}, f, indent=2, sort_keys=True)
                os.replace(tmp, manifest_path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except Exception as e:
            log.warning('split-drift repair %s: manifest write failed: %s', code, e)
            return []
    # Local JSONs must go too: _get_completed_kgs() also scans data/.../json,
    # so a leftover file would keep the block "completed" for the processor.
    for b in plan:
        try:
            (Path('data/austria_processor/json') / f'{b}.json').unlink()
        except OSError:
            pass
    try:
        _persist_tombstones_merged()
    except Exception:
        pass
    return dropped


def _requeue_recompleted(code, requeue_ts, mentries):
    """True iff a force-requeued KG has genuinely *re-completed* since its
    ``<code>_requeue`` tombstone was stamped at ``requeue_ts``.

    Coverage-oracle backed (split-layout-drift immune): a parent re-completes
    when its committed ``_json`` products geographically cover the parent
    bbox AND the newest covering upload postdates ``requeue_ts``. A block code
    re-completes when its own ``_json`` postdates ``requeue_ts``. See
    ``_kg_coverage_complete``.
    """
    if not requeue_ts or not isinstance(mentries, dict):
        return False
    try:
        done, _newest = _kg_coverage_complete(code, mentries, after_ts=requeue_ts)
        return bool(done)
    except Exception:
        return False


def _kg_structurally_complete(code, mentries):
    """True iff the KG currently has all its products committed, judged by
    geographic coverage of the parent bbox (split-layout-drift immune).

    Non-split / single-pass: the plain ``<code>_json`` covers the whole
    parent bbox. Historically-split parent: its committed block ``_json``
    products tile the parent bbox (any era's split layout). Block code: its
    own ``<code>_json``. Ignores timestamps -- answers only "is it done right
    now?". See ``_kg_coverage_complete``.
    """
    if not isinstance(mentries, dict):
        return False
    try:
        done, _newest = _kg_coverage_complete(code, mentries)
        return bool(done)
    except Exception:
        return False


@app.route('/api/v1/processing/completed_recent')
def processing_completed_recent():
    """Return recently completed KGs in chronological order (most recent last).

    Used by the dashboard to swipe through completed KGs.
    """
    data_dir = Path('data/austria_processor')
    manifest_path = data_dir / 'zenodo_manifest.json'
    try:
        from kg_splitter import parent_kg_code
    except Exception:
        def parent_kg_code(c):
            return c.split('-', 1)[0] if '-' in c else c
    # Source of truth: search index (matches db_processed counter — covers all
    # peer-synced KGs, not just locally-uploaded ones). Order by Zenodo upload
    # time from local manifest where available; fall back to generated_at.
    by_parent = {}
    if manifest_path.exists():
        try:
            m = json.loads(manifest_path.read_text())
            entries = m.get('entries', m)
            for key, val in entries.items():
                if not key.endswith('_json'):
                    continue
                if 'error' in (val.get('status', '') or ''):
                    continue
                parent = parent_kg_code(key[:-5])
                ua = val.get('uploaded_at') or ''
                prev = by_parent.get(parent)
                if prev is None or ua > prev:
                    by_parent[parent] = ua
        except Exception:
            pass
    items = []
    try:
        import search_index as _si
        rows = _si.get_index()._conn().execute(
            'SELECT kg_code, generated_at FROM kg WHERE processed=1'
        ).fetchall()
        for code, gen_at in rows:
            ua = by_parent.get(code) or (gen_at or '')
            items.append((ua, code))
    except Exception:
        for parent, ua in by_parent.items():
            items.append((ua, parent))
    items.sort()
    codes = [c for _, c in items]
    try:
        limit = int(request.args.get('limit', '500'))
    except Exception:
        limit = 500
    if limit > 0 and len(codes) > limit:
        codes = codes[-limit:]
    return jsonify({'codes': codes, 'count': len(codes)})


@app.route('/api/v1/processing/queue')
def processing_queue_get():
    """Read the priority queue with KG names and failure counts."""
    data_dir = Path('data/austria_processor')
    retry_path = data_dir / 'retry_queue.json'
    codes = []
    if retry_path.exists():
        try:
            codes = json.loads(retry_path.read_text())
        except Exception:
            pass
    # Filter out already-completed KGs, BUT keep tombstoned ones (queued for reprocessing)
    completed = _get_completed_kgs()
    # Re-read tombstone file from disk — gunicorn workers don't share memory,
    # so a POST that adds tombstones in worker A must be visible to GET in worker B.
    if _tombstone_path.exists():
        try:
            _disk_tombstones = json.loads(_tombstone_path.read_text())
            if isinstance(_disk_tombstones, dict):
                _MANIFEST_TOMBSTONES.update(_disk_tombstones)
        except Exception:
            pass
    # Extract KG code (digits, or digits-label for blocks) from tombstone keys like '12362_json', '49006-north_json'
    import re as _re
    tombstoned_kgs = set()
    # Resolve tombstones that have already been satisfied: if the KG has a
    # _json manifest entry uploaded AFTER the tombstone timestamp, the peer
    # has reprocessed it — drop the stale tombstone.  This handles the case
    # where a peer ran the KG (cleared its own tombstone, but the primary's
    # _requeue tombstone is invisible to peers).
    _stale_tombstones = []
    try:
        _mf_path = Path('data/austria_processor/zenodo_manifest.json')
        _mf_entries = {}
        if _mf_path.exists():
            _mf_data = json.loads(_mf_path.read_text())
            _mf_entries = _mf_data.get('entries', _mf_data) or {}
    except Exception:
        _mf_entries = {}
    for key, ts_val in list(_MANIFEST_TOMBSTONES.items()):
        _m = _re.match(r'^(\d+(?:-[a-z][-a-z0-9]*)?)_', key)
        if not _m:
            continue
        _kg = _m.group(1)
        # Cleared only when the KG *re-completed after the tombstone was
        # stamped*: the coverage oracle with ``after_ts`` requires the
        # newest covering ``_json`` to postdate the tombstone. This is
        # split-parent-safe (blocks' ``_json`` products count toward
        # coverage, and ``after_ts`` compares against the newest of them
        # -- the old worry that parents never emit ``<kg>_json`` is
        # handled inside ``_kg_coverage_complete``).
        #
        # History: this used to be timestamp-IGNORING ("complete now"),
        # justified by (a) split parents and (b) ``_requeue`` being
        # re-stamped on every director push. (a) is solved by the oracle,
        # (b) no longer happens (idempotent re-push guard). And the
        # ts-ignoring form was an active hole: a peer-sync manifest
        # re-merge racing a force-requeue POST (stale in-memory
        # tombstones on the sibling gunicorn worker) resurrected the
        # just-deleted old ``_json`` entries, "complete now" fired, and
        # this sweep dropped the fresh ``_requeue`` tombstones -- the
        # Aug 2026 orphan* requeue silently reverted within 5 min.
        try:
            _recompleted, _ = _kg_coverage_complete(
                _kg, _mf_entries, after_ts=str(ts_val or ''))
        except Exception:
            _recompleted = False
        if _recompleted:
            _stale_tombstones.append(key)
            continue
        tombstoned_kgs.add(_kg)
    if _stale_tombstones:
        for k in _stale_tombstones:
            _MANIFEST_TOMBSTONES.pop(k, None)
        try:
            _tombstone_path.write_text(json.dumps(_MANIFEST_TOMBSTONES, indent=2))
            log.info('Cleared %d stale tombstone(s) (KG reprocessed by peer): %s',
                     len(_stale_tombstones), _stale_tombstones[:5])
        except Exception:
            pass
    # "Effectively completed" = the coverage oracle says the KG's committed
    # ``_json`` products tile the parent bbox (split-layout-drift immune).
    # Replaces the old ``len(done_blocks) >= len(maybe_split_kg(now))`` check
    # that mislabelled historically-split KGs (e.g. left 40326/62013 -- which
    # ARE geographically complete -- queued forever because maybe_split now
    # returns a single block whose parent ``_json`` was never emitted).
    def _parent_fully_done(code: str) -> bool:
        try:
            done, _ = _kg_coverage_complete(code, _mf_entries)
            return bool(done)
        except Exception:
            return False

    # v2 upgrade mode (marker written by /processing/start {v2_upgrade}):
    # whitelisted codes that are v1-complete but lack ``_json_v2`` are
    # legitimate work for the local processor — keep them.
    _v2_keep = set()
    if (data_dir / 'v2_upgrade_mode').exists():
        from v21_products import v2_products_complete as _v2c
        for c in codes:
            e_j = _mf_entries.get(f'{c}_json')
            e_g = _mf_entries.get(f'{c}_full_gpkg')
            if (isinstance(e_j, dict) and isinstance(e_g, dict)
                    and int(e_g.get('size') or 0) > 0
                    and not _v2c(_mf_entries, c)):
                _v2_keep.add(c)
    # Sliver-sweep parents (director-pushed sweep_spec.json, sliver_sweep.py)
    # are complete by definition — the spec is what keeps them queued.
    try:
        import sliver_sweep as _sls
        _v2_keep |= {c for c in codes if c in _sls.peer_specs()}
    except Exception:
        pass
    dirty = len(codes)
    codes = [c for c in codes if
             (c not in completed and not _parent_fully_done(c))
             or c in tombstoned_kgs or c in _v2_keep]
    if len(codes) < dirty:
        # Persist the cleaned list
        try:
            retry_path.write_text(json.dumps(codes))
        except Exception:
            pass
    # Also filter out the currently-processing KG for display
    # (it's already shown in the Current KG card)
    current_kg = None
    pf = data_dir / 'progress.json'
    if pf.exists():
        try:
            pd = json.loads(pf.read_text())
            current_kg = (pd.get('current_kg') or {}).get('code')
        except Exception:
            pass
    if current_kg:
        codes = [c for c in codes if c != current_kg]
    # Load deferred KG codes (KGs awaiting retry after transient failure)
    deferred_codes = set()
    deferred_path = data_dir / 'deferred_kgs.json'
    if deferred_path.exists():
        try:
            deferred_codes = set(json.loads(deferred_path.read_text()))
        except Exception:
            pass
    # Load failure counts
    failure_counts = {}
    fc_path = data_dir / 'failure_counts.json'
    if fc_path.exists():
        try:
            failure_counts = json.loads(fc_path.read_text())
        except Exception:
            pass
    # Load permanently failed KGs — also filter out completed
    perm_failed = []
    failed_path = data_dir / 'failed_kgs.json'
    if failed_path.exists():
        try:
            all_failed = json.loads(failed_path.read_text())
            from kg_splitter import is_sweep_code as _isw_f
            perm_failed = [c for c in all_failed
                           if c not in completed and not _isw_f(str(c))]
            if len(perm_failed) < len(all_failed):
                failed_path.write_text(json.dumps(sorted(perm_failed), indent=2))
        except Exception:
            pass
    # Resolve names from search index
    items = []
    perm_failed_items = []
    try:
        import math as _math
        idx = si.get_index()
        conn = idx._conn()
        def _est_tiles(min_lon, min_lat, max_lon, max_lat, tile_km=1.5, overlap_km=0.1):
            """Estimate number of processing tiles from KG bbox."""
            if min_lon is None or min_lat is None:
                return None
            cos_lat = _math.cos(_math.radians((min_lat + max_lat) / 2))
            step_x = (tile_km - overlap_km) / (111 * cos_lat)
            step_y = (tile_km - overlap_km) / 111
            nx = max(1, _math.ceil((max_lon - min_lon) / step_x))
            ny = max(1, _math.ceil((max_lat - min_lat) / step_y))
            return nx * ny
        def _resolve(code):
            from kg_splitter import (is_block_code, parent_kg_code as _parent_code,
                                     block_label as _block_label, maybe_split_kg,
                                     all_block_codes_for_parent)
            _lookup_code = _parent_code(code) if is_block_code(code) else code
            row = conn.execute(
                'SELECT kg_name, gemeinde_name, district_name, min_lon, min_lat, max_lon, max_lat FROM kg WHERE kg_code=?',
                (_lookup_code,)
            ).fetchone()
            is_tombstoned = code in tombstoned_kgs
            is_deferred = code in deferred_codes
            if row:
                _name = row['kg_name']
                _lbl = _block_label(code)
                if _lbl:
                    _name = f"{_name} ({_lbl})"
                item = {'code': code, 'name': _name,
                        'gemeinde': row['gemeinde_name'],
                        'district': row['district_name'],
                        'failures': failure_counts.get(code, 0),
                        'est_tiles': _est_tiles(row['min_lon'], row['min_lat'], row['max_lon'], row['max_lat']),
                        'tombstoned': is_tombstoned,
                        'deferred': is_deferred}
                # Add block split info for parent KG codes (not already a block)
                if not is_block_code(code) and row['min_lon'] is not None:
                    _fake_kg = {
                        'kg_code': code,
                        'kg_name': row['kg_name'],
                        'bbox': {'min_lon': row['min_lon'], 'min_lat': row['min_lat'],
                                 'max_lon': row['max_lon'], 'max_lat': row['max_lat']},
                    }
                    _blocks = maybe_split_kg(_fake_kg)
                    if len(_blocks) > 1:
                        _done_codes = all_block_codes_for_parent(code, completed)
                        _done_labels = [_block_label(c) for c in _done_codes]
                        _all_labels = [b['_block_label'] for b in _blocks]
                        item['n_blocks'] = len(_blocks)
                        item['blocks_done'] = _done_labels
                        item['blocks_pending'] = [l for l in _all_labels if l not in _done_labels]
                        # Honest completeness: pips are LABEL-based, so a KG
                        # whose block layout drifted between runs renders
                        # 15/15 done while the coverage oracle still sees a
                        # geometric hole (and the processor has no schedulable
                        # block). Surface that so the dashboard can say
                        # "wedged" instead of silently lying. See
                        # peer_director._repair_split_drift_wedges.
                        try:
                            _wed, _plan = _split_drift_wedged(code, _mf_entries)
                            if _wed:
                                item['wedged'] = 'split_drift'
                                item['wedge_repair'] = _plan
                        except Exception:
                            pass
                return item
            return {'code': code, 'name': code, 'failures': failure_counts.get(code, 0), 'tombstoned': is_tombstoned, 'deferred': is_deferred}
        items = [_resolve(c) for c in codes]
        perm_failed_items = [_resolve(c) for c in perm_failed]
    except Exception:
        items = [{'code': c, 'name': c, 'failures': failure_counts.get(c, 0), 'tombstoned': c in tombstoned_kgs} for c in codes]
        perm_failed_items = [{'code': c, 'name': c, 'failures': failure_counts.get(c, 0), 'tombstoned': c in tombstoned_kgs} for c in perm_failed]
    return jsonify({
        'queue': items, 'count': len(items),
        'permanently_failed': perm_failed_items,
        'permanently_failed_count': len(perm_failed_items),
    })


@app.route('/api/v1/processing/queue', methods=['POST'])
def processing_queue_add():
    """Add KG codes to the priority queue at a specific position.

    Body JSON:
      kgs: list of KG codes to add (required)
      position: 0-based insertion index (default 0 = front)
               Use -1 or omit to append at end.
      skip_processed: if true (default), silently drop already-processed KGs
      keep_products: (only with skip_processed=false) stamp the ``_requeue``
               tombstone but do NOT delete / tombstone the KG's committed
               ``_json`` / ``_light_gpkg`` / ``*_v2`` manifest entries —
               the v1 (and any v2.x) products stay referenced and served
               until the fresh run replaces them in place (zenodo_client
               PUT-then-DELETE). Only the keys listed in ``gone_keys``
               (products verified missing on Zenodo, e.g.
               ``<code>_full_gpkg``) are deleted + tombstoned. Used by the
               director's v2_regen auto-requeue.
      fresh_run: (only with keep_products) stamp a ``<code>_fresh`` marker
               tombstone and delete NOTHING: the processor then rebuilds
               the full GPKG from BEV instead of reusing the one on Zenodo
               (``austria_processor`` manifest-aware reuse), while every
               manifest entry — incl. ``_full_gpkg`` — stays referenced
               until the fresh run overwrites it in place.  The marker
               travels to peers as a ``gone_keys`` item (it never names a
               manifest entry).  Used by ``qc_generation`` (QC reprocess;
               the path a v2.5 regeneration would take).

    Duplicates already in the queue are moved to the new position.
    """
    data = request.get_json(silent=True) or {}
    new_codes = data.get('kgs') or data.get('kg_codes') or data.get('queue', [])
    if isinstance(new_codes, str):
        new_codes = [new_codes]
    if not isinstance(new_codes, list) or (not new_codes and not data.get('drop')):
        return jsonify({'error': 'kgs must be a non-empty array of KG codes'}), 400
    new_codes = [str(c).strip() for c in new_codes if str(c).strip()]
    position = data.get('position', -1)
    skip_processed = data.get('skip_processed', True)
    keep_products = bool(data.get('keep_products')) and not skip_processed
    gone_keys = {str(k) for k in (data.get('gone_keys') or []) if str(k).strip()}
    if keep_products and data.get('fresh_run'):
        gone_keys |= {c + '_fresh' for c in new_codes}
    # ``drop``: codes the director reserved for *other* peers. They are
    # purged from this peer's local retry_queue.json (incl. blocks of a
    # dropped parent) — the director's exclude only ever filtered what
    # it *pushed*, so a code that landed here hours earlier survived
    # every restart as a local priority item ("outside this peer's cells
    # — running them anyway") and at205 + at233 both started 34009-east
    # five seconds apart (2026-11-07).
    drop = {str(c).strip() for c in (data.get('drop') or []) if str(c).strip()}

    retry_path = Path('data/austria_processor/retry_queue.json')
    try:
        codes = json.loads(retry_path.read_text()) if retry_path.exists() else []
    except Exception:
        codes = []
    dropped = []
    if drop:
        def _dropped(c):
            c = str(c)
            return c in drop or any(c.startswith(d + '-') for d in drop)
        dropped = [c for c in codes if _dropped(c)]
        if dropped:
            codes = [c for c in codes if not _dropped(c)]
            retry_path.write_text(json.dumps(codes))
            log.info('Priority queue: dropped %d code(s) reserved for other peers: %s',
                     len(dropped), dropped[:10])
        new_codes = [c for c in new_codes if not _dropped(c)]

    # Optionally filter out already-processed; otherwise tombstone their manifest entries
    skipped = []
    tombstoned = []
    completed = _get_completed_kgs()
    if skip_processed:
        kept = []
        for c in new_codes:
            if c in completed:
                skipped.append(c)
            else:
                kept.append(c)
        new_codes = kept
    else:
        # Force re-process: tombstone existing manifest entries so sync doesn't re-import them.
        # ALSO add a synthetic '_requeue' tombstone for any completed KG so the GET handler
        # (which filters out completed codes unless tombstoned) keeps it in the queue.
        import datetime as _dt
        ts = _dt.datetime.utcnow().isoformat()
        manifest_path = Path('data/austria_processor/zenodo_manifest.json')
        with _mf_lock():
            mentries = None
            mdata = None
            if manifest_path.exists():
                try:
                    mdata = json.loads(manifest_path.read_text())
                    mentries = mdata.get('entries', mdata)
                except Exception:
                    mentries = None
            changed = False
            for c in new_codes:
                # Mark as force-requeued whenever the KG is either fully
                # completed OR has any partial manifest entries from a
                # failed prior run (e.g. _full_gpkg / _light_gpkg uploaded
                # but _json missing). Without this, partial entries linger
                # in the Zenodo manifest and get re-merged via peer-sync.
                # A re-queued parent code (e.g. '91119') expands into block
                # codes ('91119-west', '91119-east', ...) at processing time;
                # partial manifest entries can be keyed by either form.  Match
                # both: ``c_<suffix>`` AND ``c-<dir>_<suffix>``.
                partial_keys = []
                from kg_splitter import is_sweep_code as _is_sweep_code
                if mentries is not None:
                    suffixes = ('_full_gpkg', '_light_gpkg', '_json', '_light_gpkg_v2', '_json_v2')
                    for key in mentries:
                        if not any(key.endswith(s) for s in suffixes):
                            continue
                        code = key
                        # Strip suffix more reliably: split off the trailing
                        # _full_gpkg / _light_gpkg / _json.
                        for s in suffixes:
                            if key.endswith(s):
                                code = key[:-len(s)]
                                break
                        if code == c or (code.startswith(c + '-') and not _is_sweep_code(code)):
                            # sliver-sweep add-ons (``c-swN``) are keyed on the
                            # bbox_r2 strip, not on the parent's run — a parent
                            # re-run never invalidates them (docs/sliver-sweep.md)
                            partial_keys.append(key)
                # --- Preserve COMPLETE sibling blocks (Aug 2026) ----------
                # The match above sweeps in every product of every block of a
                # split parent, including blocks that are fully and correctly
                # done. Deleting their manifest entries + tombstoning them
                # throws away finished work: re-queueing Soelden/80110 to
                # recover 2 out-of-coverage blocks invalidated all 117
                # products of its 38 finished blocks (~40 GB). The Zenodo
                # deposits survive, but the local pointers are gone and the
                # tombstones then BLOCK re-import from peers, so the loss
                # looks permanent from the dashboard.
                #
                # A block is worth invalidating only if it is *incomplete* --
                # i.e. missing its ``_json`` completion marker (GPKGs uploaded
                # but json missing = the partial-run case this logic exists
                # for). A block with a committed ``_json`` is done; leave it
                # alone. The parent's own products (code == c) are always
                # invalidated: re-running the parent supersedes them.
                if partial_keys and mentries is not None:
                    def _code_of(k):
                        for s in ('_full_gpkg', '_light_gpkg', '_json', '_light_gpkg_v2', '_json_v2'):
                            if k.endswith(s):
                                return k[:-len(s)]
                        return k
                    _complete_blocks = {
                        _code_of(k) for k in partial_keys
                        if k.endswith('_json') and _code_of(k) != c
                        and 'error' not in ((mentries.get(k) or {})
                                            .get('status', '') or '')
                    }
                    if _complete_blocks:
                        _kept = [k for k in partial_keys
                                 if _code_of(k) in _complete_blocks]
                        partial_keys = [k for k in partial_keys
                                        if _code_of(k) not in _complete_blocks]
                        log.info(
                            'requeue %s: preserving %d products of %d complete '
                            'sibling block(s); invalidating %d',
                            c, len(_kept), len(_complete_blocks),
                            len(partial_keys))
                if keep_products:
                    # v2_regen: keep every committed product referenced; only
                    # the verified-gone keys of THIS code are invalidated.
                    partial_keys = [k for k in partial_keys
                                    if k in gone_keys and (k.startswith(c + '_') or k.startswith(c + '-'))]
                if keep_products and (c + '_fresh') in gone_keys and (c + '_fresh') not in _MANIFEST_TOMBSTONES:
                    # fresh-run marker (see docstring): idempotent, first sight only
                    _MANIFEST_TOMBSTONES[c + '_fresh'] = ts
                    tombstoned.append(c + '_fresh')
                if c not in completed and not partial_keys:
                    continue
                # Guard against the force-requeue self-perpetuation loop: if the
                # KG already has a fresh ``_json`` upload AND an existing
                # ``<c>_requeue`` tombstone that predates it, the KG genuinely
                # re-completed since the last requeue. Re-stamping ``_requeue=now``
                # here (e.g. when the director re-pushes the still-queued code with
                # skip_processed=False) would resurrect the loop — the code never
                # leaves the queue and reprocesses forever. Skip the re-stamp and
                # let the satisfied-tombstone sweep drain it instead.
                _existing_rq = _MANIFEST_TOMBSTONES.get(c + '_requeue')
                if _existing_rq:
                    # IDEMPOTENT RE-PUSH GUARD. A ``_requeue`` tombstone already
                    # exists, so this code was force-requeued by an EARLIER call
                    # and its manifest products were already invalidated then. The
                    # director's queue-sync re-POSTs every still-queued tombstoned
                    # code with skip_processed=False on EVERY tick (~30 s), which
                    # lands right back here. We must treat that re-push as a no-op:
                    # NEVER re-stamp ``_requeue``/product tombstones and NEVER
                    # re-delete manifest entries on a re-push.
                    #
                    # The old guard only short-circuited when the KG was COMPLETE.
                    # For a genuinely-INCOMPLETE tombstoned KG (e.g. 40016 -- no
                    # parent _json; west-only blocks) it fell through and, every
                    # tick: (a) re-stamped ``40016_full_gpkg=now`` AND (b) deleted
                    # the fresh ``40016_full_gpkg`` manifest entry. That bumped the
                    # product tombstone past the Zenodo upload, so the next peer's
                    # manifest-aware reuse check saw ``tomb > entry`` and REBUILT
                    # the multi-GB full GPKG + re-uploaded it (the BW overage),
                    # instead of skipping straight to light+JSON. The KG never
                    # produced a parent _json (superseded mid-JSON by the next
                    # dispatch) -> never drained -> infinite loop (Jun 2026).
                    #
                    # Leaving the original (older) tombstones + the Zenodo products
                    # in place lets the manifest-aware reuse engage on the next
                    # peer (entry newer than the original requeue tombstone), so it
                    # skips the rebuild, completes light+JSON, and the KG drains.
                    # Drop tombstones ONLY on genuine re-completion: the newest
                    # covering ``_json`` must POSTDATE the requeue tombstone
                    # (``_requeue_recompleted``). The old timestamp-ignoring
                    # ``or _kg_structurally_complete(c, mentries)`` clause was
                    # the Aug 2026 requeue-revert hole: a peer-sync manifest
                    # re-merge (racing the force-requeue POST with stale
                    # in-memory tombstones on the other gunicorn worker)
                    # resurrected the just-deleted July ``_json`` entries
                    # within ~5 min, structural-complete saw "entry present"
                    # -> dropped the fresh tombstones -> GET prune evicted the
                    # 4 orphan* codes from the queue and the requeue silently
                    # reverted. Its two historical justifications are obsolete:
                    # split parents are handled by the coverage oracle (blocks
                    # count, with after_ts on the newest), and ``_requeue`` is
                    # no longer re-stamped on re-push (this very guard).
                    if mentries is not None and _requeue_recompleted(
                            c, _existing_rq, mentries):
                        # Genuinely re-completed since the requeue: drop this
                        # KG's _requeue + product tombstones (memory AND disk)
                        # so the satisfied-tombstone sweep / prune drops it
                        # from the queue.
                        import re as _re_rq
                        _drop = [k for k in list(_MANIFEST_TOMBSTONES)
                                 if _re_rq.match(
                                     r'^' + _re_rq.escape(c) + r'(-[a-z][-a-z0-9]*)?_',
                                     k)]
                        _drop_tombstone_keys(_drop)
                    # Incomplete OR complete: re-push is idempotent -> no re-stamp,
                    # no manifest deletion. The code stays in the queue (it is
                    # appended to ``codes`` after this loop regardless).
                    continue
                _MANIFEST_TOMBSTONES[c + '_requeue'] = ts
                tombstoned.append(c + '_requeue')
                for key in partial_keys:
                    del mentries[key]
                    _MANIFEST_TOMBSTONES[key] = ts
                    tombstoned.append(key)
                    changed = True
            if changed and mentries is not None:
                try:
                    import tempfile as _tf
                    fd, tmp = _tf.mkstemp(dir=manifest_path.parent, suffix='.tmp', prefix='.manifest_')
                    try:
                        with os.fdopen(fd, 'w') as f:
                            json.dump({'entries': mentries}, f, indent=2, sort_keys=True)
                        os.replace(tmp, manifest_path)
                    except BaseException:
                        try: os.unlink(tmp)
                        except OSError: pass
                except Exception:
                    pass
        if tombstoned:
            try:
                _persist_tombstones_merged()
            except Exception:
                pass

    if not new_codes:
        return jsonify({
            'status': 'nothing_to_add',
            'skipped_processed': skipped,
            'dropped': dropped,
            'queue_length': len(codes),
        })

    # Remove duplicates from existing queue (they'll be re-inserted)
    moved = [c for c in new_codes if c in codes]
    codes = [c for c in codes if c not in set(new_codes)]

    # Insert at position
    if position < 0 or position >= len(codes):
        codes.extend(new_codes)
        actual_pos = len(codes) - len(new_codes)
    else:
        for i, c in enumerate(new_codes):
            codes.insert(position + i, c)
        actual_pos = position

    retry_path.write_text(json.dumps(codes))

    # Resolve names
    added_info = []
    try:
        idx = si.get_index()
        conn = idx._conn()
        for c in new_codes:
            row = conn.execute(
                'SELECT kg_name, gemeinde_name, district_name FROM kg WHERE kg_code=?',
                (c,)
            ).fetchone()
            added_info.append({
                'code': c, 'name': row['kg_name'] if row else c,
                'gemeinde': row['gemeinde_name'] if row else None,
                'position': codes.index(c),
            })
    except Exception:
        added_info = [{'code': c, 'position': codes.index(c)} for c in new_codes]

    return jsonify({
        'status': 'added',
        'added': added_info,
        'added_count': len(new_codes),
        'moved_from_existing': moved,
        'skipped_processed': skipped,
        'tombstoned': tombstoned,
        'dropped': dropped,
        'queue_length': len(codes),
    })


# ----------------------------------------------------------------------
# Partial-KG registry — KGs that completed but had upstream-failed tiles.
# Written by austria_processor._record_partial_kg() after each KG.
# Lives at data/austria_processor/partial_kgs.json.
# ----------------------------------------------------------------------
PARTIAL_KGS_PATH = Path('data/austria_processor/partial_kgs.json')


def _load_partial_kgs_dict():
    try:
        if PARTIAL_KGS_PATH.exists():
            d = json.loads(PARTIAL_KGS_PATH.read_text())
            if isinstance(d, dict):
                return d
    except Exception as e:
        log.warning('partial_kgs.json read failed: %s', e)
    return {}


@app.route('/api/v1/processing/partial_kgs', methods=['GET'])
def processing_partial_kgs_get():
    """List KGs flagged as partial (upstream-failed tiles present)."""
    d = _load_partial_kgs_dict()
    items = list(d.values()) if isinstance(d, dict) else []
    items.sort(key=lambda r: (-int(r.get('n_upstream_failed_tiles', 0) or 0),
                              r.get('ts') or ''),
               reverse=False)
    items.sort(key=lambda r: r.get('ts') or '', reverse=True)
    return jsonify({'partial_kgs': items, 'count': len(items)})


@app.route('/api/v1/processing/partial_kgs', methods=['DELETE'])
def processing_partial_kgs_delete():
    """Drop a KG from the partial registry (after manual review or re-queue).

    Auth handled globally by `_enforce_operator_gate`.
    Supports `kg=ALL` (or `?all=1`) to clear the entire registry in one call —
    cheaper than N-round-trips from the dashboard's `dismiss all`.
    """
    code = request.args.get('kg') or (request.get_json(silent=True) or {}).get('kg', '')
    clear_all = (str(code).upper() == 'ALL') or request.args.get('all') in ('1', 'true')
    if not code and not clear_all:
        return jsonify({'error': 'kg parameter required'}), 400
    import fcntl, tempfile, os as _os
    lock_path = PARTIAL_KGS_PATH.with_suffix('.lock')
    PARTIAL_KGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    removed = 0
    existed = False
    with open(lock_path, 'w') as _lk:
        try:
            fcntl.flock(_lk.fileno(), fcntl.LOCK_EX)
            cur = {}
            if PARTIAL_KGS_PATH.exists():
                try:
                    cur = json.loads(PARTIAL_KGS_PATH.read_text()) or {}
                except Exception:
                    cur = {}
            if clear_all:
                removed = len(cur)
                existed = removed > 0
                cur = {}
            else:
                existed = code in cur
                if existed:
                    cur.pop(code, None)
                    removed = 1
            fd, tmp = tempfile.mkstemp(dir=str(PARTIAL_KGS_PATH.parent),
                                       prefix='.partial_', suffix='.tmp')
            try:
                with _os.fdopen(fd, 'w') as f:
                    json.dump(cur, f, indent=2, sort_keys=True)
                _os.replace(tmp, PARTIAL_KGS_PATH)
            except BaseException:
                try: _os.unlink(tmp)
                except OSError: pass
                raise
        finally:
            try: fcntl.flock(_lk.fileno(), fcntl.LOCK_UN)
            except Exception: pass
    if clear_all:
        return jsonify({'status': 'cleared', 'removed': removed})
    return jsonify({'status': 'removed' if existed else 'not_found', 'kg': code})


@app.route('/api/v1/processing/queue', methods=['PUT'])
def processing_queue_put():
    """Replace the entire priority queue."""
    data = request.get_json(silent=True) or {}
    codes = data.get('queue', [])
    if not isinstance(codes, list):
        return jsonify({'error': 'queue must be an array of KG codes'}), 400
    retry_path = Path('data/austria_processor/retry_queue.json')
    retry_path.write_text(json.dumps(codes))
    return jsonify({'status': 'saved', 'count': len(codes)})


@app.route('/api/v1/processing/queue', methods=['DELETE'])
def processing_queue_delete():
    """Remove a KG from the priority queue."""
    code = request.args.get('kg') or (request.get_json(silent=True) or {}).get('kg', '')
    if not code:
        return jsonify({'error': 'kg parameter required'}), 400
    retry_path = Path('data/austria_processor/retry_queue.json')
    try:
        codes = json.loads(retry_path.read_text()) if retry_path.exists() else []
        if code in codes:
            codes.remove(code)
            retry_path.write_text(json.dumps(codes))
            return jsonify({'status': 'removed', 'kg': code, 'remaining': len(codes)})
        return jsonify({'status': 'not_found', 'kg': code}), 404
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/v1/processing/log')
def processing_log():
    """Return recent processor log lines."""
    log_file = Path('data/austria_processor/logs/processor.log')
    n = int(request.args.get('lines', 200))
    if not log_file.exists():
        return jsonify({'lines': [], 'total': 0})
    try:
        lines = log_file.read_text().splitlines()[-n:]
        return jsonify({'lines': lines, 'total': len(lines)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


_zenodo_warm_lock = threading.Lock()
_zenodo_warm_started: set = set()


def _warm_zenodo_zip_indices_async():
    """Fetch ZIP central directories for every file in cache_manifest.json.

    Runs once per (process, zip_name). Each fetched index is written to
    ``data/austria_processor/zenodo_zip_index/<md5>.json`` by ``ZipIndex``,
    where the ``processing/tiles`` endpoint picks it up on subsequent calls.
    """
    try:
        manifest_path = Path('data/austria_processor/cache_manifest.json')
        if not manifest_path.exists():
            return
        manifest = json.loads(manifest_path.read_text())
    except Exception:
        return

    files = (manifest.get('files') or {})
    to_warm = []
    with _zenodo_warm_lock:
        for zip_name, entry in files.items():
            # Only legacy ZIP bundles live in the cache deposit and have a
            # central directory worth indexing. Tile-store v2 objects
            # (`*.npz`, kind='tile', own shard deposit) and chkpt tarballs
            # (`*.gz`) resolve to a WRONG URL under depo 19650075 — before
            # this filter every srv start swept ~7400 of them, producing
            # thousands of 404/429s against Zenodo (Oct 2026).
            if not zip_name.endswith('.zip') or (entry or {}).get('kind') == 'tile':
                continue
            if not (entry or {}).get('size'):
                continue   # tombstone
            if zip_name in _zenodo_warm_started:
                continue
            _zenodo_warm_started.add(zip_name)
            to_warm.append(zip_name)
    if not to_warm:
        return

    def _worker(names):
        try:
            from zenodo_cache import ZenodoCache
        except Exception:
            return
        try:
            cache = ZenodoCache()
        except Exception:
            return
        for name in names:
            try:
                idx = cache._get_zip_index(name)
                if idx is not None:
                    # Trigger fetch + on-disk caching
                    idx.list_entries()
            except Exception:
                pass

    t = threading.Thread(target=_worker, args=(to_warm,), daemon=True)
    t.start()


@app.route('/api/v1/processing/tiles')
def processing_tiles():
    """Return Zenodo cache tile bboxes for map overlay in process.html.

    Reads the locally-cached ZIP central-directory indices written by
    ``zenodo_cache.ZipIndex``.  Each entry name encodes the grid bbox as
    ``{product}_{s}_{w}_{n}_{e}[_{year}].npz``.
    """
    cop_seen: set = set()
    han_seen: set = set()
    cop_tiles: list = []
    han_tiles: list = []

    # Kick off a background warm-up of the Zenodo ZIP central-directory cache
    # so subsequent calls can include peer-uploaded tiles. Idempotent: each
    # ZIP is fetched at most once per process and cached on disk.
    _warm_zenodo_zip_indices_async()

    def _add(product: str, w: float, s: float, e: float, n: float):
        key = (round(w, 4), round(s, 4), round(e, 4), round(n, 4))
        if product == 'hansen':
            if key in han_seen:
                return
            han_seen.add(key)
            han_tiles.append({'w': w, 's': s, 'e': e, 'n': n})
        else:
            if key in cop_seen:
                return
            cop_seen.add(key)
            cop_tiles.append({'w': w, 's': s, 'e': e, 'n': n})

    try:
        # Source 1: cached central-directory indices of remote Zenodo ZIPs.
        idx_dir = Path('data/austria_processor/zenodo_zip_index')
        if idx_dir.exists():
            for fp in idx_dir.iterdir():
                if fp.suffix != '.json':
                    continue
                try:
                    raw = json.loads(fp.read_text())
                except Exception:
                    continue
                for name in raw:
                    base = name.replace('.npz', '')
                    parts = base.split('_')
                    product = parts[0]
                    floats = []
                    for p in parts[1:]:
                        try:
                            floats.append(float(p))
                        except ValueError:
                            break
                    if len(floats) < 4:
                        continue
                    s, w, n, e = floats[0], floats[1], floats[2], floats[3]
                    _add(product, w, s, e, n)

        # Source 2: locally-present tile .meta.json sidecars (tiles physically
        # on this disk right now — useful when ZIP indices are stale or absent).
        for sub, default_product in (
            ('copernicus_tiles', 'copernicus'),
            ('hansen_tiles', 'hansen'),
        ):
            d = Path('data/austria_processor') / sub
            if not d.exists():
                continue
            for fp in d.glob('*.meta.json'):
                npz = fp.with_suffix('').with_suffix('.npz')
                if not npz.exists():
                    continue
                try:
                    meta = json.loads(fp.read_text())
                    w = float(meta['w']); s = float(meta['s'])
                    e = float(meta['e']); n = float(meta['n'])
                except Exception:
                    continue
                product = meta.get('product') or default_product
                bucket = 'hansen' if (default_product == 'hansen' or product == 'hansen') else 'copernicus'
                _add(bucket, w, s, e, n)

        return jsonify({'copernicus': cop_tiles, 'hansen': han_tiles})
    except Exception as e:
        return jsonify({'error': str(e), 'copernicus': cop_tiles, 'hansen': han_tiles})


@app.route('/api/v1/processing/manifest')
def processing_manifest():
    """Return the Zenodo manifest for the processor."""
    manifest_path = Path('data/austria_processor/zenodo_manifest.json')
    if not manifest_path.exists():
        return jsonify({'entries': {}, 'count': 0})
    try:
        data = json.loads(manifest_path.read_text())
        entries = data.get('entries', {})
        # ``?summary=1``: header-only view for the dashboard's Zenodo
        # badge (polled continuously). The full ~5 MB body — with a
        # tokenised download_url per entry — is only needed while the
        # manifest panel is open.
        if request.args.get('summary', '') in ('1', 'true', 'yes'):
            by_suffix: dict[str, int] = {}
            total = 0
            for k, e in entries.items():
                if k.endswith('_error'):
                    by_suffix['error'] = by_suffix.get('error', 0) + 1
                    continue
                total += int((e or {}).get('size') or 0)
                suf = k.split('_', 1)[1] if '_' in k else '?'
                by_suffix[suf] = by_suffix.get(suf, 0) + 1
            return jsonify({'count': len(entries), 'total_size_bytes': total,
                            'by_product': by_suffix, 'summary': True})
        # Add authenticated download URLs for the dashboard
        for e in entries.values():
            depo_id = e.get('depo_id')
            fn = e.get('filename')
            if depo_id and fn:
                # Draft files need the owner's Zenodo credentials (sent as a header by
                # the fetchers); the dashboard link works once the record is published.
                e['download_url'] = f'https://zenodo.org/api/records/{depo_id}/draft/files/{fn}/content'
        return jsonify({
            'count': len(entries),
            'entries': entries,
            'total_size_bytes': sum(e.get('size', 0) for e in entries.values()),
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/v1/processing/manifest/<key>', methods=['DELETE'])
def processing_manifest_delete(key):
    """Delete a single entry from the Zenodo manifest."""
    manifest_path = Path('data/austria_processor/zenodo_manifest.json')
    if not manifest_path.exists():
        return jsonify({'error': 'no manifest'}), 404
    with _mf_lock():
        try:
            data = json.loads(manifest_path.read_text())
            entries = data.get('entries', data)
            if key not in entries:
                return jsonify({'error': f'{key} not found'}), 404
            del entries[key]
            import tempfile as _tf
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = _tf.mkstemp(dir=manifest_path.parent, suffix='.tmp', prefix='.manifest_')
            try:
                with os.fdopen(fd, 'w') as f:
                    json.dump({'entries': entries}, f, indent=2, sort_keys=True)
                os.replace(tmp, manifest_path)
            except BaseException:
                try: os.unlink(tmp)
                except OSError: pass
                raise
            # Add tombstone so sync thread doesn't re-merge stale entries from peers
            import datetime as _dt
            _MANIFEST_TOMBSTONES[key] = _dt.datetime.utcnow().isoformat()
            _persist_tombstones_merged()
            return jsonify({'deleted': key, 'remaining': len(entries)})
        except Exception as e:
            return jsonify({'error': str(e)}), 500


@app.route('/api/v1/manifest/push', methods=['POST'])
def api_manifest_push():
    """Accept a single manifest entry pushed by a peer right after upload.

    Merges with timestamp-aware overwrite. Tombstones still apply: an
    entry uploaded_at <= tombstone_ts is rejected as stale.

    Body: {"key": "<kg>_<file_kind>", "entry": {<manifest entry dict>}}.

    This is the fast path for cross-peer manifest propagation — it
    converts the up-to-5-minute peer-sync discovery window into ~1
    second after upload completion.
    """
    body = request.get_json(silent=True) or {}
    key = body.get('key')
    entry = body.get('entry')
    if not key or not isinstance(entry, dict):
        return jsonify({'error': 'key and entry required'}), 400
    new_ts = entry.get('uploaded_at') or ''
    # ``authoritative``: the primary's record replaces ours whatever the
    # stamps say (``tools/manifest_align.py`` -- a checksum / status
    # correction under an unchanged ``uploaded_at`` never wins the
    # timestamp merge).  Honoured on peers only: on the director the
    # callers are peers, and no peer may overrule the primary's manifest.
    authoritative = bool(body.get('authoritative')) and not _is_director_local()

    # Cross-worker correctness: a tombstone written by the other gunicorn
    # worker (DELETE / requeue) lives on disk but not in this worker's
    # memory. Union it in before gating, else this fast-path re-merges a
    # peer's stale orphan entry seconds after an operator deleted it.
    _reload_tombstones_from_disk()

    # Tombstone gate: stale entries (older than tombstone) are rejected.
    tomb_ts = '' if authoritative else (_MANIFEST_TOMBSTONES.get(key) or '')
    if tomb_ts and new_ts and new_ts <= tomb_ts:
        return jsonify({'rejected': 'stale_vs_tombstone',
                        'tombstone_ts': tomb_ts}), 409
    # Per-KG _requeue tombstones also apply.
    import re as _re
    m = _re.match(r'^(\d+(?:-[a-z][-a-z0-9]*)?)_', key)
    if m and not authoritative:
        rq_ts = _MANIFEST_TOMBSTONES.get(m.group(1) + '_requeue') or ''
        if rq_ts and new_ts and new_ts <= rq_ts:
            return jsonify({'rejected': 'stale_vs_requeue',
                            'tombstone_ts': rq_ts}), 409

    # Product origin (which peer holds the local copy) — consumed by
    # ne_ingest / v2_ingest peer-first pulls.  Best-effort sidecar.
    if body.get('peer') and (key.endswith('_ne_h3b') or key.endswith('_json_v2')):
        try:
            import product_origin as _po
            _po.record(key, str(body['peer']), new_ts)
        except Exception as _oe:  # noqa: BLE001
            log.debug('product_origin %s: %s', key, _oe)

    # Atomic read-modify-write of local manifest.
    manifest_path = Path('data/austria_processor/zenodo_manifest.json')
    with _mf_lock():
        try:
            local = {}
            if manifest_path.exists():
                md = json.loads(manifest_path.read_text())
                local = md.get('entries', md)
            cur = local.get(key)
            cur_ts = (cur.get('uploaded_at') or '') if isinstance(cur, dict) else ''
            if authoritative:
                if cur == entry:
                    return jsonify({'noop': 'identical', 'cur_ts': cur_ts, 'new_ts': new_ts})
                log.info('manifest push: authoritative %s (was ts=%s checksum=%s status=%s)',
                         key, cur_ts, (cur or {}).get('checksum') if isinstance(cur, dict) else None,
                         (cur or {}).get('status') if isinstance(cur, dict) else None)
            elif cur is not None and not _manifest_entry_newer(cur, entry):
                return jsonify({'noop': 'not_newer', 'cur_ts': cur_ts, 'new_ts': new_ts})
            local[key] = entry
            import tempfile as _tf
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = _tf.mkstemp(dir=manifest_path.parent, suffix='.tmp', prefix='.manifest_')
            try:
                with os.fdopen(fd, 'w') as f:
                    json.dump({'entries': local}, f, indent=2, sort_keys=True)
                os.replace(tmp, manifest_path)
            except BaseException:
                try: os.unlink(tmp)
                except OSError: pass
                raise
            return jsonify({'merged': key, 'previous_ts': cur_ts, 'new_ts': new_ts,
                            'total_entries': len(local)})
        except Exception as e:
            return jsonify({'error': str(e)}), 500


@app.route('/api/v1/manifest/reconcile', methods=['POST'])
def api_manifest_reconcile():
    """Pull every peer's manifest in parallel and merge timestamp-aware.

    Use after a director takeover, after promoting a shadow, or as a
    manual catch-up sweep.  Synchronous — returns counts.
    """
    import requests as _req
    from concurrent.futures import ThreadPoolExecutor, as_completed

    peer_urls = _get_peer_urls()
    if not peer_urls:
        return jsonify({'merged_new': 0, 'merged_updated': 0, 'peers': 0})
    headers = pd._admin_headers()

    def _fetch(url):
        try:
            r = _req.get(url.rstrip('/') + '/api/v1/processing/peers',
                         headers=headers, timeout=15)
            r.raise_for_status()
            return url, r.json().get('manifest', {}) or {}
        except Exception as e:
            return url, {'__err': str(e)}

    peer_manifests = []
    reachable = 0
    with ThreadPoolExecutor(max_workers=min(16, len(peer_urls))) as pool:
        for fut in as_completed([pool.submit(_fetch, u) for u in peer_urls]):
            url, m = fut.result()
            if isinstance(m, dict) and '__err' not in m:
                reachable += 1
                peer_manifests.append((url, m))

    # Compute the strictly-newest entry per key across all peers.
    best: dict = {}
    for _url, m in peer_manifests:
        for key, entry in m.items():
            if not isinstance(entry, dict):
                continue
            ts = entry.get('uploaded_at') or ''
            cur = best.get(key)
            if cur is None or ts > (cur.get('uploaded_at') or ''):
                best[key] = entry

    manifest_path = Path('data/austria_processor/zenodo_manifest.json')
    with _mf_lock():
        local = {}
        if manifest_path.exists():
            try:
                md = json.loads(manifest_path.read_text())
                local = md.get('entries', md)
            except Exception:
                local = {}

        # Cross-worker correctness: union in tombstones the other worker wrote.
        _reload_tombstones_from_disk()
        added = updated = blocked = 0
        import re as _re2
        for key, entry in best.items():
            new_ts = entry.get('uploaded_at') or ''
            # tombstone gate
            tomb_ts = _MANIFEST_TOMBSTONES.get(key) or ''
            if tomb_ts and new_ts <= tomb_ts:
                blocked += 1
                continue
            m = _re2.match(r'^(\d+(?:-[a-z][-a-z0-9]*)?)_', key)
            if m:
                rq_ts = _MANIFEST_TOMBSTONES.get(m.group(1) + '_requeue') or ''
                if rq_ts and new_ts <= rq_ts:
                    blocked += 1
                    continue
            cur = local.get(key)
            if cur is None:
                local[key] = entry; added += 1
                continue
            if _manifest_entry_newer(cur, entry):
                local[key] = entry; updated += 1

        if added or updated:
            import tempfile as _tf
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = _tf.mkstemp(dir=manifest_path.parent, suffix='.tmp', prefix='.manifest_')
            try:
                with os.fdopen(fd, 'w') as f:
                    json.dump({'entries': local}, f, indent=2, sort_keys=True)
                os.replace(tmp, manifest_path)
            except BaseException:
                try: os.unlink(tmp)
                except OSError: pass
                raise

    return jsonify({
        'peers_polled': len(peer_urls),
        'peers_reachable': reachable,
        'merged_new': added,
        'merged_updated': updated,
        'blocked_by_tombstone': blocked,
        'total_entries': len(local),
    })


# === SECTION: Bandwidth & Peer Director ===

import peer_director as pd

@app.route('/api/v1/bandwidth')
def api_bandwidth():
    """Return bandwidth usage for this VM (from vnstat)."""
    bw = pd.get_local_bandwidth()
    bw['budget_gb'] = pd.load_peers_config().get('budget_gb', pd.BANDWIDTH_BUDGET_GB)
    return jsonify(bw)


def _slim_director_status(status: dict) -> dict:
    """Dashboard-sized view of ``get_status()``.

    The full payload is ~1.6 MB: ``ip_pools_history`` (1440 samples,
    ~1 MB) and 107 credentials × 168 hourly usage buckets (~800 KB) —
    neither is rendered at that resolution by process.html. Drops the
    ring, compacts each credential's ``usage`` to the 4 scalars +
    non-zero buckets (``bucket_h0``/``bucket_n`` let the client keep the
    168-wide sparkline), and strips per-peer ``canary`` sample arrays.
    Everything else passes through untouched. Result: ~80 KB raw,
    ~15 KB gzipped.
    """
    out = dict(status)
    out.pop('ip_pools_history', None)
    out['_slim'] = True
    creds = []
    for c in status.get('credentials') or []:
        c2 = dict(c)
        u = c.get('usage') or {}
        if isinstance(u, dict):
            u2 = {k: u.get(k) for k in ('success_7d', 'error_7d', 'rotated_7d',
                                         'last_use', 'last_error', 'last_success',
                                         'success', 'error', 'rotated') if k in u}
            b = u.get('buckets') or []
            if b:
                h0 = b[0].get('h')
                u2['bucket_h0'] = h0
                u2['bucket_n'] = len(b)
                u2['buckets'] = [x for x in b
                                 if (x.get('s') or x.get('e') or x.get('r'))]
            c2['usage'] = u2
        creds.append(c2)
    out['credentials'] = creds
    peers = []
    for p in status.get('peers') or []:
        p2 = dict(p)
        cn = p.get('canary')
        if isinstance(cn, dict):
            p2['canary'] = {k: v for k, v in cn.items()
                            if not isinstance(v, (list, tuple)) or len(v) <= 8}
        peers.append(p2)
    out['peers'] = peers
    return out


@app.route('/api/v1/director/status')
def director_status():
    """Full director status: mode, active peer, bandwidth per peer.

    ``?slim=1`` returns the dashboard view (see ``_slim_director_status``);
    agents and forensic tooling keep the full payload by default.
    """
    d = pd.get_director()
    st = d.get_status()
    if request.args.get('slim', '') in ('1', 'true', 'yes'):
        return jsonify(_slim_director_status(st))
    return jsonify(st)


@app.route('/api/v1/director/mode', methods=['POST'])
def director_set_mode():
    """Set director mode: auto, manual, paused."""
    mode = request.args.get('mode') or (request.json or {}).get('mode', '')
    if mode not in ('auto', 'manual', 'paused'):
        return jsonify({'error': 'mode must be auto, manual, or paused'}), 400
    d = pd.get_director()
    d.set_mode(mode)
    return jsonify({'mode': mode})


@app.route('/api/v1/director/activate', methods=['POST'])
def director_activate_peer():
    """Manually activate a specific peer."""
    peer_id = request.args.get('peer') or (request.json or {}).get('peer', '')
    if not peer_id:
        return jsonify({'error': 'peer parameter required'}), 400
    d = pd.get_director()
    cfg = pd.load_peers_config()
    peer = pd.get_peer_by_id(cfg, peer_id)
    if not peer:
        return jsonify({'error': f'Unknown peer: {peer_id}'}), 404

    # Stop current active peer if different
    state = pd.load_director_state()
    old_active = state.get('active_peer')
    if old_active and old_active != peer_id:
        old_peer = pd.get_peer_by_id(cfg, old_active)
        if old_peer:
            pd.stop_peer_processor(old_peer.get('url'))

    # CRITICAL: persist new active_peer + mode to disk BEFORE starting the
    # processor. start_peer_processor can take 10-15s (systemd_fallback);
    # during that window the director loop in another gunicorn worker would
    # read stale state, see at3 as 'non-active running', and kill it.
    d.set_mode('manual')
    d.set_active_peer(peer_id)

    # Start new peer
    result = pd.start_peer_processor(peer.get('url'))
    return jsonify({'status': 'activated', 'peer': peer_id, 'start_result': result})


@app.route('/api/v1/bev_probe', methods=['GET', 'POST'])
def bev_probe_local():
    """Single-shot BEV reachability probe from THIS peer's egress.

    Issues one range request (bytes 0-1023) to ``bev_proxy._BEV_TEST_URL``
    direct (no proxy), checks HTTP 206 + BigTIFF/TIFF magic on the body.
    Used by the director's parked-pool canary loop
    (``peer_director._canary_probe_parked_pools``) to quickly clear
    `bev_pool_park` cooldowns when an egress /24's route to BEV has
    recovered. See ``docs/peer-director.md`` → BEV outage handling.

    Auth: admin-token (protected via ``_PROTECTED_PREFIXES``). Loopback
    exempt as usual.

    Response JSON: ``{ok, http_code, magic_ok, latency_s, url, error?}``.
    Total wall budget: ~6 s (connect 3 s, max 5 s).
    """
    import subprocess as _sp
    import tempfile as _tmp
    import time as _time
    try:
        from bev_proxy import _BEV_TEST_URL, _TIFF_MAGIC_LE
    except Exception as e:
        return jsonify({'ok': False, 'error': f'bev_proxy import failed: {e}'}), 500
    t0 = _time.time()
    code = ''
    magic_ok = False
    err = None
    try:
        with _tmp.NamedTemporaryFile(delete=True) as tf:
            r = _sp.run(
                ['curl', '-s', '-o', tf.name, '-w', '%{http_code}',
                 '--range', '0-1023',
                 '--connect-timeout', '3',
                 '--max-time', '5',
                 _BEV_TEST_URL],
                capture_output=True, text=True, timeout=8,
            )
            code = (r.stdout or '').strip()
            if code in ('200', '206'):
                try:
                    head = open(tf.name, 'rb').read(4)
                    magic_ok = any(head.startswith(m) for m in _TIFF_MAGIC_LE)
                except Exception as _e:
                    err = f'read body: {_e}'
    except _sp.TimeoutExpired:
        err = 'timeout'
    except Exception as e:
        err = str(e)
    ok = (code in ('200', '206')) and magic_ok
    return jsonify({
        'ok': ok,
        'http_code': code,
        'magic_ok': magic_ok,
        'latency_s': round(_time.time() - t0, 3),
        'url': _BEV_TEST_URL,
        'error': err,
    })


@app.route('/api/v1/director/bev_pause/clear', methods=['POST'])
def director_clear_bev_pause():
    """Manually clear an active BEV outage pause.

    Auth: admin-token gated via ``_PROTECTED_PREFIXES``. Surfaced in the
    dashboard's Service-card ``BEV PAUSED`` chip (click → confirm → POST).
    Records the event with ``end_reason='manual'`` so the 24h audit ring
    distinguishes operator clears from cooldown / recovery clears.

    Body (optional JSON): ``{reason: str}``. Defaults to ``'manual clear'``.
    """
    d = pd.get_director()
    reason = ''
    try:
        body = request.get_json(silent=True) or {}
        reason = (body.get('reason') or request.args.get('reason') or '').strip()
    except Exception:
        reason = (request.args.get('reason') or '').strip()
    res = d.clear_bev_pause(reason or 'manual clear')
    if not res.get('was_active'):
        return jsonify({'cleared': False, 'reason': 'no active BEV pause',
                        **{k: v for k, v in res.items() if k != 'cleared'}}), 200
    return jsonify(res)


@app.route('/api/v1/director/stop', methods=['POST'])
def director_stop_all():
    """Stop all peers and pause the director."""
    d = pd.get_director()
    cfg = pd.load_peers_config()
    results = {}
    for peer in cfg.get('peers', []):
        ps = pd.get_peer_status(peer.get('url'))
        if ps.get('state') in ('running', 'processing'):
            results[peer['id']] = pd.stop_peer_processor(peer.get('url'))
    d.set_active_peer(None)
    d.set_mode('paused')
    return jsonify({'status': 'all_stopped', 'results': results})


@app.route('/api/v1/director/peers', methods=['GET', 'POST'])
def director_peers_config():
    """GET: return peers config. POST: update it."""
    if request.method == 'GET':
        return jsonify(pd.load_peers_config())
    # POST: update config. An explicit full-roster POST is authoritative,
    # so any id it lists clears its removal tombstone (otherwise a peer
    # deliberately re-added this way would be filtered straight back out).
    new_cfg = request.json
    if not new_cfg or 'peers' not in new_cfg:
        return jsonify({'error': 'peers array required'}), 400
    listed = {p.get('id') for p in (new_cfg.get('peers') or [])
              if isinstance(p, dict) and p.get('id')}
    pd.save_peers_config(new_cfg, readded_ids=listed)
    d = pd.get_director()
    d.reload_config()
    return jsonify({'status': 'updated', 'config': new_cfg})


@app.route('/api/v1/director/peers/add', methods=['POST'])
def director_add_peer():
    """Add a new peer dynamically.

    Body JSON:
      id: peer identifier
      url: peer base URL (https://…)
      enabled: bool (default true)

    The peer must be configured with ``SRTM_PRIMARY_URL`` pointing here and
    the same ``SRTM_OPERATOR_TOKEN``; Copernicus credentials are configured
    per instance (``config.COPERNICUS_CREDENTIALS_FILE``), never pushed.
    """
    import requests
    data = request.get_json(silent=True) or {}
    peer_id = data.get('id', '').strip()
    peer_url = data.get('url', '').strip().rstrip('/')
    enabled = data.get('enabled', True)
    if not peer_id or not peer_url:
        return jsonify({'error': 'id and url are required'}), 400
    if not peer_url.startswith('https://'):
        return jsonify({'error': 'url must start with https://'}), 400
    _ok, _why = _outbound_url_ok(peer_url, allow_private=True, allow_list=None)
    if not _ok:
        return jsonify({'error': f'url rejected: {_why}'}), 400

    cfg = pd.load_peers_config()
    # Explicit re-add clears any removal tombstone (see
    # peer_director._merge_peers_with_disk) — otherwise the durable
    # tombstone would filter this peer straight back out on save.
    tomb = cfg.get('removed_peers')
    if isinstance(tomb, dict):
        tomb.pop(peer_id, None)
    readd = {peer_id}
    # Check for duplicate
    existing_ids = {p['id'] for p in cfg.get('peers', [])}
    existing_urls = {p.get('url') for p in cfg.get('peers', [])}
    if peer_id in existing_ids:
        return jsonify({'error': f'Peer {peer_id} already exists'}), 409
    if peer_url in existing_urls:
        return jsonify({'error': f'URL {peer_url} already registered'}), 409

    # Test connectivity — retry briefly because a freshly-provisioned
    # peer is often still booting (gunicorn warmup ~10-30s) when add_peer
    # is invoked from the repl/deploy script. Without retry, online stays
    # False and we silently skip credential bootstrap → peer comes up
    # with empty cred store → frontier work fails with 401 invalid_client
    # until the next director-loop self-heal pass.
    online = False
    for _attempt in range(6):  # 6 × 5s = 30s window
        try:
            r = requests.get(peer_url + '/api/v1/info', timeout=10)
            if r.ok:
                online = True
                break
        except Exception:
            pass
        time.sleep(5)

    from datetime import datetime as _dtnow, timezone as _tznow
    cfg['peers'].append({
        'id': peer_id, 'url': peer_url, 'enabled': enabled,
        # Warmup hold: record first-seen timestamp so the director
        # holds off on frontier promotion for ~5 min.
        'first_seen': _dtnow.now(_tznow.utc).isoformat(),
    })
    pd.save_peers_config(cfg, readded_ids=readd)
    d = pd.get_director()
    d.reload_config()

    # Also add to peer_urls.txt for the sync thread
    peer_urls_path = Path('data/austria_processor/peer_urls.txt')
    current_urls = set()
    if peer_urls_path.exists():
        current_urls = {u.strip() for u in peer_urls_path.read_text().splitlines() if u.strip()}
    if peer_url not in current_urls:
        current_urls.add(peer_url)
        peer_urls_path.write_text('\n'.join(sorted(current_urls)) + '\n')

    return jsonify({
        'status': 'added',
        'peer': {'id': peer_id, 'url': peer_url, 'enabled': enabled, 'online': online},
        'total_peers': len(cfg['peers']),
    })


@app.route('/api/v1/processing/cache_misses', methods=['GET'])
def processing_cache_misses_get():
    """Return the recorded cache-miss KG list (director-side store)."""
    p = Path('data/austria_processor/cache_miss_kgs.json')
    if not p.exists():
        return jsonify({})
    try:
        return jsonify(json.loads(p.read_text()))
    except Exception:
        return jsonify({})


@app.route('/api/v1/processing/cache_misses', methods=['POST'])
def processing_cache_misses_post():
    """Record a cache-miss KG.

    Body JSON: {kg_code, peer_id?, bbox?, tile_info?}
    Stored in data/austria_processor/cache_miss_kgs.json keyed by KG code.
    Future cache-only orchestration skips it until the strip's manifest
    fingerprint changes (i.e. new tiles uploaded).
    """
    data = request.get_json(silent=True) or {}
    kg = (data.get('kg_code') or '').strip()
    if not kg:
        return jsonify({'error': 'kg_code required'}), 400
    d = pd.get_director()
    entry = d.record_cache_miss(
        kg, peer_id=data.get('peer_id', '?'),
        bbox=data.get('bbox'), tile_info=data.get('tile_info', ''),
    )
    return jsonify({'status': 'recorded', 'kg_code': kg, 'entry': entry})


@app.route('/api/v1/processing/cache_misses/<kg>', methods=['DELETE'])
def processing_cache_misses_delete(kg):
    """Clear a cache-miss entry (e.g. after manual cache push)."""
    p = Path('data/austria_processor/cache_miss_kgs.json')
    if not p.exists():
        return jsonify({'status': 'not_found'}), 404
    try:
        misses = json.loads(p.read_text())
    except Exception:
        return jsonify({'error': 'corrupt store'}), 500
    if kg in misses:
        del misses[kg]
        p.write_text(json.dumps(misses, indent=2))
        # Drop director cache so next tick refreshes
        d = pd.get_director()
        with d._lock:
            d.state.pop('_cache_ready_cache', None)
        return jsonify({'status': 'cleared', 'kg_code': kg})
    return jsonify({'status': 'not_found'}), 404


@app.route('/api/v1/director/peers/<peer_id>/cooldown', methods=['POST'])
def director_cooldown_peer(peer_id):
    """Set a manual cooldown on a peer.

    Body JSON: {"hours": 24} (default 24). Sets ``not_before`` to now+hours
    and stops the peer's processor. The director will skip it until the
    cooldown lifts. Pass ``hours=0`` to clear an existing cooldown.
    """
    body = request.get_json(silent=True) or {}
    try:
        hours = float(body.get('hours', 24))
    except (TypeError, ValueError):
        return jsonify({'error': 'hours must be a number'}), 400
    cfg = pd.load_peers_config()
    peer = pd.get_peer_by_id(cfg, peer_id)
    if not peer:
        return jsonify({'error': f'Peer {peer_id} not found'}), 404
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    if hours <= 0:
        peer.pop('not_before', None)
        nb_iso = None
    else:
        nb_iso = (_dt.now(_tz.utc) + _td(hours=hours)).isoformat()
        peer['not_before'] = nb_iso
    # Cooldown always releases any KG hold so the substitute can pick it up.
    released_kg = peer.pop('reserved_kg', None)
    pd.save_peers_config(cfg)
    # Journal the change so the director-loop worker (other gunicorn
    # process) can't resurrect the old not_before / reserved_kg from its
    # in-memory snapshot mid-tick. Clearing a cooldown (hours<=0) is the
    # operation most prone to the resurrection race.
    try:
        if hours <= 0:
            pd.record_peer_intent(peer_id, clear_fields=['not_before', 'reserved_kg'])
        else:
            pd.record_peer_intent(peer_id, set_fields={'not_before': nb_iso},
                                  clear_fields=['reserved_kg'])
    except Exception:
        pass
    # Stop the peer's processor so the cooldown takes immediate effect.
    stopped = False
    if hours > 0:
        try:
            pd.safely_stop_peer(peer.get('url'), peer_id)
            stopped = True
        except Exception as e:
            log.warning('cooldown: stop %s failed: %s', peer_id, e)
    d = pd.get_director()
    d.reload_config()
    return jsonify({'status': 'ok', 'peer_id': peer_id,
                    'not_before': nb_iso, 'stopped': stopped, 'hours': hours,
                    'released_kg': released_kg})


@app.route('/api/v1/director/peers/<peer_id>/release_hold', methods=['POST'])
def director_release_hold(peer_id):
    """Release a peer's reserved KG hold.

    Peers acquire a ``reserved_kg`` when they cool down mid-KG so the
    substitute does not steal it. This endpoint clears that reservation
    and (optionally) the associated ``not_before`` cooldown so the KG
    re-enters the normal queue.

    Body JSON: {"clear_cooldown": true}
    """
    body = request.get_json(silent=True) or {}
    clear_cd = bool(body.get('clear_cooldown', True))
    cfg = pd.load_peers_config()
    peer = pd.get_peer_by_id(cfg, peer_id)
    if not peer:
        return jsonify({'error': f'Peer {peer_id} not found'}), 404
    released_kg = peer.pop('reserved_kg', None)
    cleared = False
    clear_fields = ['reserved_kg']
    if clear_cd and peer.get('not_before'):
        peer.pop('not_before', None)
        cleared = True
        clear_fields.append('not_before')
    pd.save_peers_config(cfg)
    # Journal the clear so the director-loop worker can't resurrect it
    # from its in-memory snapshot mid-tick (cross-worker race). See
    # peer_director.record_peer_intent.
    try:
        pd.record_peer_intent(peer_id, clear_fields=clear_fields)
    except Exception:
        pass
    pd.get_director().reload_config()
    return jsonify({'status': 'ok', 'peer_id': peer_id,
                    'released_kg': released_kg,
                    'cooldown_cleared': cleared})


@app.route('/api/v1/director/peers/<peer_id>/pin', methods=['POST'])
def director_pin_peer(peer_id):
    """Set or clear a peer's pinned_role.

    Body JSON: {"pinned_role": "frontier"|"cache_only"|"idle"|null}
    Pinning overrides automatic role selection. Setting null clears it.
    """
    data = request.get_json(silent=True) or {}
    role = data.get('pinned_role')
    if role is not None:
        role = str(role).strip().lower() or None
        if role and role not in ('frontier', 'cache_only', 'idle'):
            return jsonify({'error': 'pinned_role must be one of frontier, cache_only, idle, or null'}), 400
    cfg = pd.load_peers_config()
    found = None
    for p in cfg.get('peers', []):
        if p['id'] == peer_id:
            found = p
            break
    if not found:
        return jsonify({'error': f'Peer {peer_id} not found'}), 404
    if role is None:
        found.pop('pinned_role', None)
    else:
        found['pinned_role'] = role
    pd.save_peers_config(cfg)
    d = pd.get_director()
    d.reload_config()
    return jsonify({'status': 'updated', 'peer_id': peer_id,
                    'pinned_role': found.get('pinned_role')})


@app.route('/api/v1/director/peers/<peer_id>/cmd/<action>', methods=['POST'])
def director_peer_cmd(peer_id, action):
    """Proxy pause/resume/stop/start to a remote peer's processor.

    The dashboard talks to *this* director; we forward the request to the
    peer with the operator token (``peer_director._admin_headers``).

    Action whitelist matches the peer's processing endpoints. Query
    string and JSON body are forwarded verbatim so flags like
    ``graceful=1`` work.
    """
    allowed = {'start', 'stop', 'pause', 'resume', 'single', 'retry'}
    if action not in allowed:
        return jsonify({'error': f'unknown action {action!r}'}), 400
    cfg = pd.load_peers_config()
    peer = pd.get_peer_by_id(cfg, peer_id)
    if not peer:
        return jsonify({'error': f'Peer {peer_id} not found'}), 404
    url = (peer.get('url') or '').rstrip('/')
    if not url:
        # Local primary: dispatch to the same-process route. The
        # dashboard already does this directly when meta.url is null,
        # but we accept it here too for symmetry.
        from flask import url_for
        try:
            from werkzeug.test import EnvironBuilder
            return app.full_dispatch_request()
        except Exception:
            return jsonify({'error': 'primary peer has no url; call /api/v1/processing/' + action + ' directly'}), 400
    target = url + '/api/v1/processing/' + action
    try:
        import requests as _req
        headers = pd._admin_headers()
        # Forward query string + JSON body verbatim.
        body = request.get_json(silent=True)
        r = _req.post(target,
                      params=request.args.to_dict(flat=True) or None,
                      json=body if body is not None else None,
                      headers=headers, timeout=20)
        try:
            return jsonify(r.json()), r.status_code
        except Exception:
            return (r.text, r.status_code, {'Content-Type': r.headers.get('Content-Type', 'text/plain')})
    except Exception as e:
        return jsonify({'error': f'proxy to {peer_id} failed: {e}'}), 502


@app.route('/api/v1/director/peers/<peer_id>', methods=['DELETE'])
def director_remove_peer(peer_id):
    """Remove a peer from the director.

    Stops the peer's processor and removes it from peers.json and peer_urls.txt.
    Cannot remove the primary peer (url=null).
    """
    d = pd.get_director()
    result = d.remove_peer(peer_id)
    if 'error' in result:
        return jsonify(result), 400 if 'Cannot remove' in result.get('error', '') else 404
    return jsonify(result)


@app.route('/api/v1/director/barren_cells', methods=['GET'])
def director_barren_cells():
    """Cells quarantined by the frontier no-work restart-loop watchdog
    (``cells: … quarantined=`` in /process.txt), with who tripped them and
    when the 6 h TTL lifts."""
    d = pd.get_director()
    return jsonify({'barren_cells': d.barren_cells_detail(),
                    'ttl_s': d.BARREN_CELL_TTL_S})


@app.route('/api/v1/director/barren_cells/clear', methods=['POST'])
def director_barren_cells_clear():
    """Release quarantined frontier cells. Body ``{cells:[…]}`` ('S-N/W-E'
    or 'S/N/W/E' or [s,n,w,e]); empty/no body releases all. Admin token."""
    d = pd.get_director()
    data = request.get_json(silent=True) or {}
    released = d.clear_barren_cells(data.get('cells') or None)
    return jsonify({'released': released,
                    'remaining': d.barren_cells_detail()})


@app.route('/api/v1/director/throttle', methods=['GET', 'POST'])
def director_throttle():
    """GET: current throttle state. POST: set and propagate throttle to all peers."""
    d = pd.get_director()
    if request.method == 'GET':
        local = Path('data/austria_processor/upload_throttle').exists()
        return jsonify({'throttle': local})
    data = request.get_json(silent=True) or {}
    enabled = data.get('throttle', True)
    results = d.propagate_throttle(enabled)
    return jsonify({'status': 'propagated', 'throttle': enabled, 'peers': results})


@app.route('/api/v1/director/config', methods=['GET', 'POST'])
def director_config_route():
    """Live-tunable director knobs (``data/austria_processor/director_config.json``).

    GET → ``{knobs:{…}, allowed:[…], defaults:{…}}``.  POST ``{key: value, …}``
    (``null`` deletes → default).  Keys: ``v24_fast_max_peers`` (concurrent
    v2.4 fast units fleet-wide; Zenodo shared-token budget),
    ``max_v2_upgrade_peers``, ``max_cache_only_peers``, ``v2_upgrade``,
    ``ne_source`` (bevdirect, sent in every start payload),
    ``v2_ingest_mb_per_h`` / ``ne_ingest_mb_per_h`` (primary inbound
    budgets), ``ne_ingest_enabled``, ``v2_upgrade_fill_below_ready``.
    Cross-worker safe (own file, not peers.json)."""
    defaults = {
        'v24_fast_max_peers': pd.V24_FAST_MAX_PEERS,
        'max_v2_upgrade_peers': pd.MAX_V2_UPGRADE_PEERS,
        'max_cache_only_peers': pd.MAX_CACHE_ONLY_PEERS,
        'v2_upgrade': True, 'ne_source': 'bevdirect',
        'v2_upgrade_fill_below_ready': pd.V2_UPGRADE_FILL_BELOW_READY,
    }
    try:
        import v2_ingest as _v2i
        defaults['v2_ingest_mb_per_h'] = _v2i.MB_PER_H_DEFAULT
    except Exception:
        pass
    try:
        import ne_ingest as _nei
        defaults['ne_ingest_mb_per_h'] = _nei.MB_PER_H_DEFAULT
        defaults['ne_ingest_enabled'] = True
    except Exception:
        pass
    if request.method == 'GET':
        return jsonify({'knobs': pd.director_config(), 'allowed': sorted(pd.DIRECTOR_KNOBS),
                        'defaults': defaults})
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict) or not body:
        return jsonify({'error': 'JSON object of knob updates required'}), 400
    try:
        cur = pd.set_director_config(body)
    except (ValueError, TypeError) as e:
        return jsonify({'error': str(e)}), 400
    try:
        director_event(f"config: {json.dumps(body, sort_keys=True)}", peer='director')
    except Exception:
        pass
    return jsonify({'status': 'updated', 'knobs': cur, 'defaults': defaults})


@app.route('/api/v1/director/v2/priority', methods=['GET', 'POST', 'DELETE'])
def director_v2_priority():
    """Operator-pinned v2 upgrade priority list.

    GET → ``{priority:[codes]}``. POST ``{kgs:[codes], replace?:bool}``
    (or ``?kg=<code|name>``) pins product codes (parent ``63330`` or block
    ``49006-north``) so the director hands them to cache-only peers as
    upgrade units *before* the smallest-first candidate ranking — and
    regardless of the cache-ready-low gate. KG names are resolved via
    ``kg_list.json``. Codes auto-drop once ``_json_v2`` is committed.
    DELETE ``{kgs:[…]}`` unpins."""
    d = pd.get_director()
    if request.method == 'GET':
        return jsonify({'priority': d.v2_priority_codes()})
    body = request.get_json(silent=True) or {}
    raw = list(body.get('kgs') or [])
    if request.args.get('kg'):
        raw.append(request.args['kg'])
    if not raw:
        return jsonify({'error': 'kgs required'}), 400
    codes, unknown = [], []
    kg_list = None
    for r in raw:
        r = str(r).strip()
        if r and (r.split('-', 1)[0].isdigit()):
            codes.append(r)
            continue
        if kg_list is None:
            try:
                kg_list = json.loads(Path('data/austria_processor/kg_list.json').read_text())
            except Exception:
                kg_list = []
        hits = [k['kg_code'] for k in kg_list
                if str(k.get('kg_name', '')).lower() == r.lower()]
        if hits:
            codes.extend(hits)
        else:
            unknown.append(r)
    if request.method == 'DELETE':
        return jsonify({'priority': d.remove_v2_priority(codes), 'unknown': unknown})
    cur = d.set_v2_priority(codes, replace=bool(body.get('replace')))
    return jsonify({'priority': cur, 'added': codes, 'unknown': unknown})


@app.route('/api/v1/director/peer_status', methods=['POST'])
def director_peer_status():
    """Peer pushes its own /processing/status payload here.

    Cached on the primary so the director loop reads from cache instead
    of polling 50 peers every tick. Optional fields:
      * peer_id (preferred) or peer (id fallback)
      * status: full status dict from /api/v1/processing/status
      * bandwidth: optional bandwidth dict to avoid a separate poll

    No body validation — we trust admin-token auth.

    Accepts ``Content-Encoding: gzip`` to halve inbound bandwidth on
    the director (~3.6 KB/peer/30 s × 64 peers → ~600 MB/day raw,
    ~150 MB/day gzipped). Older peers POST uncompressed JSON; both
    work.
    """
    body = None
    try:
        if (request.headers.get('Content-Encoding') or '').lower() == 'gzip':
            import gzip as _gz
            raw_bytes = request.get_data(cache=False)
            # Empty gzip body = peer keep-alive ping. Old peers sometimes
            # POST a zero-byte body during a graceful shutdown or right
            # after a srv restart before the ticker has a real status to
            # ship. Treat as a 204 No Content and don't warn — these
            # were eating worker slots logging spurious 'gzip decode
            # failed: not a gzipped file' warnings during the 21:00–22:30
            # storm.
            if not raw_bytes:
                return ('', 204)
            raw = _gz.decompress(raw_bytes)
            if not raw:
                return ('', 204)
            body = json.loads(raw.decode('utf-8'))
    except Exception as _e:
        log.warning('peer_status: gzip decode failed: %s', _e)
        body = None
    if body is None:
        body = request.get_json(silent=True) or {}
    peer_id = (body.get('peer_id') or body.get('peer') or '').strip()
    if not peer_id:
        return jsonify({'error': 'peer_id required'}), 400
    status = body.get('status') or {}
    bw = body.get('bandwidth')
    pd.record_peer_push(peer_id, status, bandwidth=bw)
    _maybe_stage_ne_tooling(peer_id, status.get('ne_tooling') if isinstance(status, dict) else None)
    # Ack carries the newest recent_log ts we now hold for this peer so
    # its next full push can be a delta (see _peer_status_push_loop).
    return jsonify({'ok': True, 'next_push_in_s': pd.PEER_PUSH_INTERVAL,
                    'recent_log_wm': pd.pushed_recent_log_wm(peer_id),
                    # ~30 B: fleet-relative Zenodo PUT floor for the
                    # throughput watchdog (zenodo_client.fleet_put_floor)
                    'zput': pd.fleet_put_ack()})


@app.route('/api/v1/director/proxy/status')
def director_proxy_status():
    """Return the active peer's *live* processing state on top of the
    primary's locally-computed enrichment (manifest_* rate / ETA,
    tile_history, db_* totals, kgs_completed_per_day, total_kgs, ...).
    Without this overlay we lose all the cross-peer aggregates as soon
    as a remote peer becomes active."""
    d = pd.get_director()
    status = d.get_status()
    active_id = status.get('active_peer')
    # process.html polls this every 5 s and never reads ``_director``
    # (it has /api/v1/director/status?slim=1 for that); embedding the
    # full 1.9 MB director status here was the single biggest
    # bandwidth sink on the dashboard. Opt back in with ``?director=1``.
    _want_dir = request.args.get('director', '') in ('1', 'true', 'yes')
    _dir_view = status if _want_dir else {
        'active_peer': active_id, 'mode': status.get('mode'),
        'self_id': status.get('self_id'), '_omitted': 'pass ?director=1',
    }
    # Start from the primary's enriched status so the dashboard keeps
    # its rate / ETA / DB totals / sparkline / tile history even when
    # a remote peer is the frontier.
    base = processing_status().get_json() or {}
    if not active_id:
        base['_director'] = _dir_view
        if not base.get('state'):
            base['state'] = 'no_active_peer'
        return jsonify(base)
    cfg = pd.load_peers_config()
    peer = pd.get_peer_by_id(cfg, active_id)
    if not peer:
        base['_director'] = _dir_view
        base['state'] = 'peer_not_found'
        return jsonify(base)
    ps = pd.get_peer_status(peer.get('url')) or {}
    # Overlay only the fields that describe the peer's live work.
    # Everything else (manifest_*, db_*, total_kgs, tile_history,
    # kgs_completed_per_day, system, manifest, ...) stays from the
    # primary's view.
    LIVE_KEYS = (
        'state', 'current_kg', 'current_step', 'step', 'step_detail',
        'step_started_at', 'step_detail_ts', 'step_times', 'step_issues',
        'started_at', 'last_kg_code', 'last_kg_seconds',
        'recent_log', 'failed_kgs', 'subtile',
        'instance', 'region',
    )
    for k in LIVE_KEYS:
        if k in ps and ps[k] is not None:
            base[k] = ps[k]
    # ``git_commit`` deliberately stays the *primary's* commit: it is the
    # rollout target the director pushes (``_LOCAL_GIT_COMMIT``) and the
    # dashboard derives every stale-peer marker from it. Overlaying the
    # active peer's commit made the page show a stale target whenever
    # the frontier lagged the rollout (2026-10-23: 60b83c0 vs d16aa94).
    if ps.get('git_commit'):
        base['peer_git_commit'] = ps['git_commit']
    base['_director'] = _dir_view
    base['_active_peer_id'] = active_id
    base['_active_peer_url'] = peer.get('url')
    for p in status.get('peers', []):
        if p.get('id') == active_id:
            base['_bandwidth'] = p.get('bandwidth', {})
            break
    return jsonify(base)


@app.route('/api/v1/director/proxy/log')
def director_proxy_log():
    """Proxy a peer's processor log. Defaults to the active (frontier)
    peer; pass ?peer_id=<id> to fetch a specific peer (e.g. a cache-only
    worker)."""
    d = pd.get_director()
    state = d.state
    lines = int(request.args.get('lines', 80))
    target_id = request.args.get('peer_id') or state.get('active_peer')
    if not target_id:
        return jsonify({'lines': [], 'peer': None})
    cfg = pd.load_peers_config()
    peer = pd.get_peer_by_id(cfg, target_id)
    if not peer:
        return jsonify({'lines': [], 'peer': target_id})
    log_lines = pd.get_peer_log(peer.get('url'), lines)
    return jsonify({'lines': log_lines, 'peer': target_id})


_ALL_STATUS_CACHE = {'ts': 0.0, 'data': None, 'refreshing': False}
_ALL_STATUS_TTL = 8.0       # serve cached if newer
_ALL_STATUS_STALE = 60.0    # serve stale + bg refresh if newer
_ALL_STATUS_CACHE_FILE = _config.RUNTIME_DIR / 'all_status_cache.json'

def _all_status_load_disk():
    try:
        if _ALL_STATUS_CACHE_FILE.exists():
            d = json.loads(_ALL_STATUS_CACHE_FILE.read_text())
            _ALL_STATUS_CACHE['ts'] = float(d.get('cached_at', 0))
            _ALL_STATUS_CACHE['data'] = d
    except Exception:
        pass

def _all_status_save_disk(payload):
    try:
        tmp = _ALL_STATUS_CACHE_FILE.with_suffix('.tmp')
        tmp.write_text(json.dumps(payload))
        tmp.replace(_ALL_STATUS_CACHE_FILE)
    except Exception:
        pass

def _all_status_compute():
    """Probe every running peer in parallel and return the payload.
    Extracted from the route so background refresh can call it."""
    from concurrent.futures import ThreadPoolExecutor
    import time as _time
    d = pd.get_director()
    status = d.get_status()
    cfg = pd.load_peers_config()
    targets = []
    for p in status.get('peers', []):
        pid = p.get('id')
        if not pid:
            continue
        is_active = p.get('is_active') or pid == status.get('active_peer')
        is_cache_only = bool(p.get('cache_only_run'))
        running = p.get('processor_state') in ('running', 'processing')
        # Include the active frontier, any other running frontier peers
        # (parallel-frontier mode), and all running cache-only peers.
        if not (is_active or running):
            continue
        # Skip peers that the director already knows are offline
        # (they hang the response while we wait for connect timeout).
        if not p.get('online', True):
            continue
        peer_cfg = pd.get_peer_by_id(cfg, pid)
        if not peer_cfg:
            continue
        targets.append((pid, peer_cfg.get('url'), bool(is_active), bool(is_cache_only)))
    out: list[dict] = []
    if targets:
        def _probe(t):
            pid, url, is_active, is_cache_only = t
            # Local primary: read directly, no HTTP round-trip.
            if not url:
                try:
                    ps = processing_status().get_json() or {}
                except Exception as e:
                    ps = {'state': 'unreachable', 'error': str(e)}
            else:
                # Prefer the status the peer pushed to us in the last
                # ~75 s (identical payload to /processing/status; running
                # peers push every 30 s). Saves ~30 GETs/min per open
                # dashboard tab. Fall back to a direct probe when stale.
                ps = None
                try:
                    _pu = pd.get_pushed_status(pid)
                    if _pu and isinstance(_pu.get('status'), dict) \
                            and not _pu['status'].get('_heartbeat'):
                        ps = dict(_pu['status'])
                        ps['_pushed'] = True
                        ps['_push_age_s'] = round(_time.time() - _pu['ts'], 1)
                except Exception:
                    ps = None
                if ps is None:
                    try:
                        # Tight timeout: this endpoint feeds a fast carousel,
                        # slow/hung peers should drop out rather than block.
                        import requests as _req
                        r = _req.get(
                            url.rstrip('/') + '/api/v1/processing/status',
                            timeout=(2, 4),
                            headers=pd._admin_headers(),
                        )
                        r.raise_for_status()
                        ps = r.json() or {}
                    except Exception as e:
                        ps = {'state': 'unreachable', 'error': str(e)}
            # The peer carousel reads current_kg / state / last_kg_* /
            # system / warning_rates / v2 fields. tile_history alone is
            # ~30 KB per peer and is only ever rendered for the primary
            # (via /processing/status), so drop the bulk here.
            for _k in ('tile_history', '_completed_parent_codes',
                       'kg_centroids', 'recent_log', 'failed_kgs',
                       'manifest_daily_completions'):
                ps.pop(_k, None)
            ps['_peer_id'] = pid
            ps['_peer_url'] = url
            ps['_is_active'] = is_active
            ps['_cache_only'] = is_cache_only
            return ps
        with ThreadPoolExecutor(max_workers=min(20, len(targets))) as pool:
            out = list(pool.map(_probe, targets))
    now = _time.time()
    payload = {'peers': out, 'active_peer': status.get('active_peer'),
               'cached_at': now}
    _ALL_STATUS_CACHE['ts'] = now
    _ALL_STATUS_CACHE['data'] = payload
    _all_status_save_disk(payload)
    return payload


@app.route('/api/v1/director/proxy/all_status')
def director_proxy_all_status():
    """Return processing status for *every* running peer (active frontier
    + all cache-only running peers). Used by process.html so the user
    can swipe through current-KG cards across the fleet. Peers are
    probed in parallel so the response stays under ~3s even with 20
    peers. Stale-while-refresh keeps it snappy."""
    import time as _time
    import threading as _th
    # In-memory cache may be cold (each gunicorn worker has its own);
    # fall back to a tiny on-disk cache so workers share results.
    if _ALL_STATUS_CACHE.get('data') is None:
        _all_status_load_disk()
    now = _time.time()
    cached = _ALL_STATUS_CACHE.get('data')
    age = now - _ALL_STATUS_CACHE.get('ts', 0)
    if cached is not None and age < _ALL_STATUS_TTL:
        return jsonify(cached)
    # Re-read from disk in case another worker just refreshed.
    _all_status_load_disk()
    cached = _ALL_STATUS_CACHE.get('data')
    age = now - _ALL_STATUS_CACHE.get('ts', 0)
    if cached is not None and age < _ALL_STATUS_TTL:
        return jsonify(cached)
    if cached is not None and age < _ALL_STATUS_STALE and \
       not _ALL_STATUS_CACHE.get('refreshing'):
        def _bg_refresh():
            try:
                _all_status_compute()
            except Exception:
                pass
            finally:
                _ALL_STATUS_CACHE['refreshing'] = False
        _ALL_STATUS_CACHE['refreshing'] = True
        _th.Thread(target=_bg_refresh, daemon=True).start()
        return jsonify(cached)
    return jsonify(_all_status_compute())


_COMBINED_LOG_CACHE = {'ts': 0.0, 'data': None, 'refreshing': False}
# TTL choice: peers push their progress.json (incl. recent_log) every
# PEER_PUSH_INTERVAL_S = 30s, so refreshing the merged view more often
# than that just rescans the same in-memory data. 15s gives the
# dashboard a snappy feel without burning CPU on dict copies.
_COMBINED_LOG_TTL = 15.0      # serve cached if newer
_COMBINED_LOG_STALE = 90.0    # serve stale + bg refresh up to here

# Persistent 24h merged-log ring (across all peers). Without this we
# lose every recent_log entry the moment a peer's ring buffer wraps
# (200 lines / peer) or the peer gets restarted, which destroys our
# ability to forensically analyse fleet-level patterns (e.g. a KG
# bouncing between peers, repeated full-GPKG retries, etc.).
#
# Schema: JSONL, one entry per line:
#   {"ts": iso8601, "peer": "at3", "level": "info", "msg": "...",
#    "kg": "61225"}
# Append-only; pruned in-place every ~10 min to drop entries > 24h.
#
# IMPORTANT — EMA isolation: this ring is purely diagnostic. It is NOT
# read by ``_capacity_factor`` / per-peer noise EMAs in peer_director.
# Those are fed exclusively by peers’ self-reported ``warning_rates``
# (pushed every 30s and tallied via ``austria_processor.add_log→
# _classify_warning``). Adding more peers to the merged probe —
# including idle/paused ones — cannot raise the fleet capacity factor.
# Do not change this without re-checking peer_director._capacity_factor.
import os as _os_log
import threading as _th_log
from datetime import datetime, timedelta, timezone
from pathlib import Path as _Path_log
_COMBINED_LOG_PATH = _Path_log('data/combined_log_24h.jsonl')
_COMBINED_LOG_LOCK = _th_log.Lock()
_COMBINED_LOG_LAST_TS: dict[str, str] = {}      # per-peer last seen ts
_COMBINED_LOG_LAST_TS_RELOAD = 0.0  # next ts at which we reload watermarks
_COMBINED_LOG_LAST_PRUNE = 0.0
_COMBINED_LOG_RETAIN_S = 24 * 3600
_COMBINED_LOG_PRUNE_EVERY_S = 600   # 10 min
_COMBINED_LOG_HARD_CAP_BYTES = 64 * 1024 * 1024   # 64 MB safety cap


def _combined_log_persist(merged_with_peer: list[dict]) -> int:
    """Append novel entries (not seen on a previous tick for that peer)
    to the persistent 24h log. Returns the number of new lines written.

    Dedup is per-peer-monotonic on ts: peers append to a ring buffer in
    chronological order, so we only need to remember the last ts we
    persisted for each peer to avoid re-appending the same lines on
    every poll. Cheap, no second pass over the file.
    """
    if not merged_with_peer:
        return 0
    written = 0
    with _COMBINED_LOG_LOCK:
        try:
            _COMBINED_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            # Cross-process dedup: gunicorn runs N workers, each polling
            # peers independently and calling persist(). A purely
            # in-memory ts watermark dedups within one worker but not
            # across workers, so the file ends up with N copies of every
            # line. Refresh per-peer watermarks from the file tail every
            # ~30s (and on first run) so workers converge.
            import time as _t_dedup
            global _COMBINED_LOG_LAST_TS_RELOAD
            now_dedup = _t_dedup.time()
            if now_dedup >= _COMBINED_LOG_LAST_TS_RELOAD:
                _COMBINED_LOG_LAST_TS_RELOAD = now_dedup + 30.0
                try:
                    fsize = (_COMBINED_LOG_PATH.stat().st_size
                             if _COMBINED_LOG_PATH.exists() else 0)
                except Exception:
                    fsize = 0
                if fsize:
                    # Read tail (last ~256 KB) — enough to cover the most
                    # recent ts for every peer in a 60-peer fleet.
                    try:
                        with open(_COMBINED_LOG_PATH, 'rb') as fh:
                            fh.seek(max(0, fsize - 256 * 1024))
                            tail = fh.read().decode('utf-8',
                                                    errors='replace')
                        for line in tail.split('\n'):
                            if not line.strip():
                                continue
                            try:
                                e = json.loads(line)
                            except Exception:
                                continue
                            pid = e.get('peer') or '?'
                            ts = e.get('ts', '')
                            if ts and ts > _COMBINED_LOG_LAST_TS.get(
                                    pid, ''):
                                _COMBINED_LOG_LAST_TS[pid] = ts
                    except Exception:
                        pass
            # Group by peer, keep only entries strictly newer than the
            # last-persisted ts for that peer.
            by_peer: dict[str, list[dict]] = {}
            for e in merged_with_peer:
                pid = e.get('peer') or '?'
                by_peer.setdefault(pid, []).append(e)
            with open(_COMBINED_LOG_PATH, 'a', encoding='utf-8') as fh:
                for pid, entries in by_peer.items():
                    last = _COMBINED_LOG_LAST_TS.get(pid, '')
                    # Sort ascending so the file is roughly chronological
                    # per-peer (helps tail-grep readability).
                    entries.sort(key=lambda x: x.get('ts', ''))
                    new_last = last
                    for e in entries:
                        ts = e.get('ts', '')
                        if not ts or ts <= last:
                            continue
                        # Persist original level for forensics, but
                        # also stamp ``ema_safe=True`` to make the
                        # invariant machine-checkable: nothing in this
                        # file feeds EMA / capacity_factor. See the
                        # block comment near _COMBINED_LOG_PATH.
                        fh.write(json.dumps({
                            'ts': ts,
                            'peer': pid,
                            'level': e.get('level', ''),
                            'msg': e.get('msg', ''),
                            'kg': e.get('kg', ''),
                            'ema_safe': True,
                        }, ensure_ascii=False))
                        fh.write('\n')
                        written += 1
                        if ts > new_last:
                            new_last = ts
                    if new_last > last:
                        _COMBINED_LOG_LAST_TS[pid] = new_last
        except Exception as _e:
            log.warning('combined_log persist failed: %s', _e)
    # Periodic prune (cheap: rewrite-in-place dropping old lines).
    _combined_log_maybe_prune()
    return written


def director_event(msg: str, *, peer: str = '', kg: str = '',
                   level: str = 'info') -> None:
    """Append a director-side operational event to the persistent 24h
    merged log so it shows up in the dashboard's Live Log alongside
    peer-sourced messages.

    Use for orchestration events that have no natural peer-side log
    line: credential / cache-cell plan changes, fleet update rollouts,
    director takeover, etc. Tagged ``ema_safe=True`` like everything
    else in this ring — NEVER feeds EMA / capacity_factor.
    """
    if not msg:
        return
    try:
        ts = datetime.now(timezone.utc).isoformat()
        pid = peer or 'director'
        entry = {
            'ts': ts, 'peer': pid, 'level': level,
            'msg': str(msg), 'kg': str(kg or ''),
            'ema_safe': True,
        }
        with _COMBINED_LOG_LOCK:
            _COMBINED_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(_COMBINED_LOG_PATH, 'a', encoding='utf-8') as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + '\n')
            # Bump per-peer watermark so a subsequent push from this
            # peer at the same ts isn't double-persisted.
            if ts > _COMBINED_LOG_LAST_TS.get(pid, ''):
                _COMBINED_LOG_LAST_TS[pid] = ts
        # Also surface in the live cache so the dashboard's 5s poll
        # picks it up before the next merged refresh.
        try:
            cached = _COMBINED_LOG_CACHE.get('data')
            if cached and isinstance(cached.get('log'), list):
                cached['log'].insert(0, dict(entry))
                cached['log'] = cached['log'][:300]
        except Exception:
            pass
    except Exception as _e:
        try:
            log.debug('director_event(%s) failed: %s', msg[:80], _e)
        except Exception:
            pass


_COMBINED_LOG_ARCHIVE_DIR = _Path_log('data/log_archive')


def _archive_lines(lines):
    """Append already-serialised JSONL lines to per-UTC-day gzipped
    archive files in ``data/log_archive/YYYY-MM-DD.jsonl.gz``. Used on
    prune to keep a long-term forensic record over the full 200-day
    processing run without exploding the live ring."""
    if not lines:
        return 0
    import gzip as _gz
    by_day: dict[str, list[str]] = {}
    for line in lines:
        try:
            e = json.loads(line)
        except Exception:
            continue
        ts = e.get('ts', '')
        # ISO ts → YYYY-MM-DD; fall back to today if unparseable.
        day = ts[:10] if (len(ts) >= 10 and ts[4] == '-' and ts[7] == '-') \
            else datetime.now(timezone.utc).date().isoformat()
        by_day.setdefault(day, []).append(line if line.endswith('\n') else line + '\n')
    written = 0
    # Fold the evicted lines into the per-KG history rings
    # (kg_v2_store.kg_log) at the moment they leave the live ring — the
    # one place every merged-log line passes exactly once.  Primary only
    # (the store is primary state; the shadow receives archive days via
    # PUT /director/log_archive and folds them lazily on promotion).
    try:
        if _is_keep_role_data():
            import kg_log_harvest as _klh
            _klh.fold_lines(lines)
    except Exception as _e:
        log.debug('kg_log fold on prune: %s', _e)
    try:
        _COMBINED_LOG_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    except Exception as _e:
        log.warning('combined_log archive mkdir failed: %s', _e)
        return 0
    for day, day_lines in by_day.items():
        path = _COMBINED_LOG_ARCHIVE_DIR / f'{day}.jsonl.gz'
        try:
            with _gz.open(path, 'ab') as fh:
                for ln in day_lines:
                    fh.write(ln.encode('utf-8', errors='replace'))
                    written += 1
        except Exception as _e:
            log.warning('combined_log archive %s failed: %s', day, _e)
    return written


def _read_archive_range(since_iso: str, until_iso: str):
    """Yield raw JSONL lines from per-day archives that overlap
    [since_iso, until_iso]. Reads files newest-day first so callers can
    cap to a limit cheaply."""
    import gzip as _gz
    if not _COMBINED_LOG_ARCHIVE_DIR.exists():
        return
    since_day = since_iso[:10] if len(since_iso) >= 10 else ''
    until_day = until_iso[:10] if (until_iso and len(until_iso) >= 10) else '9999-99-99'
    try:
        files = sorted([p for p in _COMBINED_LOG_ARCHIVE_DIR.iterdir()
                        if p.name.endswith('.jsonl.gz')])
    except Exception:
        return
    for p in files:
        day = p.name[:-len('.jsonl.gz')]
        if since_day and day < since_day:
            continue
        if day > until_day:
            continue
        try:
            with _gz.open(p, 'rb') as fh:
                for line in fh:
                    try:
                        yield line.decode('utf-8', errors='replace')
                    except Exception:
                        continue
        except Exception as _e:
            log.debug('archive read %s failed: %s', p, _e)


def _combined_log_import_entries(entries: list[dict]) -> int:
    """Import merged-log entries from ANOTHER director (shadow delta push,
    takeover pull) into the local ring with per-entry dedup on
    ``(ts, peer, msg)``. Unlike ``_combined_log_persist`` this is NOT
    watermark-based: imported ranges may predate what we already hold
    (a hole in the middle), so we key on the full triple. Entries older
    than the retention window are dropped. Returns lines written."""
    if not entries:
        return 0
    cutoff = (datetime.now(timezone.utc)
              - timedelta(seconds=_COMBINED_LOG_RETAIN_S)).isoformat()
    cand = [e for e in entries
            if isinstance(e, dict) and (e.get('ts') or '') > cutoff]
    if not cand:
        return 0
    lo = min(e['ts'] for e in cand)
    written = 0
    with _COMBINED_LOG_LOCK:
        try:
            _COMBINED_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            have: set[tuple] = set()
            if _COMBINED_LOG_PATH.exists():
                with open(_COMBINED_LOG_PATH, 'rb') as fh:
                    for raw in fh:
                        try:
                            x = json.loads(raw)
                        except Exception:
                            continue
                        ts = x.get('ts') or ''
                        if ts >= lo:
                            have.add((ts, x.get('peer') or '?', x.get('msg') or ''))
            with open(_COMBINED_LOG_PATH, 'a', encoding='utf-8') as fh:
                for e in sorted(cand, key=lambda x: x.get('ts', '')):
                    pid = e.get('peer') or '?'
                    key = (e['ts'], pid, e.get('msg') or '')
                    if key in have:
                        continue
                    have.add(key)
                    fh.write(json.dumps({
                        'ts': e['ts'], 'peer': pid,
                        'level': e.get('level', ''),
                        'msg': e.get('msg', ''),
                        'kg': e.get('kg', ''),
                        'ema_safe': True,
                        **({'recovered': True} if e.get('recovered') else {}),
                    }, ensure_ascii=False))
                    fh.write('\n')
                    written += 1
                    if e['ts'] > _COMBINED_LOG_LAST_TS.get(pid, ''):
                        _COMBINED_LOG_LAST_TS[pid] = e['ts']
            _COMBINED_LOG_CACHE['ts'] = 0.0   # invalidate render cache
        except Exception as _e:
            log.warning('combined_log import failed: %s', _e)
    return written


def _combined_log_maybe_prune() -> None:
    """Drop entries older than 24h from the live ring (after archiving
    them to per-day gzipped files for the long-term forensic record).
    Also enforces a hard size cap. Runs ~every 10 min."""
    global _COMBINED_LOG_LAST_PRUNE
    import time as _t_log
    now = _t_log.time()
    if (now - _COMBINED_LOG_LAST_PRUNE) < _COMBINED_LOG_PRUNE_EVERY_S:
        return
    with _COMBINED_LOG_LOCK:
        if (now - _COMBINED_LOG_LAST_PRUNE) < _COMBINED_LOG_PRUNE_EVERY_S:
            return
        _COMBINED_LOG_LAST_PRUNE = now
        # Cross-worker guard: both gunicorn workers hit the prune window
        # at the same moment after a restart and used to race on one
        # shared ``.tmp`` (the loser's os.replace failed with ENOENT).
        # Non-blocking fcntl lock → the sibling simply skips this round;
        # the tmp name is also per-pid so a stale lock can't collide.
        import fcntl as _fcntl_log
        _lock_fh = None
        try:
            _lock_fh = open(_COMBINED_LOG_PATH.with_suffix('.prune.lock'), 'w')
            _fcntl_log.flock(_lock_fh, _fcntl_log.LOCK_EX | _fcntl_log.LOCK_NB)
        except OSError:
            try:
                if _lock_fh:
                    _lock_fh.close()
            except Exception:
                pass
            return
        tmp = _COMBINED_LOG_PATH.with_suffix(f'.jsonl.{_os_log.getpid()}.tmp')
        try:
            if not _COMBINED_LOG_PATH.exists():
                return
            size = _COMBINED_LOG_PATH.stat().st_size
            cutoff_iso = (datetime.now(timezone.utc)
                          - timedelta(seconds=_COMBINED_LOG_RETAIN_S)
                          ).isoformat()
            kept = 0
            evicted: list[str] = []
            with open(_COMBINED_LOG_PATH, 'r', encoding='utf-8') as src, \
                 open(tmp, 'w', encoding='utf-8') as dst:
                lines = src.readlines()
                # Hard size cap: drop oldest half if file got huge
                # (e.g. log spam during an incident). Those go to archive too.
                cap_evict: list[str] = []
                if size > _COMBINED_LOG_HARD_CAP_BYTES:
                    cap_evict = lines[: len(lines) // 2]
                    lines = lines[len(lines) // 2:]
                for line in lines:
                    try:
                        e = json.loads(line)
                    except Exception:
                        continue
                    if e.get('ts', '') >= cutoff_iso:
                        dst.write(line)
                        kept += 1
                    else:
                        evicted.append(line)
                evicted = cap_evict + evicted
            _os_log.replace(tmp, _COMBINED_LOG_PATH)
            archived = _archive_lines(evicted)
            log.info('combined_log pruned: kept %d, archived %d (was %.1f MB)',
                     kept, archived, size / 1e6)
        except Exception as _e:
            log.warning('combined_log prune failed: %s', _e)
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
        finally:
            try:
                _fcntl_log.flock(_lock_fh, _fcntl_log.LOCK_UN)
                _lock_fh.close()
            except Exception:
                pass


def _combined_log_bootstrap_once() -> None:
    """On first call after startup, fetch ``recent_log`` from EVERY
    reachable peer and seed the persistent file. The hot path uses the
    in-memory push cache only — but that cache is empty for ~30s after
    a srv restart, so without this bootstrap idle peers' last 200 lines
    of history evaporate on every restart.

    Runs in a background thread so the first dashboard request after
    restart returns instantly from cached/empty data while the seed
    fills in. Idempotent via the ``_done`` flag."""
    if getattr(_combined_log_bootstrap_once, '_done', False):
        return
    _combined_log_bootstrap_once._done = True
    import threading as _th_b
    _th_b.Thread(target=_combined_log_bootstrap_once_blocking,
                 daemon=True, name='combined-log-bootstrap').start()


def _combined_log_bootstrap_once_blocking() -> None:
    """Synchronous worker for the once-per-process bootstrap. Issues
    one HTTP probe per peer (parallel, capped 20) — a single 5–10s
    burst on the director at startup, never repeated."""
    try:
        cfg = pd.load_peers_config()
        targets = [(p.get('id'), p.get('url'))
                   for p in cfg.get('peers', [])
                   if p.get('id') and p.get('url')]
        if not targets:
            return
        from concurrent.futures import ThreadPoolExecutor
        merged: list[dict] = []

        def _probe(t):
            pid, url = t
            try:
                ps = pd.get_peer_status(url) or {}
            except Exception:
                return pid, []
            return pid, ps.get('recent_log') or []
        with ThreadPoolExecutor(
                max_workers=min(20, len(targets))) as pool:
            for pid, log_lines in pool.map(_probe, targets):
                for entry in log_lines:
                    e = dict(entry)
                    e['peer'] = pid
                    merged.append(e)
        n = _combined_log_persist(merged)
        log.info('combined_log bootstrap: seeded %d entries from %d peers',
                 n, len(targets))
    except Exception as _e:
        log.warning('combined_log bootstrap failed: %s', _e)


def _combined_log_compute():
    """Probe every reachable peer in parallel, merge their recent_log.
    Hot path: the dashboard polls this every 5s on every open browser.

    Probes ALL online peers (not just active/cache-running). Idle peers
    still carry the tail of their last KG’s recent_log in progress.json,
    and — more importantly — a peer that just hit auth/credential
    failures or got SIGTERMed will only show those entries while idle.
    The 2026-05-08 incident silently left half the fleet credential-less
    because we only listened to peers that managed to *start* a KG.

    All entries are tagged ``level='info'`` in the persistent ring — see
    ``_combined_log_persist`` — so they don’t feed the EMA.
    """
    from concurrent.futures import ThreadPoolExecutor
    import time as _time
    # Targets come straight from the peers config — NOT from
    # ``get_status()``. The ticker below calls this every 30 s in each
    # worker, which is exactly the status TTL, so it forced a full
    # director-status recompute per TTL forever (~3% of a core on an idle
    # primary during the run-complete hold). The status was only used as
    # an "online" filter against connect timeouts, obsolete since the
    # probe became push-only: ``get_pushed_status`` returns None for a
    # peer without a fresh push.
    cfg = pd.load_peers_config()
    targets = [(p.get('id'), p.get('url'))
               for p in cfg.get('peers', []) if p.get('id')]

    # IMPORTANT: read pushed status only — do NOT trigger synchronous
    # HTTP probes here. Every peer pushes its full progress.json (incl.
    # recent_log) to the director every 30s, so the in-memory push
    # cache already has fresh data for every online peer. Calling
    # ``pd.get_peer_status(url)`` would fall back to a per-peer HTTP
    # request when a push is stale; with N=60 peers and a 5s dashboard
    # poll that means up to ~12 outbound requests/s on the director
    # just for the live-log widget. Push-only keeps this O(memory).
    def _probe(t):
        pid, _url = t
        try:
            ent = pd.get_pushed_status(pid)
            if not ent:
                return pid, None
            ps = ent.get('status') or {}
        except Exception:
            return pid, None
        return pid, ps.get('recent_log') or []

    merged: list[dict] = []
    seen_ids: list[str] = []
    if targets:
        with ThreadPoolExecutor(
                max_workers=min(20, len(targets))) as pool:
            for pid, log_lines in pool.map(_probe, targets):
                if log_lines is None:   # no fresh push = offline
                    continue
                seen_ids.append(pid)
                for entry in log_lines:
                    e = dict(entry)
                    e['peer'] = pid
                    merged.append(e)
    merged.sort(key=lambda e: e.get('ts', ''), reverse=True)
    payload = {'log': merged[:300], 'peers': seen_ids,
               'cached_at': _time.time()}
    _COMBINED_LOG_CACHE['ts'] = payload['cached_at']
    _COMBINED_LOG_CACHE['data'] = payload
    # Persist to 24h ring (cheap: per-peer ts watermark dedup).
    try:
        _combined_log_persist(merged)
    except Exception as _e:
        log.debug('combined_log persist no-op: %s', _e)
    # First call after startup: also seed history from idle peers.
    try:
        _combined_log_bootstrap_once()
    except Exception:
        pass
    return payload


def _combined_log_ticker():
    """Keep the 24h merged-log ring fed even when no browser has
    ``process.html`` open.

    Until 2026-09-18 ``_combined_log_compute`` (the only writer of
    ``data/combined_log_24h.jsonl``) ran solely from the dashboard's
    ``/director/proxy/combined_log`` poll. Close the last browser tab and
    the ring — and with it ``/process.txt?q=…``, the per-day archive and
    the ``kg_log`` history fold — silently stopped (observed: ring frozen
    at 10:40, five hours of fleet ``v2up:`` / ``gpkg_full`` lines lost).

    Runs in every gunicorn worker (peer pushes land on either worker's
    in-memory ``_PEER_PUSH``; the persist step dedups cross-process via
    the file-tail watermark), but only while this VM is the director.
    Skips when the dashboard poll refreshed the cache recently.
    """
    import time as _time
    _time.sleep(60)
    while True:
        try:
            if _is_director_local():
                age = _time.time() - _COMBINED_LOG_CACHE.get('ts', 0)
                if age >= 25.0 and not _COMBINED_LOG_CACHE.get('refreshing'):
                    _combined_log_compute()
        except Exception as _e:
            log.debug('combined_log ticker: %s', _e)
        _time.sleep(30)


_start_bg(_combined_log_ticker, name='combined-log-ticker')


# === SECTION: srv memory sampler ===
def _own_cgroup_dir() -> Path:
    """cgroup-v2 directory of this process (works for system and --user units)."""
    try:
        rel = open('/proc/self/cgroup').read().strip().split(':', 2)[2]
        return Path('/sys/fs/cgroup' + rel)
    except Exception:
        return Path('/sys/fs/cgroup/system.slice/srv.service')


_SRV_MEM_CG = _own_cgroup_dir()
_SRV_MEM_WARN_RSS_MB = int(os.environ.get('SRV_MEM_WARN_RSS_MB', '1500'))


def _srv_mem_sample() -> dict:
    """Per-worker RSS + srv cgroup anon/file split (MB). Cheap (/proc + cgroupfs)."""
    out = {'pid': os.getpid()}
    try:
        out['rss_mb'] = int(open('/proc/self/status').read()
                            .split('VmRSS:')[1].split()[0]) // 1024
    except Exception:
        pass
    try:
        st = dict(l.split() for l in (_SRV_MEM_CG / 'memory.stat').read_text().splitlines())
        out['cg_anon_mb'] = int(st.get('anon', 0)) >> 20
        out['cg_file_mb'] = int(st.get('file', 0)) >> 20
        out['cg_cur_mb'] = int((_SRV_MEM_CG / 'memory.current').read_text()) >> 20
    except Exception:
        pass
    return out


def _srv_mem_ticker():
    """Log srv memory every 5 min; WARN (with thread names) above the RSS
    threshold. Oct 2026: srv hit MemoryHigh (3.8 G) twice in one day and
    reclaim-throttled into a wedge that also stalled srv_public on the
    same 8 GB box — nothing in the log said *what* grew. This is the
    evidence trail for the next time (grep ``srv_mem``)."""
    import time as _time
    _time.sleep(90)
    while True:
        try:
            s = _srv_mem_sample()
            msg = ('srv_mem: rss=%sMB cg_cur=%sMB anon=%sMB file=%sMB threads=%d'
                   % (s.get('rss_mb'), s.get('cg_cur_mb'), s.get('cg_anon_mb'),
                      s.get('cg_file_mb'), threading.active_count()))
            if (s.get('rss_mb') or 0) >= _SRV_MEM_WARN_RSS_MB:
                names = sorted({t.name.split('-')[0] for t in threading.enumerate()})
                log.warning('%s HIGH — threads: %s', msg, ','.join(names)[:400])
            else:
                log.info(msg)
        except Exception as _e:
            log.debug('srv_mem ticker: %s', _e)
        _time.sleep(300)


_start_bg(_srv_mem_ticker, name='srv-mem-ticker')


@app.route('/api/v1/director/log/history')
def director_log_history():
    """Query the persistent merged log (live 24h ring + per-day archive).

    Query params (all optional):
      ``hours`` int   shorthand for ``since = now - hours`` (default 24)
      ``since`` ISO-8601 (overrides ``hours``)
      ``until`` ISO-8601 (default: now)
      ``peer``  comma-separated peer ids (e.g. ``at3,at7``)
      ``kg``    KG code or substring match against ``msg``+``kg``
      ``level`` info | warning | error
      ``q``     free-text substring filter on ``msg``
      ``limit`` int, default 5000, hard cap 50000

    Returns ``{count, entries: [...]}`` ordered chronologically (oldest
    first), capped to the most recent ``limit`` matches in range. When
    ``since`` predates the live 24h ring, per-day gzipped archives in
    ``data/log_archive/`` are consulted transparently.
    """
    since = request.args.get('since', '')
    until = request.args.get('until', '')
    peer_filter = {p.strip() for p in (request.args.get('peer', '')
                                       ).split(',') if p.strip()}
    kg_filter = (request.args.get('kg', '') or '').strip()
    level_filter = (request.args.get('level', '') or '').strip().lower()
    qstr = (request.args.get('q', '') or '').lower()
    try:
        limit = max(1, min(50000, int(request.args.get('limit', '5000'))))
    except ValueError:
        limit = 5000
    try:
        hours = float(request.args.get('hours', '0') or '0')
    except ValueError:
        hours = 0.0
    if not since:
        h = hours if hours > 0 else 24.0
        since = (datetime.now(timezone.utc)
                 - timedelta(hours=h)).isoformat()

    def _match(e: dict) -> bool:
        ts = e.get('ts', '')
        if ts < since:
            return False
        if until and ts > until:
            return False
        if peer_filter and e.get('peer') not in peer_filter:
            return False
        if level_filter and (e.get('level', '').lower() != level_filter):
            return False
        if kg_filter:
            hay = str(e.get('kg', '')) + ' ' + str(e.get('msg', ''))
            if kg_filter not in hay:
                return False
        if qstr and qstr not in (e.get('msg', '').lower()):
            return False
        return True

    # Collect ALL matches in range, sort by ts, then return the last
    # ``limit`` — i.e. the MOST RECENT matches. The prior implementation
    # broke at limit while iterating the file from the start, which
    # truncated the tail of the day (the “log stops at 1pm” bug).
    matches: list[dict] = []

    # Decide whether we need to dip into archives.
    need_archive = False
    try:
        if _COMBINED_LOG_PATH.exists():
            with open(_COMBINED_LOG_PATH, 'r', encoding='utf-8') as fh:
                first = fh.readline()
            try:
                first_ts = json.loads(first).get('ts', '') if first else ''
            except Exception:
                first_ts = ''
            if first_ts and since < first_ts:
                need_archive = True
        else:
            need_archive = True
    except Exception:
        need_archive = True

    try:
        if need_archive:
            for line in _read_archive_range(since, until or '9999'):
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if _match(e):
                    matches.append(e)
        if _COMBINED_LOG_PATH.exists():
            with open(_COMBINED_LOG_PATH, 'r', encoding='utf-8') as fh:
                for line in fh:
                    try:
                        e = json.loads(line)
                    except Exception:
                        continue
                    if _match(e):
                        matches.append(e)
    except Exception as ex:
        return jsonify({'error': str(ex)}), 500
    matches.sort(key=lambda e: e.get('ts', ''))
    entries = matches[-limit:]
    return jsonify({'count': len(entries), 'entries': entries,
                    'truncated': len(matches) > len(entries)})


@app.route('/api/v1/director/proxy/combined_log')
def director_proxy_combined_log():
    """Return a merged ``recent_log`` from the active frontier peer plus
    all running cache-only peers, tagged with the source peer id. Used
    by process.html so the Live Log shows what every running peer is
    doing — not just the frontier.

    Performance: peers are probed in parallel and the result is cached
    for ``_COMBINED_LOG_TTL`` seconds (stale-while-refresh up to
    ``_COMBINED_LOG_STALE``). The dashboard polls this every 5s on
    every open browser, and the legacy serial implementation could
    block 15+s with ~20 cache-only peers — wedging gunicorn workers
    and locking out /process.html itself."""
    import time as _time
    import threading as _th
    now = _time.time()
    cached = _COMBINED_LOG_CACHE.get('data')
    age = now - _COMBINED_LOG_CACHE.get('ts', 0)
    if cached is not None and age < _COMBINED_LOG_TTL:
        return jsonify(cached)
    if cached is not None and age < _COMBINED_LOG_STALE and \
       not _COMBINED_LOG_CACHE.get('refreshing'):
        def _bg_refresh():
            try:
                _combined_log_compute()
            except Exception:
                pass
            finally:
                _COMBINED_LOG_CACHE['refreshing'] = False
        _COMBINED_LOG_CACHE['refreshing'] = True
        _th.Thread(target=_bg_refresh, daemon=True).start()
        return jsonify(cached)
    return jsonify(_combined_log_compute())


@app.route('/api/v1/director/restart_peer', methods=['POST'])
def director_restart_peer():
    """Force-restart the processor on a specific peer (stop + start).

    Body: {"peer_id": "at3"}  (or omit for active peer)

    Calls processing/stop (kills parent + children) then processing/start.
    """
    body = request.get_json(silent=True) or {}
    peer_id = body.get('peer_id')
    cfg = pd.load_peers_config()
    peer_url = None

    if peer_id:
        for p in cfg.get('peers', []):
            if p['id'] == peer_id:
                peer_url = p.get('url')
                break
        else:
            return jsonify({'error': f'Unknown peer: {peer_id}'}), 404
    else:
        # Default to active peer
        d = pd.get_director()
        active_id = d.state.get('active_peer')
        if not active_id:
            return jsonify({'error': 'No active peer'}), 404
        peer_id = active_id
        for p in cfg.get('peers', []):
            if p['id'] == active_id:
                peer_url = p.get('url')
                break

    # Stop (kills entire process group including stuck subprocesses)
    stop_result = pd.stop_peer_processor(peer_url)

    # Wait for processes to die
    time.sleep(3)

    # Start
    start_result = pd.start_peer_processor(peer_url)

    return jsonify({
        'peer_id': peer_id,
        'stop': stop_result,
        'start': start_result,
    })


# === SECTION: Zenodo upload mutex ===
#
# Serialise Zenodo write operations across peers — the API token is
# shared, and concurrent PUTs to the same draft deposition fail.  All
# peers acquire a lease before uploading and renew it via heartbeat.
# Stale leases (no heartbeat for >120s) are auto-released.

_ZENODO_LOCK = {
    'holder': None,        # peer id (str) or None
    'token': None,         # uuid string returned to the holder
    'acquired_at': 0.0,    # epoch s
    'last_heartbeat': 0.0, # epoch s
    'purpose': None,       # 'kg_upload' | 'cache_flush' | ...
    'kg': None,            # optional KG code for diagnostics
}
_ZENODO_LOCK_LOCK = threading.Lock()
_ZENODO_LOCK_TTL = 120.0  # seconds without heartbeat → stale
# Persistence: surviving an srv restart matters because peers heartbeat
# every 30s and a fresh in-memory dict would 410 every active lease,
# aborting in-flight uploads. We dump on every mutation and restore at
# import time. Only the most recent (still-fresh) lease is restored.
_ZENODO_LOCK_FILE = Path('data/austria_processor/zenodo_lock_state.json')


def _zenodo_lock_persist() -> None:
    try:
        _ZENODO_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _ZENODO_LOCK_FILE.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(_ZENODO_LOCK))
        tmp.replace(_ZENODO_LOCK_FILE)
    except Exception as e:
        log.warning('Zenodo lock persist failed: %s', e)


def _zenodo_lock_restore() -> None:
    try:
        if not _ZENODO_LOCK_FILE.exists():
            return
        d = json.loads(_ZENODO_LOCK_FILE.read_text())
        # Skip stale leases on restore.
        last_hb = float(d.get('last_heartbeat') or 0.0)
        if last_hb and (time.time() - last_hb) <= _ZENODO_LOCK_TTL:
            _ZENODO_LOCK.update(d)
            log.info('Zenodo lock restored: holder=%s purpose=%s idle=%.1fs',
                     d.get('holder'), d.get('purpose'),
                     time.time() - last_hb)
    except Exception as e:
        log.warning('Zenodo lock restore failed: %s', e)


_zenodo_lock_restore()


def _zenodo_lock_is_stale(now: float) -> bool:
    if _ZENODO_LOCK['holder'] is None:
        return False
    return (now - _ZENODO_LOCK['last_heartbeat']) > _ZENODO_LOCK_TTL


# === SECTION: Zenodo lock broker proxy ===
#
# When the standalone broker on :8001 is up, gunicorn's lock routes
# transparently proxy to it. Peers can keep their existing
# ZENODO_LOCK_URL pointing at :8000 (the public exe.dev proxy) and
# still benefit from the broker's slow-path isolation — their lock
# traffic still goes via gunicorn, but gunicorn just forwards it,
# which is much cheaper than holding the lock state itself.
# Falls back to in-process state when the broker is unreachable.

_BROKER_BASE = f'http://127.0.0.1:{_config.APP_PORT + 1}'   # zenodo_lock_broker.py (optional)
_BROKER_HEALTHY_AT = 0.0
_BROKER_HEALTHY_TTL = 30.0   # re-probe at most every 30s
_BROKER_HEALTHY = False
_BROKER_LOCK = threading.Lock()


def _broker_alive() -> bool:
    """Cached liveness probe for the standalone broker."""
    global _BROKER_HEALTHY, _BROKER_HEALTHY_AT
    now = time.time()
    with _BROKER_LOCK:
        if (now - _BROKER_HEALTHY_AT) < _BROKER_HEALTHY_TTL:
            return _BROKER_HEALTHY
    try:
        import requests as _req
        r = _req.get(_BROKER_BASE + '/api/v1/zenodo/lock', timeout=0.5)
        ok = r.status_code == 200
    except Exception:
        ok = False
    with _BROKER_LOCK:
        _BROKER_HEALTHY = ok
        _BROKER_HEALTHY_AT = time.time()
    return ok


def _broker_proxy(method: str, path_suffix: str = '') -> tuple | None:
    """Forward the current request to the broker. Returns Flask response
    tuple ``(body, status)`` or None when the broker is unreachable
    (caller should fall back to local state).
    """
    if not _broker_alive():
        return None
    try:
        import requests as _req
        url = _BROKER_BASE + '/api/v1/zenodo/lock' + path_suffix
        hdrs = {}
        body = request.get_data() or None
        if body is not None:
            hdrs['Content-Type'] = request.headers.get(
                'Content-Type', 'application/json')
        r = _req.request(method, url, data=body, headers=hdrs, timeout=3.0)
        # Mirror broker's status + JSON body.
        try:
            return jsonify(r.json()), r.status_code
        except Exception:
            return r.text, r.status_code
    except Exception as e:
        log.debug('Zenodo lock broker proxy failed: %s', e)
        with _BROKER_LOCK:
            global _BROKER_HEALTHY, _BROKER_HEALTHY_AT
            _BROKER_HEALTHY = False
            _BROKER_HEALTHY_AT = time.time()
        return None


@app.route('/api/v1/zenodo/lock', methods=['POST'])
def zenodo_lock_acquire():
    """Acquire the global Zenodo upload lease.

    Body: {peer: <id>, purpose: 'kg_upload'|'cache_flush'|..., kg?: <code>}
    Returns 200 + {token, ttl_s} on success, 423 + {holder, age_s} on conflict.
    The caller must POST /api/v1/zenodo/lock/heartbeat at least every TTL/2 s.
    """
    proxied = _broker_proxy('POST')
    if proxied is not None:
        return proxied
    import uuid as _uuid
    body = request.get_json(silent=True) or {}
    peer = str(body.get('peer') or 'anon')
    purpose = str(body.get('purpose') or 'unknown')
    kg = body.get('kg')
    now = time.time()
    with _ZENODO_LOCK_LOCK:
        if _ZENODO_LOCK['holder'] is not None and not _zenodo_lock_is_stale(now):
            # Same peer asking again — reuse the lease (idempotent acquire)
            if _ZENODO_LOCK['holder'] == peer:
                _ZENODO_LOCK['last_heartbeat'] = now
                return jsonify({
                    'token': _ZENODO_LOCK['token'],
                    'ttl_s': _ZENODO_LOCK_TTL,
                    'reacquired': True,
                })
            return jsonify({
                'error': 'locked',
                'holder': _ZENODO_LOCK['holder'],
                'purpose': _ZENODO_LOCK['purpose'],
                'kg': _ZENODO_LOCK['kg'],
                'age_s': round(now - _ZENODO_LOCK['acquired_at'], 1),
                'idle_s': round(now - _ZENODO_LOCK['last_heartbeat'], 1),
            }), 423
        # Free or stale — grant the lease
        if _ZENODO_LOCK['holder'] is not None:
            log.warning('Zenodo lock: stale holder=%s reclaimed by %s',
                        _ZENODO_LOCK['holder'], peer)
        token = _uuid.uuid4().hex
        _ZENODO_LOCK.update({
            'holder': peer, 'token': token,
            'acquired_at': now, 'last_heartbeat': now,
            'purpose': purpose, 'kg': kg,
        })
        _zenodo_lock_persist()
    # Durable audit trail for EVERY Zenodo upload. This is the one
    # chokepoint every product upload funnels through, so emitting a
    # director_event here guarantees a permanent log record even when
    # the uploading peer relays no per-tile/step lines to the director
    # (the gap that left KG 45005 with zero log trace despite a clean
    # June-4 upload). Cheap: one line per KG-upload lease, not per tile.
    try:
        if purpose == 'kg_upload':
            director_event(
                f'zenodo lock: {peer} acquired for KG {kg or "?"} (upload start)',
                peer=peer, kg=str(kg or ''))
    except Exception:
        pass
    return jsonify({'token': token, 'ttl_s': _ZENODO_LOCK_TTL})


@app.route('/api/v1/zenodo/lock/heartbeat', methods=['POST'])
def zenodo_lock_heartbeat():
    """Renew an active lease.  Body: {token: <uuid>}."""
    proxied = _broker_proxy('POST', '/heartbeat')
    if proxied is not None:
        return proxied
    body = request.get_json(silent=True) or {}
    token = body.get('token')
    now = time.time()
    with _ZENODO_LOCK_LOCK:
        if _ZENODO_LOCK['holder'] is None or _ZENODO_LOCK['token'] != token:
            return jsonify({'error': 'no_lease'}), 410
        _ZENODO_LOCK['last_heartbeat'] = now
        _zenodo_lock_persist()
        return jsonify({'ok': True, 'ttl_s': _ZENODO_LOCK_TTL,
                        'age_s': round(now - _ZENODO_LOCK['acquired_at'], 1)})


@app.route('/api/v1/zenodo/lock', methods=['DELETE'])
def zenodo_lock_release():
    """Release the lease.  Body: {token: <uuid>}."""
    proxied = _broker_proxy('DELETE')
    if proxied is not None:
        return proxied
    body = request.get_json(silent=True) or {}
    token = body.get('token')
    with _ZENODO_LOCK_LOCK:
        if _ZENODO_LOCK['holder'] is None or _ZENODO_LOCK['token'] != token:
            return jsonify({'error': 'no_lease'}), 410
        held = time.time() - _ZENODO_LOCK['acquired_at']
        _rel_peer = _ZENODO_LOCK['holder']
        _rel_purpose = _ZENODO_LOCK['purpose']
        _rel_kg = _ZENODO_LOCK['kg']
        log.info('Zenodo lock: released by %s (purpose=%s, held %.1fs)',
                 _rel_peer, _rel_purpose, held)
        _ZENODO_LOCK.update({
            'holder': None, 'token': None,
            'acquired_at': 0.0, 'last_heartbeat': 0.0,
            'purpose': None, 'kg': None,
        })
        _zenodo_lock_persist()
    # Durable completion record (mirror of the acquire event).
    try:
        if _rel_purpose == 'kg_upload':
            director_event(
                f'zenodo lock: {_rel_peer} released KG {_rel_kg or "?"} '
                f'(upload done, held {held:.0f}s)',
                peer=_rel_peer or '', kg=str(_rel_kg or ''))
    except Exception:
        pass
    return jsonify({'ok': True})


@app.route('/api/v1/zenodo/lock', methods=['GET'])
def zenodo_lock_status():
    """Inspect current lease (no auth)."""
    proxied = _broker_proxy('GET')
    if proxied is not None:
        return proxied
    now = time.time()
    with _ZENODO_LOCK_LOCK:
        if _ZENODO_LOCK['holder'] is None:
            return jsonify({'free': True})
        return jsonify({
            'free': False,
            'holder': _ZENODO_LOCK['holder'],
            'purpose': _ZENODO_LOCK['purpose'],
            'kg': _ZENODO_LOCK['kg'],
            'age_s': round(now - _ZENODO_LOCK['acquired_at'], 1),
            'idle_s': round(now - _ZENODO_LOCK['last_heartbeat'], 1),
            'stale': _zenodo_lock_is_stale(now),
            'ttl_s': _ZENODO_LOCK_TTL,
        })


@app.route('/api/v1/admin/drop_tombstones', methods=['POST'])
def admin_drop_tombstones():
    """Hard-delete manifest tombstone keys (in-memory + disk).

    Recovery tool for an over-broad force-requeue. ``POST
    /processing/queue {skip_processed:false}`` on a *split parent* deletes
    the manifest entry AND stamps a tombstone for **every** product of
    **every** block — e.g. re-queueing Soelden/80110 to recover two
    out-of-coverage blocks tombstoned all 117 products of its 38 finished
    blocks (~40 GB of completed work). The Zenodo deposits are untouched,
    but the local pointers are gone and the tombstones actively block
    re-import from peers (``_sync_peer_data`` skips any entry whose
    ``uploaded_at`` predates a live tombstone).

    Editing ``manifest_tombstones.json`` by hand is not enough: the keys
    live in the ``_MANIFEST_TOMBSTONES`` dict of each gunicorn worker and
    ``_persist_tombstones_merged`` unions disk back in (newest-wins), so a
    file edit is resurrected on the next persist. This route goes through
    ``_drop_tombstone_keys`` which removes from both under the lock.

    Body: ``{"keys": [...]}`` for exact keys, or ``{"prefix": "80110"}``
    to drop every tombstone for a KG family. ``keep`` (list, default
    ``[]``) exempts keys from a prefix sweep — use it to preserve the
    ``<code>_requeue`` marker that legitimately keeps a parent in the
    priority queue while dropping only the product tombstones.

    Read-only w.r.t. Zenodo and the tile caches; touches nothing but
    tombstone state.

    Auth: global ``_enforce_operator_gate`` hook (``/api/v1/admin/*``).
    """
    body = (request.json or {}) if request.is_json else {}
    keys = list(body.get('keys') or [])
    prefix = (body.get('prefix') or request.args.get('prefix') or '').strip()
    keep = set(body.get('keep') or [])
    if prefix:
        _reload_tombstones_from_disk()
        keys += [k for k in list(_MANIFEST_TOMBSTONES)
                 if k.startswith(prefix) and k not in keep]
    keys = [k for k in dict.fromkeys(keys) if k not in keep]
    if not keys:
        return jsonify({'error': 'keys or prefix required',
                        'matched': 0}), 400
    removed = _drop_tombstone_keys(keys)
    log.info('admin_drop_tombstones: removed %d/%d (prefix=%r keep=%s)',
             removed, len(keys), prefix, sorted(keep))
    return jsonify({'status': 'ok', 'requested': len(keys),
                    'removed': removed, 'kept': sorted(keep),
                    'remaining': len(_MANIFEST_TOMBSTONES)})


@app.route('/api/v1/admin/unfail_kgs', methods=['POST'])
def admin_unfail_kgs():
    """Clear the permanent-failure verdict on specific KG/block codes.

    ``failed_kgs.json`` is a terminal verdict and ``retried_kgs.json``
    records that a code already burned its one automatic fresh attempt,
    so a code present in both is skipped forever. That is correct for
    genuinely-unprocessable data, but a code can also land there because
    of a *classification* bug we later fixed — e.g. Soelden's
    ``80110-southeast-{3,6}``, which are 100% NoData in BEV (South
    Tyrol) and were treated as failures instead of legitimately-empty
    out-of-coverage blocks. Because the coverage oracle needs a ``_json``
    for every rectangle, those two verdicts made the whole parent KG
    undrainable.

    Clearing both files lets the fixed code path run once more. Purely a
    state edit: no cache reads/writes, no upstream traffic, and tile
    checkpoints are deliberately left intact so a retry resumes cheaply.

    POST ``{"kgs": ["code", ...]}`` (or ``?kg=<code>``).

    NOTE ordering: ``app._sync_peer_data`` unions peers' ``failed``
    lists into the primary's registry, so when clearing fleet-wide you
    must clear every *peer* before the primary, else the verdict is
    re-imported on the next 5-min sync tick.

    Auth: covered by the global ``_enforce_operator_gate`` before_request
    hook (``/api/v1/admin/*`` is a protected path; loopback exempt).
    """
    codes = []
    if request.is_json:
        codes = (request.json or {}).get('kgs') or []
    one = request.args.get('kg')
    if one:
        codes.append(one)
    codes = [str(c).strip() for c in codes if str(c).strip()]
    if not codes:
        return jsonify({'error': 'kgs (list) or kg param required'}), 400

    data_dir = Path('data/austria_processor')
    cleared = {}
    for name in ('failed_kgs.json', 'retried_kgs.json'):
        p = data_dir / name
        if not p.exists():
            continue
        try:
            cur = set(json.loads(p.read_text() or '[]'))
        except Exception:
            continue
        hit = cur & set(codes)
        if hit:
            p.write_text(json.dumps(sorted(cur - hit), indent=2))
            cleared[name] = sorted(hit)
            log.info('admin_unfail_kgs: cleared %s from %s',
                     sorted(hit), name)
    return jsonify({'status': 'ok', 'requested': codes,
                    'cleared': cleared})


_NE_TOOLING_THREAD = None


def _ne_tooling_install_async():
    """Single-flight background ``ne_h3.ensure_bevdirect_tooling()`` (pip +
    primary-served binary or ``go install``; minutes)."""
    global _NE_TOOLING_THREAD
    if _NE_TOOLING_THREAD is not None and _NE_TOOLING_THREAD.is_alive():
        return False
    import threading as _th

    def _run():
        try:
            import ne_h3 as _neh
            st = _neh.ensure_bevdirect_tooling(install=True)
            app.logger.info('ne_tooling: install finished -> %s', st)
        except Exception as e:
            app.logger.warning('ne_tooling: install failed: %s', e)
    _NE_TOOLING_THREAD = _th.Thread(target=_run, name='ne_tooling', daemon=True)
    _NE_TOOLING_THREAD.start()
    return True


@app.route('/api/v1/admin/ne_tooling', methods=['GET', 'POST'])
def admin_ne_tooling():
    """v2.4 bevdirect tooling on this peer.  GET = capability probe
    (``ne_h3.bevdirect_ready()``; ``?server=1`` also pings bevdirect-serve).
    POST = install in the background (pinned ``ne_cells`` via pip + the
    bevdirect-serve binary: primary's ``/api/v1/admin/bevdirect_binary``
    first, ``go install …/vtcseamless/cmd/bevdirect-serve@<tag>`` fallback).
    Does NOT switch ``ne_source`` — that stays a director config knob.
    Auth: global ``_enforce_operator_gate`` (``/api/v1/admin/`` prefix)."""
    import ne_h3 as _neh
    out = {'started': False}
    if request.method == 'POST':
        out['started'] = _ne_tooling_install_async()
    out['installing'] = bool(_NE_TOOLING_THREAD is not None and _NE_TOOLING_THREAD.is_alive())
    out.update(_neh.bevdirect_ready(probe_server=request.args.get('server') == '1'))
    out['ne_source'] = _neh.ne_source()
    out['last_install'] = _neh.tooling_last()
    out['python'] = __import__('sys').executable
    return jsonify(out)



# === SECTION: sliver sweep (sliver_sweep.py, docs/sliver-sweep.md) ===

_REBOOT_SLOTS_FILE = Path('data/austria_processor/host_reboot_slots.json')


@app.route('/api/v1/director/reboot_slot', methods=['POST', 'GET'])
def director_reboot_slot():
    """Peer → director: lease one of the fleet-wide host-reboot slots
    (``app._host_reboot_thread``).  Auth: global ``_enforce_operator_gate``
    (``/api/v1/director/`` prefix — loopback or ``X-Operator-Token``, the
    same header every peer→director call carries).  The lease key is the
    peer's ``peer_id`` (``config.self_id()``) as in ``peer_status``.  At most
    ``host_reboot_max_parallel`` (knob, default 2) leases of
    ``host_reboot_lease_s`` (default 1200 s) are live at once, so peers
    reboot a couple at a time.  ``data/host_reboot_off`` on the director
    refuses every slot (fleet-wide pause).  GET = current leases."""
    import fcntl as _fc
    if not _is_director_local():
        return jsonify({'error': 'not director'}), 404
    now = time.time()
    lease_s = float(pd.knob(None, 'host_reboot_lease_s', 1200) or 1200)
    maxp = int(pd.knob(None, 'host_reboot_max_parallel', 2) or 0)
    _REBOOT_SLOTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(str(_REBOOT_SLOTS_FILE) + '.lock', 'w') as lf:
        _fc.flock(lf, _fc.LOCK_EX)   # single-flight across gunicorn workers
        try:
            st = json.loads(_REBOOT_SLOTS_FILE.read_text())
        except Exception:
            st = {}
        leases = {k: v for k, v in (st.get('leases') or {}).items()
                  if now - float(v.get('at') or 0) < lease_s}
        hist = (st.get('history') or [])[-200:]
        if request.method == 'GET':
            return jsonify({'leases': leases, 'max_parallel': maxp, 'lease_s': lease_s,
                            'history': hist[-50:]})
        body = request.get_json(silent=True) or {}
        pid = str(body.get('peer_id') or '')[:40]
        if not pid:
            return jsonify({'error': 'peer_id required'}), 400
        if pid == 'primary' or pid == _config.self_id():
            return jsonify({'granted': False, 'error': 'the director never reboots via slot'}), 403
        owner = pid
        if owner in leases:
            return jsonify({'granted': True, 'renewed': True, 'active': len(leases), 'max': maxp})
        if Path('data/host_reboot_off').exists() or maxp <= 0:
            return jsonify({'granted': False, 'reason': 'paused', 'active': len(leases), 'max': maxp})
        if len(leases) >= maxp:
            return jsonify({'granted': False, 'reason': 'busy', 'active': len(leases), 'max': maxp,
                            'holders': sorted(v.get('peer') for v in leases.values())})
        leases[owner] = {'at': now, 'peer': pid, 'reason': str(body.get('reason') or '')[:60]}
        hist.append({'at': now, 'peer': pid})
        tmp = _REBOOT_SLOTS_FILE.with_suffix('.tmp')
        tmp.write_text(json.dumps({'leases': leases, 'history': hist}))
        tmp.replace(_REBOOT_SLOTS_FILE)
    try:
        director_event(f'host-reboot {pid}: slot granted ({len(leases)}/{maxp}), '
                       f'processor drained — rebooting', peer=pid)
    except Exception:
        pass
    return jsonify({'granted': True, 'active': len(leases), 'max': maxp})


@app.route('/api/v1/director/sweep/result', methods=['POST'])
def director_sweep_result():
    """Peer → primary: outcome of one sweep unit.  Query: ``unit``,
    ``parent``, ``peer``, ``attempt``, ``status`` (ok|nodata|failed),
    ``cells``, ``error``, ``seconds``; body = the unit's ``.h3b`` (status
    ok).  Counted on inbound channel ``sweep``."""
    import sliver_sweep as _sls
    import inbound_budget
    a = request.args
    unit = str(a.get('unit') or '')
    parent = str(a.get('parent') or (unit.split('-')[0] if unit else ''))
    if not unit or not parent:
        return jsonify({'error': 'unit/parent required'}), 400
    body = request.get_data() or b''
    if len(body) > 64 * 1024 * 1024:
        return jsonify({'error': 'body > 64 MB'}), 413
    inbound_budget.add('sweep', len(body))
    try:
        cells = int(a.get('cells') or 0) or None
    except Exception:
        cells = None
    try:
        secs = float(a.get('seconds') or 0) or None
    except Exception:
        secs = None
    r = _sls.accept_result(unit, parent, str(a.get('peer') or ''), int(a.get('attempt') or 0),
                           str(a.get('status') or 'failed'), body if body else None,
                           cells_observed=cells, error=a.get('error') or None, seconds=secs,
                           products=a.get('products') or None)
    if r.get('ok'):
        _prd = str(a.get('products') or '')
        director_event(f"sweep: {unit} {r.get('status')} cells={cells or 0} ({len(body) // 1024} KB)"
                       + (f" products={_prd[:100]}" if _prd and _prd != 'ok' else '')
                       + (f" — {a.get('error')}" if r.get('status') == 'failed' else '')
                       + (f" → parent {r.get('parent_state')}" if r.get('parent_state') in ('received', 'pending') else ''),
                       peer=str(a.get('peer') or ''), kg=parent,
                       level='warning' if r.get('status') == 'failed' else 'info')
        return jsonify(r)
    return jsonify(r), 404


@app.route('/api/v1/director/sweep', methods=['GET', 'POST'])
def director_sweep():
    """GET → ``sliver_sweep.status()`` (+ ``?kg=`` plan of one parent).
    POST ``{"refresh":true}`` re-pulls the bbox_changes list; ``{"reset":
    [codes]}`` puts parents back to ``wait``; ``{"scan": N}`` scans now;
    ``{"rerun": [codes] | true}`` re-dispatches ok units lacking add-on
    products (``sliver_sweep.rerun_missing_products``)."""
    import sliver_sweep as _sls
    if request.method == 'POST':
        body = request.get_json(silent=True) or {}
        out = {}
        if body.get('refresh'):
            out['refresh'] = _sls.refresh(force=True)
        if body.get('reset'):
            with _sls._Locked() as st:
                for c in body['reset']:
                    k = st['kgs'].get(str(c))
                    if k:
                        k.update(state='wait', attempts=0, units=[]); k.pop('error', None)
                        out.setdefault('reset', []).append(str(c))
        if body.get('scan'):
            out['scan'] = _sls.scan(max_n=int(body['scan']))
        if body.get('rerun') is not None:
            # ok units without add-on products → pending again (list of codes, or true = all)
            _codes = None if body['rerun'] is True else [str(c) for c in body['rerun']]
            out['rerun'] = _sls.rerun_missing_products(_codes)
        return jsonify(out)
    out = _sls.status()
    if request.args.get('kg'):
        out['plan'] = _sls.load_state()['kgs'].get(str(request.args['kg']))
    return jsonify(out)


@app.route('/api/v1/processing/sweep_spec', methods=['GET', 'PUT'])
def processing_sweep_spec():
    """Director → peer: replace this peer's sliver-sweep units
    (``{"specs": {parent: spec}}``, see ``sliver_sweep.spec_for``).  The
    processor turns whitelisted parents with a spec into bbox units."""
    import sliver_sweep as _sls
    if request.method == 'GET':
        return jsonify({'specs': _sls.peer_specs()})
    body = request.get_json(force=True, silent=True) or {}
    n = _sls.peer_store_spec(body.get('specs') or {})
    return jsonify({'ok': True, 'parents': n})


@app.route('/api/v1/admin/vct_pilot', methods=['GET', 'POST'])
def admin_vct_pilot():
    """VTC pilot switch + telemetry on this peer (docs/vct-pilot.md).
    GET → ``vct_pilot.summary()`` (+ ``?rows=N`` last rows).  POST
    ``{"on": true|false}`` flips the sidecar live — the processor reads it at
    every KG's NE step, so no restart.  ``on`` is refused while the bevdirect
    tooling is missing (installer kicked in the background).  Director uses
    this to put a running frontier into / out of the pilot without touching
    its KG.  Auth: ``/api/v1/admin/`` prefix token gate."""
    import vct_pilot as _vct
    import ne_h3 as _neh
    out: dict = {}
    if request.method == 'POST':
        body = request.get_json(silent=True) or {}
        # ``ne_source`` (bevdirect) = per-peer bev mode, live: the sidecar
        # is read at every KG's NE step.  bevdirect implies the pilot (the
        # declared build IS the pilot run).
        _src = str(body.get('ne_source') or '').strip().lower()
        if _src and _src != 'bevdirect':
            return jsonify({'error': 'ne_source must be bevdirect'}), 400
        want = str(body.get('on', '')).strip().lower() in ('1', 'true', 'yes', 'on') or _src == 'bevdirect'
        if want or _src == 'bevdirect':
            _bd = _neh.bevdirect_ready(probe_server=False)
            if not (_bd.get('binary') and _bd.get('package')):
                out['started_install'] = _ne_tooling_install_async()
                out['refused'] = 'tooling not ready'
                want = False
                _src = ''
        if 'on' in body or _src == 'bevdirect':
            out['changed'] = False
            if want != _vct.enabled():
                out['note'] = 'switch is SRTM_BEV_VECTOR_CONTEXT in the environment; restart to change'
        if _src:
            _p = Path('data/austria_processor/ne_source')
            _cur = _neh.ne_source()
            if _cur != _src:
                _p.parent.mkdir(parents=True, exist_ok=True)
                _p.write_text(_src)
                out['ne_source_changed'] = True
                app.logger.info('ne_source %s -> %s via admin/vct_pilot (live sidecar)', _cur, _src)
    out.update(_vct.summary())
    try:
        n = int(request.args.get('rows') or 0)
        if n > 0:
            out['rows'] = _vct.rows()[-min(n, 200):]
    except Exception:
        pass
    return jsonify(out)


@app.route('/api/v1/admin/bevdirect_binary', methods=['GET'])
def admin_bevdirect_binary():
    """Serve this host's ``data/bin/bevdirect-serve`` so peers without Go
    can pull it (``ne_h3.ensure_bevdirect_tooling`` step 1).  Token-gated;
    ``X-Bevdirect-Tag`` carries the pinned tag for a sanity check."""
    import ne_h3 as _neh
    if not _neh.BEVDIRECT_BIN.exists():
        return jsonify({'error': 'binary not built on this host',
                        'hint': 'POST /api/v1/admin/ne_tooling'}), 404
    resp = send_file(str(_neh.BEVDIRECT_BIN), mimetype='application/octet-stream',
                     as_attachment=True, download_name='bevdirect-serve')
    resp.headers['X-Bevdirect-Tag'] = _neh.BEVDIRECT_TAG
    return resp


@app.route('/api/v1/admin/clear_tile_checkpoints', methods=['POST'])
def admin_clear_tile_checkpoints():
    """Delete ``data/austria_processor/tile_checkpoints/<kg>`` for one KG.

    Needed when a KG ran far enough to persist tile-level pickles but
    its copernicus_accum is tainted (e.g. peer had empty cred store and
    silently cached 401-driven empty features). Without this, a retry
    would resume from the broken pickle and bake bad data into the
    final JSON.

    POST body or query: ``kg=<code>``. 404 if no dir exists.
    """
    kg = (request.args.get('kg') or '').strip()
    if not kg and request.is_json:
        kg = ((request.get_json(silent=True) or {}).get('kg') or '').strip()
    if not kg:
        return jsonify({'error': 'kg parameter required'}), 400
    # Defend against traversal — kg codes are alnum + dash.
    import re as _re
    if not _re.match(r'^[0-9A-Za-z_-]+$', kg):
        return jsonify({'error': 'invalid kg code'}), 400
    ckpt_dir = Path('data/austria_processor/tile_checkpoints') / kg
    if not ckpt_dir.exists():
        return jsonify({'kg': kg, 'cleared': False, 'reason': 'no checkpoint dir'}), 404
    import shutil as _sh
    try:
        n_files = sum(1 for _ in ckpt_dir.rglob('*') if _.is_file())
        _sh.rmtree(ckpt_dir, ignore_errors=False)
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    return jsonify({'kg': kg, 'cleared': True, 'files_removed': n_files})


@app.route('/api/v1/admin/v2_strikes', methods=['GET'])
def admin_v2_strikes_get():
    """This peer's ``v2_upgrade_failed.json`` — {code: {n, defer, reason, ts}}.
    The director's fleet union only carries counts; use this to read the
    *reason* behind a struck code before deciding to clear / re-queue."""
    vf = Path('data/austria_processor/v2_upgrade_failed.json')
    try:
        d = json.loads(vf.read_text()) if vf.exists() else {}
    except Exception as e:
        return jsonify({'error': f'unreadable: {e}'}), 500
    return jsonify(d if isinstance(d, dict) else {})


@app.route('/api/v1/admin/v2_strikes/clear', methods=['POST'])
def admin_v2_strikes_clear():
    """Drop v2-upgrade strikes from this peer's ``v2_upgrade_failed.json``.

    Body (JSON): ``{"codes": [...]}`` clears those codes outright;
    ``{"checks": ["segment_type_no_holes", ...]}`` clears every entry whose
    recorded *fatal* verify failures are all within that set (the reason
    string is ``v2verify: <code> FAIL n/m checks | a: ..; b: .. | warn: ..``).
    Use after a verify-gate fix so struck codes are re-dispatched; the
    director's fleet union drops the peer's stale entries on the next
    full status push. Returns the codes removed.
    """
    body = request.get_json(silent=True) or {}
    codes = {str(c) for c in (body.get('codes') or [])}
    checks = {str(c) for c in (body.get('checks') or [])}
    if not codes and not checks:
        return jsonify({'error': 'codes or checks required'}), 400
    vf = Path('data/austria_processor/v2_upgrade_failed.json')
    if not vf.exists():
        return jsonify({'removed': [], 'remaining': 0})
    try:
        d = json.loads(vf.read_text())
        if not isinstance(d, dict):
            d = {}
    except Exception as e:
        return jsonify({'error': f'unreadable: {e}'}), 500
    import re as _re
    removed = []
    for code, e in list(d.items()):
        if code in codes:
            removed.append(code); d.pop(code); continue
        if not checks:
            continue
        reason = str((e or {}).get('reason') or '')
        # Fatal section = between "FAIL n/m checks | " and " | warn:" /
        # " | hint:".  Check names are the tokens followed by ": " at the
        # start of the section or after "; " / "| " — a plain split on ";"
        # broke on details like "(≥300 m²; raw 82.8/87.9) | lost=…".
        m = _re.search(r' FAIL \d+/\d+ checks \| (.*?)(?: \| (?:warn|hint):|$)', reason)
        if not m:
            continue
        fatal = _re.findall(r'(?:^|\| |; )([a-z][a-z0-9_.]*): ', m.group(1))
        if fatal and all(f in checks for f in fatal):
            removed.append(code); d.pop(code)
    if removed:
        try:
            tmp = vf.with_suffix('.tmp')
            tmp.write_text(json.dumps(d, indent=1))
            tmp.replace(vf)
        except Exception as e:
            return jsonify({'error': str(e)}), 500
    return jsonify({'removed': sorted(removed), 'remaining': len(d)})


@app.route('/api/v1/admin/flush_tiles', methods=['POST'])
def admin_flush_tiles():
    """Force-upload local Copernicus + Hansen tiles to Zenodo.

    Idempotent. Skips on cache-only peers (COPERNICUS_FORBIDDEN=1).
    Returns immediately; the actual upload runs in the background so
    the request doesn't tie up the gunicorn worker for minutes.
    """
    import threading as _th
    def _do():
        try:
            from austria_processor import flush_tile_cache_to_zenodo
            flush_tile_cache_to_zenodo(force=True)
        except Exception as _e:
            log.warning('flush_tiles background: %s', _e)
    _th.Thread(target=_do, daemon=True).start()
    return jsonify({'status': 'started'})


@app.route('/api/v1/admin/restart_processor', methods=['POST'])
def admin_restart_processor():
    """Restart the austria_processor via systemd (called by director as fallback)."""
    try:
        import subprocess as sp
        sp.run(['sudo', 'systemctl', 'restart', 'austria_processor'],
               capture_output=True, text=True, timeout=15)
        time.sleep(2)
        status = sp.run(['systemctl', 'is-active', 'austria_processor'],
                        capture_output=True, text=True, timeout=5)
        return jsonify({
            'status': 'restarted',
            'service_state': status.stdout.strip(),
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/v1/admin/backfill_jsons_from_manifest', methods=['POST'])
def admin_backfill_jsons_from_manifest():
    """Download any KG JSON listed in the local Zenodo manifest that is
    missing from `data/austria_processor/json/` and not tombstoned.

    Useful when the primary's local JSON dir was lost / never populated
    for KGs that completed on peers — the manifest already records the
    Zenodo deposit, so we can backfill from there directly without
    waiting for peer-sync.

    Body JSON (optional):
      * limit         : cap the number of downloads this call (default 200)
      * codes         : explicit list of KG codes (parent or block) to fetch
      * dry_run       : don't download, just return the list
    """
    import requests as _req
    import zenodo_client as _zc
    body = request.get_json(silent=True) or {}
    limit = int(body.get('limit') or 200)
    explicit = set(body.get('codes') or [])
    dry_run = bool(body.get('dry_run'))

    json_dir = Path('data/austria_processor/json')
    json_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = Path('data/austria_processor/zenodo_manifest.json')
    if not manifest_path.exists():
        return jsonify({'error': 'manifest missing'}), 404
    try:
        md = json.loads(manifest_path.read_text())
        manifest = md.get('entries', md)
    except Exception as e:
        return jsonify({'error': f'manifest parse: {e}'}), 500

    local = {p.stem for p in json_dir.glob('*.json')}
    candidates = []   # (code, entry)
    for key, entry in manifest.items():
        if not key.endswith('_json'):
            continue
        if not isinstance(entry, dict):
            continue
        if 'error' in (entry.get('status') or ''):
            continue
        code = key[:-5]
        if explicit and code not in explicit:
            continue
        if code in local:
            continue
        if _MANIFEST_TOMBSTONES.get(key):
            continue
        candidates.append((code, entry))
    candidates.sort(key=lambda x: x[1].get('uploaded_at', ''), reverse=True)

    if dry_run:
        return jsonify({
            'missing': [c for c, _ in candidates],
            'count': len(candidates),
            'dry_run': True,
        })

    downloaded, failed = [], []
    for code, entry in candidates[:limit]:
        link = entry.get('link', '')
        if not link and entry.get('depo_id') and entry.get('filename'):
            link = (f"https://zenodo.org/api/records/{entry['depo_id']}"
                    f"/draft/files/{entry['filename']}/content")
        if not link and entry.get('bucket_url') and entry.get('filename'):
            link = f"{entry['bucket_url']}/{entry['filename']}"
        if not link or not _zc.is_zenodo_url(link):
            failed.append({'code': code, 'reason': 'no link' if not link else 'link not on zenodo'})
            continue
        target = json_dir / f'{code}.json'
        tmp = target.with_suffix('.tmp')
        try:
            with _req.get(link, timeout=120, stream=True, headers=_zc.auth_headers(link)) as r:
                r.raise_for_status()
                with open(tmp, 'wb') as f:
                    for chunk in r.iter_content(65536):
                        f.write(chunk)
            tmp.rename(target)
            downloaded.append({'code': code, 'size': target.stat().st_size})
            log.info('backfill_jsons_from_manifest: downloaded %s.json (%s bytes)',
                     code, target.stat().st_size)
        except Exception as e:
            try: tmp.unlink(missing_ok=True)
            except Exception: pass
            failed.append({'code': code, 'reason': str(e)})
            log.warning('backfill_jsons_from_manifest: %s failed: %s', code, e)

    # Trigger search-index refresh for newly arrived parents.
    try:
        if downloaded:
            from kg_splitter import parent_kg_code
            idx = si.get_index()
            seen = set()
            for d in downloaded:
                p = parent_kg_code(d['code'])
                if p in seen: continue
                seen.add(p)
                jp = json_dir / f"{d['code']}.json"
                idx.update_kg(d['code'], json_path=str(jp), manifest=manifest)
    except Exception as e:
        log.warning('backfill_jsons_from_manifest: index refresh failed: %s', e)

    return jsonify({
        'downloaded': downloaded,
        'failed': failed,
        'remaining': max(0, len(candidates) - limit),
        'total_missing': len(candidates),
    })


@app.route('/api/v1/admin/reindex_split_kgs', methods=['POST'])
def admin_reindex_split_kgs():
    """Re-enrich every parent KG that has split / maybe-split block files
    on disk. Surgical — does not rebuild the whole index, only refreshes
    rows whose JSONs span multiple files.
    """
    json_dir = Path('data/austria_processor/json')
    if not json_dir.exists():
        return jsonify({'error': 'json dir missing'}), 404
    manifest = {}
    mp = Path('data/austria_processor/zenodo_manifest.json')
    if mp.exists():
        try:
            md = json.loads(mp.read_text())
            manifest = md.get('entries', md)
        except Exception:
            pass
    parents = set()
    for jf in json_dir.glob('*.json'):
        s = jf.stem
        if '-' in s and s.split('-', 1)[0].isdigit():
            parents.add(s.split('-', 1)[0])
    refreshed, failed = [], []
    try:
        idx = si.get_index()
    except Exception as e:
        return jsonify({'error': f'index unavailable: {e}'}), 500
    for parent in sorted(parents):
        try:
            idx.update_kg(parent, manifest=manifest)
            refreshed.append(parent)
        except Exception as e:
            failed.append({'code': parent, 'reason': str(e)})
    return jsonify({
        'refreshed': refreshed,
        'failed': failed,
        'count': len(refreshed),
    })


@app.route('/api/v1/admin/proc_env', methods=['GET'])
def admin_proc_env():
    """Diagnostic: dump environ + cmdline for the running processor.
    Used to debug whether director-set assignment env vars actually
    reach the subprocess. Returns a small filtered set of keys.
    """
    import subprocess as sp
    info = {}
    try:
        out = sp.check_output(['pgrep', '-af', 'austria_processor.py'],
                              text=True, timeout=3).strip().splitlines()
        info['pgrep'] = out
    except Exception as e:
        info['pgrep'] = f'err: {e}'
        out = []
    rows = []
    for line in out:
        try:
            pid_s, *_ = line.split(None, 1)
            pid = int(pid_s)
        except Exception:
            continue
        row = {'pid': pid}
        try:
            with open(f'/proc/{pid}/cmdline', 'rb') as f:
                row['cmdline'] = f.read().replace(b'\0', b' ').decode('utf-8', 'ignore').strip()
        except Exception as e:
            row['cmdline_err'] = str(e)
        try:
            st = open(f'/proc/{pid}/status').read()
            for ln in st.splitlines():
                if ln.startswith(('Uid:', 'Name:', 'PPid:', 'State:')):
                    row[ln.split(':')[0].lower()] = ln.split(':',1)[1].strip()
        except Exception as e:
            row['status_err'] = str(e)
        try:
            with open(f'/proc/{pid}/environ', 'rb') as f:
                envs = f.read().split(b'\0')
            interesting = {}
            for kv in envs:
                if not kv or b'=' not in kv:
                    continue
                k, v = kv.split(b'=', 1)
                k = k.decode('utf-8', 'ignore')
                if k in ('COPERNICUS_CRED_INDICES', 'KG_LAT_STRIP_FILTER',
                        'KG_CELL_FILTER',
                        'ZENODO_LOCK_URL', 'COPERNICUS_FORBIDDEN', 'HOME',
                        'PYTHONUNBUFFERED', 'USER'):
                    interesting[k] = v.decode('utf-8', 'ignore')
            row['env'] = interesting
        except Exception as e:
            row['env_err'] = str(e)
        rows.append(row)
    info['procs'] = rows
    # Descendants of the processor (multiprocessing *spawn* workers have a
    # ``python -c 'from multiprocessing.spawn …'`` cmdline, so pgrep on
    # 'austria_processor.py' misses them) + the systemd-run scope's cgroup
    # memory counters. Lets the director side tell "worker OOM-killed and
    # Pool lost the task" apart from "worker alive but slow" without ssh.
    try:
        info['tree'] = _processor_process_tree({r['pid'] for r in rows})
    except Exception as e:
        info['tree_err'] = str(e)
    try:
        info['cgroup'] = _processor_cgroup_mem(rows)
    except Exception as e:
        info['cgroup_err'] = str(e)
    return jsonify(info)


@app.route('/api/v1/admin/pystack', methods=['GET'])
def admin_pystack():
    """Diagnostic: ``py-spy dump`` of the running processor (python parent +
    every live descendant) so a wedged peer can be stack-sampled from the
    director without ssh. ``?pid=N`` restricts to one pid. Installs py-spy
    (``pip install --user``) on first use. Read-only (``--nonblocking``
    never pauses the target). Admin-token gated like every /admin route.
    """
    import subprocess as sp
    import shutil
    out: dict = {}
    spy = shutil.which('py-spy') or os.path.expanduser('~/.local/bin/py-spy')
    if not os.path.exists(spy):
        try:
            r = sp.run([sys.executable, '-m', 'pip', 'install', '--user', '-q',
                        '--break-system-packages', 'py-spy'],
                       capture_output=True, text=True, timeout=180)
            out['install'] = (r.stdout + r.stderr)[-400:] or 'ok'
        except Exception as e:
            out['install'] = f'err: {e}'
    if not os.path.exists(spy):
        out['error'] = 'py-spy unavailable'
        return jsonify(out), 500
    pids: list = []
    one = request.args.get('pid')
    if one and one.isdigit():
        pids = [int(one)]
    else:
        roots = set(_processor_python_pids())
        try:
            tree = _processor_process_tree(roots)
        except Exception:
            tree = []
        out['tree'] = tree
        pids = [r['pid'] for r in tree
                if 'python' in (r.get('cmd') or '')
                and not r.get('state', '').startswith('Z')]
        pids = sorted(set(pids) | roots)
    dumps = {}
    for pid in pids[:8]:
        try:
            r = sp.run(['sudo', '-n', spy, 'dump', '--pid', str(pid),
                        '--nonblocking'],
                       capture_output=True, text=True, timeout=60)
            dumps[str(pid)] = (r.stdout or '') + (('\n[stderr] ' + r.stderr[-800:]) if r.returncode else '')
        except Exception as e:
            dumps[str(pid)] = f'err: {e}'
    out['dumps'] = dumps
    return jsonify(out)


def _processor_process_tree(root_pids: set) -> list:
    """Every process whose ancestry reaches one of ``root_pids``:
    pid, ppid, state, RSS MB, cmdline head."""
    procs = {}
    for d in os.listdir('/proc'):
        if not d.isdigit():
            continue
        pid = int(d)
        try:
            st = open(f'/proc/{pid}/status').read()
        except Exception:
            continue
        row = {'pid': pid}
        for ln in st.splitlines():
            k, _, v = ln.partition(':')
            v = v.strip()
            if k == 'PPid':
                row['ppid'] = int(v)
            elif k == 'State':
                row['state'] = v
            elif k == 'VmRSS':
                row['rss_mb'] = round(int(v.split()[0]) / 1024, 1)
            elif k == 'VmHWM':
                row['hwm_mb'] = round(int(v.split()[0]) / 1024, 1)
        procs[pid] = row
    out = []
    for pid, row in procs.items():
        cur, hops = pid, 0
        while cur in procs and hops < 32:
            if cur in root_pids:
                break
            cur = procs[cur].get('ppid', 0)
            hops += 1
        else:
            continue
        if cur not in root_pids:
            continue
        try:
            with open(f'/proc/{pid}/cmdline', 'rb') as f:
                row['cmd'] = f.read().replace(b'\0', b' ').decode('utf-8', 'ignore').strip()[:160]
        except Exception:
            pass
        try:
            row['etime_s'] = int(time.time() - os.stat(f'/proc/{pid}').st_mtime)
        except Exception:
            pass
        out.append(row)
    return sorted(out, key=lambda r: r['pid'])


def _processor_cgroup_mem(rows: list) -> dict:
    """memory.{current,peak,max,high,events} of the processor's cgroup
    (the ``austria-processor-<ts>`` transient scope when launched via
    systemd-run)."""
    out = {}
    cg = None
    for r in rows:
        try:
            for ln in open(f"/proc/{r['pid']}/cgroup").read().splitlines():
                p = ln.split(':', 2)[-1]
                if 'austria-processor' in p:
                    cg = p
                    break
        except Exception:
            continue
        if cg:
            break
    if not cg:
        return {'note': 'no austria-processor scope found'}
    base = '/sys/fs/cgroup' + cg
    out['path'] = cg
    for f in ('memory.current', 'memory.peak', 'memory.max', 'memory.high', 'memory.swap.current'):
        try:
            v = open(f'{base}/{f}').read().strip()
            out[f.split('.', 1)[1]] = (round(int(v) / 2**20) if v.isdigit() else v)
        except Exception:
            pass
    try:
        out['events'] = dict(ln.split() for ln in open(f'{base}/memory.events').read().splitlines())
    except Exception as e:
        out['events_err'] = str(e)
    return out


@app.route('/api/v1/admin/mem_top', methods=['GET'])
def admin_mem_top():
    """Per-worker heap census for leak hunting (Oct 2026: the director
    worker's anon grew ~0.5 GB/day between restarts and nothing said
    what). Cheap-ish (one gc walk, ~1 s at 2 GB RSS); loopback/admin
    only. ``?pid=`` is informational — gunicorn routes the request to
    whichever worker picks it up, so call twice and compare ``pid``.
    Adds the biggest module-level containers in app / peer_director so
    an unbounded ring shows up by name."""
    import gc, sys
    from collections import Counter
    out = _srv_mem_sample()
    out['threads'] = threading.active_count()
    objs = gc.get_objects()
    out['gc_objects'] = len(objs)
    cnt: Counter = Counter()
    sz: Counter = Counter()
    for o in objs:
        t = type(o).__name__
        cnt[t] += 1
        try:
            sz[t] += sys.getsizeof(o)
        except Exception:
            pass
    out['top_by_count'] = cnt.most_common(15)
    out['top_by_size_mb'] = [(k, round(v / 1048576, 1)) for k, v in sz.most_common(15)]
    big = []
    for modname in ('app', 'peer_director', 'search_index',
                    'kg_v2_store', 'zenodo_fetch', 'ne_ingest', 'v2_ingest',
                    'net_meter', 'http_pool', 'json_cache'):
        mod = sys.modules.get(modname)
        if not mod:
            continue
        for name, val in list(vars(mod).items()):
            if isinstance(val, (dict, list, set, tuple)) and len(val) >= 500:
                big.append((f'{modname}.{name}', type(val).__name__, len(val)))
    try:
        d = pd.get_director()
        for name, val in list(vars(d).items()):
            if isinstance(val, (dict, list, set)) and len(val) >= 500:
                big.append((f'director.{name}', type(val).__name__, len(val)))
        for name, val in list((d.state or {}).items()):
            if isinstance(val, (dict, list)) and len(val) >= 500:
                big.append((f'director.state[{name}]', type(val).__name__, len(val)))
    except Exception:
        pass
    out['big_containers'] = sorted(big, key=lambda r: -r[2])[:40]
    del objs
    return jsonify(out)


# === SECTION: host package / security-patch status ===
# Read-only fleet patch audit (`python3 tools/fleet_pkgstat.py`). Reports the
# installed versions of the security-relevant OS packages + the pip pins from
# requirements.txt, so the operator can confirm every VM runs the same patched
# set without shell access. Never runs apt-get update / upgrade itself.
_PKGSTAT_WATCH = ('openssl', 'libssl3t64', 'openssh-server', 'openssh-client',
                  'sudo', 'libc6', 'python3.12', 'libpython3.12t64', 'nginx',
                  'curl', 'libcurl4t64', 'git', 'linux-image-virtual')
_PKGSTAT_CACHE = {'at': 0.0, 'out': None}


def _pkgstat_collect() -> dict:
    import subprocess as _sp
    out = {'host': __import__('socket').gethostname(),
           'git_commit': getattr(__import__('peer_director'), '_LOCAL_GIT_COMMIT', '')}
    try:
        r = _sp.run(['dpkg-query', '-W', '-f', '${Package}\t${Version}\t${db:Status-Abbrev}\n',
                     *_PKGSTAT_WATCH], capture_output=True, text=True, timeout=20)
        out['dpkg'] = {p: v for p, v, s in (l.split('\t') for l in r.stdout.splitlines()
                                            if l.count('\t') == 2) if s.startswith('ii')}
    except Exception as e:
        out['dpkg_err'] = str(e)
    try:
        r = _sp.run(['apt', 'list', '--upgradable'], capture_output=True, text=True, timeout=60)
        sec = [l.split('/')[0] for l in r.stdout.splitlines() if '-security' in l]
        out['upgradable'] = sum(1 for l in r.stdout.splitlines() if '/' in l)
        out['security_pending'] = len(sec)
        out['security_pending_watch'] = sorted(set(sec) & set(_PKGSTAT_WATCH))
    except Exception as e:
        out['apt_err'] = str(e)
    try:
        st = os.stat('/var/lib/apt/periodic/update-success-stamp')
        out['apt_lists_age_h'] = round((time.time() - st.st_mtime) / 3600, 1)
    except Exception:
        try:
            st = os.stat('/var/lib/apt/lists')
            out['apt_lists_age_h'] = round((time.time() - st.st_mtime) / 3600, 1)
        except Exception:
            pass
    out['reboot_required'] = os.path.exists('/var/run/reboot-required')
    out['kernel'] = os.uname().release
    try:
        out['uptime_s'] = int(float(Path('/proc/uptime').read_text().split()[0]))
    except Exception:
        pass
    # pip pins (exact `==` lines only) vs what is importable right now
    pins, drift = {}, {}
    try:
        from importlib import metadata as _md
        for line in Path('requirements.txt').read_text().splitlines():
            line = line.split('#', 1)[0].strip()
            if '==' not in line:
                continue
            name, want = (x.strip() for x in line.split('==', 1))
            try:
                have = _md.version(name)
            except Exception:
                have = None
            pins[name] = have
            if have != want:
                drift[name] = {'want': want, 'have': have}
    except Exception as e:
        out['pip_err'] = str(e)
    out['pip'] = pins
    out['pip_drift'] = drift
    for _k, _f in (('host_patch', 'data/host_patch_state.json'),
                   ('host_patch_launch', 'data/host_patch_launch'),
                   ('host_reboot_pending', 'data/host_reboot_pending'),
                   ('host_reboot_last', 'data/host_reboot_last')):
        try:
            out[_k] = json.loads(Path(_f).read_text())
        except Exception:
            pass
    out['at'] = datetime.utcnow().isoformat(timespec='seconds') + 'Z'
    return out


@app.route('/api/v1/admin/pkgstat', methods=['GET'])
def admin_pkgstat():
    """Package / security-patch status of this VM (operator gate; 10 min
    cache, ``?fresh=1`` bypasses). See `docs/host-maintenance.md →
    Host patch audit`."""
    now = time.time()
    if (request.args.get('fresh') != '1' and _PKGSTAT_CACHE['out']
            and now - _PKGSTAT_CACHE['at'] < 600):
        return jsonify(_PKGSTAT_CACHE['out'])
    out = _pkgstat_collect()
    _PKGSTAT_CACHE.update(at=now, out=out)
    return jsonify(out)


@app.route('/api/v1/admin/zenodo_verify', methods=['GET', 'POST'])
def admin_zenodo_verify():
    """Download one Zenodo product file on THIS host, hash it and check the
    GeoPackage (detached child, ``zenodo_verify.py``).  POST {key, entry?,
    force?} starts / returns the job, GET ?key= returns its state."""
    import zenodo_verify as _zv
    try:
        if request.method == 'POST':
            body = request.get_json(silent=True) or {}
            return jsonify(_zv.start(str(body.get('key') or ''), body.get('entry'),
                                     force=bool(body.get('force'))))
        return jsonify(_zv.status(str(request.args.get('key') or '')))
    except (KeyError, ValueError) as e:
        return jsonify({'error': str(e)}), 400


@app.route('/api/v1/admin/diskstat', methods=['GET'])
def admin_diskstat():
    """Per-VM disk + role status. Used to diagnose disk pressure on
    demoted peers and verify the role-data eviction policy."""
    import shutil
    out = {}
    try:
        u = shutil.disk_usage('/')
        out['disk_total_gb'] = round(u.total / (1024 ** 3), 1)
        out['disk_free_gb'] = round(u.free / (1024 ** 3), 1)
        out['disk_used_pct'] = round(100 * u.used / u.total, 1)
    except Exception as e:
        out['disk_err'] = str(e)
    paths = {
        'json': 'data/austria_processor/json',
        'search_index': 'data/search_index.db',
        'shares': 'data/shares',
        'tile_checkpoints': 'data/austria_processor/tile_checkpoints',
        'zenodo_zip_index': 'data/austria_processor/zenodo_zip_index',
        'logs': 'data/austria_processor/logs',
        'cop_cache': 'data/austria_processor/copernicus_tiles',
        'hansen_cache': 'data/austria_processor/hansen_tiles',
        'bev_cache': 'data/austria_processor/bev_tile_cache',
        'ortho_cache': 'data/austria_processor/ortho_tile_cache',
        'segment_results': str(_RESULTS_DIR),
    }
    sizes = {}
    for k, p in paths.items():
        pp = Path(p)
        try:
            if not pp.exists():
                sizes[k] = None; continue
            if pp.is_file():
                sizes[k] = round(pp.stat().st_size / (1024 ** 2), 1)
            else:
                tot = sum(f.stat().st_size for f in pp.rglob('*') if f.is_file())
                sizes[k] = round(tot / (1024 ** 2), 1)
        except Exception as e:
            sizes[k] = f'err:{e}'
    out['sizes_mb'] = sizes
    # Invisible-to-du consumers (Sep 30 2026 outage forensics: ~4 GB was
    # released by the cold reboot and no on-disk tree accounted for it):
    #  * unlinked-but-open files held by our own processes (a wedged
    #    gunicorn worker keeps evicted gpkg_cache / replaced tmp files
    #    allocated until it dies — shows up as ext4 "orphan inodes")
    #  * SQLite WAL files, which grow without bound while any reader
    #    holds a transaction open (checkpoint starvation).
    try:
        wal = {}
        for p in Path('data').glob('*-wal'):
            wal[p.name] = round(p.stat().st_size / (1024 ** 2), 1)
        out['wal_mb'] = wal
    except Exception as e:
        out['wal_err'] = str(e)
    try:
        import re as _re
        held = []
        tot = 0
        for fd in Path('/proc').glob('[0-9]*/fd/*'):
            try:
                tgt = os.readlink(fd)
            except OSError:
                continue
            if not tgt.endswith(' (deleted)') or tgt.startswith('/memfd:') \
                    or '/dev/shm' in tgt or '/tmp/wgunicorn-' in tgt:
                continue
            try:
                sz = fd.stat().st_size
            except OSError:
                continue
            if sz < 1024 ** 2:
                continue
            tot += sz
            pid = fd.parts[2]
            try:
                comm = (Path('/proc') / pid / 'comm').read_text().strip()
            except OSError:
                comm = '?'
            held.append({'pid': int(pid), 'comm': comm,
                         'path': _re.sub(r' \(deleted\)$', '', tgt),
                         'mb': round(sz / (1024 ** 2), 1)})
        held.sort(key=lambda h: -h['mb'])
        out['deleted_open_mb'] = round(tot / (1024 ** 2), 1)
        out['deleted_open'] = held[:20]
    except Exception as e:
        out['deleted_open_err'] = str(e)
    # ?deep=1 — `du` breakdown of the usual suspects so a remote operator
    # can find the ~18 GB that the fixed `paths` list above doesn't cover
    # (venv, /tmp scratch, journal, stray data/ subdirs). Bounded by a
    # 90 s timeout per root; entries below `min_mb` (default 50) are
    # dropped to keep the payload small.
    if request.args.get('deep') in ('1', 'true', 'yes'):
        import subprocess as _sp
        try:
            min_mb = float(request.args.get('min_mb') or 50)
        except ValueError:
            min_mb = 50.0
        roots = ['/', str(Path.home()), str(_config.ROOT), '/tmp', '/var',
                 '/var/log', 'data', 'data/austria_processor']
        deep = {}
        for root in roots:
            try:
                res = _sp.run(['du', '-xak', '--max-depth=1', root],
                              capture_output=True, text=True, timeout=90)
                rows = []
                for ln in res.stdout.splitlines():
                    try:
                        kb, p = ln.split('\t', 1)
                        mb = int(kb) / 1024
                    except ValueError:
                        continue
                    if mb >= min_mb:
                        rows.append([round(mb, 1), p])
                rows.sort(reverse=True)
                deep[root] = rows[:25]
            except Exception as e:
                deep[root] = f'err:{e}'
        out['deep_mb'] = deep
    try:
        out['role'] = _role_data_eviction_tick()
    except Exception as e:
        out['role_err'] = str(e)
    return jsonify(out)


@app.route('/api/v1/admin/role_evict', methods=['POST'])
def admin_role_evict():
    """Force-run a role-data eviction tick. If keep_role and force=true,
    purge anyway (use only on standalone peers being decommissioned)."""
    body = request.get_json(silent=True) or {}
    force = bool(body.get('force', False))
    if force:
        # Bypass keep_role check by stamping a far-past demotion marker.
        # Best-effort only: on a *full* disk the marker write fails with
        # ENOSPC, but the inline purge below is exactly what frees space,
        # so we must NOT abort here — that would leave a wedged 0-GB peer
        # unrecoverable. The marker is only an optimisation (so the
        # background tick stays in the demoted state); the purge itself
        # doesn't need it.
        try:
            _ROLE_DEMOTED_AT_FILE.parent.mkdir(parents=True, exist_ok=True)
            _ROLE_DEMOTED_AT_FILE.write_text(str(int(time.time()) - ROLE_EVICT_GRACE_SECONDS - 1))
        except Exception as e:
            log.warning('role_evict force: marker write failed (%s) — '
                        'proceeding with inline purge anyway', e)
        # Override keep check for one tick by directly running the purge body.
        # Simpler: call tick. If force pretends keep=False, the existing tick
        # would still see keep=True. So bypass: do the purge inline.
        json_dir = Path('data/austria_processor/json')
        idx_path = Path('data/search_index.db')
        n = 0; bytes_freed = 0
        for f in list(json_dir.glob('*.json')) if json_dir.exists() else []:
            try:
                bytes_freed += f.stat().st_size
                f.unlink(); n += 1
            except Exception:
                pass
        for sfx in ('', '-wal', '-shm', '-journal'):
            p = Path(f'{idx_path}{sfx}')
            try:
                if p.exists():
                    bytes_freed += p.stat().st_size; p.unlink()
            except Exception:
                pass
        return jsonify({'ok': True, 'forced': True, 'purged_count': n,
                        'purged_mb': round(bytes_freed / (1024 ** 2), 1),
                        **_shrink_feedback_db_after_purge()})
    return jsonify({'ok': True, 'tick': _role_data_eviction_tick()})


@app.route('/api/v1/admin/disable_autostart', methods=['POST'])
def admin_disable_autostart():
    """Disable austria_processor systemd auto-start.

    Called by the director to ensure peers don't restart their processor
    independently via systemd. The director manages processor lifecycle.
    """
    try:
        import subprocess as sp
        # Disable auto-start on boot (don't stop — let current KG finish)
        sp.run(['sudo', 'systemctl', 'disable', 'austria_processor'],
               capture_output=True, text=True, timeout=5)
        # Mask prevents manual start too — use unmask to re-enable
        # sp.run(['sudo', 'systemctl', 'mask', 'austria_processor'], ...)
        return jsonify({'status': 'disabled'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/v1/admin/combined_log/evict', methods=['POST'])
def admin_combined_log_evict():
    """Evict entries from the persistent merged 24h log.

    The merged log is written to ``data/combined_log_24h.jsonl`` and
    pruned only by age (24h) / hard-cap. After we fix a noisy bug, the
    pre-fix warnings stick around in the dashboard until they age out.
    This endpoint lets us drop them deterministically.

    Filters (all optional, AND'd together):
      ``peer``  substring match on the entry's peer id
      ``q``     substring match on the message body
      ``level`` exact match (e.g. ``error``); also accepts list ``error,warning``
      ``before`` ISO timestamp; only entries with ts < before are evicted
      ``kg``    substring match on entry kg_code

    Returns ``{evicted: N, kept: M, before_bytes, after_bytes}``.
    Refuses to run unfiltered (would nuke the whole log).
    """
    try:
        body = request.get_json(silent=True) or {}
    except Exception:
        body = {}
    args = request.args
    def _g(k):
        v = body.get(k)
        if v is None:
            v = args.get(k)
        return v
    peer_q = (_g('peer') or '').strip().lower()
    msg_q = (_g('q') or '').strip().lower()
    kg_q = (_g('kg') or '').strip().lower()
    before = (_g('before') or '').strip()
    levels_raw = (_g('level') or '').strip().lower()
    levels = {x.strip() for x in levels_raw.split(',') if x.strip()}
    if not (peer_q or msg_q or kg_q or before or levels):
        return jsonify({'error': 'at least one filter required '
                        '(peer, q, kg, level, before)'}), 400
    path = _COMBINED_LOG_PATH
    if not path.exists():
        return jsonify({'evicted': 0, 'kept': 0,
                        'before_bytes': 0, 'after_bytes': 0})
    with _COMBINED_LOG_LOCK:
        try:
            before_bytes = path.stat().st_size
            evicted = 0
            kept = 0
            tmp = path.with_suffix('.jsonl.evict.tmp')
            with open(path, 'r', encoding='utf-8') as src, \
                 open(tmp, 'w', encoding='utf-8') as dst:
                for line in src:
                    try:
                        e = json.loads(line)
                    except Exception:
                        dst.write(line)
                        kept += 1
                        continue
                    pid = (e.get('peer') or e.get('peer_id') or '').lower()
                    msg = (e.get('msg') or e.get('message') or '').lower()
                    kgc = (e.get('kg_code') or '').lower()
                    lvl = (e.get('level') or '').lower()
                    ts = e.get('ts') or ''
                    match = True
                    if peer_q and peer_q not in pid:
                        match = False
                    if match and msg_q and msg_q not in msg:
                        match = False
                    if match and kg_q and kg_q not in kgc:
                        match = False
                    if match and levels and lvl not in levels:
                        match = False
                    if match and before and not (ts < before):
                        match = False
                    if match:
                        evicted += 1
                    else:
                        dst.write(line)
                        kept += 1
            _os_log.replace(tmp, path)
            after_bytes = path.stat().st_size
        except Exception as e:
            return jsonify({'error': str(e)}), 500
    log.info('combined_log evict: peer=%r q=%r kg=%r level=%r before=%r '
             '→ evicted=%d kept=%d',
             peer_q, msg_q, kg_q, levels_raw, before, evicted, kept)
    return jsonify({'evicted': evicted, 'kept': kept,
                    'before_bytes': before_bytes,
                    'after_bytes': after_bytes})


# === SECTION: Director identity ===

@app.route('/api/v1/director/identity', methods=['GET'])
def director_identity():
    """Self identity (id, director_url, peers) derived from ``config``."""
    return jsonify({'id': _config.self_id(),
                    'url': _config.SELF_URL or None,
                    'director_url': _config.PRIMARY_URL or None,
                    'peer_urls': sorted(_get_peer_urls() or []),
                    'is_director': _config.is_director(),
                    'single_vm': _config.single_vm()})


# Start the director background thread — on the director instance only
# (``config.is_director()``: always in single-VM mode; a worker pointed at
# ``SRTM_PRIMARY_URL`` never runs it).
def _start_director():
    time.sleep(3)  # let Flask boot first
    if os.environ.get('SRTM_APP_IMPORT_ONLY'):
        # CLI tools (sliver_sweep.py, ne_ingest.py …) import app for
        # helpers such as _kg_coverage_complete — never run a second
        # director from a shell.
        return
    if not _config.is_director():
        log.info('Worker instance (SRTM_PRIMARY_URL set) — director loop disabled')
        return
    d = pd.get_director()
    d.start()
_start_bg(_start_director)


# === SECTION: Search index API endpoints ===

# === SECTION: live insights aggregate ===
# This runs on the director/primary, so the heavy ~0.3s of aggregate
# SELECTs must fire at most ONCE PER DAY. The result is cached on disk
# (shared across both gunicorn workers + survives restarts) and behind a
# single-flight lock so a burst of page loads can never stampede the DB.
_INSIGHTS_CACHE = {'ts': 0.0, 'data': None}
_INSIGHTS_TTL = 86400  # 24h — index changes slowly; director must not be overwhelmed
_INSIGHTS_FILE = 'data/insights_cache.json'
_INSIGHTS_LOCK = threading.Lock()


def _load_insights_disk():
    """Hydrate the in-memory cache from disk (cross-worker / post-restart)."""
    try:
        with open(_INSIGHTS_FILE) as f:
            blob = json.load(f)
        if isinstance(blob, dict) and blob.get('data'):
            return float(blob.get('ts', 0.0)), blob['data']
    except (FileNotFoundError, ValueError, OSError):
        pass
    return 0.0, None


def _store_insights_disk(ts, data):
    try:
        tmp = _INSIGHTS_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump({'ts': ts, 'data': data}, f)
        os.replace(tmp, _INSIGHTS_FILE)
    except OSError as e:
        app.logger.warning('insights: disk persist failed: %s', e)

def _compute_insights():
    """Compute the dynamic insights payload live from the search index.
    Every number here is a `SELECT` against the current DB, so the page
    is never an outdated snapshot. ~0.3 s cold; cached 5 min."""
    idx = si.get_index()
    c = idx._conn()
    def rows(sql, *a):
        return [tuple(x) for x in c.execute(sql, a).fetchall()]
    def one(sql, *a):
        r = c.execute(sql, a).fetchone()
        return r[0] if r and r[0] is not None else 0

    out = {}
    out['generated_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())

    # ── headline KPIs ──────────────────────────────────────────────
    out['headline'] = {
        'kg_total': int(one('SELECT COUNT(*) FROM kg')),
        'kg_processed': int(one('SELECT COUNT(*) FROM kg WHERE processed=1')),
        'area_km2': round(one('SELECT COALESCE(SUM(total_area_sqm),0)/1e6 FROM kg WHERE processed=1'), 1),
        'segments': int(one('SELECT COALESCE(SUM(n_objects),0) FROM kg_landcover')),
        'tree_segments': int(one('SELECT COALESCE(SUM(tree_count),0) FROM kg WHERE processed=1')),
        'tree_count': int(one('SELECT COALESCE(SUM(tree_count),0) FROM kg WHERE processed=1')),  # deprecated alias of tree_segments
        'tree_volume_m3': int(one('SELECT COALESCE(SUM(tree_stem_volume_m3),0) FROM kg WHERE processed=1')),
        'buildings': int(one('SELECT COALESCE(SUM(building_count),0) FROM kg WHERE processed=1')),
        'new_buildings': int(one('SELECT COALESCE(SUM(new_building_count),0) FROM kg WHERE processed=1')),
        'net_volume_change_m3': int(one('SELECT COALESCE(SUM(net_volume_change_m3),0) FROM kg WHERE processed=1')),
        'disturbed_volume_m3': int(one('SELECT COALESCE(SUM(total_disturbed_volume_m3),0) FROM kg WHERE processed=1')),
        'states': int(one('SELECT COUNT(DISTINCT state_code) FROM kg WHERE processed=1 AND state_code!=""')),
        'districts': int(one('SELECT COUNT(DISTINCT district_code) FROM kg WHERE processed=1 AND district_code!=""')),
        'rf_mean_conf': round(one('SELECT AVG(rf_mean_confidence) FROM kg WHERE processed=1 AND rf_mean_confidence IS NOT NULL'), 3),
        'rf_diverged_pct': round(one('SELECT AVG(rf_diverged_pct) FROM kg WHERE processed=1 AND rf_diverged_pct IS NOT NULL'), 1),
    }

    # ── 1. Hansen forest loss by year (loss_pixels resampled to 1 m2) ──
    PX_HA = 1.0 / 1e4
    out['hansen'] = [{'yr': int(y), 'ha': round(p * PX_HA, 0)}
                     for y, p in rows('SELECT loss_year,SUM(loss_pixels) FROM kg_hansen GROUP BY loss_year ORDER BY loss_year')]
    hv = [r['ha'] for r in out['hansen']]
    base = [r for r in out['hansen'] if 2001 <= r['yr'] <= 2016]
    out['hansen_baseline_ha'] = round(sum(r['ha'] for r in base)/max(1,len(base)), 0)
    out['hansen_total_ha'] = round(sum(hv), 0)
    out['hansen_peak'] = max(out['hansen'], key=lambda r: r['ha']) if out['hansen'] else None

    # ── 2. Land cover ──────────────────────────────────────────────
    out['lc'] = [{'type': t, 'area_km2': round(a, 1), 'n': int(n)}
                 for t, a, n in rows('SELECT object_type,SUM(area_sqm)/1e6,SUM(n_objects) FROM kg_landcover '
                                     'WHERE object_type NOT IN ("unclassified") GROUP BY object_type ORDER BY 2 DESC')]
    lc_total = sum(r['area_km2'] for r in out['lc']) or 1
    green = sum(r['area_km2'] for r in out['lc'] if r['type'] in ('tree','grass','crop','shrub','hedge','orchard','vineyard','garden'))
    out['green_pct'] = round(green/lc_total*100, 0)

    out['auto'] = []; out['dominant'] = []; out['frav'] = {}

    # ── 5. Tall trees / giant atlas ────────────────────────────────
    out['tree_hist'] = [{'band': str(b), 'n': int(n)} for b, n in
        rows("SELECT CASE WHEN height_max_m>=55 THEN '55+' ELSE CAST(height_max_m/5 AS INT)*5 END b,"
             "COUNT(*) FROM kg_type_top WHERE object_type='tree' AND height_max_m>=35 GROUP BY b ORDER BY 1")]
    out['giants_40'] = int(one("SELECT COUNT(*) FROM kg_type_top WHERE object_type='tree' AND height_max_m>=40"))
    out['giants_40_55'] = int(one("SELECT COUNT(*) FROM kg_type_top WHERE object_type='tree' AND height_max_m BETWEEN 40 AND 55"))
    out['tall_raw'] = [{'h': round(h,1), 'kg': k} for h, k in
        rows("SELECT height_max_m,kg_code FROM kg_type_top WHERE object_type='tree' ORDER BY height_max_m DESC LIMIT 8")]

    # ── 6. Buildings: stories histogram + roof types ───────────────
    out['stories'] = [{'s': int(s), 'n': int(n)} for s, n in
        rows('SELECT stories_est,COUNT(*) FROM kg_buildings WHERE stories_est BETWEEN 1 AND 12 '
             'GROUP BY stories_est ORDER BY stories_est')]
    out['roofs'] = [{'roof': (rt or 'unknown'), 'n': int(n), 'h': round(h or 0,1)} for rt, n, h in
        rows("SELECT roof_type_hint,COUNT(*),AVG(max_height_m) FROM kg_buildings "
             "WHERE roof_type_hint IN ('flat','pitched') GROUP BY roof_type_hint")]

    # ── 7. Elevation gradient (KG-level bands) ─────────────────────
    out['elev'] = [{'band': int(b), 'kgs': int(n), 'diversity': round(d,2), 'trees': round(tr,0), 'ndvi': round(nd,2)}
        for b, n, d, tr, nd in rows(
        'SELECT CAST(elevation_mean_m/250 AS INT)*250 b,COUNT(*),AVG(shannon_diversity),AVG(tree_count),AVG(ndvi_mean) '
        'FROM kg WHERE processed=1 AND elevation_mean_m IS NOT NULL GROUP BY b ORDER BY b')]

    # ── 8. Aspect compass (KG-level) ──────
    out['aspect'] = [{'a': a, 'n': int(n)} for a, n in
        rows('SELECT aspect_dominant,COUNT(*) FROM kg WHERE processed=1 AND aspect_dominant IS NOT NULL '
             'AND aspect_dominant!="" GROUP BY aspect_dominant')]

    # ── 9. Terrain roughness (TRI classes, KG-level) ───────────────
    out['terrain'] = [{'t': t, 'n': int(n), 'elev': round(e or 0,0), 'slope': round(sl or 0,1),
                       'forest': round(ff or 0,3), 'veg': round(vf or 0,3), 'bldg_pct': round(bp or 0,1)}
        for t, n, e, sl, ff, vf, bp in rows(
        'SELECT terrain_class,COUNT(*),AVG(elevation_mean_m),AVG(slope_mean_deg),NULL,'
        'AVG(vegetated_fraction),AVG(CASE WHEN building_count>0 THEN 100.0 ELSE 0 END) '
        'FROM kg WHERE processed=1 AND terrain_class IS NOT NULL GROUP BY terrain_class')]
    _torder = {'level':0,'nearly_level':1,'slightly_rugged':2,'intermediately_rugged':3,'moderately_rugged':4,'highly_rugged':5}
    out['terrain'].sort(key=lambda r: _torder.get(r['t'], 9))

    # ── 10. Classifier divergence ──────────────────────────────────
    out['divergence'] = [{'rf': rf, 'final': fn, 'n': int(n)} for rf, fn, n in
        rows('SELECT rf_type,final_type,SUM(count) FROM kg_divergence GROUP BY rf_type,final_type '
             'ORDER BY 3 DESC LIMIT 10')]

    # ── bonus: state coverage ──────────────────────────────────────
    out['states'] = [{'state': s, 'kgs': int(n)} for s, n in
        rows('SELECT state_name,COUNT(*) FROM kg WHERE processed=1 AND state_name!="" '
             'GROUP BY state_name ORDER BY 2 DESC')]
    return out


def _insights_fresh(now):
    """Return cached payload if still within TTL, else None.
    Checks in-memory first, then falls back to the disk copy written by
    the other worker / a previous boot."""
    if _INSIGHTS_CACHE['data'] and (now - _INSIGHTS_CACHE['ts']) < _INSIGHTS_TTL:
        return _INSIGHTS_CACHE['data']
    ts, data = _load_insights_disk()
    if data and (now - ts) < _INSIGHTS_TTL:
        _INSIGHTS_CACHE['ts'], _INSIGHTS_CACHE['data'] = ts, data
        return data
    return None


@app.route('/api/v1/insights')
def api_insights():
    """Daily insights aggregate for /insights.html.

    Recomputed at most once per 24h. Result is cached in-memory AND on
    disk (shared across gunicorn workers, survives restart). A
    single-flight lock guarantees only one thread ever runs the heavy
    aggregate; everyone else serves the existing (possibly stale) copy.
    `?force=1` is admin-only so the public can't stampede the director.
    """
    now = time.time()
    force = request.args.get('force') in ('1', 'true')
    if force:
        # Forcing a recompute is admin/loopback-only — the public must
        # never be able to stampede the director's DB on demand.
        if not (_request_is_loopback() or _operator_token_ok()):
            force = False  # silently ignore

    cached = _insights_fresh(now)
    if cached is not None and not force:
        resp = jsonify(cached)
        resp.headers['X-Cache'] = 'HIT'
        return resp

    # Only the VM currently holding the director role may run the heavy
    # aggregate. Every other peer serves whatever cached copy it has (of
    # any age — the director refreshes it daily and it's synced over) and
    # never touches the DB. This keeps the once-a-day compute pinned to a
    # single VM even as the director role floats across the fleet.
    if not _is_director_local():
        stale = _INSIGHTS_CACHE['data'] or _load_insights_disk()[1]
        if stale:
            resp = jsonify(stale)
            resp.headers['X-Cache'] = 'STALE-NONDIRECTOR'
            return resp
        return jsonify({'error': 'insights computed on the director only',
                        'hint': 'this VM is not the active director and has no cached copy yet'}), 503

    # Single-flight: only one thread computes; others wait then serve cache.
    with _INSIGHTS_LOCK:
        now = time.time()
        if not force:
            cached = _insights_fresh(now)
            if cached is not None:
                resp = jsonify(cached)
                resp.headers['X-Cache'] = 'HIT'
                return resp
        try:
            data = _compute_insights()
        except Exception as e:
            import traceback as _tb
            # Fall back to any stale copy rather than 500 on a transient DB error.
            stale = _INSIGHTS_CACHE['data'] or _load_insights_disk()[1]
            if stale:
                resp = jsonify(stale)
                resp.headers['X-Cache'] = 'STALE'
                return resp
            return jsonify({'error': str(e), 'trace': _tb.format_exc()}), 500
        _INSIGHTS_CACHE['data'] = data
        _INSIGHTS_CACHE['ts'] = now
        _store_insights_disk(now, data)
    resp = jsonify(data)
    resp.headers['X-Cache'] = 'MISS'
    return resp


@app.route('/api/v1/index/status')
def index_status():
    """Search index status and statistics."""
    try:
        idx = si.get_index()
        return jsonify(idx.stats())
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/v1/processing/kg_outlines')
def api_kg_outlines():
    """Return processed-KG bboxes for the dashboard map. Cheap (one
    SQL query against the search index).

    Query params:
      processed=1     only KGs marked processed (default)
      processed=0     all KGs (warning: large response)
    """
    only_processed = request.args.get('processed', '1') != '0'
    try:
        conn = si.get_index()._conn()
        sql = ('SELECT kg_code, kg_name, min_lon, min_lat, max_lon, max_lat '
               'FROM kg WHERE min_lon IS NOT NULL')
        if only_processed:
            sql += ' AND processed=1'
        rows = conn.execute(sql).fetchall()
        out = [{'code': r[0], 'name': r[1] or '',
                'bbox': [r[2], r[3], r[4], r[5]]} for r in rows]
        return jsonify({'kgs': out, 'count': len(out)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/v1/processing/kg_search')
def api_processing_kg_search():
    """KG name autocomplete for the processor dashboard (process.html KG
    search / prioritize boxes).  ``?q=<text>&limit=N`` → FTS over KG /
    Gemeinde / district / state names (``search_index.query_text``), slim
    rows {kg_code, kg_name, gemeinde_name, district_name, processed}.
    Replaces the retired ``/api/v1/query?q=``."""
    q = (request.args.get('q') or '').strip()
    if not q:
        return jsonify({'total': 0, 'results': []})
    try:
        limit = max(1, min(50, int(request.args.get('limit', 10))))
    except ValueError:
        limit = 10
    try:
        r = si.get_index().query_text(q, limit=limit)
    except Exception as e:
        log.warning('kg_search %r: %s', q, e)
        return jsonify({'error': str(e)}), 500
    rows = [{'kg_code': k.get('kg_code'), 'kg_name': k.get('kg_name') or '',
             'gemeinde_name': k.get('gemeinde_name') or '',
             'district_name': k.get('district_name') or '',
             'processed': bool(k.get('processed'))} for k in r.get('results', [])]
    return jsonify({'total': r.get('total', len(rows)), 'results': rows})


@app.route('/api/v1/index/rebuild', methods=['POST'])
def index_rebuild():
    """Rebuild the search index. Pass ``?force=1`` (or JSON
    ``{"force": true}``) to drop & recreate all tables; otherwise
    runs an incremental refresh that only re-enriches KGs whose
    JSON mtime has changed since the last sweep."""
    try:
        force = bool(request.args.get('force')) or bool(
            (request.get_json(silent=True) or {}).get('force'))
        idx = si.get_index()
        idx.build(force=force)
        return jsonify(idx.stats())
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/v1/kg/<kg_code>')
def api_kg(kg_code):
    """Return KG info from index. If JSON exists locally, serves the full JSON.
    Otherwise returns index data with Zenodo download links."""
    # If full JSON exists locally, serve it directly (backwards-compatible).
    # For split / maybe-split KGs we synthesize a merged JSON-shape view so
    # callers see complete buildings/landscape stats instead of the
    # flat index row that only carries one block's data.
    json_path = Path(f'data/austria_processor/json/{kg_code}.json')
    use_idx = bool(request.args.get('index_only'))
    want_hist = request.args.get('history', '').lower() in ('1', 'true', 'yes')
    try:
        idx = si.get_index()
    except Exception as e:
        log.warning('index get %s: %s', kg_code, e)
        idx = None
    # v2 blob-store fast-path (the v1 file is deleted after ingest): serve
    # the decoded doc; ``?raw=1`` streams the kgjson/2 gzip blob as-is.
    if not use_idx:
        try:
            import kg_v2_store as _kvs
            if _kvs.has(kg_code):
                if request.args.get('raw', '').lower() in ('1', 'true', 'yes'):
                    _blob = _kvs.get_blob(kg_code)
                    _r = Response(_blob, mimetype='application/gzip')
                    _r.headers['Content-Disposition'] = f'attachment; filename="{kg_code}_v2.json.gz"'
                    _r.headers['X-KG-Doc-Source'] = 'store'
                    return _r
                _doc = _kvs.get(kg_code)
                if _doc is not None:
                    if want_hist:
                        import copy as _cp
                        _doc = _cp.copy(_doc)
                        _doc['history'] = _kvs.get_log(kg_code)
                    _r = jsonify(_doc)
                    _r.headers['X-KG-Doc-Source'] = 'store'
                    return _r
        except Exception as e:
            log.warning('kg store %s: %s', kg_code, e)
    # Plain file fast-path: skip merge work when the parent JSON exists.
    if json_path.exists() and not use_idx and not want_hist:
        return send_file(str(json_path), mimetype='application/json')
    if not use_idx and idx is not None:
        try:
            merged = idx.merged_kg_json(kg_code)
            if merged is not None:
                if want_hist:
                    try:
                        import kg_docs as _kd
                        merged['history'] = _kd.history(kg_code)
                    except Exception:
                        pass
                # Annotate Zenodo links on the merged dict so the dashboard
                # can surface freshest URLs without a second round-trip.
                row = idx.query_kg(kg_code)
                if row:
                    for k in ('zenodo_json_url', 'zenodo_json_size',
                              'zenodo_light_gpkg_url', 'zenodo_light_gpkg_size',
                              'zenodo_full_gpkg_url', 'zenodo_full_gpkg_size'):
                        if row.get(k) is not None:
                            merged[k] = row[k]
                    if row.get('_links'):
                        merged.setdefault('_links', row['_links'])
                return jsonify(merged)
        except Exception as e:
            log.warning('merged_kg_json %s: %s', kg_code, e)
    if idx is not None:
        try:
            result = idx.query_kg(kg_code)
            if result:
                return jsonify(result)
        except Exception as e:
            log.warning('index query_kg %s: %s', kg_code, e)
    return jsonify({'error': f'KG {kg_code} not found'}), 404


@app.route('/api/v1/kg/<kg_code>/history')
def api_kg_history(kg_code):
    """Per-KG processing history: merged-log lines mentioning this code
    (starts, one row per tile, warnings/errors, uploads, v2 upgrade +
    verify verdicts), flattened into a bounded ring in the primary's blob
    store (``kg_v2_store.kg_log``) from the live 24h ring + the long-term
    archive.  ``?limit=N`` newest rows; blocks of a parent are merged."""
    try:
        limit = int(request.args.get('limit', '0') or 0) or None
    except ValueError:
        limit = None
    import kg_docs as _kd
    rows = _kd.history(kg_code, limit=limit)
    return jsonify({'kg_code': kg_code, 'count': len(rows), 'history': rows})



def _parse_bbox_param(s):
    """Parse 'w,s,e,n' bbox string to tuple, or None."""
    if not s:
        return None
    try:
        parts = [float(x) for x in s.split(',')]
        if len(parts) == 4:
            return tuple(parts)
    except (ValueError, TypeError):
        pass
    return None


# === SECTION: Zenodo fetch progress (sync GPKG endpoints) ===

def _gpkg_wait_param(default: float = 25.0, cap: float = 120.0) -> float:
    """``?wait=S`` for the sync GPKG-backed ``/kg/<code>/*`` endpoints: how
    long to block on a cold Zenodo download before answering 202.  Default
    25 s (under typical proxy idle timeouts); ``wait=0`` = never block."""
    try:
        return max(0.0, min(cap, float(request.args.get('wait', default))))
    except (TypeError, ValueError):
        return default


def _fetch_in_progress_response(exc, kg_code: str, what: str):
    """202 Accepted for a GPKG that is still downloading from Zenodo.

    Body carries the live ``zenodo_fetch`` state (bytes, pct, MB/s, ETA,
    attempt) plus ``retry_after_s``; the same URL returns 200 once the file
    is local.  The download keeps running server-side regardless of the
    client, so polling is cheap and idempotent (single-flight)."""
    import zenodo_fetch
    st = dict(getattr(exc, 'state', {}) or {})
    eta = st.get('eta_s')
    retry = int(max(2, min(30, (eta or 10) / 4))) if st.get('status') == 'downloading' else 5
    body = {
        'status': 'fetching', 'kg_code': kg_code, 'resource': what,
        'message': st.get('detail') or f'{what} for KG {kg_code} is being downloaded from Zenodo',
        'fetch': {k: st.get(k) for k in ('status', 'label', 'bytes_done', 'bytes_total', 'pct',
                                         'rate_mbps', 'eta_s', 'elapsed_s', 'attempt', 'error')},
        'retry_after_s': retry,
        'poll': request.full_path.rstrip('?'),
        'zenodo': zenodo_fetch.stats(),
        'hint': 'Poll this URL (200 when ready); wait=0 returns immediately, wait=120 blocks longest; '
                'fleet-wide download state at /api/v1/zenodo/fetches',
    }
    resp = jsonify(body)
    resp.status_code = 202
    resp.headers['Retry-After'] = str(retry)
    if st.get('pct') is not None:
        resp.headers['X-Fetch-Progress'] = f"{st['pct']}%"
    return resp


@app.route('/api/v1/zenodo/fetches')
def api_zenodo_fetches():
    """Live view of every Zenodo product download on this host (both
    gunicorn workers, via sidecars) + the last completed ones and a
    throughput verdict.  ``?recent=N`` (default 10)."""
    import zenodo_fetch
    try:
        n = max(0, min(50, int(request.args.get('recent', 10))))
    except ValueError:
        n = 10
    return jsonify({
        'inflight': zenodo_fetch.inflight(),
        'recent': zenodo_fetch.recent()[:n],
        'stats': zenodo_fetch.stats(),
        'text': zenodo_fetch.text_line(),
    })


@app.route('/api/v1/kg/<kg_code>/segments')
def api_kg_segments(kg_code):
    """Segment polygons from the light GPKG.

    Params: bbox=w,s,e,n  type=t1,t2,...  limit=N  offset=N
    """
    try:
        idx = si.get_index()
        bbox = _parse_bbox_param(request.args.get('bbox'))
        type_str = request.args.get('type', '')
        type_filter = [t.strip() for t in type_str.split(',') if t.strip()] or None
        limit = min(int(request.args.get('limit', 500)), 5000)
        offset = int(request.args.get('offset', 0))
        result = idx.query_segments_detail(kg_code, bbox=bbox, type_filter=type_filter,
                                           limit=limit, offset=offset, wait=_gpkg_wait_param())
        if result is None:
            return jsonify({'error': f'No segment data available for KG {kg_code}'}), 404
        return jsonify(result)
    except FetchInProgress as fip:
        return _fetch_in_progress_response(fip, kg_code, 'segments (light GPKG)')
    except Exception as e:
        log.warning('api_kg_segments %s: %s', kg_code, e)
        return jsonify({'error': str(e)}), 500


# === SECTION: /api/v1/kg/<code>/heightfield — index-only gridded DTM estimate ===

def _grid25_product_version(grids) -> str | None:
    """Highest ``product_version`` among the v2 store metas of the grids' codes."""
    try:
        import kg_v2_store
        vs = [(kg_v2_store.get_meta(g['code']) or {}).get('product_version') for g in grids]
        vs = [v for v in vs if v]
        return max(vs, key=lambda v: tuple(int(x) for x in str(v).split('.'))) if vs else None
    except Exception:
        return None


_HEIGHTFIELD_CACHE = {}          # (kg, cell) -> (ts, payload)
_HEIGHTFIELD_CACHE_MAX = 400


def _grid25_for_kg(kg_code):
    """Decoded product-2.1 ``grid25`` sections for a parent KG (one entry per
    product code — split KGs have several blocks).  Reads only the small
    ``grid25`` store column (no document decode).  [] when none is 2.1."""
    import kg_v2_store as _kvs
    import v21_products as _v21
    out = []
    for code in _kvs.codes_for_parent(kg_code) or []:
        g = _kvs.get_grid25(code)
        if not g or not g.get('terrain'):
            continue
        try:
            import grid25_sample as _g25s
            t = _g25s.register(code, _v21.decode_terrain_grid25(g['terrain']))
            lc = _v21.decode_landcover_grid25(g['landcover']) if g.get('landcover') else None
        except Exception as e:  # noqa: BLE001
            log.warning('grid25 decode %s: %s', code, e)
            continue
        out.append({'code': code, 'terrain': t, 'landcover': lc})
    return out


def _grid25_sample(grid, E, N, *, bilinear=True):
    """Sample a decoded grid25 array dict at EPSG:3035 coords (arrays).
    Bilinear on the cell centres with nearest fallback where a neighbour is
    nodata; NaN outside the grid."""
    a = grid['elev'] if 'elev' in grid else grid['cls']
    cell = grid['cell_m']
    rows, cols = a.shape
    fx = (E - grid['x0']) / cell - 0.5          # cell-centre coordinates
    fy = (grid['y0'] - N) / cell - 0.5
    inside = (fx > -0.5) & (fx < cols - 0.5) & (fy > -0.5) & (fy < rows - 0.5)
    out = np.full(E.shape, np.nan, np.float32)
    if not inside.any():
        return out
    ci = np.clip(np.round(fx).astype(int), 0, cols - 1)
    ri = np.clip(np.round(fy).astype(int), 0, rows - 1)
    nearest = a[ri, ci].astype(np.float32)
    out[inside] = nearest[inside]
    if bilinear and a.dtype.kind == 'f':
        c0 = np.clip(np.floor(fx).astype(int), 0, cols - 1); c1 = np.clip(c0 + 1, 0, cols - 1)
        r0 = np.clip(np.floor(fy).astype(int), 0, rows - 1); r1 = np.clip(r0 + 1, 0, rows - 1)
        wx = np.clip(fx - c0, 0, 1); wy = np.clip(fy - r0, 0, 1)
        v00, v01, v10, v11 = a[r0, c0], a[r0, c1], a[r1, c0], a[r1, c1]
        bil = (v00 * (1 - wx) * (1 - wy) + v01 * wx * (1 - wy)
               + v10 * (1 - wx) * wy + v11 * wx * wy)
        ok = inside & np.isfinite(bil)
        out[ok] = bil[ok]
    return out


def _heightfield_from_grid25(kg_code, grids, w, s, e, n, cell, want_landcover):
    """Product-2.1 fast path: resample ``terrain.grid25`` (EPSG:3035, 25 m)
    onto the lon/lat output grid the IDW path uses.  Returns payload or None."""
    import pyproj
    cell = max(25, cell)
    lat0 = (s + n) / 2.0
    mx = 111320.0 * _math.cos(_math.radians(lat0))
    my = 110540.0
    cols = int(_math.ceil((e - w) * mx / cell)) + 1
    rows = int(_math.ceil((n - s) * my / cell)) + 1
    if cols * rows > 250_000:
        return {'error': 'grid too large; increase cell'}, 400
    gx = w + (np.arange(cols) * cell) / mx
    gy = n - (np.arange(rows) * cell) / my
    LON, LAT = np.meshgrid(gx, gy)
    tx = pyproj.Transformer.from_crs('EPSG:4326', 'EPSG:3035', always_xy=True)
    E, N = tx.transform(LON.ravel(), LAT.ravel())
    E = np.asarray(E); N = np.asarray(N)
    Z = np.full(E.shape, np.nan, np.float32)
    LC = np.zeros(E.shape, np.int16) if want_landcover else None
    from grid25_sample import merge
    Z = merge([g['terrain'] for g in grids], E, N)
    for g in grids:
        if want_landcover and g.get('landcover'):
            c = _grid25_sample(g['landcover'], E, N, bilinear=False)
            f2 = (LC == 0) & np.isfinite(c)
            LC[f2] = c[f2].astype(np.int16)
    Z = Z.reshape(rows, cols)
    zr = np.round(Z, 1)
    zl = [[None if not np.isfinite(v) else float(v) for v in row] for row in zr]
    fin = Z[np.isfinite(Z)]
    payload = {
        'kg_code': kg_code, 'bbox': [w, s, e, n], 'cell_m': cell,
        'cols': cols, 'rows': rows, 'origin': 'nw', 'rows_major_north_to_south': True,
        'elev_min': float(fin.min()) if fin.size else None,
        'elev_max': float(fin.max()) if fin.size else None,
        'samples': int(sum(int(np.isfinite(g['terrain']['elev']).sum()) for g in grids)),
        'product_codes': [g['code'] for g in grids],
        'product_version': _grid25_product_version(grids),
        'source': 'dtm_grid25_v2.1',
        'source_detail': '25 m block means of BEV ALS DTM 1 m (CC BY 4.0, bearbeitet), '
                         'bilinear-resampled from the v2.1+ product terrain.grid25',
        'null_cells': int(np.isnan(Z).sum()),
        'z': zl,
    }
    if want_landcover:
        legend = {}
        for g in grids:
            if g.get('landcover'):
                legend.update(g['landcover']['legend'])
        payload['landcover'] = [[int(v) for v in row] for row in LC.reshape(rows, cols)]
        payload['landcover_legend'] = legend
        payload['landcover_source'] = 'dominant v2 segment class per 25 m cell (landcover.grid25), nearest'
    return payload, 200


@app.route('/api/v1/kg/<kg_code>/landcover')
def api_kg_landcover(kg_code):
    """Product-2.1 ``landcover.grid25`` for a KG — the dominant v2 segment
    class per 25 m cell, native EPSG:3035 grid, one block per product code.

    Returns ``{kg_code, product_version:"2.1", grids:[{code, x0, y0, cell_m,
    cols, rows, origin:'nw', crs:'EPSG:3035', legend:{code:type},
    cls:[[int]], cover_frac:[[0..1]]}]}``; 404 when the KG has no 2.1
    product yet (``?fallback`` is deliberately absent — use
    ``/heightfield?landcover=1`` for a lon/lat grid).  Data: BEV ALS/DOP
    (CC BY 4.0, bearbeitet) + Copernicus via the v2 segmenter."""
    try:
        grids = _grid25_for_kg(kg_code)
        grids = [g for g in grids if g.get('landcover')]
        if not grids:
            return jsonify({'error': f'KG {kg_code} has no product-2.1 landcover grid yet'}), 404
        out = []
        for g in grids:
            lc = g['landcover']
            out.append({'code': g['code'], 'x0': lc['x0'], 'y0': lc['y0'], 'cell_m': lc['cell_m'],
                        'cols': lc['cols'], 'rows': lc['rows'], 'origin': 'nw', 'crs': 'EPSG:3035',
                        'legend': lc['legend'], 'cls': lc['cls'].tolist(),
                        'cover_frac': np.round(lc['cover_frac'], 2).tolist()})
            # 2.2 adds per-cell woody / tree / apex-inventory canopy fractions
            for k in ('woody_frac', 'tree_frac', 'canopy_frac'):
                if lc.get(k) is not None:
                    out[-1][k] = np.round(np.asarray(lc[k], dtype=float), 2).tolist()
        return jsonify({'kg_code': kg_code, 'product_version': _grid25_product_version(grids),
                        'grids': out,
                        'source': 'landcover.grid25 — dominant v2 segment class per 25 m cell; '
                                  'woody_frac/tree_frac/canopy_frac present for 2.2+ products'})
    except Exception as e:
        log.warning('api_kg_landcover %s: %s', kg_code, e)
        return jsonify({'error': str(e)}), 500


@app.route('/api/v1/kg/<kg_code>/heightfield')
def api_kg_heightfield(kg_code):
    """Fast (<100 ms) gridded terrain estimate for a KG — index only, no raster.

    Interpolates (IDW, k nearest) the pre-indexed sample points from
    `kg_buildings` (centroid_dtm_m — dense in settlements) onto a regular
    lon/lat grid covering the KG bbox. Meant for game-style 2.5D relief
    (browser map clients), NOT survey use: coarse accuracy.

    Params: cell=N   grid spacing in metres (default 50, min 20, max 500)
            k=N      IDW neighbours (default 8; IDW path only)
            landcover=1  also return ``landcover:[[code]]`` + legend (2.1 only)
    Returns {kg_code, bbox:[w,s,e,n], cell_m, cols, rows, elev_min, elev_max,
             origin:'nw', rows_major_north_to_south:true,
             z:[[…]]  (rows of floats, null where no data within 3 km),
             samples:N, source}

    **Product 2.1 fast path**: when the primary store holds ``terrain.grid25``
    for the KG (``source:"dtm_grid25_v2.1"``) the field is a bilinear resample
    of true 25 m DTM block means — no nulls inside the KG, forest/alpine
    included; ``cell`` is floored at 25.  Otherwise the legacy IDW estimate
    over indexed building centroids (``source:"idw_index"``).
    """
    try:
        cell = max(20, min(500, int(request.args.get('cell', 50))))
        k = max(1, min(32, int(request.args.get('k', 8))))
        want_lc = request.args.get('landcover', '').lower() in ('1', 'true', 'yes')
        ck = (kg_code, cell, k, want_lc)
        hit = _HEIGHTFIELD_CACHE.get(ck)
        if hit and time.time() - hit[0] < 3600:
            return jsonify(hit[1])
        idx = si.get_index()
        c = idx._conn()
        kg = c.execute('SELECT min_lon,min_lat,max_lon,max_lat,elevation_min_m,'
                       'elevation_max_m,processed FROM kg WHERE kg_code=?',
                       (kg_code,)).fetchone()
        if not kg:
            return jsonify({'error': f'unknown KG {kg_code}'}), 404
        w, s, e, n, emin, emax, processed = kg
        try:
            grids = _grid25_for_kg(kg_code)
        except Exception as _ge:  # noqa: BLE001
            log.warning('heightfield grid25 %s: %s', kg_code, _ge)
            grids = []
        if grids:
            payload, status = _heightfield_from_grid25(kg_code, grids, w, s, e, n, cell, want_lc)
            if status != 200:
                return jsonify(payload), status
            payload['kg_elev_min'] = emin; payload['kg_elev_max'] = emax
            if len(_HEIGHTFIELD_CACHE) >= _HEIGHTFIELD_CACHE_MAX:
                _HEIGHTFIELD_CACHE.pop(next(iter(_HEIGHTFIELD_CACHE)))
            _HEIGHTFIELD_CACHE[ck] = (time.time(), payload)
            return jsonify(payload)
        pts = c.execute('SELECT centroid_lon,centroid_lat,centroid_dtm_m FROM kg_buildings '
                         'WHERE kg_code=? AND centroid_dtm_m IS NOT NULL', (kg_code,)).fetchall()
        if len(pts) < 3:
            return jsonify({'error': f'KG {kg_code} has no indexed elevation samples',
                            'processed': bool(processed)}), 404
        P = np.asarray(pts, dtype=np.float64)
        lat0 = (s + n) / 2.0
        mx = 111320.0 * _math.cos(_math.radians(lat0))   # m per deg lon
        my = 110540.0                                  # m per deg lat
        cols = int(_math.ceil((e - w) * mx / cell)) + 1
        rows = int(_math.ceil((n - s) * my / cell)) + 1
        if cols * rows > 250_000:
            return jsonify({'error': 'grid too large; increase cell'}), 400
        gx = w + (np.arange(cols) * cell) / mx
        gy = n - (np.arange(rows) * cell) / my          # north → south
        # sample coords in metres
        sx = (P[:, 0] - w) * mx
        sy = (n - P[:, 1]) * my
        sz = P[:, 2]
        GX, GY = np.meshgrid((gx - w) * mx, (n - gy) * my)
        q = np.stack([GX.ravel(), GY.ravel()], axis=1)
        try:
            from scipy.spatial import cKDTree
            tree = cKDTree(np.stack([sx, sy], axis=1))
            kk = min(k, len(sz))
            d, i = tree.query(q, k=kk, distance_upper_bound=3000.0)
            if kk == 1:
                d = d[:, None]; i = i[:, None]
            valid = np.isfinite(d)
            i = np.where(valid, i, 0)
            wgt = np.where(valid, 1.0 / (np.maximum(d, 1.0) ** 2), 0.0)
            num = (wgt * sz[i]).sum(1)
            den = wgt.sum(1)
            z = np.where(den > 0, num / np.where(den > 0, den, 1), np.nan)
        except ImportError:  # brute force fallback (fine for <10k samples)
            d2 = ((q[:, None, 0] - sx[None]) ** 2 + (q[:, None, 1] - sy[None]) ** 2)
            kk = min(k, len(sz))
            i = np.argpartition(d2, kk - 1, axis=1)[:, :kk]
            dd = np.take_along_axis(d2, i, 1)
            wgt = 1.0 / np.maximum(dd, 1.0)
            wgt[dd > 3000.0 ** 2] = 0
            den = wgt.sum(1)
            z = np.where(den > 0, (wgt * sz[i]).sum(1) / np.where(den > 0, den, 1), np.nan)
        Z = z.reshape(rows, cols)
        zr = np.round(Z, 1)
        zl = [[None if not np.isfinite(v) else float(v) for v in row] for row in zr]
        fin = Z[np.isfinite(Z)]
        payload = {
            'kg_code': kg_code, 'bbox': [w, s, e, n], 'cell_m': cell,
            'cols': cols, 'rows': rows, 'origin': 'nw',
            'rows_major_north_to_south': True,
            'elev_min': float(fin.min()) if fin.size else None,
            'elev_max': float(fin.max()) if fin.size else None,
            'kg_elev_min': emin, 'kg_elev_max': emax,
            'samples': int(len(sz)), 'k': k,
            'source': 'idw_index',
            'source_detail': 'IDW over indexed building centroid DTM '
                             '(BEV ALS DTM 1 m, CC BY 4.0, bearbeitet); coarse accuracy',
            'z': zl,
        }
        if len(_HEIGHTFIELD_CACHE) >= _HEIGHTFIELD_CACHE_MAX:
            _HEIGHTFIELD_CACHE.pop(next(iter(_HEIGHTFIELD_CACHE)))
        _HEIGHTFIELD_CACHE[ck] = (time.time(), payload)
        return jsonify(payload)
    except Exception as e:
        log.warning('api_kg_heightfield %s: %s', kg_code, e)
        return jsonify({'error': str(e)}), 500


@app.route('/api/v1/kg/<kg_code>/layers')
def api_kg_layers(kg_code):
    """List available vector layers in a KG's GPKG.

    Params: variant=light|full (default: light)
    """
    try:
        idx = si.get_index()
        variant = request.args.get('variant', 'light')
        if variant not in ('light', 'full'):
            return jsonify({'error': 'variant must be light or full'}), 400
        result = idx.gpkg_layers(kg_code, variant=variant, wait=_gpkg_wait_param())
        if result is None:
            return jsonify({'error': f'No GPKG available for KG {kg_code}'}), 404
        return jsonify({'kg_code': kg_code, 'variant': variant, 'layers': result})
    except FetchInProgress as fip:
        return _fetch_in_progress_response(fip, kg_code, 'layers (GPKG)')
    except Exception as e:
        log.warning('api_kg_layers %s: %s', kg_code, e)
        return jsonify({'error': str(e)}), 500


# === SECTION: Geometry + parameter helpers ===

def _get_geometry():
    """Extract geometry from request. Supports JSON body, form data, file upload.

    Also validates each feature is within Austria and unions multiple features
    into a single convex-hull geometry.
    """
    if 'file' in request.files:
        f = request.files['file']
        content = f.read().decode('utf-8')
        features = geo_parse.parse_input(content)
    elif request.is_json:
        body = request.get_json()
        if 'geometry' in body:
            geom_input = body['geometry']
        elif 'type' in body:
            geom_input = body
        else:
            raise ValueError("JSON body must contain 'geometry' or be a valid GeoJSON")
        features = geo_parse.parse_input(geom_input)
    elif request.form.get('geometry'):
        features = geo_parse.parse_input(request.form['geometry'])
    else:
        data = request.get_data(as_text=True)
        if data:
            features = geo_parse.parse_input(data)
        else:
            raise ValueError("No geometry provided. Send GeoJSON, KML, or coordinates.")

    # Complexity cap before any O(n log n) repair / union work on untrusted input.
    if len(features) > MAX_INPUT_FEATURES:
        raise ValueError(f"Too many features ({len(features)}); the maximum is {MAX_INPUT_FEATURES}.")
    try:
        import shapely as _shp_mod
        n_coords = sum(int(_shp_mod.get_num_coordinates(f['geometry'])) for f in features)
    except Exception:  # noqa: BLE001
        n_coords = 0
    if n_coords > MAX_INPUT_VERTICES:
        raise ValueError(f"Geometry too complex ({n_coords} vertices); the maximum is {MAX_INPUT_VERTICES}.")

    # Repair invalid input polygons (self-intersections, mis-ordered ring sets
    # where a hole is emitted as the exterior, etc.). Without this a caller can
    # get a confident answer computed on the wrong footprint — see the Jun 2026
    features = _repair_invalid_geometries(features)

    # Validate each feature is within Austria
    for feat in features:
        geo_parse.validate_austria_bounds(feat['geometry'])

    # Union multiple features into one
    if len(features) > 1:
        features = geo_parse.union_features(features)

    # Convert non-polygon geometries to polygon via buffer + union
    for feat in features:
        geom = feat['geometry']
        if geom.geom_type not in ('Polygon', 'MultiPolygon'):
            feat['geometry'] = _non_polygon_to_polygon(geom)

    return features


def _repair_invalid_geometries(features):
    """make_valid() any invalid input geometry; record what we did in `g`.

    Callers surface the record via `_geometry_meta()` so a consumer can tell
    a repaired footprint from a pristine one (`meta.geometry_repaired`).
    """
    from shapely.validation import explain_validity, make_valid
    from shapely.geometry import MultiPolygon as _MP, Polygon as _P
    from shapely.ops import unary_union as _uu

    notes = []
    out = []
    for feat in features:
        geom = feat.get('geometry')
        try:
            if geom is None or geom.is_empty or geom.is_valid:
                out.append(feat)
                continue
            reason = explain_validity(geom)
            fixed = make_valid(geom)
            # make_valid can return GeometryCollection / lines for degenerate
            # input — keep only the polygonal parts when any exist.
            if fixed.geom_type == 'GeometryCollection':
                polys = [gm for gm in fixed.geoms if gm.geom_type in ('Polygon', 'MultiPolygon')]
                if polys:
                    fixed = _uu(polys)
            if fixed.is_empty or fixed.geom_type not in ('Polygon', 'MultiPolygon'):
                # Nothing polygonal survived — fall back to buffer(0), then original.
                try:
                    b = geom.buffer(0)
                    fixed = b if (not b.is_empty and b.geom_type in ('Polygon', 'MultiPolygon')) else geom
                except Exception:
                    fixed = geom
            if fixed is not geom and not fixed.is_empty:
                feat = dict(feat)
                feat['geometry'] = fixed
                notes.append({
                    'name': feat.get('name'),
                    'reason': str(reason),
                    'area_before_sqm': None,
                    'geom_type': fixed.geom_type,
                })
        except Exception as e:  # never fail the request on a repair attempt
            log.warning('geometry repair failed: %s', e)
        out.append(feat)

    if notes:
        try:
            g._geometry_repairs = notes
        except Exception:
            pass
        log.info('repaired %d invalid input geometry(ies): %s',
                 len(notes), [n['reason'] for n in notes][:3])
    return out


def _geometry_meta():
    """Meta fields describing input-geometry repairs done by `_get_geometry()`.

    Empty dict when the input was already valid, so healthy responses are
    unchanged.
    """
    try:
        notes = getattr(g, '_geometry_repairs', None)
    except Exception:
        notes = None
    if not notes:
        return {}
    return {
        'geometry_repaired': True,
        'warnings': [
            f"input geometry invalid ({n['reason']}); repaired with make_valid() "
            f"before rasterising" for n in notes
        ],
    }


def _clean_polygon(geom, min_hole_area=500, min_part_area=100):
    """Remove small holes and tiny polygon slivers from a geometry (metric CRS)."""
    from shapely.geometry import Polygon as ShpPolygon, MultiPolygon as ShpMultiPolygon
    if geom.geom_type == 'Polygon':
        kept = [h for h in geom.interiors if ShpPolygon(h).area >= min_hole_area]
        return ShpPolygon(geom.exterior, kept)
    elif geom.geom_type == 'MultiPolygon':
        parts = [_clean_polygon(p, min_hole_area, min_part_area)
                 for p in geom.geoms if p.area >= min_part_area]
        if not parts:
            return geom
        return parts[0] if len(parts) == 1 else ShpMultiPolygon(parts)
    return geom


def _non_polygon_to_polygon(geom):
    """Convert non-polygon geometry to Polygon.

    For lines: polygonize the network, union, buffer to close gaps, simplify.
    For points: buffer 10m.
    Falls back to convex hull on error.
    """
    from shapely.ops import transform as shp_transform, linemerge, polygonize, unary_union
    import pyproj

    try:
        to_m = pyproj.Transformer.from_crs('EPSG:4326', 'EPSG:3035', always_xy=True).transform
        to_ll = pyproj.Transformer.from_crs('EPSG:3035', 'EPSG:4326', always_xy=True).transform

        if geom.geom_type in ('LineString', 'MultiLineString'):
            # Polygonize the line network first
            merged_lines = linemerge(geom)
            polys = list(polygonize(merged_lines))
            if polys:
                result = unary_union(polys)
                # Project to metric; gently close road-width gaps while
                # preserving boundary detail: expand 5m to bridge narrow
                # road gaps, remove small holes (< 2000 m² = road strips),
                # then shrink back and lightly simplify.
                result_m = shp_transform(to_m, result)
                result_m = result_m.buffer(5)
                result_m = _clean_polygon(result_m, min_hole_area=2000)
                result_m = result_m.buffer(-5)
                result_m = _clean_polygon(result_m, min_hole_area=500)
                result_m = result_m.simplify(0.5)
                result = shp_transform(to_ll, result_m)
                if result.geom_type in ('Polygon', 'MultiPolygon') and not result.is_empty:
                    n_verts = (len(result.exterior.coords) if result.geom_type == 'Polygon'
                               else sum(len(p.exterior.coords) for p in result.geoms))
                    log.info("_parse_geometry: polygonize+union %s → %s (%d polygonized, %d vertices)",
                             geom.geom_type, result.geom_type, len(polys), n_verts)
                    return result

            # Polygonize failed — buffer lines directly
            geom_m = shp_transform(to_m, geom)
            result_m = geom_m.buffer(10).simplify(1)
            result = shp_transform(to_ll, result_m)
            if result.geom_type in ('Polygon', 'MultiPolygon') and not result.is_empty:
                log.info("_parse_geometry: line buffer fallback %s → %s", geom.geom_type, result.geom_type)
                return result
        else:
            # Points/other: buffer 10m
            geom_m = shp_transform(to_m, geom)
            result_m = geom_m.buffer(10).simplify(1)
            result = shp_transform(to_ll, result_m)
            if result.geom_type in ('Polygon', 'MultiPolygon') and not result.is_empty:
                log.info("_parse_geometry: buffer %s → %s", geom.geom_type, result.geom_type)
                return result
    except Exception:
        log.warning("_parse_geometry: polygonize/buffer failed, falling back", exc_info=True)

    hull = geom.convex_hull
    if hull.geom_type == 'Polygon' and not hull.is_empty:
        return hull
    return geom.buffer(0.001)


def _get_params():
    params = {}
    if request.is_json:
        body = request.get_json()
        params = {k: v for k, v in body.items()
                  if k not in ('geometry', 'type', 'features', 'coordinates')}
    for key in ('dataset', 'date_a', 'date_b', 'dates',
                'min_height', 'max_height', 'min_area', 'min_change',
                'object_types', 'resolution', 'format',
                'include_ortho', 'include_temporal',
                'include_copernicus',
                'include_hansen', 'include_infra', 'mark_uncertain', 'color_mode', 'types',
                'ortho_year', 'min_object_size',
                'felz_scale', 'rag_threshold', 'groups',
                'include_dtm', 'include_dsm', 'include_segments', 'include_segments_vector',
                'ortho_years', 'raster_layers',
                'top_n_classes', 'top_n_objects', 'min_height_m',
                'layer', 'min_zoom', 'max_zoom',
                'share_id',
                'min_tree_height', 'crown_radius_a', 'crown_radius_b',
                'smooth_sigma', 'crown_cap_factor', 'max_crown_area',
                'match_radius_m', 'felling_min_drop_m', 'growth_eps_m',
                'min_patch_sqm', 'crown_geometry', 'crown_min_area',
                'key_property', 'include_trees',
                'height_min', 'height_max', 'height_op',
                # v2/v3 tree service
                'fallback_live', 'stand_context', 'min_tree_likelihood',
                'detection_mode', 'reject_nonforest', 'merge_by_key',
                'include_records', 'h_dom_basis', 'min_apex_prominence_m',
                'legacy_ids', 'tree_id_v2', 'include_edge', 'date_b', 'source',
                'model'):
        val = request.args.get(key)
        if val is not None:
            params[key] = val
    if _public_request():
        _public_params(params)
    return params


def _validate_area(geom_3035, public: bool | None = None):
    area = geom_3035.area
    cap = MAX_AREA_SQM
    if public or (public is None and _public_request()):
        cap = min(cap, PUBLIC_KEYED_MAX_AREA_SQM if _public_keyed() else PUBLIC_MAX_AREA_SQM)
    if area > cap:
        raise ValueError(
            f"The selected area is too large ({area/1e6:.1f} km²). "
            f"Please choose a smaller region — the maximum allowed is "
            f"{cap/1e6:.0f} km²."
        )


def _error(msg, code=400):
    return jsonify({"error": str(msg)}), code


def _v2_model_meta(model: str) -> dict:
    """segv2 model provenance for response meta (only when model == 'v2')."""
    if model != 'v2':
        return {}
    try:
        from segv2.model_v2 import get_model
        m = get_model().meta or {}
        cv = m.get('cv_metrics')
        return {
            "v2_trained_at": m.get('trained_at'),
            "v2_n_train": m.get('n_train'),
            "v2_cv_macro_f1": round(cv, 3) if isinstance(cv, (int, float)) else cv,
            "v2_classes": m.get('classes'),
        }
    except Exception:
        return {}


def _rf_model_meta(load: bool = True) -> dict:
    """Return RF model version info for response metadata.

    ``load=False`` (product-backed answers, which never run the RF) reads the
    meta JSON only unless the model is already resident: ``get_classifier()``
    would otherwise pull the 380 MB joblib (~700 MB RSS) into *every* srv
    worker just to fill four metadata fields.
    """
    try:
        import learned_classifier as lc
        if not load and lc._cached_classifier is None:
            mp = lc.BEST_META_PATH if lc.BEST_META_PATH.exists() else lc.META_PATH
            if not mp.exists():
                return {}
            m = json.loads(mp.read_text())
            return {
                "rf_trained_at": m.get("trained_at", ""),
                "rf_n_kgs": m.get("n_kgs", 0),
                "rf_oob": round(float(m.get("oob_score", 0) or 0), 4),
                "rf_n_train": m.get("n_train", 0),
            }
        clf = lc.get_classifier()
        if clf.is_trained:
            return {
                "rf_trained_at": clf.trained_at,
                "rf_n_kgs": clf.n_kgs,
                "rf_oob": round(clf.oob_score, 4),
                "rf_n_train": clf.n_train,
            }
    except Exception:
        pass
    return {}


def _try_read_ortho(data: dict) -> tuple:
    """Attempt to read RGB+NIR ortho aligned to ALS data.

    Returns (rgb, spectral) or (None, None).  *spectral* will include
    an ``"ndvi"`` key when NIR is available from an RGBI operate.
    """
    try:
        import ortho_io
        rgb, nir = ortho_io.read_ortho_for_als(data)
        spectral = ortho_io.compute_spectral_indices(rgb, nir=nir)
        # Add raw bands for object_segmentation fused gradient + classification
        if rgb is not None:
            spectral["red"] = rgb[0].astype(np.float32)
            spectral["green"] = rgb[1].astype(np.float32)
            spectral["blue"] = rgb[2].astype(np.float32)
        if nir is not None:
            spectral["nir"] = nir.astype(np.float32)
        return rgb, spectral
    except Exception as e:
        log.warning("Ortho read failed (non-fatal): %s", e)
        return None, None


def _try_copernicus(geom_wgs84, *, ndvi=True, landcover=True, sar=False,
                    harmonics=False, year: int = 2023) -> dict | None:
    """Attempt to fetch Copernicus data for a geometry.

    Always tries the tile cache (local files + Zenodo) first.  Falls back
    to the live openEO API only when cache misses AND the Austria processor
    is not running (to avoid credential conflicts).

    Parameters
    ----------
    year : int
        Observation year.  NDVI composite and SAR backscatter are fetched
        for the growing season (Apr–Sep) of this year.
    """
    bbox = geom_wgs84.bounds  # (minx, miny, maxx, maxy)
    bbox_dict = {"west": bbox[0], "south": bbox[1], "east": bbox[2], "north": bbox[3]}

    # --- Fast path: serve from tile cache (local + Zenodo) ---
    cached = _try_copernicus_cached(bbox_dict, ndvi=ndvi, landcover=landcover,
                                    sar=sar, harmonics=harmonics, year=year)
    if cached is not None:
        return cached

    # Cache miss — need live API.  Block if processor is running.
    if _is_processor_running():
        log.info('Copernicus cache miss — skipping (processor running)')
        return None

    # --- Slow path: live openEO API ---
    try:
        import copernicus
        result = {}
        if ndvi:
            try:
                ndvi_data = copernicus.get_ndvi_composite(bbox_dict, year=year)
                result["ndvi"] = ndvi_data["ndvi"]
                result["transform"] = ndvi_data["transform"]
                result["crs"] = ndvi_data["crs"]
            except Exception as e:
                log.warning("Copernicus NDVI failed: %s", e)
        if landcover:
            try:
                lc = copernicus.get_land_cover(bbox_dict)
                result["landcover"] = lc
            except Exception as e:
                log.warning("Copernicus land cover failed: %s", e)
        if sar:
            try:
                sar_start = f"{year}-06-01"
                sar_end   = f"{year}-09-30"
                sar_data = copernicus.get_sar_backscatter(bbox_dict, sar_start, sar_end)
                result["vv"] = sar_data["vv"]
                result["vh"] = sar_data["vh"]
                result["sar_transform"] = sar_data["transform"]
                result["sar_crs"] = sar_data["crs"]
            except Exception as e:
                log.warning("Copernicus SAR failed: %s", e)
        if harmonics:
            try:
                import ndvi_harmonics
                harm = ndvi_harmonics.get_harmonic_features(bbox_dict, year=year)
                if harm:
                    result["harmonics"] = harm
                    log.info("NDVI harmonics: mean amp=%.3f",
                             float(np.nanmean(harm.get("h_amplitude", [0]))))
            except Exception as e:
                log.warning("NDVI harmonics failed: %s", e)
        return result if result else None
    except ImportError:
        log.info("Copernicus module not available")
        return None
    except Exception as e:
        log.warning("Copernicus data failed: %s", e)
        return None


def _try_copernicus_cached(bbox_dict: dict, *, ndvi=True, landcover=True,
                           sar=False, harmonics=False,
                           year: int = 2023) -> dict | None:
    """Serve Copernicus data from tile cache (local + Zenodo) only.

    Reads per-cell (0.1°) cached tiles and mosaics them if the request
    spans multiple cells.  Returns None on any miss so the caller can
    fall back to the live API.
    """
    try:
        from tile_cache import CopernicusTileCache
        cache = CopernicusTileCache()

        if not cache.has_cached(bbox_dict, ndvi=ndvi, landcover=landcover,
                                sar=sar, harmonics=harmonics, year=year):
            return None

        log.info("Copernicus serving from tile cache")
        result = {}
        if ndvi:
            d = cache.read_cached_product(bbox_dict, "ndvi", year=year)
            if d and "ndvi" in d:
                result["ndvi"] = d["ndvi"]
                result["transform"] = d["transform"]
                result["crs"] = d["crs"]
            else:
                return None
        if landcover:
            d = cache.read_cached_product(bbox_dict, "worldcover", year=year)
            if d:
                result["landcover"] = d
            else:
                return None
        if sar:
            d = cache.read_cached_product(bbox_dict, "sar", year=year)
            if d and "vv" in d:
                result["vv"] = d["vv"]
                result["vh"] = d["vh"]
                result["sar_transform"] = d["transform"]
                result["sar_crs"] = d["crs"]
            else:
                return None
        if harmonics:
            d = cache.read_cached_product(bbox_dict, "harmonics", year=year)
            if d:
                result["harmonics"] = d
            else:
                return None
        return result if result else None
    except Exception as e:
        log.debug("Copernicus cache read failed: %s", e)
        return None


def _try_hansen(geom_wgs84, transform, shape) -> dict | None:
    """Attempt to load Hansen forest prior for segment_and_classify."""
    try:
        bbox = geom_wgs84.bounds
        return hansen.get_forest_prior(bbox, transform, shape)
    except Exception as e:
        log.warning("Hansen prior failed: %s", e)
        return None


def _clear_raster_caches():
    """Delete cached .npz / .tif / batch dirs to reclaim memory after training."""
    import pathlib, shutil
    cleared = 0
    for cache_dir in [
        pathlib.Path("/tmp/copernicus_cache"),
        pathlib.Path("/tmp/hansen_cache"),
    ]:
        if cache_dir.exists():
            for f in cache_dir.iterdir():
                try:
                    if f.is_dir():
                        shutil.rmtree(f)
                    else:
                        f.unlink()
                    cleared += 1
                except Exception:
                    pass
    if cleared:
        log.info("Cleared %d cached raster entries after training", cleared)


# === SECTION: /api/v1/elevation endpoint ===

@app.route('/api/v1/elevation', methods=['POST'])
def elevation():
    try:
        t0 = time.time()
        features = _get_geometry()
        params = _get_params()
        dataset = params.get('dataset', ti.DEFAULT_DATASET)

        result_features = []
        for feat in features:
            geom = feat['geometry']
            geom_3035 = ti.geometry_to_3035(geom)

            if geom.geom_type == 'Point':
                e, n = geom_3035.coords[0][:2]
                bounds = (e - 5, n - 5, e + 5, n + 5)
                dsm_data, tf, _ = raster_io.read_window_bbox('DSM', *bounds, dataset, pad=0)
                dtm_data, _, _ = raster_io.read_window_bbox('DTM', *bounds, dataset, pad=0)
                row = max(0, min(int((tf.f - n) / abs(tf.e)), dsm_data.shape[0]-1))
                col = max(0, min(int((e - tf.c) / tf.a), dsm_data.shape[1]-1))
                dsm_val = round(float(dsm_data[row, col]), 2)
                dtm_val = round(float(dtm_data[row, col]), 2)
                props = dict(feat.get('properties', {}))
                props['dsm_elevation_m'] = dsm_val
                props['dtm_elevation_m'] = dtm_val
                props['object_height_m'] = round(float(dsm_val - dtm_val), 2)
                # Add DSM altitude as Z coordinate
                geom_z = Point(geom.x, geom.y, dsm_val)
                result_features.append({"type": "Feature", "properties": props, "geometry": mapping(geom_z)})

            elif geom.geom_type in ('LineString', 'MultiLineString'):
                _validate_area(geom_3035.buffer(10))
                coords_3035 = list(geom_3035.coords) if geom.geom_type == 'LineString' else \
                    [c for ls in geom_3035.geoms for c in ls.coords]
                bounds = geom_3035.bounds
                dsm_data, tf, _ = raster_io.read_window_bbox('DSM', *bounds, dataset)
                dtm_data, _, _ = raster_io.read_window_bbox('DTM', *bounds, dataset)
                enriched_coords = []
                coords_wgs_3d = []
                for e, n in coords_3035:
                    row = max(0, min(int((tf.f - n) / abs(tf.e)), dsm_data.shape[0]-1))
                    col = max(0, min(int((e - tf.c) / tf.a), dsm_data.shape[1]-1))
                    dsm_val = round(float(dsm_data[row, col]), 2)
                    dtm_val = round(float(dtm_data[row, col]), 2)
                    pt_wgs = ti.geometry_from_3035(Point(e, n))
                    enriched_coords.append({
                        "lon": round(pt_wgs.x, 8), "lat": round(pt_wgs.y, 8),
                        "dsm_elevation_m": dsm_val,
                        "dtm_elevation_m": dtm_val,
                        "object_height_m": round(float(dsm_val - dtm_val), 2),
                    })
                    coords_wgs_3d.append((round(pt_wgs.x, 8), round(pt_wgs.y, 8), dsm_val))
                props = dict(feat.get('properties', {}))
                props['elevation_profile'] = enriched_coords
                props['dsm_elevation_min'] = min(p['dsm_elevation_m'] for p in enriched_coords)
                props['dsm_elevation_max'] = max(p['dsm_elevation_m'] for p in enriched_coords)
                # Return geometry with DSM altitude as Z coordinate
                geom_z = SLineString(coords_wgs_3d)
                result_features.append({"type": "Feature", "properties": props, "geometry": mapping(geom_z)})

            else:
                _validate_area(geom_3035)
                data = raster_io.read_dtm_dsm(geom_3035, dataset)
                dtm_valid = data['dtm'][data['mask']]
                dsm_valid = data['dsm'][data['mask']]
                ndsm_valid = data['ndsm'][data['mask']]
                props = dict(feat.get('properties', {}))
                for name, arr in [('dsm_elevation', dsm_valid), ('dtm_elevation', dtm_valid), ('object_heights', ndsm_valid)]:
                    props[name] = {'min': round(float(np.nanmin(arr)), 2), 'max': round(float(np.nanmax(arr)), 2), 'mean': round(float(np.nanmean(arr)), 2)}
                props['area_sqm'] = int(np.sum(data['mask']))
                # Add mean DSM altitude as Z coordinate on polygon exterior
                dsm_mean = round(float(np.nanmean(dsm_valid)), 2)
                geom_dict = mapping(geom)
                if geom_dict.get('type') == 'Polygon' and geom_dict.get('coordinates'):
                    geom_dict['coordinates'] = tuple(
                        tuple((x, y, dsm_mean) for x, y, *_ in ring)
                        for ring in geom_dict['coordinates']
                    )
                result_features.append({"type": "Feature", "properties": props, "geometry": geom_dict})

        return jsonify({"type": "FeatureCollection", "features": result_features,
                        "meta": {"dataset": dataset, "processing_time_s": round(time.time()-t0, 2),
                                 **_geometry_meta()}})
    except ValueError as e:
        return _error(str(e))
    except Exception as e:
        log.error(traceback.format_exc())
        return _error(f"Internal error: {e}", 500)


# === SECTION: /api/v1/terrain endpoint ===

@app.route('/api/v1/terrain', methods=['POST'])
def terrain():
    try:
        t0 = time.time()
        features = _get_geometry()
        params = _get_params()
        dataset = params.get('dataset', ti.DEFAULT_DATASET)
        results = []
        for feat in features:
            geom = feat['geometry']
            geom_3035 = ti.geometry_to_3035(geom)
            _validate_area(geom_3035.buffer(10) if geom.geom_type == 'Point' else geom_3035)
            if geom.geom_type == 'Point':
                geom_3035 = geom_3035.buffer(50)
            dtm_data, mask, tf, crs = raster_io.read_masked('DTM', geom_3035, dataset)
            terrain_stats = ta.characterise_terrain(dtm_data, mask)
            props = dict(feat.get('properties', {}))
            props['terrain'] = terrain_stats
            results.append({"type": "Feature", "properties": props, "geometry": mapping(feat['geometry'])})
        return jsonify({"type": "FeatureCollection", "features": results,
                        "meta": {"dataset": dataset, "processing_time_s": round(time.time()-t0, 2),
                                 **_geometry_meta()}})
    except ValueError as e:
        return _error(str(e))
    except Exception as e:
        log.error(traceback.format_exc())
        return _error(f"Internal error: {e}", 500)





# === SECTION: /api/v1/segment endpoint (async segmentation pipeline) ===

@app.route('/api/v1/segment', methods=['POST'])
def segment_objects():
    """Watershed-based object segmentation and classification.

    Fused gradient → Felzenszwalb → RAG merge → per-object features → classify → group.
    Returns individual objects (tree, roof, road_surface, …) AND groups (forest, building, …).

    When async=true is passed, returns 202 immediately with {task_id, status: 'running'}.
    Poll /api/v1/segment/progress?task_id=... for status.
    Fetch /api/v1/segment/result?task_id=... when done.
    """
    task_id = request.args.get('task_id', '')
    run_async = str(request.args.get('async', 'false')).lower() in ('true', '1', 'yes')

    # Parse request data upfront (must happen in request context)
    try:
        features = _get_geometry()
        params = _get_params()
    except Exception as e:
        return _error(str(e))

    # Carry any input-geometry repair notes into the (possibly async) response
    params['_geometry_meta'] = _geometry_meta()

    # Capture raw geometry text for auto-save share recovery
    geometry_text = ''
    try:
        from shapely.geometry import mapping
        if features:
            geom_dict = mapping(features[0]['geometry'])
            geometry_text = json.dumps(geom_dict)
    except Exception:
        pass

    if run_async:
        # Area cap up front (same check _segment_core repeats per feature) so an
        # oversized request is a 400 now, not a 202 + a worker that errors later.
        try:
            for _f in features:
                _g = shape(_f['geometry']) if isinstance(_f.get('geometry'), dict) else _f['geometry']
                _g3035 = ti.geometry_to_3035(_g)
                if _g.geom_type == 'Point':
                    _g3035 = _g3035.buffer(100)
                _validate_area(_g3035, public=bool(params.get('_public')))
        except ValueError as e:
            return _error(str(e))
        task_id = _accept_task_id(task_id)
        _mark_public_task(task_id)
        # Queue check: reject early if too many waiting
        with _TASK_QUEUE_LOCK:
            if _TASK_QUEUE_SIZE >= MAX_QUEUE_SIZE:
                return _error('Server busy — too many tasks queued. Try again in a few minutes.', 503)
        _progress_start(task_id)
        _save_task_request(task_id, 'segment', features, params, geometry_text)
        _cleanup_old_results()
        thread = threading.Thread(
            target=_segment_worker,
            args=(task_id, features, params, geometry_text),
            daemon=True,
        )
        thread.start()
        return jsonify({"task_id": task_id, "status": "running", "queued": _TASK_QUEUE_SIZE}), 202

    return _segment_sync(task_id, features, params)


def _segment_worker(task_id: str, features: list, params: dict, geometry_text: str = ''):
    """Background worker for async segment processing (queue-aware)."""
    global _TASK_QUEUE_SIZE
    with _TASK_QUEUE_LOCK:
        _TASK_QUEUE_SIZE += 1
    _progress_set(task_id, 'queued', f'Waiting for slot ({_TASK_QUEUE_SIZE} in queue)…')
    try:
        acquired = _TASK_SEMAPHORE.acquire(timeout=300)  # wait up to 5 min for a slot
        with _TASK_QUEUE_LOCK:
            _TASK_QUEUE_SIZE = max(0, _TASK_QUEUE_SIZE - 1)
        if not acquired:
            _progress_error(task_id, 'Server busy — timed out waiting in queue. Try again later.')
            return
        try:
            _bind_fetch_progress(task_id)
            with _public_slot_ctx(params):
                resp = _segment_core(task_id, features, params)
            _store_result(task_id, resp)
            import gc; gc.collect()
            share_id = _auto_save_share(task_id, resp, geometry_text, params)
            _progress_done(task_id, auto_share_id=share_id)
            log.info("Async segment task %s completed (auto-share=%s)", task_id, share_id)
        except Exception as e:
            log.error("Async segment task %s failed: %s", task_id, traceback.format_exc())
            _progress_error(task_id, str(e))
        finally:
            _bind_fetch_progress('')
            _TASK_SEMAPHORE.release()
    except Exception as e:
        with _TASK_QUEUE_LOCK:
            _TASK_QUEUE_SIZE = max(0, _TASK_QUEUE_SIZE - 1)
        _progress_error(task_id, str(e))


def _unique_share_id(base_name: str, public: bool = False) -> str:
    """Return base_name if unused, otherwise append date + counter (e.g. MyArea-0415-2)."""
    candidate = base_name
    if not (_share_path(candidate, public)).exists():
        return candidate
    # Collision — append date stamp
    date_suffix = time.strftime('%m%d')
    candidate = f"{base_name}-{date_suffix}"
    if not (_share_path(candidate, public)).exists():
        return candidate
    # Still collides — add counter
    for i in range(2, 100):
        candidate = f"{base_name}-{date_suffix}-{i}"
        if not (_share_path(candidate, public)).exists():
            return candidate
    # Fallback
    return f"{base_name}-{date_suffix}-{int(time.time()) % 10000}"


def _auto_save_share(task_id: str, result: dict, geometry_text: str, params: dict):
    """Auto-save completed analysis as a share for recovery."""
    public = bool(params.get('_public'))
    try:
        # Check if onestop meta specifies a custom save name
        custom_name = None
        onestop_meta_path = _PROGRESS_DIR / f"{task_id}.onestop.json"
        if onestop_meta_path.exists():
            try:
                meta = json.loads(onestop_meta_path.read_text())
                custom_name = meta.get('params', {}).get('name', '')
                if custom_name:
                    custom_name = custom_name.strip().strip("'").strip('"')
            except Exception:
                pass
        if custom_name and _valid_share_id(custom_name):
            share_id = _unique_share_id(custom_name, public=public)
        else:
            share_id = f"auto-{task_id[:8]}"
        state = {
            'v': 1, 'center': [47.3, 15.3], 'zoom': 14,
            'endpoint': 'segment',
            'min_area': int(params.get('min_object_size', 30)),
            'ortho': str(params.get('include_ortho', 'true')).lower() in ('true', '1', 'yes'),
            'temporal': str(params.get('include_temporal', 'false')).lower() in ('true', '1', 'yes'),
            'copernicus': str(params.get('include_copernicus', 'false')).lower() in ('true', '1', 'yes'),
            'source': str(params.get('source', 'bev')),
            'hansen': str(params.get('include_hansen', 'false')).lower() in ('true', '1', 'yes'),
            'mark_uncertain': str(params.get('mark_uncertain', 'false')).lower() in ('true', '1', 'yes'),
            'geometry': geometry_text,
        }
        # Compute center from result bbox if available
        if result.get('features'):
            lats, lngs = [], []
            for f in result['features'][:100]:
                coords = f.get('geometry', {}).get('coordinates')
                if coords:
                    def _extract(c):
                        if isinstance(c, (list, tuple)) and len(c) >= 2 and isinstance(c[0], (int, float)):
                            lngs.append(c[0]); lats.append(c[1])
                        elif isinstance(c, (list, tuple)):
                            for x in c: _extract(x)
                    _extract(coords)
            if lats and lngs:
                state['center'] = [round(sum(lats)/len(lats), 6), round(sum(lngs)/len(lngs), 6)]
                state['zoom'] = 15

        name = custom_name if custom_name and _valid_share_id(custom_name) else f"Auto-save {time.strftime('%Y-%m-%d %H:%M')}"
        payload = {'state': state, 'result': result, 'name': name}

        # Tag one-stop shares with their onestop params for direct-download UX
        onestop_meta_path = _PROGRESS_DIR / f"{task_id}.onestop.json"
        if onestop_meta_path.exists():
            try:
                payload['onestop'] = json.loads(onestop_meta_path.read_text())
            except Exception:
                pass
        data_json = json.dumps(payload, separators=(',', ':'), sort_keys=True)
        data = gzip.compress(data_json.encode())

        _share_dir(public).mkdir(parents=True, exist_ok=True)
        (_share_path(share_id, public)).write_bytes(data)
        _share_evict()
        log.info("auto-save: saved share %s (%d KB)", share_id, len(data) // 1024)
        return share_id
    except Exception as e:
        log.error("auto-save failed: %s", e)
        return None


def _segment_sync(task_id: str, features: list, params: dict):
    """Synchronous segment processing (original behavior)."""
    try:
        resp = _segment_core(task_id, features, params)
        _progress_end(task_id)
        return jsonify(resp)
    except ValueError as e:
        _progress_end(task_id)
        return _error(str(e))
    except Exception as e:
        _progress_end(task_id)
        log.error(traceback.format_exc())
        return _error(f"Internal error: {e}", 500)


def _segment_core(task_id: str, features: list, params: dict) -> dict:
    """Core segment processing logic. Returns response dict."""
    def _prog(step, detail=''):
        if task_id:
            _progress_set(task_id, step, detail)

    t0 = time.time()
    if task_id:
        _progress_start(task_id)
    _prog('Parsing geometry')
    dataset = params.get('dataset', ti.DEFAULT_DATASET)
    min_object_size = int(params.get('min_object_size', 30))
    felz_scale = float(params.get('felz_scale', 150))
    rag_threshold = float(params.get('rag_threshold', 0.12))
    include_ortho = str(params.get('include_ortho', 'true')).lower() in ('true', '1', 'yes')
    include_temporal = str(params.get('include_temporal', 'false')).lower() in ('true', '1', 'yes')
    include_copernicus = str(params.get('include_copernicus', 'false')).lower() in ('true', '1', 'yes')
    include_hansen = str(params.get('include_hansen', 'false')).lower() in ('true', '1', 'yes')
    include_infra = str(params.get('include_infra', 'true')).lower() in ('true', '1', 'yes')
    mark_uncertain = str(params.get('mark_uncertain', 'false')).lower() in ('true', '1', 'yes')
    # classifier: 'v1' (deployed RF) | 'v2' (segv2 LightGBM); default from env
    seg_model = str(params.get('model', os.environ.get('SEG_MODEL_VERSION', 'v1'))).lower()
    if seg_model not in ('v1', 'v2'):
        seg_model = 'v1'
    type_filter = params.get('types', None)
    if isinstance(type_filter, str):
        type_filter = [t.strip() for t in type_filter.split(',')]
    group_filter = params.get('groups', None)
    if isinstance(group_filter, str):
        group_filter = [g.strip() for g in group_filter.split(',')]

    all_objects = []
    all_stats = None
    all_evaluation = None
    all_labels = None
    all_transform = None
    all_shape = None
    all_mask = None
    hansen_evaluation = None
    copernicus_missing = False  # set per feature below (copernicus_data is del'd early)
    # source: 'bev' (live BEV rasters, the default), 'auto' (frozen v2.x products when the
    # whole AOI has them, else live), 'product' (products only — error when none)
    source = str(params.get('source', 'bev')).lower()
    if source not in ('bev', 'auto', 'product'):
        source = 'bev'
    product_meta = {'source': 'bev'}
    product_warnings: list[str] = []

    for feat in features:
        geom = feat['geometry']
        geom_3035 = ti.geometry_to_3035(geom)
        if geom.geom_type == 'Point':
            geom_3035 = geom_3035.buffer(100)
        _validate_area(geom_3035, public=bool(params.get('_public')))

        # --- product path: the fleet already segmented this area (product_segments) ---
        prod = None
        auto_dec: dict = {}
        if source in ('auto', 'product'):
            import product_segments as _ps
            prod = _ps.build(geom_3035, mode=source, progress=_prog, decision=auto_dec)
        if prod is not None:
            data = {'mask': prod['mask'], 'transform': prod['transform'],
                    'shape': prod['shape'], 'ndsm': prod['ndsm']}
            result = {'objects': prod['objects'], 'labels': prod['labels'], 'stats': prod['stats'],
                      'evaluation': None}
            objects, labels = result['objects'], result['labels']
            hansen_evaluation = None
            copernicus_missing = False
            product_meta = {'source': 'product', 'product_codes': prod['codes'],
                            'product_version': prod['version'], 'product_frac': prod['product_frac'],
                            'product_obs_year': prod['obs_year']}
            product_warnings.extend(prod.get('warnings') or [])
        else:
          # --- live path ("bevdirect"): BEV rasters + context layers + Felzenszwalb ---
          product_meta = {'source': 'bev'}
          if source == 'auto' and auto_dec.get('pending_bytes'):
              # products exist but pulling them would cost more than a live run
              product_meta['auto_reason'] = auto_dec.get('reason')
              product_meta['product_pending_mb'] = round(auto_dec['pending_bytes'] / 1e6)
              product_warnings.append('auto: ' + str(auto_dec.get('reason')))

          # Load DTM/DSM
          _prog('Loading DTM/DSM', 'remote raster reads')
          dtm_dates, dsm_dates = None, None
          if include_temporal:
              _prog('Loading DTM/DSM', 'multi-temporal (3 dates)')
              try:
                  multi = raster_io.read_multi_date_ndsm(geom_3035)
                  data = {
                      'dtm': multi['dtm'], 'dsm': multi['dsm'],
                      'ndsm': multi['ndsm'], 'mask': multi['mask'],
                      'transform': multi['transform'], 'crs': multi['crs'],
                      'shape': multi['shape'],
                  }
                  dtm_dates, dsm_dates = {}, {}
                  for d in multi['dates_loaded']:
                      try:
                          _prog('Loading DTM/DSM', f'date {d}')
                          dd = raster_io.read_dtm_dsm(geom_3035, dataset=d)
                          mh = min(dd['shape'][0], data['shape'][0])
                          mw = min(dd['shape'][1], data['shape'][1])
                          dtm_dates[d] = dd['dtm'][:mh, :mw]
                          dsm_dates[d] = dd['dsm'][:mh, :mw]
                      except Exception as e:
                          log.warning("Date %s load failed: %s", d, e)
              except Exception as e:
                  log.warning("Multi-temporal failed, single date: %s", e)
                  data = raster_io.read_dtm_dsm(geom_3035, dataset)
          else:
              data = raster_io.read_dtm_dsm(geom_3035, dataset)

          rgb, spectral = (None, None)
          if include_ortho:
              _prog('Loading orthophoto', 'RGBI 20cm')
              rgb, spectral = _try_read_ortho(data)

          copernicus_data = None
          if include_copernicus:
              _prog('Loading Copernicus', 'NDVI + landcover + SAR + harmonics')
              copernicus_data = _try_copernicus(geom, sar=True, harmonics=True, year=ti.dataset_to_year(dataset))

          # Building-footprint / vector model context is not part of the
          # live request path in the public build (products carry it).
          building_footprints = None
          v2_context = None

          hansen_data = None
          if include_hansen:
              _prog('Loading Hansen', 'forest change data')
              hansen_data = _try_hansen(geom, data['transform'], data['shape'])

          # Infrastructure lookup (for rule-based solar/wind/substation/mast)
          _infra_lookup = None
          if include_infra:
              try:
                  from infrastructure_lookup import InfrastructureLookup
                  from pyproj import Transformer as _Tx
                  _tx = _Tx.from_crs('EPSG:3035', 'EPSG:4326', always_xy=True)
                  bounds_3035 = geom.bounds  # (minx, miny, maxx, maxy) in EPSG:3035
                  w4, s4 = _tx.transform(bounds_3035[0], bounds_3035[1])
                  e4, n4 = _tx.transform(bounds_3035[2], bounds_3035[3])
                  _infra_lookup = InfrastructureLookup.for_bbox(w4, s4, e4, n4)
                  log.info('Infrastructure lookup: %d features', len(_infra_lookup))
              except Exception as _ie:
                  log.warning('Infrastructure lookup failed: %s', _ie)

          # Run segmentation pipeline
          _prog('Segmenting & classifying', 'watershed + classification')
          obs_year = ti.dataset_to_year(dataset)
          result = seg.segment_and_classify(
              data['dtm'], data['dsm'], data['mask'], data['transform'],
              dtm_dates=dtm_dates,
              dsm_dates=dsm_dates,
              spectral=spectral,
              copernicus=copernicus_data,
              building_footprints=building_footprints,
              hansen=hansen_data,
              min_object_size=min_object_size,
              felz_scale=felz_scale,
              rag_threshold=rag_threshold,
              observation_year=obs_year,
              infra_lookup=_infra_lookup,
              mark_uncertain=mark_uncertain,
              model=seg_model,
              v2_context=v2_context,
          )

          objects = result['objects']
          labels = result['labels']

          # Free heavy intermediates that segment_and_classify already consumed
          copernicus_missing = copernicus_data is None
          del dtm_dates, dsm_dates, spectral, copernicus_data, building_footprints, v2_context
          import gc; gc.collect()

          # Hansen forest loss calibration
          hansen_evaluation = None
          if include_hansen and hansen_data:
              try:
                  objects = hansen.calibrate_tree_loss(objects, labels, hansen_data, observation_year=obs_year)
                  hansen_evaluation = hansen.evaluate_forest_loss(objects, labels, hansen_data, observation_year=obs_year)
              except Exception as e:
                  log.warning("Hansen calibration failed: %s", e)

        # Populate seg_cache so overlay/gpkg endpoints can reuse results
        seg_cache_key = _seg_cache_key(geom_3035, dataset, include_ortho, include_copernicus,
                                       include_hansen, include_infra, mark_uncertain,
                                       product=prod is not None)
        _seg_cache.update({
            "labels": labels, "objects": objects,
            "mask": data['mask'], "transform": data['transform'],
            "shape": data['shape'], "ndsm": data.get('ndsm'), "key": seg_cache_key,
        })
        # Populate raster data cache so overlay endpoints don't re-fetch
        if prod is None:
            raster_cache_key = f"{geom_3035.bounds}_{dataset}"
            _raster_cache.update({"key": raster_cache_key, "data": data})
            if rgb is not None:
                _raster_cache.update({"ortho": rgb, "ortho_key": raster_cache_key})
        log.info("segment: cached results for overlay reuse")
        # Persist to disk so other gunicorn workers can reuse
        _seg_cache_save(seg_cache_key, labels, objects, data['mask'],
                        data['transform'], data['shape'], data.get('ndsm'))

        # Filters
        if prod is not None and min_object_size > 0:
            # live pipeline applies min_object_size inside Felzenszwalb; products ship every segment
            objects = [o for o in objects if o.area_sqm >= min_object_size]
        if type_filter:
            objects = [o for o in objects if o.obj_type in type_filter]
        if group_filter:
            objects = [o for o in objects if o.group_type in group_filter]

        # top_n_classes: keep only top N most frequent types
        top_n_classes = params.get('top_n_classes')
        if top_n_classes:
            top_n_classes = int(top_n_classes)
            from collections import Counter
            type_counts = Counter(o.obj_type for o in objects)
            top_types = set(t for t, _ in type_counts.most_common(top_n_classes))
            objects = [o for o in objects if o.obj_type in top_types]

        # top_n_objects: keep only the N tallest objects
        top_n_objects = params.get('top_n_objects')
        if top_n_objects:
            top_n_objects = int(top_n_objects)
            objects = sorted(objects, key=lambda o: o.height_max, reverse=True)[:top_n_objects]

        # min_height_m: keep only objects taller than Y metres
        min_height_m = params.get('min_height_m')
        if min_height_m:
            min_height_m = float(min_height_m)
            objects = [o for o in objects if o.height_max >= min_height_m]

        all_objects.extend(objects)
        all_stats = result.get('stats')
        all_labels = labels
        all_transform = data['transform']
        all_shape = data['shape']
        all_mask = data['mask']
        if result.get('evaluation'):
            all_evaluation = result['evaluation']

    # Build GeoJSON response
    obj_features = []
    for obj in all_objects:
        centroid_wgs = ti.geometry_from_3035(Point(obj.centroid_e, obj.centroid_n))
        props = {
            "id": obj.obj_id,
            "type": obj.obj_type,
            "type_code": obj.type_code,
            "group_id": obj.group_id,
            "group_type": obj.group_type,
            "height_max_m": obj.height_max,
            "height_mean_m": obj.height_mean,
            "height_p90_m": obj.height_p90,
            "area_sqm": obj.area_sqm,
            "compactness": obj.compactness,
            "elongation": obj.elongation,
            "solidity": obj.solidity,
            "extent": obj.extent,
            "dsm_edge_strength": obj.dsm_edge_strength,
            "slope_mean": obj.slope_mean,
            "aspect_mean": obj.aspect_mean,
            "aspect_dominant": obj.aspect_dominant,
            "roughness": obj.roughness,
            "elevation_mean": obj.elevation_mean,
            "elevation_min": obj.elevation_min,
            "elevation_max": obj.elevation_max,
            "tri_mean": obj.tri_mean,
            "tpi_mean": obj.tpi_mean,
            "curvature_mean": obj.curvature_mean,
            "terrain_class": obj.terrain_class,
            "is_manmade": obj.is_manmade,
            "confidence": obj.confidence,
            "classifier_source": obj.classifier_source,
            "rf_type": obj.rf_type,
            "rf_confidence": obj.rf_confidence,
        }
        if seg_model == 'v2':
            _f = obj.features or {}
            if _f.get("invekos_type"):
                props["invekos_type"] = _f["invekos_type"]
                props["invekos_snar"] = _f.get("invekos_snar", "")
                props["invekos_frac"] = round(float(_f.get("invekos_frac", 0.0)), 3)
            if _f.get("v2_type2"):
                props["type2"] = _f["v2_type2"]
                props["type2_confidence"] = round(float(_f.get("v2_conf2", 0.0)), 3)
        if include_ortho or include_copernicus:
            props["ndvi_mean"] = obj.ndvi_mean
            props["ndvi_fused"] = obj.ndvi_fused
            props["brightness_mean"] = obj.brightness_mean
            props["nir_mean"] = obj.nir_mean
        if include_temporal:
            props["height_change"] = obj.height_change
            props["dtm_change"] = obj.dtm_change
            props["temporal_stability"] = obj.temporal_stability
            props["volume_change_m3"] = obj.volume_change_m3
            props["volume_change_abs_m3"] = obj.volume_change_abs_m3
            props["dtm_change_max"] = obj.dtm_change_max
        # Texture features
        if obj.glcm_entropy > 0:
            props["glcm_entropy"] = obj.glcm_entropy
            props["glcm_homogeneity"] = obj.glcm_homogeneity
            props["texture_complexity"] = obj.texture_complexity
        # SAR features
        if obj.sar_vv > 0:
            props["sar_vv"] = obj.sar_vv
            props["sar_vh"] = obj.sar_vh
        # Phenology features
        if obj.harm_amplitude > 0:
            props["harm_amplitude"] = obj.harm_amplitude
            props["harm_phase"] = obj.harm_phase
            props["phenology_class"] = obj.phenology_class
        obj_features.append({
            "type": "Feature",
            "properties": props,
            "geometry": mapping(centroid_wgs),
        })

    resp = {
        "type": "FeatureCollection",
        "features": obj_features,
        "stats": all_stats,
        "meta": {
            "classifier": "watershed_v1",
            "model": (result.get('stats') or {}).get('model', 'v1'),
            "model_classifier": (result.get('stats') or {}).get('classifier', ''),
            **_v2_model_meta((result.get('stats') or {}).get('model', 'v1')),
            "pipeline": "Sobel→Felzenszwalb→RAG→classify→group",
            "attribution": __import__('attributions').attribution_short(),
            "license": __import__('attributions').OUTPUT_LICENSE,
            "dataset": dataset,
            "min_object_size": min_object_size,
            "felz_scale": felz_scale,
            "rag_threshold": rag_threshold,
            "include_ortho": include_ortho,
            "include_temporal": include_temporal,
            "include_copernicus": include_copernicus,
            "include_hansen": include_hansen,
            "include_infra": include_infra,
            "mark_uncertain": mark_uncertain,
            "processing_time_s": round(time.time() - t0, 2),
            **_rf_model_meta(load=product_meta.get('source') != 'product'),
            **(params.get('_geometry_meta') or {}),
            **product_meta,
        },
    }
    if product_warnings:
        resp.setdefault('warnings', []).extend(product_warnings)
    if hansen_evaluation:
        resp["hansen_evaluation"] = hansen_evaluation
    if include_copernicus and copernicus_missing and _is_processor_running():
        resp.setdefault('warnings', []).append(
            'Copernicus data not in cache — served without Sentinel-2/SAR (processor running)')

    return resp


# === SECTION: /api/v1/segment/overlay + raster rendering ===

def _seg_cache_key(geom_3035, dataset, include_ortho, include_copernicus,
                   include_hansen, include_infra, mark_uncertain, product=False) -> str:
    """Key shared by ``_segment_core`` and ``/segment/overlay`` (+ exports via the
    ``{bounds}_{dataset}`` prefix scan).  Product-backed results get their own
    suffix so a live render never reuses frozen labels and vice versa."""
    k = (f"{geom_3035.bounds}_{dataset}_{include_ortho}_{include_copernicus}"
         f"_{include_hansen}_{include_infra}_{mark_uncertain}_temporal")
    return k + '_product' if product else k


# Cache for last segmentation result so legend filter re-renders are instant
_seg_cache = {"labels": None, "objects": None, "mask": None,
              "transform": None, "shape": None, "ndsm": None, "key": None}

# File-backed seg cache so all gunicorn workers share segmentation results
_SEG_CACHE_DIR = _config.RUNTIME_DIR / 'seg_cache'
_SEG_CACHE_DIR.mkdir(parents=True, exist_ok=True)

def _seg_cache_path(cache_key: str) -> Path:
    """Deterministic filename for a seg cache key."""
    h = hashlib.sha256(cache_key.encode()).hexdigest()[:16]
    return _SEG_CACHE_DIR / f"seg_{h}.pkl"

def _seg_cache_save(cache_key: str, labels, objects, mask, transform, shape_hw, ndsm):
    """Persist seg cache to disk for cross-worker reuse.

    Snapshots all data into a single dict up-front (in the calling thread),
    then pickles + writes to disk in a background thread so the API response
    is not blocked.
    """
    # Capture everything NOW — numpy arrays are refcounted, not copied
    payload = {
        'key': cache_key,
        'labels': labels,
        'objects': objects,
        'mask': mask,
        'transform': tuple(transform)[:6] if hasattr(transform, '__iter__') else transform,
        'shape': shape_hw,
        'ndsm': ndsm,
        'ts': time.time(),
    }

    def _do_save():
        try:
            p = _seg_cache_path(cache_key)
            tmp = p.with_suffix('.tmp')
            with open(tmp, 'wb') as f:
                pickle.dump(payload, f, protocol=pickle.HIGHEST_PROTOCOL)
            tmp.rename(p)
            log.info("seg_cache: saved to disk (%s, %.1f MB)", p.name, p.stat().st_size / 1e6)
            # Evict old entries (keep at most 3)
            entries = sorted(_SEG_CACHE_DIR.glob('seg_*.pkl'), key=lambda f: f.stat().st_mtime)
            for old in entries[:-3]:
                old.unlink(missing_ok=True)
        except Exception as e:
            log.warning("seg_cache: disk save failed: %s", e)

    threading.Thread(target=_do_save, daemon=True).start()


def _seg_cache_load(cache_key: str):
    """Try to load seg cache from disk. Returns dict or None."""
    try:
        p = _seg_cache_path(cache_key)
        if not p.exists():
            return None
        if time.time() - p.stat().st_mtime > 3600:
            p.unlink(missing_ok=True)
            return None
        with open(p, 'rb') as f:
            data = _safe_load.load(f)
        if data.get('key') != cache_key:
            return None
        # Restore transform as rasterio Affine
        from rasterio.transform import Affine
        t = data['transform']
        if isinstance(t, (list, tuple)):
            data['transform'] = Affine(*t[:6])
        log.info("seg_cache: loaded from disk (%s)", p.name)
        return data
    except Exception as e:
        log.warning("seg_cache: disk load failed: %s", e)
        return None


_SEG_SHARE_CACHE_DIR = _SEG_CACHE_DIR / 'shares'
_SEG_SHARE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
_SEG_SHARE_CACHE_TTL = 30 * 86400  # 30 days
_SEG_SHARE_CACHE_MAX = 200          # LRU cap on per-share label files

def _seg_share_cache_path(share_id: str) -> Path:
    """Per-share label cache (persists across srv restarts and seg cache eviction)."""
    safe = ''.join(c for c in share_id if c.isalnum() or c in ('-', '_'))[:64]
    return _SEG_SHARE_CACHE_DIR / f'share_{safe}.pkl'

def _seg_share_cache_save(share_id: str, labels, objects, mask, transform, shape_hw, ndsm):
    """Persist labels keyed by share_id so the share's overlay is instant on cold start."""
    if not share_id:
        return
    payload = {
        'share_id': share_id,
        'labels': labels,
        'objects': objects,
        'mask': mask,
        'transform': tuple(transform)[:6] if hasattr(transform, '__iter__') else transform,
        'shape': shape_hw,
        'ndsm': ndsm,
        'ts': time.time(),
    }
    def _do_save():
        try:
            p = _seg_share_cache_path(share_id)
            tmp = p.with_suffix('.tmp')
            with open(tmp, 'wb') as f:
                pickle.dump(payload, f, protocol=pickle.HIGHEST_PROTOCOL)
            tmp.rename(p)
            log.info("seg_share_cache: saved %s (%.1f MB)", share_id, p.stat().st_size / 1e6)
            entries = sorted(_SEG_SHARE_CACHE_DIR.glob('share_*.pkl'),
                             key=lambda f: f.stat().st_mtime)
            for old in entries[:-_SEG_SHARE_CACHE_MAX]:
                old.unlink(missing_ok=True)
        except Exception as e:
            log.warning("seg_share_cache: save failed for %s: %s", share_id, e)
    threading.Thread(target=_do_save, daemon=True).start()

def _seg_share_cache_load(share_id: str):
    """Load labels stored for this share. Refreshes mtime on hit so LRU keeps it warm."""
    if not share_id:
        return None
    try:
        p = _seg_share_cache_path(share_id)
        if not p.exists():
            return None
        if time.time() - p.stat().st_mtime > _SEG_SHARE_CACHE_TTL:
            p.unlink(missing_ok=True)
            return None
        with open(p, 'rb') as f:
            data = _safe_load.load(f)
        from rasterio.transform import Affine
        t = data.get('transform')
        if isinstance(t, (list, tuple)):
            data['transform'] = Affine(*t[:6])
        try:
            p.touch()  # refresh mtime so the LRU keeps active shares
        except Exception:
            pass
        log.info("seg_share_cache: hit for %s", share_id)
        return data
    except Exception as e:
        log.warning("seg_share_cache: load failed for %s: %s", share_id, e)
        return None


def _seg_cache_scan(cache_key_substring: str):
    """Scan all disk cache files for one whose key contains the substring.

    Used by GeoPackage/MBTiles which match on a partial key (bounds+dataset).
    Returns dict with labels/objects/mask/ndsm or None.
    """
    for p in sorted(_SEG_CACHE_DIR.glob('seg_*.pkl'),
                    key=lambda f: f.stat().st_mtime, reverse=True):
        try:
            if time.time() - p.stat().st_mtime > 3600:
                continue
            with open(p, 'rb') as f:
                data = _safe_load.load(f)
            if data.get('key') and cache_key_substring in data['key']:
                from rasterio.transform import Affine
                t = data['transform']
                if isinstance(t, (list, tuple)):
                    data['transform'] = Affine(*t[:6])
                log.info("seg_cache: scan hit (%s)", p.name)
                return data
        except Exception:
            pass
    return None

# Cache for raster data (DTM/DSM/nDSM/ortho) keyed by (bounds, dataset)
# so overlay endpoints don't re-fetch from remote after segment has loaded them
_raster_cache = {"key": None, "data": None, "ortho": None, "ortho_key": None}

# Segment type → RGBA colour (matches frontend TYPE_SHAPES)
SEGMENT_COLORS = {
    "tree":         (0, 100, 0, 180),
    "shrub":        (34, 139, 34, 180),
    "grass":        (124, 252, 0, 150),
    "hedge":        (46, 139, 87, 170),
    "water":        (30, 144, 255, 180),
    "wetland":      (0, 168, 150, 170),
    "roof":         (220, 20, 60, 200),
    "greenhouse":   (255, 105, 180, 180),
    "solar_panel":  (65, 105, 225, 200),
    "fence":        (160, 82, 45, 170),
    "wall":         (139, 69, 19, 170),
    "mast":         (64, 64, 64, 200),
    "wind_turbine": (21, 101, 192, 200),
    "substation":   (255, 111, 0, 200),
    "road":         (128, 128, 128, 160),
    "path":         (169, 169, 169, 150),
    "parking":      (105, 105, 105, 160),
    "bridge":       (112, 128, 144, 170),
    "rail":         (90, 60, 110, 180),
    "crop":         (218, 165, 32, 160),
    "orchard":      (107, 142, 35, 170),
    "vineyard":     (147, 112, 219, 170),
    "garden":       (60, 179, 113, 160),
    "bare_soil":    (210, 180, 140, 140),
    "rock":         (139, 134, 130, 160),
    "glacier":      (200, 235, 255, 180),
    "excavation":   (139, 0, 0, 200),
    "fill":         (255, 140, 0, 200),
    "tree_loss":    (255, 0, 255, 200),
    "construction": (255, 69, 0, 200),
    "unclassified": (190, 190, 190, 120),
}


def _viridis_rgb(t):
    """Return (R,G,B) for t in [0,1] on the viridis scale."""
    VIRIDIS = [
        (68,1,84),(72,35,116),(64,67,135),(52,94,141),(41,120,142),
        (32,144,140),(34,167,132),(68,190,112),(121,209,81),(189,222,38),(253,231,37)
    ]
    t = max(0.0, min(1.0, t))
    idx = t * (len(VIRIDIS) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(VIRIDIS) - 1)
    f = idx - lo
    return tuple(int(VIRIDIS[lo][c] + f * (VIRIDIS[hi][c] - VIRIDIS[lo][c])) for c in range(3))


def _diverging_rgb(t):
    """Blue-white-red diverging scale, t in [-1,1] mapped to [0,1]."""
    t = max(0.0, min(1.0, t))
    if t < 0.5:
        # Blue to white
        f = t * 2
        return (int(33 + f * 222), int(102 + f * 153), int(172 + f * 83))
    else:
        # White to red
        f = (t - 0.5) * 2
        return (int(255 - f * 37), int(255 - f * 192), int(255 - f * 192))


def _segment_rgba(labels, objects, mask, type_filter=None, color_mode='type', ndsm=None, type_overrides=None, height_filter=None):
    """Render segmentation labels as RGBA image.

    color_mode: 'type' = categorical colors, 'height' = viridis by height
    type_overrides: optional dict {obj_id: type_name} to override object types
                    (used when rendering a share's stored result over cached labels)

    Vectorised through per-label lookup tables (one pass over the raster
    instead of one ``labels == id`` scan per object — product-backed AOIs
    carry 10^4–10^5 segments).
    """
    h, w = labels.shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    if not objects:
        return rgba
    max_id = int(max(max(o.obj_id for o in objects), int(labels.max()) if labels.size else 0))
    if max_id < 0:
        return rgba

    def _effective_type(obj):
        if type_overrides and obj.obj_id in type_overrides:
            return type_overrides[obj.obj_id]
        return obj.obj_type

    included = np.zeros(max_id + 1, dtype=bool)
    lut = np.zeros((max_id + 1, 4), dtype=np.uint8)
    for obj in objects:
        oid = obj.obj_id
        if oid < 0 or oid > max_id:
            continue
        etype = _effective_type(obj)
        if type_filter and etype not in type_filter:
            continue
        if height_filter and not height_filter(obj.height_max):
            continue
        included[oid] = True
        lut[oid] = SEGMENT_COLORS.get(etype, (128, 128, 128, 120))
    lab = np.clip(labels, 0, max_id)
    inc = included[lab]

    if color_mode == 'height' and ndsm is not None:
        # Per-pixel viridis coloring from actual nDSM values
        vlut = np.zeros((256, 3), dtype=np.uint8)
        for i in range(256):
            vlut[i] = _viridis_rgb(i / 255.0)
        nd = np.nan_to_num(ndsm, nan=0.0)
        idx = np.clip((np.clip(np.sqrt(np.clip(nd, 0, 45) / 45.0), 0, 1) * 255).astype(np.uint8), 0, 255)
        for c in range(3):
            rgba[:, :, c] = vlut[idx, c]
        rgba[:, :, 3] = np.where(inc & mask, np.where(nd > 0.3, 180, 60).astype(np.uint8), 0)
    else:
        rgba = lut[lab]
        rgba[~inc] = 0

    # Transparent where no data
    rgba[:, :, 3][~mask] = 0
    return rgba


def _render_seg_overlay(labels, objects, mask, transform, shape_hw, type_filter=None, color_mode='type', ndsm=None, type_overrides=None):
    """Render segmentation as RGBA, reproject to WGS84, return overlay response."""
    from rasterio.warp import calculate_default_transform, reproject as rp, Resampling
    from rasterio.crs import CRS
    from rasterio.transform import array_bounds

    rgba_3035 = _segment_rgba(labels, objects, mask, type_filter, color_mode=color_mode, ndsm=ndsm, type_overrides=type_overrides)

    src_crs = CRS.from_epsg(3035)
    dst_crs = CRS.from_epsg(4326)
    h, w = shape_hw
    dst_tf, dst_w, dst_h = calculate_default_transform(
        src_crs, dst_crs, w, h, *array_bounds(h, w, transform),
    )
    rgba_wgs = np.zeros((4, dst_h, dst_w), dtype=np.uint8)
    for band in range(4):
        rp(
            source=rgba_3035[:, :, band],
            destination=rgba_wgs[band],
            src_transform=transform,
            src_crs=src_crs,
            dst_transform=dst_tf,
            dst_crs=dst_crs,
            resampling=Resampling.nearest,
        )
    rgba_out = np.transpose(rgba_wgs, (1, 2, 0))  # (H,W,4)
    bounds = array_bounds(dst_h, dst_w, dst_tf)
    bounds_wgs = (bounds[1], bounds[0], bounds[3], bounds[2])  # south,west,north,east
    return _send_rgba_overlay(rgba_out, bounds_wgs)


def _load_share_type_overrides(share_id: str) -> dict | None:
    """Load a share's features and return {obj_id: type_name} mapping.

    This lets the overlay endpoint render with the share's stored classification
    instead of whatever the current model or cache contains.
    """
    try:
        resolved_id, path = _resolve_share(share_id)
        if not path or not path.exists():
            log.warning("share type overrides: share %s not found", share_id)
            return None
        raw = gzip.decompress(path.read_bytes())
        share_data = json.loads(raw)
        result = share_data.get('result', {})
        features = result.get('features', [])
        if not features:
            return None
        overrides = {}
        for f in features:
            props = f.get('properties', {})
            obj_id = props.get('id')
            obj_type = props.get('type')
            if obj_id is not None and obj_type:
                overrides[int(obj_id)] = obj_type
        return overrides if overrides else None
    except Exception as e:
        log.warning("share type overrides: failed for %s: %s", share_id, e)
        return None


@app.route('/api/v1/segment/overlay', methods=['POST'])
def segment_overlay():
    """Return segment classification as a coloured PNG overlay (reprojected to WGS84).

    First call runs full segmentation and caches the result.
    Subsequent calls with only ?types= changed use the cache for instant re-renders.

    When share_id is provided, the overlay uses the share's stored type assignments
    instead of the current model's classification, so historical shares render correctly.
    """
    try:
        t0 = time.time()
        features = _get_geometry()
        params = _get_params()
        dataset = params.get('dataset', ti.DEFAULT_DATASET)
        include_ortho = str(params.get('include_ortho', 'true')).lower() in ('true', '1', 'yes')
        include_copernicus = str(params.get('include_copernicus', 'false')).lower() in ('true', '1', 'yes')
        include_hansen = str(params.get('include_hansen', 'false')).lower() in ('true', '1', 'yes')
        include_infra = str(params.get('include_infra', 'true')).lower() in ('true', '1', 'yes')
        mark_uncertain = str(params.get('mark_uncertain', 'false')).lower() in ('true', '1', 'yes')
        seg_model = str(params.get('model', os.environ.get('SEG_MODEL_VERSION', 'v1'))).lower()
        if seg_model not in ('v1', 'v2'):
            seg_model = 'v1'
        type_filter_str = params.get('types', None)
        type_filter = None
        if type_filter_str:
            type_filter = set(t.strip() for t in type_filter_str.split(','))
        color_mode = params.get('color_mode', 'type')  # 'type' or 'height'
        top_n_classes = params.get('top_n_classes')
        share_id = params.get('share_id')

        # Build type overrides from share's stored result features
        type_overrides = None
        if share_id:
            type_overrides = _load_share_type_overrides(share_id)
            if type_overrides:
                log.info("segment overlay: using type overrides from share %s (%d mappings)",
                         share_id, len(type_overrides))

        feat = features[0]
        geom = feat['geometry']
        geom_3035 = ti.geometry_to_3035(geom)
        if geom.geom_type == 'Point':
            geom_3035 = geom_3035.buffer(100)
        _validate_area(geom_3035)

        # Build a cache key from geometry bounds + dataset + analysis options
        cache_key = _seg_cache_key(geom_3035, dataset, include_ortho, include_copernicus,
                                   include_hansen, include_infra, mark_uncertain)
        source = str(params.get('source', 'bev')).lower()
        if source not in ('bev', 'auto', 'product'):
            source = 'bev'

        # When share_id is provided, try to find ANY cached labels for this geometry
        # (regardless of analysis options) — we only need the pixel labels, not the types
        if type_overrides:
            bounds_prefix = str(geom_3035.bounds)
            cached = None
            # 1. Per-share persistent label cache (survives srv restarts + LRU eviction).
            cached = _seg_share_cache_load(share_id)
            # 2. In-process cache (any key with same bounds)
            if cached is None and _seg_cache["labels"] is not None and _seg_cache.get("key", "").startswith(bounds_prefix):
                cached = _seg_cache
            if cached is None:
                # Try exact key on disk
                cached = _seg_cache_load(cache_key)
            if cached is None:
                # Scan disk caches for any entry with matching geometry bounds
                cached = _seg_cache_scan(bounds_prefix)
            if cached is not None:
                log.info("segment overlay: rendering with share type overrides (share=%s)", share_id)
                # Promote whatever cache hit to the per-share persistent
                # cache so subsequent cold loads skip the seg-cache scan
                # entirely (the seg cache may have been written by a
                # different geometry+options key, or be evicted soon).
                # Skip re-save when this hit already came from the share cache.
                if cached.get('share_id') != share_id:
                    _seg_share_cache_save(
                        share_id, cached["labels"], cached["objects"],
                        cached["mask"], cached["transform"],
                        cached["shape"], cached.get("ndsm"),
                    )
                return _render_seg_overlay(
                    cached["labels"], cached["objects"],
                    cached["mask"], cached["transform"],
                    cached["shape"], type_filter, color_mode,
                    ndsm=cached.get("ndsm"), type_overrides=type_overrides,
                )
            # Fall through to full pipeline if no cached labels found
            log.info("segment overlay: no cached labels for share %s, running full pipeline", share_id)

        # --- product-backed labels (same oracle as _segment_core; see product_segments) ---
        if source in ('auto', 'product'):
            pkey = cache_key + '_product'
            cached = _seg_cache if _seg_cache["key"] == pkey else _seg_cache_load(pkey)
            if cached is None:
                import product_segments as _ps
                prod = _ps.build(geom_3035, mode=source)
                if prod is not None:
                    cached = {"labels": prod['labels'], "objects": prod['objects'], "mask": prod['mask'],
                              "transform": prod['transform'], "shape": prod['shape'],
                              "ndsm": prod['ndsm'], "key": pkey}
                    _seg_cache.update(cached)
                    _seg_cache_save(pkey, prod['labels'], prod['objects'], prod['mask'],
                                    prod['transform'], prod['shape'], prod['ndsm'])
            if cached is not None:
                if _seg_cache["key"] != pkey:
                    _seg_cache.update({k: cached[k] for k in ("labels", "objects", "mask", "transform", "shape", "ndsm")}, key=pkey)
                if top_n_classes:
                    from collections import Counter
                    _tn = int(top_n_classes)
                    _tc = Counter(o.obj_type for o in cached["objects"])
                    _top = set(t for t, _ in _tc.most_common(_tn))
                    type_filter = (type_filter & _top) if type_filter else _top
                log.info("segment overlay: product-backed render (filter=%s)", type_filter)
                return _render_seg_overlay(cached["labels"], cached["objects"], cached["mask"],
                                           cached["transform"], cached["shape"], type_filter, color_mode,
                                           ndsm=cached.get("ndsm"), type_overrides=type_overrides)
            # source=auto falls through to the live pipeline below

        if _seg_cache["key"] == cache_key:
            # Re-render from cache — instant
            log.info("segment overlay: re-render from cache (filter=%s)", type_filter)
            if top_n_classes:
                from collections import Counter
                _tn = int(top_n_classes)
                _tc = Counter(o.obj_type for o in _seg_cache["objects"])
                _top = set(t for t, _ in _tc.most_common(_tn))
                type_filter = (type_filter & _top) if type_filter else _top
            return _render_seg_overlay(
                _seg_cache["labels"], _seg_cache["objects"],
                _seg_cache["mask"], _seg_cache["transform"],
                _seg_cache["shape"], type_filter, color_mode,
                ndsm=_seg_cache.get("ndsm"), type_overrides=type_overrides,
            )

        # Check file-backed cache (shared across gunicorn workers)
        _disk = _seg_cache_load(cache_key)
        if _disk is not None:
            log.info("segment overlay: loaded from disk cache (filter=%s)", type_filter)
            # Populate in-process cache for subsequent re-renders
            _seg_cache.update({
                "labels": _disk["labels"], "objects": _disk["objects"],
                "mask": _disk["mask"], "transform": _disk["transform"],
                "shape": _disk["shape"], "ndsm": _disk.get("ndsm"), "key": cache_key,
            })
            if top_n_classes:
                from collections import Counter
                _tn = int(top_n_classes)
                _tc = Counter(o.obj_type for o in _disk["objects"])
                _top = set(t for t, _ in _tc.most_common(_tn))
                type_filter = (type_filter & _top) if type_filter else _top
            return _render_seg_overlay(
                _disk["labels"], _disk["objects"],
                _disk["mask"], _disk["transform"],
                _disk["shape"], type_filter, color_mode,
                ndsm=_disk.get("ndsm"), type_overrides=type_overrides,
            )

        # Full segmentation pipeline
        # Always load temporal data for stability-based building detection
        dtm_dates, dsm_dates = None, None
        try:
            multi = raster_io.read_multi_date_ndsm(geom_3035)
            data = {
                'dtm': multi['dtm'], 'dsm': multi['dsm'],
                'ndsm': multi['ndsm'], 'mask': multi['mask'],
                'transform': multi['transform'], 'crs': multi['crs'],
                'shape': multi['shape'],
            }
            dtm_dates, dsm_dates = {}, {}
            for d in multi['dates_loaded']:
                try:
                    dd = raster_io.read_dtm_dsm(geom_3035, dataset=d)
                    mh = min(dd['shape'][0], data['shape'][0])
                    mw = min(dd['shape'][1], data['shape'][1])
                    dtm_dates[d] = dd['dtm'][:mh, :mw]
                    dsm_dates[d] = dd['dsm'][:mh, :mw]
                except Exception as e:
                    log.warning("overlay: date %s load failed: %s", d, e)
        except Exception as e:
            log.warning("overlay: multi-temporal failed, single date: %s", e)
            data = raster_io.read_dtm_dsm(geom_3035, dataset)

        rgb, spectral = (None, None)
        if include_ortho:
            rgb, spectral = _try_read_ortho(data)

        copernicus_data = None
        if include_copernicus:
            copernicus_data = _try_copernicus(geom, sar=True, harmonics=True, year=ti.dataset_to_year(dataset))

        building_footprints = None

        hansen_data = None
        if include_hansen:
            hansen_data = _try_hansen(geom, data['transform'], data['shape'])

        _infra_lookup = None
        if include_infra:
            try:
                from infrastructure_lookup import InfrastructureLookup
                from pyproj import Transformer as _Tx
                _tx = _Tx.from_crs('EPSG:3035', 'EPSG:4326', always_xy=True)
                b = geom.bounds
                w4, s4 = _tx.transform(b[0], b[1])
                e4, n4 = _tx.transform(b[2], b[3])
                _infra_lookup = InfrastructureLookup.for_bbox(w4, s4, e4, n4)
            except Exception:
                pass

        obs_year = ti.dataset_to_year(dataset)
        result = seg.segment_and_classify(
            data['dtm'], data['dsm'], data['mask'], data['transform'],
            dtm_dates=dtm_dates,
            dsm_dates=dsm_dates,
            spectral=spectral,
            copernicus=copernicus_data,
            building_footprints=building_footprints,
            hansen=hansen_data,
            observation_year=obs_year,
            infra_lookup=_infra_lookup,
            mark_uncertain=mark_uncertain,
            model=seg_model,
        )

        objects = result['objects']
        labels = result['labels']

        # Hansen calibration
        if include_hansen and hansen_data:
            try:
                objects = hansen.calibrate_tree_loss(objects, labels, hansen_data, observation_year=obs_year)
            except Exception as e:
                log.warning("Hansen calibration failed in overlay: %s", e)

        # Store in cache for fast re-renders with different type filters
        _seg_cache.update({
            "labels": labels, "objects": objects,
            "mask": data['mask'], "transform": data['transform'],
            "shape": data['shape'], "ndsm": data['ndsm'], "key": cache_key,
        })
        log.info("segment overlay: full pipeline %.1fs, cached for re-renders", time.time() - t0)
        _seg_cache_save(cache_key, labels, objects, data['mask'],
                        data['transform'], data['shape'], data['ndsm'])
        # When the call was on behalf of a share, persist labels keyed by
        # share_id so cold reloads (after srv restart / LRU eviction) skip
        # the 100s+ Felzenszwalb pipeline.
        if share_id:
            _seg_share_cache_save(share_id, labels, objects, data['mask'],
                                  data['transform'], data['shape'], data['ndsm'])

        if top_n_classes:
            from collections import Counter
            _tn = int(top_n_classes)
            _tc = Counter(o.obj_type for o in objects)
            _top = set(t for t, _ in _tc.most_common(_tn))
            type_filter = (type_filter & _top) if type_filter else _top

        return _render_seg_overlay(labels, objects, data['mask'],
                                   data['transform'], data['shape'], type_filter, color_mode,
                                   ndsm=data['ndsm'], type_overrides=type_overrides)
    except Exception as e:
        log.error("segment overlay: %s", traceback.format_exc())
        return _error(str(e))


# === SECTION: /api/v1/export/geopackage endpoint ===

@app.route('/api/v1/export/geopackage', methods=['POST'])
def export_geopackage():
    """Export selected raster layers as a GeoPackage.

    Query params:
      include_dtm=true       Include DTM/DSM/nDSM bands
      include_dsm=true       (same as above, kept for compat)
      include_segments=true   Include segment_type + segment_height raster bands
      include_segments_vector=true  Include vector polygon layer with segment outlines
      ortho_years=2024,2023   Ortho RGB(I) for listed years
      raster_layers=dtm-2024,dsm-2023,hansen,raster  RGBA overlay renders
      types=tree,road,...     Segment type filter
      height_min=X            Filter segments: height >= X metres
      height_max=X            Filter segments: height <= X metres
      height_op=gt|lt|between Explicit operator (inferred if omitted)
      color_mode=type|height  Segment raster color mode
      include_ortho=true      Legacy: same as ortho_years=default
      async=true              Return 202 with task_id; poll progress; download via GET
    """
    try:
        import fiona
        from fiona.crs import from_epsg
    except ImportError:
        pass

    try:
        features = _get_geometry()
        params = _get_params()

        run_async = str(request.args.get('async', params.get('async', 'false'))).lower() in ('true', '1', 'yes')
        task_id = request.args.get('task_id', params.get('task_id', ''))

        if run_async:
            for _f in features:
                _validate_area(ti.geometry_to_3035(shape(_f['geometry'])))
            if not task_id or _public_request():
                task_id = str(uuid.uuid4())
            _mark_public_task(task_id)
            _progress_start(task_id)
            thread = threading.Thread(
                target=_gpkg_worker,
                args=(task_id, features, params),
                daemon=True,
            )
            thread.start()
            return jsonify({"task_id": task_id, "status": "running"}), 202

        # Synchronous path
        tmp_path, table_count, elapsed = _gpkg_core(features, params)
        if table_count == 0:
            return _error('No layers selected')
        log.info("GeoPackage export: %d tables, %.1fs", table_count, elapsed)
        return send_file(
            tmp_path, mimetype='application/geopackage+sqlite3',
            as_attachment=True, download_name='landscape_export.gpkg',
        )
    except ValueError as e:
        return _error(str(e))
    except Exception as e:
        log.error("geopackage export: %s", traceback.format_exc())
        return _error(f"Internal error: {e}", 500)


def _gpkg_worker(task_id: str, features: list, params: dict):
    """Background worker for async GeoPackage export."""
    try:
        _progress_set(task_id, 'gpkg_export', 'Building GeoPackage…')
        with _public_slot_ctx(params):
            tmp_path, table_count, elapsed = _gpkg_core(features, params, task_id=task_id)
        if table_count == 0:
            _progress_error(task_id, 'No layers selected')
            return
        # Move result to well-known location
        dest = _RESULTS_DIR / f"{task_id}.gpkg"
        import shutil
        shutil.move(tmp_path, str(dest))
        _progress_done(task_id)
        log.info("Async GPKG task %s completed: %d tables, %.1fs", task_id, table_count, elapsed)
    except Exception as e:
        log.error("Async GPKG task %s failed: %s", task_id, traceback.format_exc())
        _progress_error(task_id, str(e))


@app.route('/api/v1/export/geopackage/download/<task_id>', methods=['GET'])
def download_gpkg(task_id):
    """Download a completed async GeoPackage export."""
    if not task_id or not re.match(r'^[a-f0-9\-]+$', task_id):
        return _error('Invalid task_id', 400)
    try:
        dest = _safe_child(_RESULTS_DIR, task_id, '.gpkg')
    except ValueError:
        return _error('Invalid task_id', 400)
    if not dest.exists() or not _task_visible(task_id):
        return _error('GeoPackage not found or not ready yet', 404)
    try:
        resp = send_file(
            str(dest), mimetype='application/geopackage+sqlite3',
            as_attachment=True, download_name='landscape_export.gpkg',
        )
        # Clean up after download
        @resp.call_on_close
        def _cleanup():
            try:
                dest.unlink(missing_ok=True)
                (_PROGRESS_DIR / f"{task_id}.json").unlink(missing_ok=True)
            except Exception:
                pass
        return resp
    except Exception as e:
        log.error("GPKG download failed: %s", e)
        return _error(f"Download error: {e}", 500)


# === SECTION: /api/v1/export/kml endpoint ===

@app.route('/api/v1/export/kml', methods=['POST'])
def export_kml():
    """Export segment features as KML with type/height_class folders.

    Query params:
      types=tree,grass,...    Filter object types (default: all)
      group_by=type|height_class  Folder grouping (default: type)
      height_min=X            Filter: height >= X metres
      height_max=X            Filter: height <= X metres
      height_op=gt|lt|between Explicit operator (inferred from min/max if omitted)
    """
    try:
        features = _get_geometry()
        params = _get_params()
        result_json = params.get('result_json', '')

        type_filter_str = params.get('types', None)
        type_filter = set(t.strip() for t in type_filter_str.split(',')) if type_filter_str else None
        group_by = params.get('group_by', 'type')
        seg_geom = params.get('segment_geometry', 'point').lower().strip()

        # Get features from posted result or from cache
        if result_json:
            try:
                result_data = json.loads(result_json)
                obj_features = result_data.get('features', [])
            except Exception:
                obj_features = []
        else:
            obj_features = []

        if not obj_features:
            return _error('No features to export. Include result_json in the request body.')

        # Filter by type
        if type_filter:
            obj_features = [f for f in obj_features
                           if f.get('properties', {}).get('type') in type_filter]

        # Filter by height
        obj_features = _apply_height_filter_features(obj_features, params)

        # Polygon vectorisation if requested
        kml_features = obj_features
        if seg_geom == 'polygon' and features:
            try:
                geom_wgs = features[0]['geometry']
                dataset = params.get('dataset', ti.DEFAULT_DATASET)
                poly_features = _vectorise_segments_to_geojson(
                    geom_wgs, dataset, type_filter=type_filter,
                    height_params=params)
                if poly_features:
                    kml_features = poly_features
                else:
                    log.warning('kml export polygon: vectorisation returned 0 features, using points')
            except Exception as e:
                log.warning('kml export polygon fallback to points: %s', e)

        # Build KML
        style_mode = params.get('segment_geometry_style', 'type').lower().strip()
        kml = _build_kml(kml_features, group_by, style_mode=style_mode)

        tmp = tempfile.NamedTemporaryFile(suffix='.kml', delete=False, mode='w', encoding='utf-8')
        tmp.write(kml)
        tmp.close()

        return send_file(
            tmp.name, mimetype='application/vnd.google-earth.kml+xml',
            as_attachment=True, download_name='landscape_export.kml',
        )
    except ValueError as e:
        return _error(str(e))
    except Exception as e:
        log.error("kml export: %s", traceback.format_exc())
        return _error(f"Internal error: {e}", 500)


def _vectorise_segments_to_geojson(geom_wgs, dataset: str, type_filter=None,
                                    height_params: dict = None,
                                    style_mode: str = 'type') -> list:
    """Vectorise cached segment labels into GeoJSON polygon features (WGS84).

    Returns a list of GeoJSON Feature dicts with Polygon geometry and rich
    properties.  Falls back to empty list if segment cache is unavailable.
    """
    from shapely.ops import transform as shapely_transform
    import pyproj

    geom_3035 = ti.geometry_to_3035(geom_wgs)
    bounds_prefix = f"{geom_3035.bounds}_{dataset}"

    # Try to load from seg cache (in-memory → disk scan)
    cached = None
    if (_seg_cache.get('labels') is not None and
            _seg_cache.get('key') and bounds_prefix in _seg_cache['key']):
        cached = _seg_cache
    else:
        cached = _seg_cache_load(bounds_prefix) or _seg_cache_scan(bounds_prefix)
    if cached is None or cached.get('labels') is None:
        return []

    v_labels = cached['labels']
    v_objects = cached['objects']
    v_mask = cached['mask']
    v_tf = cached['transform']
    from rasterio.transform import Affine
    if isinstance(v_tf, (list, tuple)):
        v_tf = Affine(*v_tf[:6])

    obj_map = {o.obj_id: o for o in v_objects}
    # Apply type filter
    if type_filter:
        v_filtered = [o for o in v_objects if o.obj_type in type_filter]
    else:
        v_filtered = list(v_objects)
    # Apply height filter
    if height_params:
        v_filtered = _apply_height_filter_objects(v_filtered, height_params)
    filtered_ids = {o.obj_id for o in v_filtered}
    if not filtered_ids:
        return []

    from rasterio.features import shapes as rasterize_shapes
    label_int = v_labels.astype(np.int32)
    seg_mask = v_mask & np.isin(label_int, list(filtered_ids))

    # CRS transform: EPSG:3035 → EPSG:4326
    proj = pyproj.Transformer.from_crs('EPSG:3035', 'EPSG:4326', always_xy=True)

    out_features = []
    for geom_dict, val in rasterize_shapes(
        label_int, mask=seg_mask, transform=v_tf, connectivity=4,
    ):
        oid = int(val)
        obj = obj_map.get(oid)
        if obj is None:
            continue
        # Reproject polygon coords 3035→4326
        from shapely.geometry import shape, mapping
        poly_3035 = shape(geom_dict)
        poly_wgs = shapely_transform(proj.transform, poly_3035)

        tc = SEGMENT_COLORS.get(obj.obj_type, (128, 128, 128, 120))
        hex_type = '#{:02X}{:02X}{:02X}'.format(tc[0], tc[1], tc[2])
        hv = _viridis_rgb(min(1.0, (max(0, obj.height_max) / 45.0) ** 0.5))
        hex_height = '#{:02X}{:02X}{:02X}'.format(*hv)

        out_features.append({
            'type': 'Feature',
            'geometry': mapping(poly_wgs),
            'properties': {
                'id': oid,
                'type': obj.obj_type,
                'group_type': obj.group_type or '',
                'height_class': _height_class(obj.height_max),
                'height_max_m': round(obj.height_max, 2),
                'height_mean_m': round(obj.height_mean, 2),
                'area_sqm': round(obj.area_sqm, 1),
                'confidence': round(obj.confidence, 2),
                'is_manmade': int(obj.is_manmade) if obj.is_manmade else 0,
                'ndvi_mean': round(obj.ndvi_mean, 3) if obj.ndvi_mean else 0.0,
                'color': hex_type,
                'color_height': hex_height,
            },
        })
    log.info('vectorise_to_geojson: %d polygon features', len(out_features))
    return out_features


def _build_kml(features, group_by='type', style_mode='type'):
    """Build a KML string from GeoJSON features (points or polygons), organised into folders.

    style_mode: 'type' — colour by object type (default)
                'height' — colour by viridis height ramp
    """
    import xml.etree.ElementTree as ET

    # Derive KML colours (AABBGGRR) from the canonical SEGMENT_COLORS
    TYPE_KML_COLORS = {
        t: 'ff{:02x}{:02x}{:02x}'.format(rgba[2], rgba[1], rgba[0])
        for t, rgba in SEGMENT_COLORS.items()
    }

    # Group features
    groups = {}
    for f in features:
        p = f.get('properties', {})
        h_max = p.get('height_max_m') or p.get('height_after_m') or 0
        hc = _height_class(h_max)
        key = p.get('type', 'unknown') if group_by == 'type' else hc
        groups.setdefault(key, []).append((f, p, hc))

    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<kml xmlns="http://www.opengis.net/kml/2.2">',
             '<Document>',
             '<name>Landscape Analysis Export</name>']

    # Styles — include IconStyle (points), PolyStyle (fill), LineStyle (outline)
    for tname, color in TYPE_KML_COLORS.items():
        # Semi-transparent fill: replace 'ff' alpha with '80' (~50% opacity)
        fill_color = '80' + color[2:]
        lines.append(
            f'<Style id="style-{tname}">'
            f'<IconStyle><color>{color}</color><scale>0.8</scale>'
            '<Icon><href>http://maps.google.com/mapfiles/kml/shapes/placemark_circle.png</href></Icon>'
            '</IconStyle>'
            f'<LineStyle><color>{color}</color><width>1.5</width></LineStyle>'
            f'<PolyStyle><color>{fill_color}</color></PolyStyle>'
            '</Style>'
        )

    # Default style
    lines.append(
        '<Style id="style-default">'
        '<IconStyle><color>ff888888</color><scale>0.6</scale>'
        '<Icon><href>http://maps.google.com/mapfiles/kml/shapes/placemark_circle.png</href></Icon>'
        '</IconStyle>'
        '<LineStyle><color>ff888888</color><width>1</width></LineStyle>'
        '<PolyStyle><color>80888888</color></PolyStyle>'
        '</Style>'
    )

    # Height-based viridis styles (10 buckets: 0-5, 5-10, ..., 40-45, 45+)
    HEIGHT_BUCKETS = 10
    for i in range(HEIGHT_BUCKETS):
        t_val = (i + 0.5) / HEIGHT_BUCKETS  # midpoint fraction 0..1
        rgb = _viridis_rgb(t_val)
        color = 'ff{:02x}{:02x}{:02x}'.format(rgb[2], rgb[1], rgb[0])  # KML AABBGGRR
        fill_color = '80' + color[2:]
        lines.append(
            f'<Style id="style-h{i}">'
            f'<IconStyle><color>{color}</color><scale>0.8</scale>'
            '<Icon><href>http://maps.google.com/mapfiles/kml/shapes/placemark_circle.png</href></Icon>'
            '</IconStyle>'
            f'<LineStyle><color>{color}</color><width>1.5</width></LineStyle>'
            f'<PolyStyle><color>{fill_color}</color></PolyStyle>'
            '</Style>'
        )

    def _coords_to_kml_ring(ring_coords):
        """Convert a GeoJSON ring [[lon,lat], ...] to KML coordinate string."""
        parts = []
        for c in ring_coords:
            lon, lat = c[0], c[1]
            alt = c[2] if len(c) > 2 else 0
            parts.append(f'{lon},{lat},{alt}')
        return ' '.join(parts)

    for group_name in sorted(groups.keys()):
        items = groups[group_name]
        lines.append(f'<Folder><name>{_xml_escape(group_name)} ({len(items)})</name>')
        for feat, props, hc in items:
            geom = feat.get('geometry', {})
            geom_type = geom.get('type', '')
            coords = geom.get('coordinates', [])
            if not coords:
                continue
            tname = props.get('type', 'unknown')
            if style_mode == 'height':
                h_bucket = min(int((h_max / 45.0) ** 0.5 * HEIGHT_BUCKETS),
                               HEIGHT_BUCKETS - 1)
                if h_bucket < 0: h_bucket = 0
                style_id = f'style-h{h_bucket}'
            else:
                style_id = f'style-{tname}' if tname in TYPE_KML_COLORS else 'style-default'
            h_max = props.get('height_max_m', 0) or 0
            area = props.get('area_sqm', 0) or 0
            rgba = SEGMENT_COLORS.get(tname, (128, 128, 128, 120))
            hex_color = '#{:02X}{:02X}{:02X}'.format(rgba[0], rgba[1], rgba[2])
            desc_parts = [f'Type: {tname}', f'Color: {hex_color}',
                         f'Height class: {hc}',
                         f'Height max: {h_max:.1f}m', f'Area: {area:.0f} m\u00b2']
            if props.get('confidence'):
                desc_parts.append(f'Confidence: {props["confidence"]:.0%}')
            if props.get('group_type'):
                desc_parts.append(f'Group: {props["group_type"]}')
            desc = '<br/>'.join(desc_parts)
            name_str = f'{tname} ({h_max:.1f}m, {area:.0f}m\u00b2)'

            # Build geometry KML
            if geom_type == 'Polygon' and coords:
                rings_kml = ''
                for i, ring in enumerate(coords):
                    tag = 'outerBoundaryIs' if i == 0 else 'innerBoundaryIs'
                    rings_kml += (f'<{tag}><LinearRing>'
                                  f'<coordinates>{_coords_to_kml_ring(ring)}</coordinates>'
                                  f'</LinearRing></{tag}>')
                geom_kml = f'<Polygon><tessellate>1</tessellate>{rings_kml}</Polygon>'
            elif geom_type == 'MultiPolygon' and coords:
                polys_kml = ''
                for poly_coords in coords:
                    rings_kml = ''
                    for i, ring in enumerate(poly_coords):
                        tag = 'outerBoundaryIs' if i == 0 else 'innerBoundaryIs'
                        rings_kml += (f'<{tag}><LinearRing>'
                                      f'<coordinates>{_coords_to_kml_ring(ring)}</coordinates>'
                                      f'</LinearRing></{tag}>')
                    polys_kml += f'<Polygon><tessellate>1</tessellate>{rings_kml}</Polygon>'
                geom_kml = f'<MultiGeometry>{polys_kml}</MultiGeometry>'
            elif geom_type == 'Point' and len(coords) >= 2:
                lon, lat = coords[0], coords[1]
                alt = coords[2] if len(coords) > 2 else 0
                geom_kml = f'<Point><coordinates>{lon},{lat},{alt}</coordinates></Point>'
            else:
                continue

            lines.append(f'<Placemark><name>{_xml_escape(name_str)}</name>'
                         f'<description><![CDATA[{desc}]]></description>'
                         f'<styleUrl>#{style_id}</styleUrl>'
                         f'<ExtendedData>'
                         f'<Data name="color"><value>{hex_color}</value></Data>'
                         f'<Data name="type"><value>{_xml_escape(tname)}</value></Data>'
                         f'</ExtendedData>'
                         f'{geom_kml}'
                         '</Placemark>')
        lines.append('</Folder>')

    lines.append('</Document></kml>')
    return '\n'.join(lines)


def _xml_escape(s):
    """Escape XML special characters."""
    return (str(s).replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;').replace('"', '&quot;'))


def _fix_gpkg_raster_crs(gpkg_path: str):
    """Ensure GPKG raster layers are properly registered for QGIS.

    Layers written by rasterio fall into two categories:
    - float32 (DTM/DSM/etc): already '2d-gridded-coverage' with proper ancillary
    - uint8 (Ortho/CIR/segment_type/WorldCover/Hansen): registered as 'tiles'

    The 'tiles' data_type is the correct GPKG standard for PNG/JPEG tile pyramids.
    GDAL and QGIS both read CRS from 'tiles' layers via gpkg_tile_matrix_set.srs_id.
    Do NOT convert 'tiles' to '2d-gridded-coverage' — that extension is for
    single-band gridded elevation data (TIFF tiles) and breaks multi-band
    JPEG/PNG layers (Ortho, CIR) in QGIS, causing 'h_band null' errors and
    the raster to appear at 0,0 without CRS.

    This function:
    1. Ensures the gpkg_spatial_ref_sys entry is complete (WKT1 + WKT2)
    2. Repairs uint8 layers that were wrongly converted to '2d-gridded-coverage'
       by an older version of this code (reverts them to 'tiles' and cleans up
       bogus extension/ancillary entries)
    """
    import sqlite3 as _sq
    if not os.path.exists(gpkg_path) or os.path.getsize(gpkg_path) == 0:
        return
    conn = _sq.connect(gpkg_path)
    try:
        # --- 1. Ensure EPSG:3035 has both WKT1 and WKT2 definitions ---
        row = conn.execute(
            "SELECT definition, definition_12_063 FROM gpkg_spatial_ref_sys "
            "WHERE srs_id = 3035"
        ).fetchone()
        if row:
            wkt1, wkt2 = row
            needs_update = False
            if not wkt1 or wkt1 == 'undefined':
                from pyproj import CRS
                wkt1 = CRS.from_epsg(3035).to_wkt('WKT1_GDAL')
                needs_update = True
            if not wkt2 or wkt2 == 'undefined':
                from pyproj import CRS
                wkt2 = CRS.from_epsg(3035).to_wkt('WKT2_2019')
                needs_update = True
            if needs_update:
                conn.execute(
                    "UPDATE gpkg_spatial_ref_sys "
                    "SET definition = ?, definition_12_063 = ? "
                    "WHERE srs_id = 3035",
                    (wkt1, wkt2)
                )
                log.info("Updated EPSG:3035 WKT definitions in %s", gpkg_path)

        # --- 2. Repair uint8 layers wrongly registered as 2d-gridded-coverage ---
        # Legitimate float32 gridded layers have column_name='tile_data' in
        # gpkg_extensions.  Bogus uint8 layers (from old code) have
        # column_name IS NULL.  Revert those to 'tiles' data_type and clean
        # up the spurious extension + ancillary rows.
        try:
            bogus = conn.execute(
                "SELECT table_name FROM gpkg_extensions "
                "WHERE extension_name = 'gpkg_2d_gridded_coverage' "
                "AND column_name IS NULL "
                "AND table_name NOT IN "
                "  ('gpkg_2d_gridded_coverage_ancillary', "
                "   'gpkg_2d_gridded_tile_ancillary')"
            ).fetchall()
            if bogus:
                bogus_names = [r[0] for r in bogus]
                log.info("Repairing %d uint8 layers wrongly registered as "
                         "2d-gridded-coverage: %s", len(bogus_names), bogus_names)
                for tname in bogus_names:
                    conn.execute(
                        "UPDATE gpkg_contents SET data_type = 'tiles' "
                        "WHERE table_name = ? AND data_type = '2d-gridded-coverage'",
                        (tname,)
                    )
                    conn.execute(
                        "DELETE FROM gpkg_extensions "
                        "WHERE table_name = ? "
                        "AND extension_name = 'gpkg_2d_gridded_coverage' "
                        "AND column_name IS NULL",
                        (tname,)
                    )
                    try:
                        conn.execute(
                            "DELETE FROM gpkg_2d_gridded_coverage_ancillary "
                            "WHERE tile_matrix_set_name = ?",
                            (tname,)
                        )
                    except Exception:
                        pass
                    try:
                        conn.execute(
                            "DELETE FROM gpkg_2d_gridded_tile_ancillary "
                            "WHERE tpudt_name = ?",
                            (tname,)
                        )
                    except Exception:
                        pass
        except Exception as e:
            log.debug("GPKG repair check skipped (no extensions table?): %s", e)

        conn.commit()
    except Exception as e:
        log.warning("GPKG CRS fix failed for %s: %s", gpkg_path, e)
    finally:
        conn.close()


def _gpkg_core(features: list, params: dict, task_id: str = '') -> tuple:
    """Core GeoPackage building logic. Returns (tmp_path, table_count, elapsed_s)."""
    t0 = time.time()
    dataset = params.get('dataset', ti.DEFAULT_DATASET)

    # --- Parse layer selection params ---
    _bool = lambda k, d='false': str(params.get(k, d)).lower() in ('true', '1', 'yes')
    include_dtm = _bool('include_dtm', 'true') or _bool('include_dsm', 'true')
    include_segments = _bool('include_segments', 'false')
    include_segments_vector = _bool('include_segments_vector', 'false')
    include_ortho_legacy = _bool('include_ortho', 'false')

    ortho_years_str = params.get('ortho_years', '')
    ortho_years = [int(y.strip()) for y in ortho_years_str.split(',') if y.strip().isdigit()] if ortho_years_str else []
    if include_ortho_legacy and not ortho_years:
        ortho_years = [ti.dataset_to_year(dataset)]

    raster_layers_str = params.get('raster_layers', '')
    raster_layers = [x.strip() for x in raster_layers_str.split(',') if x.strip()] if raster_layers_str else []

    type_filter_str = params.get('types', None)
    type_filter = set(t.strip() for t in type_filter_str.split(',')) if type_filter_str else None
    color_mode = params.get('color_mode', 'type')

    feat = features[0]
    geom = feat['geometry']
    geom_3035 = ti.geometry_to_3035(geom)
    if geom.geom_type == 'Point':
        geom_3035 = geom_3035.buffer(100)
    _validate_area(geom_3035, public=bool(params.get('_public')) or None)

    _progress_set(task_id, 'gpkg_raster', 'Reading DTM/DSM…')
    data = raster_io.read_dtm_dsm(geom_3035, dataset)
    dtm = data['dtm']
    dsm = data['dsm']
    ndsm = data['ndsm']
    tf = data['transform']
    h, w = data['shape']
    mask = data['mask']

    tmp = tempfile.NamedTemporaryFile(suffix='.gpkg', delete=False)
    tmp_path = tmp.name
    tmp.close()
    os.unlink(tmp_path)  # GPKG driver needs a fresh path

    table_count = 0

    def _write_gpkg_table(name, arrays_list, dtype='float32', descriptions=None):
        """Write one raster table to the GPKG. First call creates, rest append."""
        nonlocal table_count
        n = len(arrays_list)
        opts = dict(
            driver='GPKG', width=w, height=h, count=n,
            dtype=dtype, crs='EPSG:3035', transform=tf,
            RASTER_TABLE=name, RASTER_IDENTIFIER=name,
        )
        if dtype == 'float32':
            opts['nodata'] = float('nan')
        if table_count > 0:
            opts['APPEND_SUBDATASET'] = 'YES'
        with rasterio.open(tmp_path, 'w', **opts) as dst:
            for i, arr in enumerate(arrays_list, 1):
                out = arr[:h, :w] if arr.shape[0] >= h and arr.shape[1] >= w else arr
                dst.write(out, i)
                if descriptions and i <= len(descriptions):
                    dst.set_band_description(i, descriptions[i - 1])
        table_count += 1
        log.info("GPKG table %s: %d bands (%s)", name, n, dtype)

    # --- Core DTM/DSM/nDSM (1 band each = cleaner in QGIS) ---
    if include_dtm:
        _progress_set(task_id, 'gpkg_dtm', 'Writing DTM/DSM/nDSM…')
        _write_gpkg_table('DTM', [dtm.astype(np.float32)])
        _write_gpkg_table('DSM', [dsm.astype(np.float32)])
        _write_gpkg_table('nDSM', [ndsm.astype(np.float32)])

    # --- Orthophoto for each requested year (RGBA uint8) ---
    rgb = None
    for year in ortho_years:
        try:
            import ortho_io
            _progress_set(task_id, 'gpkg_ortho', f'Writing ortho {year}…')
            rgb_arr, nir = ortho_io.read_ortho_for_als(data, year=year)
            if rgb_arr is not None:
                bands_u8 = [rgb_arr[0], rgb_arr[1], rgb_arr[2]]
                descs = ['Red', 'Green', 'Blue']
                if nir is not None:
                    bands_u8.append(nir)
                    descs.append('NIR')
                _write_gpkg_table(f'Ortho_{year}', bands_u8,
                                  dtype='uint8', descriptions=descs)
                if rgb is None:
                    rgb = rgb_arr
        except Exception as e:
            log.warning("Ortho %d for gpkg failed: %s", year, e)

    # --- Segment type/height rasters ---
    if include_segments:
        try:
            _progress_set(task_id, 'gpkg_segments', 'Building segment rasters…')
            labels = None
            objects = None
            cache_key_check = f"{geom_3035.bounds}_{dataset}"
            if _seg_cache.get("labels") is not None and _seg_cache["key"] and cache_key_check in _seg_cache["key"]:
                log.info("GeoPackage: using cached segmentation (in-process)")
                labels = _seg_cache["labels"]
                objects = _seg_cache["objects"]
            else:
                # Try file-backed cache (cross-worker)
                _dc = _seg_cache_scan(cache_key_check)
                if _dc is not None:
                    log.info("GeoPackage: using cached segmentation (disk)")
                    labels = _dc['labels']
                    objects = _dc['objects']
            if labels is None:
                spectral = None
                if rgb is not None:
                    import ortho_io
                    _, nir_arr = ortho_io.read_ortho_for_als(data)
                    spectral = ortho_io.compute_spectral_indices(rgb, nir=nir_arr)
                    spectral["red"] = rgb[0].astype(np.float32)
                    spectral["green"] = rgb[1].astype(np.float32)
                    spectral["blue"] = rgb[2].astype(np.float32)
                    if nir_arr is not None:
                        spectral["nir"] = nir_arr.astype(np.float32)
                _il = None
                _incl_infra = str(params.get('include_infra', 'true')).lower() in ('true', '1', 'yes')
                if _incl_infra:
                    try:
                        from infrastructure_lookup import InfrastructureLookup
                        from pyproj import Transformer as _Tx2
                        _tx2 = _Tx2.from_crs('EPSG:3035', 'EPSG:4326', always_xy=True)
                        _b = geom_3035.bounds
                        _w4, _s4 = _tx2.transform(_b[0], _b[1])
                        _e4, _n4 = _tx2.transform(_b[2], _b[3])
                        _il = InfrastructureLookup.for_bbox(_w4, _s4, _e4, _n4)
                    except Exception:
                        pass
                _mark_uncertain = str(params.get('mark_uncertain', 'false')).lower() in ('true', '1', 'yes')
                result = seg.segment_and_classify(
                    dtm, dsm, mask, tf, spectral=spectral,
                    observation_year=ti.dataset_to_year(dataset),
                    infra_lookup=_il,
                    mark_uncertain=_mark_uncertain,
                )
                objects = result['objects']
                labels = result['labels']

            if labels is not None and objects is not None:
                if type_filter:
                    seg_filtered = [o for o in objects if o.obj_type in type_filter]
                else:
                    seg_filtered = list(objects)
                seg_filtered = _apply_height_filter_objects(seg_filtered, params)
                filtered_ids = {o.obj_id for o in seg_filtered}

                type_raster = np.zeros((h, w), dtype=np.float32)
                obj_map = {o.obj_id: o for o in objects}
                for oid in filtered_ids:
                    if oid in obj_map:
                        type_raster[labels == oid] = float(obj_map[oid].type_code)
                height_raster = np.where(ndsm > 0, ndsm, 0).astype(np.float32)

                _write_gpkg_table('segment_type', [type_raster])
                _write_gpkg_table('segment_height', [height_raster])
            else:
                log.info("GeoPackage: skipping segment layers (no segment data available)")
        except Exception as e:
            log.warning("Segments for gpkg failed: %s", e)

    # --- Vector segment polygons ---
    if include_segments_vector:
        try:
            _progress_set(task_id, 'gpkg_vector', 'Vectorising segments…')
            # Get labels + objects (reuse from raster segments if already loaded)
            v_labels = None
            v_objects = None
            cache_key_check = f"{geom_3035.bounds}_{dataset}"
            if include_segments and labels is not None:
                v_labels, v_objects = labels, objects
            else:
                if _seg_cache.get('labels') is not None and _seg_cache.get('key') and cache_key_check in _seg_cache['key']:
                    v_labels = _seg_cache['labels']
                    v_objects = _seg_cache['objects']
                else:
                    _dc = _seg_cache_scan(cache_key_check)
                    if _dc is not None:
                        v_labels = _dc['labels']
                        v_objects = _dc['objects']
            if v_labels is not None and v_objects is not None:
                # Apply type filter
                if type_filter:
                    v_filtered = [o for o in v_objects if o.obj_type in type_filter]
                else:
                    v_filtered = list(v_objects)
                # Apply height filter
                v_filtered = _apply_height_filter_objects(v_filtered, params)
                filtered_ids = {o.obj_id for o in v_filtered}

                # Vectorise the labels raster
                label_int = v_labels.astype(np.int32)
                seg_mask = mask & np.isin(label_int, list(filtered_ids))

                # Delegate to the processor's canonical full-attribute
                # writers (same 55-prop schema as the Zenodo *_full/_light
                # GPKGs: shape, terrain, spectral, temporal, texture, SAR,
                # phenology, RF provenance). Chunked writerecords() —
                # per-record writes into a raster-laden GPKG are ~100x
                # slower (25s vs 0.25s for 10k polys).
                import austria_processor as _ap
                obs_year = ti.dataset_to_year(dataset)
                v_objs_filtered = [o for o in v_objects if o.obj_id in filtered_ids]
                _ap._write_segment_vectors(
                    tmp_path, label_int, v_objs_filtered, seg_mask, tf,
                    layer_name='segments', obs_year=obs_year)
                table_count += 1
                # Centroid points (WGS84) — mirrors API GeoJSON + Zenodo GPKGs
                try:
                    _ap._write_segment_points(
                        tmp_path, v_objs_filtered,
                        layer_name='segment_points', obs_year=obs_year)
                    table_count += 1
                except Exception as e:
                    log.warning('GPKG segment_points failed: %s', e)
                # Processor writer styles by type; add height style if asked
                if color_mode == 'height':
                    try:
                        _write_gpkg_categorized_style(tmp_path, 'segments', 'height')
                    except Exception as e:
                        log.warning('GPKG style table failed: %s', e)
            else:
                log.info('GeoPackage: skipping vector segments (no segment data available)')
        except Exception as e:
            log.warning('Vector segments for gpkg failed: %s', e)

    # --- Rendered RGBA raster overlays ---
    geom_wgs = _extract_single_geom(features)
    for rlayer in raster_layers:
        try:
            _progress_set(task_id, 'gpkg_overlay', f'Rendering {rlayer}…')
            rgba = _render_overlay_for_gpkg(
                rlayer, data, geom_3035, geom_wgs, dataset,
                type_filter, color_mode, params,
            )
            if rgba is not None:
                bands_u8 = [rgba[:, :, i] for i in range(4)]
                _write_gpkg_table(rlayer, bands_u8, dtype='uint8',
                                  descriptions=['R', 'G', 'B', 'A'])
        except Exception as e:
            log.warning("Raster overlay %s for gpkg failed: %s", rlayer, e)

    # Fix CRS for uint8 raster layers (GDAL registers as 'tiles' not '2d-gridded-coverage')
    _fix_gpkg_raster_crs(tmp_path)

    elapsed = round(time.time() - t0, 2)
    return tmp_path, table_count, elapsed


def _write_gpkg_categorized_style(gpkg_path: str, layer_name: str, color_mode: str = 'type'):
    """Write a QGIS-compatible layer_styles table so the GPKG auto-renders.

    Uses the ``color`` (type) or ``color_height`` field as a data-defined
    fill colour, depending on *color_mode*.
    """
    import sqlite3
    color_field = 'color_height' if color_mode == 'height' else 'color'

    # Build a QML style XML that uses data-defined colour from the color field
    qml = (
        '<!DOCTYPE qgis PUBLIC "http://mrcc.com/qgis.dtd" "SYSTEM">'
        '<qgis version="3.34">'
        '<renderer-v2 type="singleSymbol" symbollevels="0" enableorderby="0">'
        '<symbols>'
        '<symbol type="fill" name="0" clip_to_extent="1" alpha="0.7">'
        '<layer class="SimpleFill" enabled="1" locked="0" pass="0">'
        '<Option type="Map">'
        '<Option type="QString" value="solid" name="style"/>'
        '<Option type="QString" value="0.35,0.35,0.35,255,rgb:0,0,0,1" name="outline_color"/>'
        '<Option type="QString" value="0.2" name="outline_width"/>'
        '</Option>'
        f'<data_defined_properties><Property><Option type="Map">'
        f'<Option type="Map" name="properties"><Option type="Map" name="fillColor">'
        f'<Option type="bool" value="true" name="active"/>'
        f'<Option type="QString" value="&quot;{color_field}&quot;" name="expression"/>'
        f'<Option type="int" value="3" name="type"/>'
        f'</Option></Option></Option></Property></data_defined_properties>'
        '</layer></symbol></symbols></renderer-v2></qgis>'
    )

    conn = sqlite3.connect(gpkg_path)
    try:
        conn.execute(
            'CREATE TABLE IF NOT EXISTS layer_styles ('
            'id INTEGER PRIMARY KEY AUTOINCREMENT,'
            'f_table_catalog TEXT DEFAULT \'\','
            'f_table_schema TEXT DEFAULT \'\','
            'f_table_name TEXT,'
            'f_geometry_column TEXT,'
            'styleName TEXT,'
            'styleQML TEXT,'
            'styleSLD TEXT,'
            'useAsDefault BOOLEAN,'
            'description TEXT,'
            'owner TEXT,'
            'ui TEXT,'
            'update_time TIMESTAMP DEFAULT (strftime(\'%Y-%m-%dT%H:%M:%fZ\',\'now\'))'
            ')'
        )
        conn.execute(
            'INSERT INTO layer_styles '
            '(f_table_name, f_geometry_column, styleName, styleQML, useAsDefault, description) '
            'VALUES (?, ?, ?, ?, 1, ?)',
            (layer_name, 'geom', f'Segment {color_mode}', qml,
             f'Auto-generated colour-by-{color_mode} style'),
        )
        conn.commit()
    finally:
        conn.close()
    log.info('GPKG style written for %s (color_mode=%s)', layer_name, color_mode)


def _render_overlay_for_gpkg(layer_id, data, geom_3035, geom_wgs, dataset,
                              type_filter, color_mode, params):
    """Render a single overlay layer as RGBA array in EPSG:3035 space.

    Returns (h, w, 4) uint8 array or None.
    """
    h, w = data['shape']
    tf = data['transform']
    mask = data['mask']

    ds_map = {
        'dtm-2024': '20240915', 'dtm-2023': '20230915', 'dtm-2022': '20220915',
        'dsm-2024': '20240915', 'dsm-2023': '20230915', 'dsm-2022': '20220915',
    }

    if layer_id.startswith('dtm-'):
        ds = ds_map.get(layer_id, dataset)
        d = raster_io.read_dtm_dsm(geom_3035, ds) if ds != dataset else data
        return _dtm_rgba(d['dtm'], d['mask'])

    elif layer_id.startswith('dsm-'):
        ds = ds_map.get(layer_id, dataset)
        d = raster_io.read_dtm_dsm(geom_3035, ds) if ds != dataset else data
        return _ndsm_rgba(d['ndsm'], d['dsm'], d['mask'])

    elif layer_id.startswith('cir-'):
        # CIR false-color: NIR→R, Red→G, Green→B
        year_str = layer_id.split('-', 1)[1]
        year = int(year_str) if year_str.isdigit() else None
        import ortho_io
        rgb_arr, nir = ortho_io.read_ortho_for_als(data, year=year)
        if nir is None or rgb_arr is None:
            return None
        rgba = np.zeros((h, w, 4), dtype=np.uint8)
        rgba[:, :, 0] = nir[:h, :w]
        rgba[:, :, 1] = rgb_arr[0, :h, :w]
        rgba[:, :, 2] = rgb_arr[1, :h, :w]
        rgba[:, :, 3] = np.where(mask[:h, :w], 255, 0)
        return rgba

    elif layer_id == 'hansen':
        bbox_wgs = geom_wgs.bounds if hasattr(geom_wgs, 'bounds') else _extract_single_geom([{'geometry': geom_wgs}]).bounds
        prior = hansen.get_forest_prior(bbox_wgs, tf, (h, w))
        rgba = np.zeros((h, w, 4), dtype=np.uint8)
        forest = prior['current_forest']
        rgba[forest] = [20, 120, 20, 140]
        gain = prior['gain']
        rgba[gain] = [0, 200, 200, 180]
        ly = prior['loss_year']
        loss = ly > 0
        brightness = np.clip(80 + (ly.astype(np.float32) / 24.0) * 175, 80, 255).astype(np.uint8)
        rgba[:, :, 0][loss] = brightness[loss]
        rgba[:, :, 1][loss] = 0
        rgba[:, :, 2][loss] = brightness[loss]
        rgba[:, :, 3][loss] = 200
        rgba[:, :, 3][~mask] = 0
        return rgba

    elif layer_id == 'raster':
        # Segment classification raster — needs segmentation
        import object_segmentation as oseg
        labels = None
        objects = None
        seg_mask = None
        seg_ndsm = None
        cache_key_check = f"{geom_3035.bounds}_{dataset}"
        if _seg_cache["key"] and cache_key_check in _seg_cache["key"]:
            labels = _seg_cache["labels"]
            objects = _seg_cache["objects"]
            seg_mask = _seg_cache["mask"]
            seg_ndsm = _seg_cache.get("ndsm")
        else:
            # Try file-backed cache (cross-worker)
            _dc = _seg_cache_scan(cache_key_check)
            if _dc is not None:
                log.info("MBTiles raster: using cached segmentation (disk)")
                labels = _dc['labels']
                objects = _dc['objects']
                seg_mask = _dc['mask']
                seg_ndsm = _dc.get('ndsm')
        if not (labels is not None and objects is not None):
            log.info("gpkg raster overlay: running segmentation")
            spectral = None
            try:
                import ortho_io
                rgb_arr, nir = ortho_io.read_ortho_for_als(data)
                if rgb_arr is not None:
                    spectral = ortho_io.compute_spectral_indices(rgb_arr, nir=nir)
                    spectral["red"] = rgb_arr[0].astype(np.float32)
                    spectral["green"] = rgb_arr[1].astype(np.float32)
                    spectral["blue"] = rgb_arr[2].astype(np.float32)
                    if nir is not None:
                        spectral["nir"] = nir.astype(np.float32)
            except Exception:
                pass
            _il2 = None
            _incl_infra2 = str(params.get('include_infra', 'true')).lower() in ('true', '1', 'yes')
            if _incl_infra2:
                try:
                    from infrastructure_lookup import InfrastructureLookup
                    from pyproj import Transformer as _Tx3
                    _tx3 = _Tx3.from_crs('EPSG:3035', 'EPSG:4326', always_xy=True)
                    _b2 = geom_3035.bounds
                    _w42, _s42 = _tx3.transform(_b2[0], _b2[1])
                    _e42, _n42 = _tx3.transform(_b2[2], _b2[3])
                    _il2 = InfrastructureLookup.for_bbox(_w42, _s42, _e42, _n42)
                except Exception:
                    pass
            _mark_uncertain2 = str(params.get('mark_uncertain', 'false')).lower() in ('true', '1', 'yes')
            result = seg.segment_and_classify(
                data['dtm'], data['dsm'], mask, tf, spectral=spectral,
                observation_year=ti.dataset_to_year(dataset),
                infra_lookup=_il2,
                mark_uncertain=_mark_uncertain2,
            )
            labels = result['labels']
            objects = result['objects']
            seg_mask = mask
            seg_ndsm = data.get('ndsm')

        hf = _parse_height_filter(params) if params else None
        rgba = _segment_rgba(
            labels, objects, seg_mask,
            type_filter, color_mode=color_mode, ndsm=seg_ndsm,
            height_filter=hf,
        )
        return rgba

    return None


# === SECTION: /api/v1/export/mbtiles endpoint ===

@app.route('/api/v1/export/mbtiles', methods=['POST'])
def export_mbtiles():
    """Export a single raster layer as MBTiles for offline mobile use.

    Query params:
      layer=dtm-2024|ortho-2024|cir-2024|... (required)
      min_zoom=10 (default 10)
      max_zoom=18 (default 18)
      async=true  Return 202 with task_id
    """
    try:
        features = _get_geometry()
        params = _get_params()
        layer = request.args.get('layer', params.get('layer', ''))
        if not layer:
            return _error('layer parameter required')

        run_async = str(request.args.get('async', 'false')).lower() in ('true', '1', 'yes')
        task_id = request.args.get('task_id', str(uuid.uuid4()))
        if _public_request():
            task_id = str(uuid.uuid4())
        for _f in features:
            _validate_area(ti.geometry_to_3035(shape(_f['geometry'])))
        _mark_public_task(task_id)

        if run_async:
            _progress_start(task_id)
            thread = threading.Thread(
                target=_mbtiles_worker,
                args=(task_id, features, params, layer),
                daemon=True,
            )
            thread.start()
            return jsonify({"task_id": task_id, "status": "running"}), 202

        # Sync
        path, elapsed = _mbtiles_core(features, params, layer)
        return send_file(path, mimetype='application/x-sqlite3',
                        as_attachment=True, download_name=f'{layer}.mbtiles')
    except Exception as e:
        log.error("mbtiles export: %s", traceback.format_exc())
        return _error(str(e))


def _mbtiles_worker(task_id, features, params, layer):
    try:
        _progress_set(task_id, 'mbtiles_export', f'Building {layer} MBTiles\u2026')
        with _public_slot_ctx(params):
            path, elapsed = _mbtiles_core(features, params, layer, task_id=task_id)
        dest = _RESULTS_DIR / f"{task_id}.mbtiles"
        import shutil
        shutil.move(path, str(dest))
        _progress_done(task_id)
        log.info("MBTiles %s completed: %.1fs", task_id, elapsed)
    except Exception as e:
        log.error("MBTiles %s failed: %s", task_id, traceback.format_exc())
        _progress_error(task_id, str(e))


@app.route('/api/v1/export/mbtiles/download/<task_id>', methods=['GET'])
def download_mbtiles(task_id):
    if not task_id or not re.match(r'^[a-f0-9\\-]+$', task_id):
        return _error('Invalid task_id', 400)
    try:
        dest = _safe_child(_RESULTS_DIR, task_id, '.mbtiles')
    except ValueError:
        return _error('Invalid task_id', 400)
    if not dest.exists() or not _task_visible(task_id):
        return _error('MBTiles not found or not ready yet', 404)
    from werkzeug.utils import secure_filename as _sfn
    layer_name = _sfn(request.args.get('layer', 'layer')) or 'layer'
    resp = send_file(str(dest), mimetype='application/x-sqlite3',
                    as_attachment=True, download_name=f'{layer_name}.mbtiles')
    @resp.call_on_close
    def _cleanup():
        try:
            dest.unlink(missing_ok=True)
            (_PROGRESS_DIR / f"{task_id}.json").unlink(missing_ok=True)
        except Exception:
            pass
    return resp


def _mbtiles_core(features, params, layer, task_id=''):
    """Generate MBTiles for a single raster layer."""
    import sqlite3, math
    t0 = time.time()

    feat = features[0]
    geom = feat['geometry']
    geom_3035 = ti.geometry_to_3035(geom)
    if geom.geom_type == 'Point':
        geom_3035 = geom_3035.buffer(100)
    _validate_area(geom_3035, public=bool(params.get('_public')) or None)

    dataset = params.get('dataset', ti.DEFAULT_DATASET)
    min_zoom = int(params.get('min_zoom', '10'))
    max_zoom = int(params.get('max_zoom', '16'))

    # Generate the overlay image
    _progress_set(task_id, 'mbtiles_render', f'Rendering {layer}\u2026')

    # Get the overlay PNG + bounds (reuse existing overlay logic)
    geom_wgs = geom
    data = _get_cached_raster(geom_3035, dataset)
    if data is None:
        data = raster_io.read_dtm_dsm(geom_3035, dataset)

    rgba, bounds_wgs = _render_overlay_for_mbtiles(layer, data, geom_3035, geom_wgs, dataset, params, task_id)
    if rgba is None:
        raise ValueError(f'Could not render layer {layer}')

    # bounds_wgs = (south, west, north, east)
    s, w, n, e = bounds_wgs

    # Create MBTiles
    tmp = tempfile.NamedTemporaryFile(suffix='.mbtiles', delete=False)
    tmp_path = tmp.name
    tmp.close()

    conn = sqlite3.connect(tmp_path)
    c = conn.cursor()
    c.execute('CREATE TABLE metadata (name TEXT, value TEXT)')
    c.execute('CREATE TABLE tiles (zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER, tile_data BLOB)')
    c.execute('CREATE UNIQUE INDEX tile_index ON tiles (zoom_level, tile_column, tile_row)')

    c.execute("INSERT INTO metadata VALUES ('name', ?)", (layer,))
    c.execute("INSERT INTO metadata VALUES ('format', 'png')")
    c.execute("INSERT INTO metadata VALUES ('bounds', ?)", (f'{w},{s},{e},{n}',))
    c.execute("INSERT INTO metadata VALUES ('minzoom', ?)", (str(min_zoom),))
    c.execute("INSERT INTO metadata VALUES ('maxzoom', ?)", (str(max_zoom),))
    c.execute("INSERT INTO metadata VALUES ('type', 'overlay')")

    from PIL import Image
    # rgba is a numpy array (H, W, 4)
    src_img = Image.fromarray(rgba)
    src_w, src_h = src_img.size

    total_tiles = 0
    for zoom in range(min_zoom, max_zoom + 1):
        _progress_set(task_id, 'mbtiles_tiles', f'Zoom {zoom}/{max_zoom}')
        n_tiles = 2 ** zoom

        # Tile bounds in tile coordinates
        x_min = int((w + 180) / 360 * n_tiles)
        x_max = int((e + 180) / 360 * n_tiles)
        y_min_merc = int((1 - math.log(math.tan(math.radians(n)) + 1/math.cos(math.radians(n))) / math.pi) / 2 * n_tiles)
        y_max_merc = int((1 - math.log(math.tan(math.radians(s)) + 1/math.cos(math.radians(s))) / math.pi) / 2 * n_tiles)

        x_min = max(0, x_min)
        x_max = min(n_tiles - 1, x_max)
        y_min_merc = max(0, y_min_merc)
        y_max_merc = min(n_tiles - 1, y_max_merc)

        for tx in range(x_min, x_max + 1):
            for ty_merc in range(y_min_merc, y_max_merc + 1):
                # Tile bounds in WGS84
                tile_w = tx / n_tiles * 360 - 180
                tile_e = (tx + 1) / n_tiles * 360 - 180
                tile_n_rad = math.atan(math.sinh(math.pi * (1 - 2 * ty_merc / n_tiles)))
                tile_s_rad = math.atan(math.sinh(math.pi * (1 - 2 * (ty_merc + 1) / n_tiles)))
                tile_n_deg = math.degrees(tile_n_rad)
                tile_s_deg = math.degrees(tile_s_rad)

                # Map source image pixels to this tile
                # Source image covers (s,w)->(n,e)
                px_left = (tile_w - w) / (e - w) * src_w
                px_right = (tile_e - w) / (e - w) * src_w
                px_top = (n - tile_n_deg) / (n - s) * src_h
                px_bottom = (n - tile_s_deg) / (n - s) * src_h

                # Crop and resize to 256x256
                crop_box = (int(px_left), int(px_top), int(px_right), int(px_bottom))
                # Skip fully out-of-bounds tiles
                if crop_box[2] <= 0 or crop_box[0] >= src_w or crop_box[3] <= 0 or crop_box[1] >= src_h:
                    continue

                # Clamp
                crop_box = (max(0, crop_box[0]), max(0, crop_box[1]),
                           min(src_w, crop_box[2]), min(src_h, crop_box[3]))
                if crop_box[2] - crop_box[0] < 1 or crop_box[3] - crop_box[1] < 1:
                    continue

                tile_img = src_img.crop(crop_box).resize((256, 256), Image.LANCZOS)

                import io as _io
                buf = _io.BytesIO()
                tile_img.save(buf, format='PNG', optimize=True)
                tile_data = buf.getvalue()

                # TMS y-flip
                tms_y = n_tiles - 1 - ty_merc
                c.execute('INSERT OR REPLACE INTO tiles VALUES (?,?,?,?)',
                         (zoom, tx, tms_y, tile_data))
                total_tiles += 1

    conn.commit()
    conn.close()
    elapsed = time.time() - t0
    log.info("MBTiles %s: %d tiles, %.1fs", layer, total_tiles, elapsed)
    return tmp_path, elapsed


def _render_overlay_for_mbtiles(layer, data, geom_3035, geom_wgs, dataset, params, task_id=''):
    """Render a layer overlay and return (rgba_array, bounds_wgs).
    bounds_wgs = (south, west, north, east)
    """
    from rasterio.warp import reproject, Resampling, calculate_default_transform
    from rasterio.transform import array_bounds

    tf = data['transform']
    h, w_px = data['shape']
    mask = data['mask']

    def _reproject_rgba_to_wgs84(rgba_3035):
        """Reproject an (H, W, 4) uint8 RGBA from EPSG:3035 → EPSG:4326.

        Returns (rgba_wgs, bounds_wgs) where bounds_wgs = (south, west, north, east).
        """
        src_crs = 'EPSG:3035'
        dst_crs = 'EPSG:4326'
        bounds_3035 = array_bounds(h, w_px, tf)
        dst_transform, dst_w, dst_h = calculate_default_transform(
            src_crs, dst_crs, w_px, h, *bounds_3035)
        rgba_wgs = np.zeros((dst_h, dst_w, 4), dtype=np.uint8)
        for band in range(4):
            reproject(
                rgba_3035[:, :, band], rgba_wgs[:, :, band],
                src_transform=tf, src_crs=src_crs,
                dst_transform=dst_transform, dst_crs=dst_crs,
                resampling=Resampling.bilinear,
            )
        # (left, bottom, right, top) → (south, west, north, east)
        b = array_bounds(dst_h, dst_w, dst_transform)
        bounds_wgs = (b[1], b[0], b[3], b[2])
        return rgba_wgs, bounds_wgs

    try:
        # Extract params needed by _render_overlay_for_gpkg
        type_filter_str = params.get('types', None)
        type_filter = set(t.strip() for t in type_filter_str.split(',')) if type_filter_str else None
        color_mode = params.get('color_mode', 'type')

        # Delegate to _render_overlay_for_gpkg which handles all layer types
        # in EPSG:3035, then reproject the result to WGS84.
        rgba_3035 = _render_overlay_for_gpkg(
            layer, data, geom_3035, geom_wgs, dataset,
            type_filter, color_mode, params,
        )

        if rgba_3035 is None:
            # _render_overlay_for_gpkg doesn't handle ortho-* layers;
            # render them here directly.
            if layer.startswith('ortho-'):
                year_str = layer.split('-', 1)[1]
                year = int(year_str) if year_str.isdigit() else None
                import ortho_io
                rgb_arr, nir = ortho_io.read_ortho_for_als(data, year=year)
                if rgb_arr is None:
                    log.error("MBTiles render %s: no ortho data", layer)
                    return None, None
                rgba_3035 = np.zeros((h, w_px, 4), dtype=np.uint8)
                rgba_3035[:, :, 0] = rgb_arr[0, :h, :w_px]
                rgba_3035[:, :, 1] = rgb_arr[1, :h, :w_px]
                rgba_3035[:, :, 2] = rgb_arr[2, :h, :w_px]
                rgba_3035[:, :, 3] = np.where(mask[:h, :w_px], 255, 0)
            else:
                # Unknown layer – fall back to DTM hillshade
                log.warning("MBTiles render %s: unknown layer, falling back to DTM", layer)
                rgba_3035 = _dtm_rgba(data['dtm'], mask)

        if rgba_3035 is None:
            return None, None

        return _reproject_rgba_to_wgs84(rgba_3035)

    except Exception as e:
        log.error("MBTiles render %s failed: %s", layer, e)
        return None, None


# === SECTION: /api/v1/changes endpoint (temporal analysis) ===

@app.route('/api/v1/changes', methods=['POST'])
def changes():
    """Detect changes between two ALS dates. Returns classified change events."""
    try:
        t0 = time.time()
        features = _get_geometry()
        params = _get_params()
        date_a = params.get('date_a', '20220915')
        date_b = params.get('date_b', '20240915')
        min_change = float(params.get('min_change', 1.0))

        feat = features[0]
        geom = feat['geometry']
        geom_3035 = ti.geometry_to_3035(geom)
        if geom.geom_type == 'Point':
            geom_3035 = geom_3035.buffer(200)
        _validate_area(geom_3035)

        comparison = tca.compare_dates(geom_3035, date_a, date_b)
        events = tca.detect_changes(geom_3035, date_a, date_b,
                                    min_change=min_change, comparison=comparison)

        event_features = []
        for ev in events:
            centroid_wgs = ti.geometry_from_3035(Point(ev.centroid_e, ev.centroid_n))
            props = {
                "event_type": ev.event_type,
                "area_sqm": ev.area_sqm,
                "height_before_m": ev.height_before,
                "height_after_m": ev.height_after,
                "height_change_mean_m": ev.height_change_mean,
                "height_change_max_m": ev.height_change_max,
                "dtm_change_mean_m": ev.dtm_change_mean,
                "dtm_change_max_m": ev.dtm_change_max,
                "dsm_change_mean_m": ev.dsm_change_mean,
                "confidence": ev.confidence,
                "detail": ev.detail,
            }
            event_features.append({"type": "Feature", "properties": props,
                                   "geometry": mapping(centroid_wgs)})

        # Summarise by type
        by_type = {}
        for ev in events:
            t2 = ev.event_type
            by_type.setdefault(t2, {"count": 0, "total_area_sqm": 0})
            by_type[t2]["count"] += 1
            by_type[t2]["total_area_sqm"] += ev.area_sqm
        for v in by_type.values():
            v["total_area_sqm"] = round(v["total_area_sqm"], 1)

        return jsonify({
            "type": "FeatureCollection", "features": event_features,
            "summary": {"total_events": len(events), "by_type": by_type},
            "comparison_stats": comparison["stats"],
            "meta": {"date_a": date_a, "date_b": date_b, "min_change_m": min_change,
                     "processing_time_s": round(time.time()-t0, 2), **_geometry_meta()},
        })
    except ValueError as e:
        return _error(str(e))
    except Exception as e:
        log.error(traceback.format_exc())
        return _error(f"Internal error: {e}", 500)


# === SECTION: /api/v1/changes/trees + /api/v1/trees endpoints ===

def _tree_geom_prepare(features):
    """Common geometry prep for the tree endpoints (buffer points, validate)."""
    feat = features[0]
    geom = feat['geometry']
    geom_3035 = ti.geometry_to_3035(geom)
    if geom.geom_type == 'Point':
        geom_3035 = geom_3035.buffer(200)
    _validate_area(geom_3035)
    return geom_3035


_LEAF_TYPE = {
    'tree_coniferous': 'coniferous',
    'tree_broadleaf': 'broadleaf',
    'dead_tree': 'dead',
}


def _changes_trees_core(task_id, features, params):
    """Per-tree growth / felling analysis between two dates (sync core)."""
    import tree_inventory as tv
    t0 = time.time()
    date_a = params.get('date_a', '20220915')
    date_b = params.get('date_b', '20240915')
    crown_geometry = str(params.get('crown_geometry', 'point')).lower()
    min_tree_height = float(params.get('min_tree_height', 3.0))
    reject_nonforest = str(params.get('reject_nonforest', 'true')).lower() in ('true', '1', 'yes')
    min_tree_likelihood = float(params.get('min_tree_likelihood', tv.MIN_TREE_LIKELIHOOD))

    geom_3035 = _tree_geom_prepare(features)

    _progress_set(task_id, 'trees', f'Detecting trees for {date_a} vs {date_b}…')
    tree_changes, rasters = tca.detect_tree_growth(
        geom_3035, date_a, date_b,
        min_tree_height=min_tree_height, return_rasters=True)

    # v2.3 non-forest suppression — same engine as /api/v2/trees. Critical
    # here because a demolished barn otherwise shows up as 'felled' timber
    # and a new shed as a 'new' tree. Judge on the epoch where the object
    # exists (after-date if present, else before-date).
    surf_meta = {'nonforest_rejection': reject_nonforest}
    if reject_nonforest and tree_changes:
        _progress_set(task_id, 'surface', 'Checking surfaces (buildings/crops)…')
        bmask_a = bmask_b = None
        surf_meta['building_mask'] = 'unavailable'
        vb = tv.surface_filter_labels(
            rasters['labels_b'], rasters['ndsm_b'], rasters['transform_b'],
            {tc.label_b for tc in tree_changes if tc.label_b},
            building_mask=bmask_b, min_likelihood=min_tree_likelihood)
        va = tv.surface_filter_labels(
            rasters['labels_a'], rasters['ndsm_a'], rasters['transform_a'],
            {tc.label_a for tc in tree_changes if tc.label_a and not tc.label_b},
            building_mask=bmask_a, min_likelihood=min_tree_likelihood)
        rej = {}
        kept = []
        for tc in tree_changes:
            v = vb.get(tc.label_b) or va.get(tc.label_a)
            if v is None or v['keep']:
                kept.append(tc)
            else:
                rej[v['surface_class']] = rej.get(v['surface_class'], 0) + 1
        surf_meta['rejected_by_surface'] = len(tree_changes) - len(kept)
        surf_meta['rejected_by_surface_class'] = rej
        tree_changes = kept

    crowns_a = crowns_b = {}
    if crown_geometry == 'polygon' and tree_changes:
        _progress_set(task_id, 'crowns', 'Vectorising crown polygons…')
        want_a = {tc.label_a for tc in tree_changes if tc.label_a}
        want_b = {tc.label_b for tc in tree_changes if tc.label_b}
        import object_classifier as oc
        if want_a:
            crowns_a = oc.crown_polygons(rasters['labels_a'], rasters['transform_a'], want_a)
        if want_b:
            crowns_b = oc.crown_polygons(rasters['labels_b'], rasters['transform_b'], want_b)

    tree_features = []
    for tc in tree_changes:
        geom_out = None
        if crown_geometry == 'polygon':
            # Prefer the after-date crown (current state); fall back to before.
            g = crowns_b.get(tc.label_b) or crowns_a.get(tc.label_a)
            if g is not None:
                geom_out = mapping(ti.geometry_from_3035(g))
        if geom_out is None:
            geom_out = mapping(ti.geometry_from_3035(Point(tc.centroid_e, tc.centroid_n)))
        tree_features.append({"type": "Feature", "properties": {
            "tree_id": tc.tree_id, "status": tc.status,
            "height_before_m": tc.height_before, "height_after_m": tc.height_after,
            "height_change_m": tc.height_change,
            "crown_area_before_sqm": tc.crown_area_before,
            "crown_area_after_sqm": tc.crown_area_after,
        }, "geometry": geom_out})

    by_status = {}
    for tc in tree_changes:
        by_status.setdefault(tc.status, {"count": 0, "mean_dh": []})
        by_status[tc.status]["count"] += 1
        by_status[tc.status]["mean_dh"].append(tc.height_change)
    for v in by_status.values():
        dh_list = v.pop("mean_dh")
        v["height_change_mean_m"] = round(float(np.mean(dh_list)), 2) if dh_list else 0

    return {
        "type": "FeatureCollection", "features": tree_features,
        "summary": {"total_trees": len(tree_changes), "by_status": by_status},
        "meta": {"date_a": date_a, "date_b": date_b,
                 "crown_geometry": crown_geometry,
                 "min_tree_height_m": min_tree_height,
                 **surf_meta,
                 "processing_time_s": round(time.time()-t0, 2),
                 **params.get('_geometry_meta', {})},
    }


def _trees_core(task_id, features, params):
    """Single-date per-tree inventory (sync core)."""
    import object_classifier as oc
    import tree_inventory as tv
    t0 = time.time()
    dataset = params.get('dataset', ti.DEFAULT_DATASET)
    crown_geometry = str(params.get('crown_geometry', 'point')).lower()
    min_tree_height = float(params.get('min_tree_height', 3.0))
    crown_min_area = int(params.get('crown_min_area', 4))
    include_ortho = str(params.get('include_ortho', 'true')).lower() in ('true', '1', 'yes')
    reject_nonforest = str(params.get('reject_nonforest', 'true')).lower() in ('true', '1', 'yes')
    min_tree_likelihood = float(params.get('min_tree_likelihood', tv.MIN_TREE_LIKELIHOOD))

    geom_3035 = _tree_geom_prepare(features)

    _progress_set(task_id, 'lidar', f'Reading DTM/DSM for {dataset}…')
    data = raster_io.read_dtm_dsm(geom_3035, dataset=dataset)

    rgb = nir = spectral = None
    if include_ortho:
        _progress_set(task_id, 'ortho', 'Reading orthophoto…')
        try:
            import ortho_io
            rgb, nir = ortho_io.read_ortho_for_als(data)
            spectral = ortho_io.compute_spectral_indices(rgb, nir)
        except Exception as e:
            log.warning("trees: ortho unavailable (%s), continuing LiDAR-only", e)

    _progress_set(task_id, 'trees', 'Detecting trees…')
    objects, labels = oc.classify_objects(
        data['ndsm'], data['dtm'], data['mask'], data['transform'],
        min_height=min_tree_height, min_area=crown_min_area,
        dsm=data['dsm'], rgb=rgb, spectral=spectral, return_labels=True)

    trees = [o for o in objects
             if 'tree' in o.obj_type or o.obj_type == 'shrub_bush']
    # shrub_bush only counts as a tree candidate if tall enough
    trees = [o for o in trees
             if o.obj_type != 'shrub_bush' or o.height_max >= min_tree_height]

    # v2.3 non-forest suppression, shared with /api/v2/trees. The v1
    # detector has its own building pixel class, but it is geometry+spectral
    # only and demonstrably leaks: on a Waldviertel farmyard AOI it reported
    # 175 "trees", 85 of them sitting on building footprints.
    # Running the same evidence engine here means both API versions get the
    # same verdict instead of two different qualities.
    surf_meta = {'nonforest_rejection': reject_nonforest}
    if reject_nonforest and trees:
        bmask = None
        surf_meta['building_mask'] = 'unavailable'
        _progress_set(task_id, 'surface', 'Checking surfaces (buildings/crops)…')
        verdicts = tv.surface_filter_labels(
            labels, data['ndsm'], data['transform'],
            [o.label for o in trees if o.label],
            building_mask=bmask,
            ndvi=(spectral or {}).get('ndvi') if nir is not None else None,
            min_likelihood=min_tree_likelihood)
        rej = {}
        kept = []
        for o in trees:
            v = verdicts.get(o.label)
            if v is None:
                kept.append(o)
                continue
            o.surface_class = v['surface_class']
            o.tree_likelihood = v['tree_likelihood']
            if v['keep']:
                kept.append(o)
            else:
                rej[v['surface_class']] = rej.get(v['surface_class'], 0) + 1
        surf_meta['rejected_by_surface'] = len(trees) - len(kept)
        surf_meta['rejected_by_surface_class'] = rej
        trees = kept

    crowns = {}
    if crown_geometry == 'polygon' and trees:
        _progress_set(task_id, 'crowns', 'Vectorising crown polygons…')
        crowns = oc.crown_polygons(labels, data['transform'],
                                   {o.label for o in trees if o.label})

    tree_features = []
    by_leaf = {}
    heights = []
    crown_area_total = 0.0
    for o in trees:
        leaf = _LEAF_TYPE.get(o.obj_type, 'unknown')
        by_leaf[leaf] = by_leaf.get(leaf, 0) + 1
        heights.append(o.height_max)
        crown_area_total += o.area_sqm
        geom_out = None
        if crown_geometry == 'polygon':
            g = crowns.get(o.label)
            if g is not None:
                geom_out = mapping(ti.geometry_from_3035(g))
        if geom_out is None:
            geom_out = mapping(ti.geometry_from_3035(Point(o.centroid_e, o.centroid_n)))
        props = {
            "tree_id": o.obj_id,
            "height_max_m": o.height_max,
            "height_mean_m": o.height_mean,
            "height_p90_m": o.height_p90,
            "crown_area_sqm": o.area_sqm,
            "crown_shape": o.crown_shape,
            "leaf_type": leaf,
            "compactness": o.compactness,
            "elongation": o.elongation,
        }
        if o.ndvi_mean:
            props["ndvi_mean"] = o.ndvi_mean
        sc = getattr(o, 'surface_class', None)
        if sc:
            props["surface_class"] = sc
            props["tree_likelihood"] = getattr(o, 'tree_likelihood', None)
        tree_features.append({"type": "Feature", "properties": props,
                              "geometry": geom_out})

    area_ha = geom_3035.area / 1e4
    hs = sorted(heights, reverse=True)
    summary = {
        "total_trees": len(trees),
        "stems_per_ha": round(len(trees) / area_ha, 1) if area_ha > 0 else 0,
        "by_leaf_type": by_leaf,
        "height_mean_m": round(float(np.mean(heights)), 2) if heights else 0,
        "height_max_m": round(max(heights), 2) if heights else 0,
        # h_dom: mean height of the 100 tallest stems per ha (standard top height)
        "top_height_m": round(float(np.mean(hs[:max(1, int(100 * area_ha))])), 2) if hs else 0,
        "crown_area_total_sqm": round(crown_area_total, 1),
        "crown_cover_pct": round(100.0 * crown_area_total / geom_3035.area, 1)
        if geom_3035.area > 0 else 0,
    }

    return {
        "type": "FeatureCollection", "features": tree_features,
        "summary": summary,
        "meta": {"dataset": dataset, "crown_geometry": crown_geometry,
                 "min_tree_height_m": min_tree_height,
                 "crown_min_area_px": crown_min_area,
                 "ortho_used": rgb is not None,
                 "area_ha": round(area_ha, 3),
                 **surf_meta,
                 "processing_time_s": round(time.time()-t0, 2),
                 **params.get('_geometry_meta', {})},
    }


def _tree_task_worker(task_id, core_fn, features, params):
    """Queue-aware async worker shared by /trees and /changes/trees."""
    global _TASK_QUEUE_SIZE
    with _TASK_QUEUE_LOCK:
        _TASK_QUEUE_SIZE += 1
    _progress_set(task_id, 'queued', f'Waiting for slot ({_TASK_QUEUE_SIZE} in queue)…')
    try:
        acquired = _TASK_SEMAPHORE.acquire(timeout=300)
        with _TASK_QUEUE_LOCK:
            _TASK_QUEUE_SIZE = max(0, _TASK_QUEUE_SIZE - 1)
        if not acquired:
            _progress_error(task_id, 'Server busy — timed out waiting in queue. Try again later.')
            return
        try:
            _bind_fetch_progress(task_id)
            resp = core_fn(task_id, features, params)
            _store_result(task_id, resp)
            _progress_done(task_id)
        except Exception as e:
            log.error("Async tree task %s failed: %s", task_id, traceback.format_exc())
            _progress_error(task_id, str(e))
        finally:
            _bind_fetch_progress('')
            _TASK_SEMAPHORE.release()
    except Exception as e:
        with _TASK_QUEUE_LOCK:
            _TASK_QUEUE_SIZE = max(0, _TASK_QUEUE_SIZE - 1)
        _progress_error(task_id, str(e))


def _tree_endpoint(core_fn, geometry_fn=None):
    """Shared request handling for /trees and /changes/trees (sync + async)."""
    run_async = str(request.args.get('async',
                    request.form.get('async', 'false'))).lower() in ('true', '1', 'yes')
    try:
        features = (geometry_fn or _get_geometry)()
        params = _get_params()
    except Exception as e:
        return _error(str(e))
    params['_geometry_meta'] = _geometry_meta()
    if str(params.get('async', 'false')).lower() in ('true', '1', 'yes'):
        run_async = True

    if run_async:
        task_id = _accept_task_id(request.args.get('task_id', ''))
        with _TASK_QUEUE_LOCK:
            if _TASK_QUEUE_SIZE >= MAX_QUEUE_SIZE:
                return _error('Server busy — too many tasks queued. Try again in a few minutes.', 503)
        _mark_public_task(task_id)
        _progress_start(task_id)
        _cleanup_old_results()
        threading.Thread(target=_tree_task_worker,
                         args=(task_id, core_fn, features, params),
                         daemon=True).start()
        return jsonify({"task_id": task_id, "status": "running",
                        "poll": f"/api/v1/segment/progress?task_id={task_id}",
                        "result": f"/api/v1/segment/result?task_id={task_id}"}), 202

    try:
        return jsonify(core_fn('', features, params))
    except ValueError as e:
        return _error(str(e))
    except Exception as e:
        log.error(traceback.format_exc())
        return _error(f"Internal error: {e}", 500)


@app.route('/api/v1/changes/trees', methods=['POST'])
def changes_trees():
    """Per-tree growth / felling analysis between two dates.

    Params: date_a, date_b, min_tree_height (default 3.0),
    crown_geometry=point|polygon (default point), async=true|false.
    """
    return _tree_endpoint(_changes_trees_core)


@app.route('/api/v1/trees', methods=['POST'])
def trees_inventory():
    """Single-date per-tree inventory with crown polygons + leaf-type hint.

    Params: dataset (default 20240915), min_tree_height (default 3.0),
    crown_min_area (px, default 4), crown_geometry=point|polygon,
    include_ortho=true|false (spectral leaf-type support), async=true|false.
    Summary includes stems_per_ha, top_height_m (h_dom), crown_cover_pct.

    NOTE for forestry consumers: /api/v2/trees is the apex-based inventory
    with marker-controlled watershed, stable tree IDs and explicit
    denominators — prefer it for stem density / height distributions.
    """
    return _tree_endpoint(_trees_core)


# === SECTION: /api/v2 tree service (apex-based forestry inventory) ===
# Contract from forestry-manager feedback (FEEDBACK-srtm-lidar-at-trees-v2):
# variable-window local-maximum seeding, marker-controlled watershed with
# crown radius caps, stable location-derived tree IDs, apex matching with
# raster veto, felling patches, explicit summary denominators.

_TREE_V2_DATE_FMT = '%Y%m%d'


def _tree_v2_params(params):
    """Extract + echo the effective v2 algorithm parameters."""
    import tree_inventory as tv
    eff = {
        'min_tree_height': float(params.get('min_tree_height', tv.DEFAULT_MIN_TREE_HEIGHT)),
        'crown_radius_a': float(params.get('crown_radius_a', tv.DEFAULT_CROWN_RADIUS_A)),
        'crown_radius_b': float(params.get('crown_radius_b', tv.DEFAULT_CROWN_RADIUS_B)),
        'smooth_sigma': float(params.get('smooth_sigma', tv.DEFAULT_SMOOTH_SIGMA)),
        'crown_cap_factor': float(params.get('crown_cap_factor', tv.DEFAULT_CROWN_CAP_FACTOR)),
        'max_crown_area': float(params.get('max_crown_area', tv.DEFAULT_MAX_CROWN_AREA)),
        'min_apex_prominence_m': float(params.get('min_apex_prominence_m',
                                                  tv.DEFAULT_MIN_APEX_PROMINENCE_M)),
        'leaf_type_min_conf': float(params.get('leaf_type_min_conf', 0.5)),
        'h_dom_basis': str(params.get('h_dom_basis', 'canopy')).lower(),
        # v2.2 (FEEDBACK-3): ortho-fused detection
        'detection_mode': str(params.get('detection_mode', 'fused')).lower(),
        'ortho_seed_res_m': float(params.get('ortho_seed_res_m', 0.4)),
        # v2.3: non-forest suppression (buildings / crops / hard surfaces)
        'reject_nonforest': str(params.get('reject_nonforest', 'true')).lower()
                            in ('true', '1', 'yes'),
        'min_tree_likelihood': float(params.get('min_tree_likelihood',
                                                tv.MIN_TREE_LIKELIHOOD)),
    }
    return eff


def _tree_v2_ortho_meta(data, year=None):
    """Best-effort provenance of the orthophoto that feeds vitality (Q7.3).

    Reports the RGBI operates whose bbox covers the AOI in preference
    order (the mosaic reads them newest-first until coverage completes).
    """
    try:
        import ortho_io, pyproj
        tf = data['transform']; h, w = data['shape']; res = abs(tf.a)
        min_e, max_n = tf.c, tf.f
        max_e, min_n = min_e + w * res, max_n - h * res
        tx = pyproj.Transformer.from_crs('EPSG:3035', 'EPSG:4326', always_xy=True)
        lon_min, lat_min = tx.transform(min_e, min_n)
        lon_max, lat_max = tx.transform(max_e, max_n)
        ops = ortho_io.find_rgbi_operates(lat_min, lon_min, lat_max, lon_max,
                                          year=year)
        if not ops:
            return {'ortho_source': 'DOP 50km fallback (RGB only, no NIR)'}
        infos = []
        for opid in ops[:4]:
            info = ortho_io.RGBI_OPERATES.get(opid, {})
            infos.append({'operate_id': opid,
                          'flight_year': int(opid[:4]),
                          'series': info.get('series')})
        return {
            'ortho_operates': infos,
            'ortho_epoch': infos[0]['flight_year'],
            'ortho_operate_id': infos[0]['operate_id'],
            'ortho_note': ('mosaic reads operates newest-first until AOI '
                           'coverage completes; first entry dominates. '
                           'Operate flight month/day not published by BEV.'),
        }
    except Exception as e:
        return {'ortho_source': f'unknown ({e})'}


def _tree_v2_hires_ortho(data, res_m, task_id):
    """Read native-ish resolution ortho intensity for apex seeding (v2.2).

    Returns (intensity, eff_res_m, source) or (None, None, reason). The
    intensity grid is aligned to the 1 m ALS grid: shape (h*f, w*f) with
    f = round(1/res). Pixel budget capped at 80 Mpx (the DoG seeding pass
    peaks at ~4 float copies of the grid; srv runs under a 3 GB cap) —
    res is coarsened for very large AOIs (seeding still helps at 0.5 m).
    """
    import ortho_io
    from rasterio.transform import Affine
    h, w = data['shape']
    # integer zoom factor keeps the hi-res grid exactly aligned to 1 m px
    f = max(1, int(round(1.0 / max(res_m, 0.2))))
    while f > 1 and (h * f) * (w * f) > 80_000_000:
        f -= 1
    if f <= 1:
        return None, None, 'aoi_too_large_for_hires_seeding'
    res = 1.0 / f
    tf = data['transform']
    tf_hi = Affine(tf.a / f, tf.b, tf.c, tf.d, tf.e / f, tf.f)
    als_like = {'transform': tf_hi, 'shape': (h * f, w * f), 'crs': 'EPSG:3035'}
    _progress_set(task_id, 'ortho_seed',
                  f'Reading {res:.2f} m ortho for apex seeding…')
    try:
        rgb_hi, nir_hi = ortho_io.read_ortho_for_als(als_like)
    except Exception as e:
        return None, None, f'hires_ortho_read_failed: {e}'
    if rgb_hi is None:
        return None, None, 'no_ortho_coverage'
    if nir_hi is not None:
        del rgb_hi
        return nir_hi.astype(np.float32), res, 'nir'
    lum = (0.35 * rgb_hi[0].astype(np.float32)
           + 0.5 * rgb_hi[1].astype(np.float32)
           + 0.15 * rgb_hi[2].astype(np.float32))
    del rgb_hi
    return lum, res, 'luminance'



def _tree_v2_det_meta(det_meta, nir_used):
    """v2.2 detection provenance block for response meta (FEEDBACK-3 §5)."""
    used_for = []
    if nir_used:
        used_for.append('classification')
    if det_meta.get('detection_mode') == 'fused':
        used_for.append('detection' if det_meta.get('seed_band') == 'nir'
                        else 'detection_luminance')
    out = dict(det_meta)
    out['nir_used_for'] = used_for
    return out



def _tree_v2_inventory(data, eff, include_ortho, task_id):
    """Shared: run apex inventory on a read_dtm_dsm() result dict.

    Returns (trees, labels, canopy, ortho_used, nir_used, det_meta).
    det_meta carries v2.2 detection provenance (mode actually used,
    fallback reason, seed counts).
    """
    import tree_inventory as tv
    rgb = nir = spectral = None
    if include_ortho:
        _progress_set(task_id, 'ortho', 'Reading orthophoto…')
        try:
            import ortho_io
            rgb, nir = ortho_io.read_ortho_for_als(data)
            spectral = ortho_io.compute_spectral_indices(rgb, nir)
        except Exception as e:
            log.warning("trees v2: ortho unavailable (%s), continuing LiDAR-only", e)

    # v2.2: native-resolution ortho apex seeding (detection recall)
    det_meta = {'detection_mode': 'ndsm_only'}
    ortho_intensity = None
    ortho_res = None
    want_fused = eff.get('detection_mode', 'fused') == 'fused'
    if want_fused and include_ortho:
        ortho_intensity, ortho_res, why = _tree_v2_hires_ortho(
            data, eff.get('ortho_seed_res_m', 0.4), task_id)
        if ortho_intensity is not None:
            det_meta['detection_mode'] = 'fused'
            det_meta['seed_band'] = why  # 'nir' | 'luminance'
        else:
            det_meta['detection_fallback_reason'] = why
    elif want_fused and not include_ortho:
        det_meta['detection_fallback_reason'] = 'include_ortho=false'

    building_mask = None
    if eff.get('reject_nonforest', True):
        det_meta['building_mask'] = 'unavailable'

    _progress_set(task_id, 'trees', 'Detecting tree apices + crowns…')
    det_info = {}
    trees, labels, canopy = tv.build_inventory(
        data['ndsm'], data['mask'], data['transform'],
        min_height=eff['min_tree_height'],
        a=eff['crown_radius_a'], b=eff['crown_radius_b'],
        smooth_sigma=eff['smooth_sigma'], cap_factor=eff['crown_cap_factor'],
        max_crown_area=eff['max_crown_area'],
        min_apex_prominence=eff.get('min_apex_prominence_m', 0.0),
        leaf_type_min_conf=eff.get('leaf_type_min_conf', 0.5),
        spectral=spectral, nir=nir,
        ortho_intensity=ortho_intensity, ortho_res_m=ortho_res,
        building_mask=building_mask,
        reject_nonforest=eff.get('reject_nonforest', True),
        min_tree_likelihood=eff.get('min_tree_likelihood',
                                    tv.MIN_TREE_LIKELIHOOD),
        det_info=det_info)
    det_meta.update(det_info)
    return trees, labels, canopy, (rgb is not None), (nir is not None), det_meta


def _tree_v2_feature(t, geom_out):
    props = {
        'tree_id': t.tree_id, 'seq': t.seq,
        'apex_lon': None, 'apex_lat': None,  # filled below
        'height_m': t.height_m,
        'crown_area_sqm': t.crown_area_sqm,
        'crown_radius_mean_m': t.crown_radius_mean_m,
        'crown_radius_max_m': t.crown_radius_max_m,
        'is_edge': t.is_edge,
        'dbh_est_cm': t.dbh_est_cm, 'dbh_method': 'heuristic_h_crown',
        'volume_m3_est': t.volume_m3_est,
        'leaf_type': t.leaf_type, 'leaf_type_conf': t.leaf_type_conf,
        'leaf_type_prob_conifer': t.leaf_type_prob_conifer,
        'species_hint': t.species_hint, 'species_conf': t.species_conf,
        'vitality': t.vitality, 'vitality_conf': t.vitality_conf,
        'detection_source': t.detection_source,
        'detection_conf': t.detection_conf,
        # v2.3 non-forest suppression (only 'tree' survives by default)
        'surface_class': t.surface_class,
        'tree_likelihood': t.tree_likelihood,
        **{('surface_' + k): v for k, v in t.surface_evidence.items()},
    }
    props.update(t.spectral)
    apex_wgs = ti.geometry_from_3035(Point(t.apex_e, t.apex_n))
    props['apex_lon'] = round(apex_wgs.x, 7)
    props['apex_lat'] = round(apex_wgs.y, 7)
    return {'type': 'Feature', 'properties': props, 'geometry': geom_out}


def _trees_v2_core(task_id, features, params):
    """POST /api/v2/trees — apex-based single-tree inventory."""
    import tree_inventory as tv
    t0 = time.time()
    dataset = params.get('dataset', ti.DEFAULT_DATASET)
    crown_geometry = str(params.get('crown_geometry', 'polygon')).lower()
    include_ortho = str(params.get('include_ortho', 'true')).lower() in ('true', '1', 'yes')
    eff = _tree_v2_params(params)

    geom_3035 = _tree_geom_prepare(features)
    _progress_set(task_id, 'lidar', f'Reading DTM/DSM for {dataset}…')
    data = raster_io.read_dtm_dsm(geom_3035, dataset=dataset)

    trees, labels, canopy, ortho_used, nir_used, det_meta = _tree_v2_inventory(
        data, eff, include_ortho, task_id)

    crowns = {}
    if crown_geometry == 'polygon' and trees:
        _progress_set(task_id, 'crowns', 'Vectorising crown polygons…')
        import object_classifier as oc
        crowns = oc.crown_polygons(labels, data['transform'],
                                   {t.label for t in trees})

    legacy_ids = str(params.get('legacy_ids', params.get('tree_id_v2', 'false'))).lower() in ('true', '1', 'yes')
    tree_features = []
    for t in trees:
        geom_out = None
        if crown_geometry == 'polygon':
            g = crowns.get(t.label)
            if g is not None:
                geom_out = mapping(ti.geometry_from_3035(g))
        if geom_out is None:
            geom_out = mapping(ti.geometry_from_3035(Point(t.apex_e, t.apex_n)))
        f = _tree_v2_feature(t, geom_out)
        if legacy_ids:
            f['properties']['tree_id_v2'] = tv.legacy_tree_id(t.apex_e, t.apex_n, geom_3035.bounds)
        tree_features.append(f)

    summary = tv.summarise(trees, canopy, data['mask'], data['transform'],
                           geom_3035.area, ndsm=data['ndsm'],
                           h_dom_basis=eff.get('h_dom_basis', 'canopy'))
    import als_acquisition
    acq = als_acquisition.lookup(geom_3035, dataset)
    eff_meta = dict(eff, dataset=dataset, crown_geometry=crown_geometry,
                    include_ortho=include_ortho)
    # meta.detection_mode must reflect what actually RAN (det_meta), not the
    # requested param — keep the request echo under a distinct key.
    eff_meta['detection_mode_requested'] = eff_meta.pop('detection_mode', None)
    return {
        'type': 'FeatureCollection', 'features': tree_features,
        'summary': summary,
        'meta': {
            'tree_algo_version': tv.TREE_ALGO_VERSION,
            'params_hash': tv.params_hash(eff_meta),
            'algorithm': 'marker_watershed_variable_window',
            'grid_anchor': raster_io.GRID_ANCHOR,
            'tree_id_note': ('since tree_algo_version 2.4.0 the raster grid is anchored to the '
                             'integer-metre BEV grid, so tree_id is AOI-independent and equal to the '
                             'v3 product id; legacy_ids=1 adds tree_id_v2 = the pre-2.4.0 id for this AOI'),
            'acquisition': acq,
            'ortho_used': ortho_used, 'nir_used': nir_used,
            **_tree_v2_det_meta(det_meta, nir_used),
            **(_tree_v2_ortho_meta(data) if ortho_used else {}),
            'vitality_note': ('NDVI anomaly within leaf-type population '
                              '(stressed = <= p10 in AOI); dead = absolute '
                              'NDVI < 0.15. Raw ndvi_percentile_in_aoi per '
                              'tree for client-side thresholds.'
                              if nir_used else
                              'unknown — no NIR coverage for this AOI/epoch'),
            'processing_time_s': round(time.time() - t0, 2),
            **eff_meta,
            **params.get('_geometry_meta', {}),
        },
    }


def _tree_v2_rowcol(transform, e, n, shape):
    """Apex E/N → clamped (row, col) on a raster grid."""
    col, row = ~transform * (e, n)
    return (int(min(max(row, 0), shape[0] - 1)),
            int(min(max(col, 0), shape[1] - 1)))


def _changes_trees_v2_core(task_id, features, params):
    """POST /api/v2/changes/trees — apex matching + raster veto + patches."""
    import tree_inventory as tv
    import temporal_analysis as tca_mod
    from datetime import datetime as _dt
    t0 = time.time()
    date_a = params.get('date_a', '20220915')
    date_b = params.get('date_b', '20240915')
    crown_geometry = str(params.get('crown_geometry', 'point')).lower()
    include_ortho = str(params.get('include_ortho', 'false')).lower() in ('true', '1', 'yes')
    eff = _tree_v2_params(params)
    # Cross-epoch matching quality is bounded by the WORSE epoch's recall;
    # mixing detector generations (fused epoch-b vs ndsm-only epoch-a) would
    # surface recall deltas as bogus new/felled records (FEEDBACK-3 §5.6).
    # Force symmetric nDSM-only detection for BOTH epochs — ortho (when
    # include_ortho=true) still feeds vitality/leaf-type on epoch b, just
    # not apex seeding.
    eff = dict(eff, detection_mode='ndsm_only')
    match_radius_m = float(params.get('match_radius_m', tv.DEFAULT_MATCH_RADIUS_M))
    felling_min_drop_m = float(params.get('felling_min_drop_m', tv.DEFAULT_FELLING_MIN_DROP_M))
    growth_eps_m = float(params.get('growth_eps_m', tv.DEFAULT_GROWTH_EPS_M))
    min_patch_sqm = float(params.get('min_patch_sqm', 25.0))

    geom_3035 = _tree_geom_prepare(features)
    _progress_set(task_id, 'lidar', f'Reading DTM/DSM for {date_a}…')
    data_a = raster_io.read_dtm_dsm(geom_3035, dataset=date_a)
    _progress_set(task_id, 'lidar', f'Reading DTM/DSM for {date_b}…')
    data_b = raster_io.read_dtm_dsm(geom_3035, dataset=date_b)
    data_a, data_b = tca_mod._align_grids(data_a, data_b)

    trees_a, labels_a, canopy_a, _, _, det_meta_a = _tree_v2_inventory(data_a, eff, False, task_id)
    trees_b, labels_b, canopy_b, ortho_used, nir_used, det_meta_b = _tree_v2_inventory(
        data_b, eff, include_ortho, task_id)

    # Re-derive raster indices on the ALIGNED shared grid (transforms can
    # differ by a pixel between epochs before alignment).
    shape = data_a['shape']
    for t in trees_a:
        t.apex_row, t.apex_col = _tree_v2_rowcol(data_a['transform'], t.apex_e, t.apex_n, shape)
    for t in trees_b:
        t.apex_row, t.apex_col = _tree_v2_rowcol(data_b['transform'], t.apex_e, t.apex_n, shape)

    _progress_set(task_id, 'match', 'Matching apices across epochs…')
    recs = tv.match_trees(trees_a, trees_b, data_a['ndsm'], data_b['ndsm'],
                          match_radius_m=match_radius_m,
                          felling_min_drop_m=felling_min_drop_m,
                          growth_eps_m=growth_eps_m,
                          a=eff['crown_radius_a'], b=eff['crown_radius_b'],
                          labels_a=labels_a, labels_b=labels_b)

    # Q1: real acquisition dates. The BEV ALS folders are national mosaic
    # snapshots, NOT flight dates — normalise growth by the per-block
    # flight years when known.
    import als_acquisition
    acq_a = als_acquisition.lookup(geom_3035, date_a)
    acq_b = als_acquisition.lookup(geom_3035, date_b)
    days_nominal = None
    try:
        days_nominal = (_dt.strptime(date_b, _TREE_V2_DATE_FMT)
                        - _dt.strptime(date_a, _TREE_V2_DATE_FMT)).days
    except Exception:
        pass
    days_effective = als_acquisition.effective_days(acq_a, acq_b)
    same_flight_epoch = days_effective == 0
    growth_is_nominal = days_effective is None or days_effective <= 0
    days = days_nominal if growth_is_nominal else days_effective
    years = (days / 365.25) if days else None

    crowns_b = crowns_a = {}
    if crown_geometry == 'polygon':
        _progress_set(task_id, 'crowns', 'Vectorising crown polygons…')
        import object_classifier as oc
        want_b = {r['_tb'].label for r in recs if r['_tb'] is not None}
        want_a = {r['_ta'].label for r in recs if r['_ta'] is not None and r['_tb'] is None}
        if want_b:
            crowns_b = oc.crown_polygons(labels_b, data_b['transform'], want_b)
        if want_a:
            crowns_a = oc.crown_polygons(labels_a, data_a['transform'], want_a)

    tree_features = []
    growth_rates = []
    for r in recs:
        ta, tb = r.pop('_ta'), r.pop('_tb')
        props = {k: v for k, v in r.items() if k not in ('apex_a', 'apex_b')}
        # FEEDBACK-3 §5.6: alias for recall-bounded unmatched pairs — the
        # counterpart epoch had no detection but the canopy is intact, i.e.
        # a detector-recall artefact, NOT a physical change.
        if r['status'] in ('unmatched_a_canopy_intact',
                           'unmatched_b_canopy_preexisting'):
            props['match_status'] = 'unmatched_recall'
        if years and r['status'] in ('grown', 'stable', 'shrunk') \
                and r['height_change_m'] is not None:
            g = 100.0 * r['height_change_m'] / years
            props['growth_cm_yr'] = round(g, 1)
            if r['status'] in ('grown', 'stable'):
                growth_rates.append(g)
        for key, pt in (('apex_a', r.get('apex_a')), ('apex_b', r.get('apex_b'))):
            if pt is not None:
                wgs = ti.geometry_from_3035(Point(*pt))
                props[f'{key}_lon'] = round(wgs.x, 7)
                props[f'{key}_lat'] = round(wgs.y, 7)
        geom_out = None
        if crown_geometry == 'polygon':
            g = (crowns_b.get(tb.label) if tb is not None else None) or \
                (crowns_a.get(ta.label) if ta is not None else None)
            if g is not None:
                geom_out = mapping(ti.geometry_from_3035(g))
        if geom_out is None:
            pt = r.get('apex_b') or r.get('apex_a')
            geom_out = mapping(ti.geometry_from_3035(Point(*pt)))
        tree_features.append({'type': 'Feature', 'properties': props,
                              'geometry': geom_out})

    _progress_set(task_id, 'patches', 'Extracting felling patches…')
    shared_mask = data_a['mask'] & data_b['mask']
    patches = tv.felling_patches(
        data_a['ndsm'], data_b['ndsm'], shared_mask, data_a['transform'],
        min_drop_m=felling_min_drop_m,
        min_tree_height=eff['min_tree_height'], min_patch_sqm=min_patch_sqm)
    patch_features = []
    felled_area = 0.0
    felled_volume_patch = 0.0
    for p in patches:
        felled_area += p['area_sqm']
        # patch-derived standing-volume proxy (stand-level yield rule):
        # Vorrat [m³/ha] ≈ 16 × mean canopy height [m] for spruce-dominated
        # stands → vol = area_ha × h_before × 16. Reported separately as
        # felled_volume_m3_patch — NOT a per-tree sum (Q2).
        felled_volume_patch += (p['area_sqm'] / 1e4) * p['height_a_mean_m'] * 16.0
        patch_features.append({'type': 'Feature', 'properties': {
            'area_sqm': p['area_sqm'], 'drop_mean_m': p['drop_mean_m'],
            'drop_max_m': p['drop_max_m'],
            'height_before_mean_m': p['height_a_mean_m'],
        }, 'geometry': mapping(ti.geometry_from_3035(p['geometry_3035']))})

    by_status = {}
    for f in tree_features:
        s = f['properties']['status']
        by_status[s] = by_status.get(s, 0) + 1

    # Q2: felled volume = sum of per-tree allometric volumes over
    # status=felled (same allometry as /v2/trees).
    felled_volume_trees = round(sum(
        f['properties'].get('volume_m3_est') or 0.0
        for f in tree_features if f['properties']['status'] == 'felled'), 1)

    gr = np.array(growth_rates, dtype=np.float32)
    growth_pct = {}
    if len(gr):
        growth_pct = {f'p{p}': round(float(np.percentile(gr, p)), 1)
                      for p in (10, 25, 50, 75, 90)}

    eff_meta = dict(eff, date_a=date_a, date_b=date_b,
                    match_radius_m=match_radius_m,
                    felling_min_drop_m=felling_min_drop_m,
                    growth_eps_m=growth_eps_m, min_patch_sqm=min_patch_sqm,
                    crown_geometry=crown_geometry)
    eff_meta['detection_mode_requested'] = eff_meta.pop('detection_mode', None)
    return {
        'type': 'FeatureCollection', 'features': tree_features,
        'felling_patches': {'type': 'FeatureCollection',
                            'features': patch_features},
        'summary': {
            'by_status': by_status,
            'n_records': len(tree_features),
            'n_trees_a': len(trees_a), 'n_trees_b': len(trees_b),
            'felled_area_sqm': round(felled_area, 1),
            'felled_volume_m3_est': felled_volume_trees,
            'felled_volume_m3_est_note': ('sum of per-tree volume_m3_est '
                                          'over status=felled (same '
                                          'allometry as /v2/trees)'),
            'felled_volume_m3_patch': round(felled_volume_patch, 1),
            'felled_volume_m3_patch_note': (
                'patch-derived proxy: area_ha x height_before_mean_m x '
                '16 m3/ha per metre of stand height (spruce yield rule of '
                'thumb); independent of tree segmentation'),
            'felled_note': ('felled requires raster veto: nDSM(3 m radius, '
                            f'date_b) dropped >= {felling_min_drop_m} m AND '
                            '< 40% of date_a height; failures are sub-'
                            'classified unmatched_a_canopy_intact (canopy '
                            'still standing - matching failure, not a '
                            'loss), unmatched_a_partial_drop (crown break/'
                            'damage), unmatched_a_ambiguous'),
            'growth_cm_yr_percentiles': growth_pct,
            'growth_cm_yr_is_nominal': growth_is_nominal,
            'growth_cm_yr_note': (
                ('WARNING: both epochs were flown in the same year(s) per '
                 'the BEV flight-block overlay - the rasters are likely '
                 'the SAME acquisition republished; height changes are '
                 'processing noise, not growth')
                if same_flight_epoch else
                ('normalised by nominal mosaic dates - REAL flight dates '
                 'unknown for this AOI; treat rates as "per nominal epoch"')
                if growth_is_nominal else
                (f'normalised by effective acquisition span '
                 f'({days_effective} days from per-block flight years, '
                 f'mid-year assumption) - NOT the nominal '
                 f'{days_nominal}-day mosaic span')),
        },
        'epoch_dates': {'a': date_a, 'b': date_b, 'days': days,
                        'days_nominal': days_nominal,
                        'days_effective': days_effective,
                        'same_flight_epoch': same_flight_epoch},
        'meta': {
            'tree_algo_version': tv.TREE_ALGO_VERSION,
            'params_hash': tv.params_hash(eff_meta),
            'acquisition': {'a': acq_a, 'b': acq_b,
                            'note': ('BEV ALS folders are national mosaic '
                                     'snapshots, not flight dates; per-'
                                     'block Flugjahr from the BEV '
                                     '"Aktualitaet DGM - ALS" overlay')},
            'ortho_used': ortho_used, 'nir_used': nir_used,
            **_tree_v2_det_meta(det_meta_b, nir_used),
            **(_tree_v2_ortho_meta(data_b) if ortho_used else {}),
            'processing_time_s': round(time.time() - t0, 2),
            **eff_meta,
            **params.get('_geometry_meta', {}),
        },
    }


def _tree_v2_prepare_stands(features, params, warnings):
    """Shared stand prep for the by-polygons endpoints (Q9).

    Handles: null keys -> key: null + warning; merge_by_key=true merges
    multipart stands (n_parts); duplicate-key flags; overlap diagnostics.
    """
    from shapely.ops import unary_union
    key_prop = str(params.get('key_property', 'name'))
    merge_by_key = str(params.get('merge_by_key', 'false')).lower() in ('true', '1', 'yes')

    if not features:
        raise ValueError('No stand polygons provided')
    stands = []
    for i, f in enumerate(features):
        props = f.get('properties', {}) or {}
        raw = props.get(key_prop, props.get('name'))
        if raw is None or (isinstance(raw, str) and
                           raw.strip().lower() in ('', 'none', 'null')):
            key = None
            warnings.append(f'feature {i}: missing/null key property '
                            f'{key_prop!r} - returned as key: null')
        else:
            key = str(raw)
        g3035 = ti.geometry_to_3035(f['geometry'])
        if not g3035.is_valid:
            g3035 = g3035.buffer(0)
        stands.append({'key': key, 'feature_index': i, 'geom': g3035,
                       'props': props, 'n_parts': 1})

    if merge_by_key:
        by_key = {}
        order = []
        for s in stands:
            k = s['key']
            if k not in by_key:
                by_key[k] = []
                order.append(k)
            by_key[k].append(s)
        merged = []
        for k in order:
            grp = by_key[k]
            if len(grp) == 1:
                merged.append(grp[0])
            else:
                merged.append({'key': k, 'feature_index': grp[0]['feature_index'],
                               'geom': unary_union([g['geom'] for g in grp]),
                               'props': grp[0]['props'], 'n_parts': len(grp)})
        stands = merged
    else:
        seen = {}
        for s in stands:
            seen[s['key']] = seen.get(s['key'], 0) + 1
        for s in stands:
            if seen[s['key']] > 1:
                s['key_is_duplicate'] = True

    # overlap diagnostics (owner-drawn stand maps overlap; Q9.4)
    n_overlap_pairs = 0
    overlap_area = 0.0
    try:
        from shapely.strtree import STRtree
        geoms = [s['geom'] for s in stands]
        tree = STRtree(geoms)
        seen_pairs = set()
        for i, g in enumerate(geoms):
            for j in tree.query(g):
                j = int(j)
                if j <= i:
                    continue
                inter = g.intersection(geoms[j])
                if inter.area > 1.0:
                    seen_pairs.add((i, j))
                    overlap_area += inter.area
        n_overlap_pairs = len(seen_pairs)
    except Exception:
        pass

    union = unary_union([s['geom'] for s in stands])
    diagnostics = {
        'union_area_ha': round(union.area / 1e4, 3),
        'sum_area_ha': round(sum(s['geom'].area for s in stands) / 1e4, 3),
        'n_overlapping_pairs': n_overlap_pairs,
        'overlap_area_ha': round(overlap_area / 1e4, 3),
    }
    return stands, union, key_prop, merge_by_key, diagnostics


def _tree_v2_assign(stands, trees):
    """Apex-containment assignment (no double counting at boundaries...
    unless stands themselves overlap, which the diagnostics expose)."""
    from shapely.strtree import STRtree
    tree_pts = [Point(t.apex_e, t.apex_n) for t in trees]
    tree_kd = STRtree(tree_pts) if tree_pts else None
    assigned = {}
    for si, s in enumerate(stands):
        idxs = []
        if tree_kd is not None:
            for ti_ in tree_kd.query(s['geom']):
                if s['geom'].contains(tree_pts[int(ti_)]):
                    idxs.append(int(ti_))
        assigned[si] = idxs
    return assigned


def _trees_v2_by_polygons_core(task_id, features, params):
    """POST /api/v2/trees/by-polygons — per-stand batch inventory.

    Computes the inventory ONCE on the union raster, then assigns trees to
    stands by apex containment (no double counting at boundaries).
    """
    import tree_inventory as tv
    from rasterio.features import geometry_mask
    t0 = time.time()
    dataset = params.get('dataset', ti.DEFAULT_DATASET)
    include_ortho = str(params.get('include_ortho', 'true')).lower() in ('true', '1', 'yes')
    include_trees = str(params.get('include_trees', 'false')).lower() in ('true', '1', 'yes')
    eff = _tree_v2_params(params)

    warnings = []
    stands, union, key_prop, merge_by_key, diag = _tree_v2_prepare_stands(
        features, params, warnings)
    _validate_area(union)

    _progress_set(task_id, 'lidar', f'Reading DTM/DSM for {dataset} '
                                    f'({len(stands)} stands, union raster)…')
    data = raster_io.read_dtm_dsm(union, dataset=dataset)
    trees, labels, canopy, ortho_used, nir_used, det_meta = _tree_v2_inventory(
        data, eff, include_ortho, task_id)

    _progress_set(task_id, 'assign', 'Assigning trees to stands…')
    assigned = _tree_v2_assign(stands, trees)

    # per-stand canopy area from the shared canopy raster
    results = []
    for si, s in enumerate(stands):
        smask = geometry_mask([mapping(s['geom'])], out_shape=data['shape'],
                              transform=data['transform'], invert=True)
        s_canopy = canopy & smask & data['mask']
        s_ndsm = np.where(smask, data['ndsm'], np.nan)
        s_trees = [trees[i] for i in assigned[si]]
        summary = tv.summarise(s_trees, s_canopy, data['mask'],
                               data['transform'], s['geom'].area,
                               ndsm=s_ndsm,
                               h_dom_basis=eff.get('h_dom_basis', 'canopy'))
        entry = {'key': s['key'], 'feature_index': s['feature_index'],
                 'summary': summary}
        if s.get('n_parts', 1) > 1:
            entry['n_parts'] = s['n_parts']
        if s.get('key_is_duplicate'):
            entry['key_is_duplicate'] = True
        if include_trees:
            entry['trees'] = [
                _tree_v2_feature(t, mapping(ti.geometry_from_3035(
                    Point(t.apex_e, t.apex_n))))
                for t in s_trees]
        results.append(entry)
        _progress_set(task_id, 'assign',
                      f'Summarised stand {si+1}/{len(stands)}…')

    import als_acquisition
    acq = als_acquisition.lookup(union, dataset)
    eff_meta = dict(eff, dataset=dataset, include_ortho=include_ortho,
                    merge_by_key=merge_by_key)
    eff_meta['detection_mode_requested'] = eff_meta.pop('detection_mode', None)
    return {
        'stands': results,
        'summary': {
            'n_stands': len(stands),
            'n_trees_total': len(trees),
            'n_trees_assigned': sum(len(v) for v in assigned.values()),
            **diag,
        },
        'warnings': warnings,
        'meta': {
            'tree_algo_version': tv.TREE_ALGO_VERSION,
            'params_hash': tv.params_hash(eff_meta),
            'key_property': key_prop,
            'acquisition': acq,
            'ortho_used': ortho_used, 'nir_used': nir_used,
            **_tree_v2_det_meta(det_meta, nir_used),
            **(_tree_v2_ortho_meta(data) if ortho_used else {}),
            'processing_time_s': round(time.time() - t0, 2),
            **eff_meta,
        },
    }


def _changes_trees_v2_by_polygons_core(task_id, features, params):
    """POST /api/v2/changes/trees/by-polygons — per-stand growth+mortality.

    Runs the full two-epoch change analysis ONCE on the union raster,
    then buckets the per-tree change records into stands by apex
    containment (apex_b preferred, apex_a fallback). Q9.5.
    """
    import tree_inventory as tv
    t0 = time.time()
    include_records = str(params.get('include_records', 'false')).lower() in ('true', '1', 'yes')

    warnings = []
    stands, union, key_prop, merge_by_key, diag = _tree_v2_prepare_stands(
        features, params, warnings)
    _validate_area(union)

    # Reuse the single-AOI changes core on the union geometry.
    union_feat = [{'type': 'Feature', 'properties': {},
                   'geometry': ti.geometry_from_3035(union)}]
    changes = _changes_trees_v2_core(task_id, union_feat, dict(params))

    _progress_set(task_id, 'assign', 'Assigning change records to stands…')
    from shapely.strtree import STRtree
    recs = changes['features']
    pts = []
    for f in recs:
        p = f['properties']
        # prefer epoch-b apex (survivors/new), fall back to epoch-a (felled)
        lon = p.get('apex_b_lon', p.get('apex_a_lon'))
        lat = p.get('apex_b_lat', p.get('apex_a_lat'))
        g = ti.geometry_to_3035(Point(lon, lat))
        pts.append(g)
    kd = STRtree(pts) if pts else None
    per_stand = {si: [] for si in range(len(stands))}
    for si, s in enumerate(stands):
        if kd is None:
            continue
        for i in kd.query(s['geom']):
            if s['geom'].contains(pts[int(i)]):
                per_stand[si].append(int(i))

    growth_keys = ('grown', 'stable', 'shrunk')
    results = []
    for si, s in enumerate(stands):
        idx = per_stand[si]
        by_status = {}
        growth = []
        felled_vol = 0.0
        felled_n = 0
        for i in idx:
            p = recs[i]['properties']
            st = p['status']
            by_status[st] = by_status.get(st, 0) + 1
            if st in growth_keys and p.get('growth_cm_yr') is not None:
                growth.append(p['growth_cm_yr'])
            if st == 'felled':
                felled_n += 1
                felled_vol += p.get('volume_m3_est') or 0.0
        garr = np.array(growth, dtype=np.float32)
        gsum = {}
        if len(garr):
            gsum = {f'p{q}': round(float(np.percentile(garr, q)), 1)
                    for q in (10, 50, 90)}
        entry = {
            'key': s['key'], 'feature_index': s['feature_index'],
            'summary': {
                'n_records': len(idx),
                'by_status': by_status,
                'area_ha_total': round(s['geom'].area / 1e4, 3),
                'growth_cm_yr_percentiles': gsum,
                'felled_volume_m3_est': round(felled_vol, 1),
                'mortality_pct': round(100.0 * felled_n /
                                       max(1, sum(by_status.get(k, 0)
                                                  for k in growth_keys) + felled_n), 2),
            },
        }
        if s.get('n_parts', 1) > 1:
            entry['n_parts'] = s['n_parts']
        if s.get('key_is_duplicate'):
            entry['key_is_duplicate'] = True
        if include_records:
            entry['records'] = [recs[i] for i in idx]
        results.append(entry)

    out = {
        'stands': results,
        'summary': {**changes['summary'], 'n_stands': len(stands), **diag},
        'warnings': warnings,
        'epoch_dates': changes['epoch_dates'],
        'felling_patches': changes['felling_patches'],
        'meta': {**changes['meta'], 'key_property': key_prop,
                 'merge_by_key': merge_by_key,
                 'processing_time_s': round(time.time() - t0, 2)},
    }
    return out


@app.route('/api/v2/trees', methods=['POST'])
def trees_inventory_v2():
    """Apex-based single-tree inventory (forestry-grade).

    Marker-controlled watershed on smoothed nDSM with variable-window local
    maxima (r(h) = crown_radius_a + crown_radius_b*h), crown radius caps and
    stable location-derived tree IDs (t_<E_dm>_<N_dm>, EPSG:3035 apex @ 1 dm).
    Params: dataset, min_tree_height, crown_radius_a/b, smooth_sigma,
    crown_cap_factor, max_crown_area, crown_geometry=point|polygon,
    include_ortho, async.
    """
    return _tree_endpoint(_trees_v2_core)


@app.route('/api/v2/changes/trees', methods=['POST'])
def changes_trees_v2():
    """Apex-matched tree change detection with raster veto + felling patches.

    Two-pass matching: apex nearest-neighbour, then crown-overlap (>=30% of smaller crown)
    for apex-unmatched trees (match_method: apex|crown|none). Statuses:
    stable|grown|shrunk|felled|new|unmatched_a_canopy_intact|
    unmatched_a_partial_drop|unmatched_a_ambiguous|
    unmatched_b_canopy_preexisting.
    'felled' and 'new' are gated by raw-nDSM evidence at the apex, so
    segmentation churn produces honest 'unmatched' instead of false felling.
    growth_cm_yr uses REAL per-block acquisition dates when known
    (meta.acquisition, epoch_dates.days_effective); otherwise
    growth_cm_yr_is_nominal=true.
    Params: date_a, date_b, match_radius_m, felling_min_drop_m, growth_eps_m,
    min_patch_sqm, + all /api/v2/trees params.
    """
    return _tree_endpoint(_changes_trees_v2_core)


def _get_geometry_multi():
    """Like _get_geometry() but preserves individual features (no union).

    Used by /api/v2/trees/by-polygons where each feature is a stand polygon
    with its own key. Validates Austria bounds + repairs invalid rings.
    """
    if request.is_json:
        body = request.get_json()
        if 'geometry' in body:
            geom_input = body['geometry']
        elif 'type' in body:
            geom_input = body
        else:
            raise ValueError("JSON body must contain 'geometry' or be a valid GeoJSON")
        features = geo_parse.parse_input(geom_input)
    elif 'file' in request.files:
        features = geo_parse.parse_input(request.files['file'].read().decode('utf-8'))
    elif request.form.get('geometry'):
        features = geo_parse.parse_input(request.form['geometry'])
    else:
        data = request.get_data(as_text=True)
        if not data:
            raise ValueError("No geometry provided. Send a GeoJSON FeatureCollection of stand polygons.")
        features = geo_parse.parse_input(data)
    features = _repair_invalid_geometries(features)
    for feat in features:
        geo_parse.validate_austria_bounds(feat['geometry'])
        geom = feat['geometry']
        if geom.geom_type not in ('Polygon', 'MultiPolygon'):
            feat['geometry'] = _non_polygon_to_polygon(geom)
    return features


@app.route('/api/v2/trees/by-polygons', methods=['POST'])
def trees_by_polygons_v2():
    """Per-stand batch inventory: FeatureCollection of stand polygons in,
    per-polygon summaries out. Trees assigned by apex containment on a
    single union raster (no double counting). Params: key_property (stand
    id property, default 'name'), include_trees, + /api/v2/trees params.
    """
    return _tree_endpoint(_trees_v2_by_polygons_core, geometry_fn=_get_geometry_multi)


@app.route('/api/v2/changes/trees/by-polygons', methods=['POST'])
def changes_trees_by_polygons_v2():
    """Per-stand growth + mortality in one call (Q9.5): FeatureCollection
    of stand polygons in, per-stand change summaries out (by_status,
    growth percentiles, felled volume, mortality_pct). Change analysis
    runs once on the union raster; records bucketed by apex containment.
    Params: key_property, merge_by_key, include_records, + all
    /api/v2/changes/trees params (date_a, date_b, ...).
    """
    return _tree_endpoint(_changes_trees_v2_by_polygons_core,
                          geometry_fn=_get_geometry_multi)


# === SECTION: /api/v3 tree service (product-backed: tree_apices + grid25) ===
# v3 answers from the frozen 2.1 products (``tree_apices`` in the light GPKG,
# ``landcover.grid25`` in the store) and only falls back to the live v2
# detector for AOI parts without a 2.1 product.  See trees_v3.py and
# docs/v2.1-product-spec.md.

def _tree_v3_params(params):
    eff = _tree_v2_params(params)
    # product apices are ndsm_only; the live fallback stays symmetric unless
    # the client opts into detection_mode=fused (whole-AOI live v2.3 fusion
    # enriched with product fields — v2 cost, FEEDBACK-5 §2)
    eff['detection_mode'] = 'fused' if str(params.get('detection_mode', 'ndsm_only')).lower() == 'fused' \
        else 'ndsm_only'
    eff['fallback_live'] = str(params.get('fallback_live', 'true')).lower() in ('true', '1', 'yes')
    eff['dataset'] = params.get('dataset', ti.DEFAULT_DATASET)
    # Two distinct knobs (2.4.1 fix, forestry user report): the live
    # detector's non-forest rejection threshold stays at the v2.3 default
    # (tv.MIN_TREE_LIKELIHOOD, set by _tree_v2_params) and is only moved by
    # an explicit ``min_tree_likelihood``; the *row filter* over product +
    # live rows defaults to 0.0 (product apices are pre-filtered at build
    # time).  Up to 2.4.0 the filter default of 0.0 leaked into
    # build_inventory() and disabled rejection in the live_fused path, so
    # roofs / crop plateaus shipped as stems with DBH + volume.
    eff['filter_min_tree_likelihood'] = float(params.get('min_tree_likelihood', 0.0))
    eff['stand_context'] = [s.strip() for s in str(params.get('stand_context', '')).split(',') if s.strip()]
    eff['crown_geometry'] = str(params.get('crown_geometry', 'point')).lower()
    eff['legacy_ids'] = str(params.get('legacy_ids', params.get('tree_id_v2', 'false'))).lower() in ('true', '1', 'yes')
    eff['include_edge'] = str(params.get('include_edge', 'true')).lower() in ('true', '1', 'yes')
    return eff


def _tree_v3_filter_rows(rows, eff):
    """Apply the request filters (height / likelihood / stand_context) to
    product + live rows alike."""
    mh = eff['min_tree_height']; sc = eff['stand_context']
    ml = eff.get('filter_min_tree_likelihood', eff.get('min_tree_likelihood', 0.0))
    out = []
    for r in rows:
        if (r.get('h_m') or 0.0) < mh:
            continue
        tl = r.get('tree_likelihood')
        if ml > 0 and (tl if tl is not None else 1.0) < ml:
            continue
        if sc and (r.get('stand_context') or 'none') not in sc:
            continue
        if not eff.get('include_edge', True) and r.get('_is_edge'):
            continue
        out.append(r)
    return out


_PRODUCT_CARRY_FIELDS = ('stand_context', 'segment_type', 'segment_type_conf', 'dh_per_year_m',
                         'als_year', 'product_code', 'product_version', 'tree_id_product', 'tree_id_prev')


def _tree_v3_acquisition(codes, geom_3035, dataset):
    """``meta.acquisition`` — per-product flight blocks (from the product JSON
    ``acquisition`` section) + the fleet-wide roll-up + the live dataset's
    ``als_acquisition`` lookup (FEEDBACK-5 §7)."""
    import kg_v2_store
    import als_acquisition
    per = {}
    years, gaps = [], []
    for c in codes:
        try:
            doc = kg_v2_store.get(c) or {}
        except Exception:  # noqa: BLE001
            doc = {}
        acq = (doc.get('acquisition') or {})
        summ = acq.get('summary') or {}
        if summ:
            per[c] = {**summ, 'n_tiles': summ.get('n_tiles'),
                      'flight_dates': sorted({t.get('eff_date') for t in (acq.get('tiles') or [])
                                              if t.get('eff_date')})}
            if summ.get('als_year_min'):
                years.append(int(summ['als_year_min']))
            if summ.get('als_year_max'):
                years.append(int(summ['als_year_max']))
            if summ.get('years_gap_median'):
                gaps.append(float(summ['years_gap_median']))
    try:
        live = als_acquisition.lookup(geom_3035, dataset)
    except Exception as e:  # noqa: BLE001
        live = {'known': False, 'error': str(e)[:120]}
    return {
        'note': ('meta.dataset names the BEV mosaic release; the per-tree als_year and the '
                 'blocks below are the actual ALS flight years the heights come from'),
        'product': per,
        'als_year_min': min(years) if years else None,
        'als_year_max': max(years) if years else None,
        'years_gap_median': round(float(np.median(gaps)), 2) if gaps else None,
        'dataset': {'name': dataset, **live},
    }


def _tree_v3_collect(task_id, geom_3035, eff, include_ortho=False):
    """Shared: coverage → product apices (+ live fallback, deduped).

    Returns (rows, canopy_grid, meta, live_canopy_m2, live_geom).  ``meta``
    also carries ``_gpkg_paths`` (for crown polygons) and ``_labels`` when a
    live run happened."""
    import trees_v3 as t3
    from shapely.ops import unary_union
    from shapely.prepared import prep
    _progress_set(task_id, 'coverage', 'Resolving product coverage…')
    cov = t3.resolve_coverage(geom_3035)
    failed_reasons, versions, paths = {}, {}, {}
    rows, used, failed = t3.collect_product_trees(
        cov, geom_3035, progress=lambda m, st=None: _progress_set(task_id, 'download' if st else 'product', m, fetch=st),
        failed_reasons=failed_reasons, product_versions=versions, gpkg_paths=paths)
    grid = t3.CanopyGrid(used, geom_3035)
    live_rows, live_canopy_m2, live_meta = [], 0.0, {}
    live_geom = cov['live_geom']
    # product codes whose GPKG we could not read fall back to live too
    if failed:
        fb = unary_union([p['bbox_3035'] for p in cov['product'] if p['code'] in failed])
        live_geom = live_geom.union(fb.intersection(geom_3035))
    n_dropped = 0
    live_ran = False
    fused = eff.get('detection_mode') == 'fused'
    n_enriched = 0
    if fused:
        # whole-AOI live v2.3 fused run; product rows are matched by tree_id
        # (identical grid anchor) and their product-only fields carried over
        live_ran = True
        _progress_set(task_id, 'lidar', f"detection_mode=fused: reading DTM/DSM for {eff['dataset']} "
                                        f"({geom_3035.area / 1e4:.1f} ha, live ortho fusion)…")
        data = raster_io.read_dtm_dsm(geom_3035, dataset=eff['dataset'])
        trees, labels, canopy, ortho_used, nir_used, det_meta = _tree_v2_inventory(
            data, eff, True, task_id)
        pl = prep(geom_3035)
        by_id = {r['tree_id']: r for r in rows}
        fused_rows = []
        for t in trees:
            if not pl.contains(Point(t.apex_e, t.apex_n)):
                continue
            r = t3.live_tree_to_row(t, source='live_fused')
            pr = by_id.pop(t.tree_id, None)
            if pr is not None:
                for k in _PRODUCT_CARRY_FIELDS:
                    if pr.get(k) is not None:
                        r[k] = pr[k]
                r['_source'] = 'fused_product'
                n_enriched += 1
            fused_rows.append(r)
        # product apices the fused run did not reproduce (within 1.5 m) stay
        rest, n_dropped = t3.dedupe_live(fused_rows, list(by_id.values()))
        # nearest-neighbour carry for product rows that sit within 1.5 m of a
        # fused apex but got a different pixel (sub-metre apex jitter)
        rows = fused_rows + rest
        live_rows = []
        px = abs(data['transform'].a * data['transform'].e)
        live_canopy_m2 = float((canopy & data['mask']).sum()) * px
        live_geom = geom_3035
        live_meta = {**_tree_v2_det_meta(det_meta, nir_used), 'ortho_used': ortho_used,
                     'nir_used': nir_used, 'dataset': eff['dataset'],
                     'product_rows_enriched': n_enriched, 'product_rows_unmatched_kept': len(rest)}
        grid = t3.CanopyGrid([], geom_3035)       # canopy from the live 1 m mask
    elif eff['fallback_live'] and not live_geom.is_empty and live_geom.area >= t3.LIVE_MIN_AREA_M2:
        live_ran = True
        _progress_set(task_id, 'lidar', f"Live fallback: reading DTM/DSM for {eff['dataset']} "
                                        f"({live_geom.area / 1e4:.1f} ha without 2.1+ product)…")
        data = raster_io.read_dtm_dsm(live_geom, dataset=eff['dataset'])
        trees, labels, canopy, ortho_used, nir_used, det_meta = _tree_v2_inventory(
            data, eff, include_ortho, task_id)
        pl = prep(live_geom)
        live_rows = [t3.live_tree_to_row(t) for t in trees if pl.contains(Point(t.apex_e, t.apex_n))]
        live_rows, n_dropped = t3.dedupe_live(rows, live_rows)
        px = abs(data['transform'].a * data['transform'].e)
        from rasterio.features import geometry_mask
        lmask = geometry_mask([mapping(live_geom)], out_shape=data['shape'],
                              transform=data['transform'], invert=True)
        live_canopy_m2 = float((canopy & lmask & data['mask']).sum()) * px
        live_meta = {**_tree_v2_det_meta(det_meta, nir_used), 'ortho_used': ortho_used,
                     'nir_used': nir_used, 'dataset': eff['dataset']}
    all_rows = rows + live_rows
    # Belt and braces: with reject_nonforest on, no live row may carry a
    # non-crown verdict past this point (build_inventory already dropped
    # them; this guards against a future eff-plumbing regression).  Rejected
    # rows are counted, never emitted, exactly like the v2.3 contract.
    n_rej_live = 0
    if eff.get('reject_nonforest', True) and live_ran:
        keep_cls = t3.SURFACE_KEEP_CLASSES
        kept = []
        for r in all_rows:
            if (r.get('_source') in ('live', 'live_fused', 'fused_product')
                    and r.get('surface_class') is not None
                    and r.get('surface_class') not in keep_cls):
                n_rej_live += 1
                live_meta['rejected_by_surface'] = int(live_meta.get('rejected_by_surface', 0) or 0) + 1
                rc = live_meta.setdefault('rejected_by_surface_class', {})
                rc[r['surface_class']] = rc.get(r['surface_class'], 0) + 1
                continue
            kept.append(r)
        all_rows = kept
        if n_rej_live:
            log.warning('trees_v3: post-hoc dropped %d live rows with non-crown surface_class', n_rej_live)
    n_edge = t3.mark_edge(all_rows, geom_3035)
    t3.rank_vitality_in_aoi(all_rows)
    if eff.get('legacy_ids'):
        import tree_inventory as tv
        for r in all_rows:
            r['tree_id_v2'] = tv.legacy_tree_id(r['e'], r['n'], geom_3035.bounds)
    rows = _tree_v3_filter_rows(all_rows, eff)
    meta = {
        'source_mix': {'product': used, 'live': sorted(set(cov['live_parents']) | set(failed))},
        'product_codes_failed': failed,
        'product_codes_failed_reasons': failed_reasons,
        'product_versions': versions,
        'parents': cov['parents'],
        'coverage': {'product_frac': cov['product_frac'],
                     'live_area_ha': round(live_geom.area / 1e4, 3),
                     'live_ran': live_ran,
                     'live_deduped': n_dropped,
                     'note': ('coverage from product footprints; '
                              'live part = AOI minus the classified grid25 footprint of every 2.1+ '
                              'product (bbox when no grid25), deduped against product apices within '
                              f'{t3.LIVE_DEDUPE_M} m')},
        'grid25_codes': grid.codes,
        'live': live_meta,
        # v2.3 non-forest rejection counters hoisted to top level (they used
        # to be reachable only under meta.live; consumers book timber from
        # the top-level meta)
        'nonforest_rejection': bool(eff.get('reject_nonforest', True)),
        'rejected_by_surface': int(live_meta.get('rejected_by_surface', 0) or 0),
        'rejected_by_surface_class': dict(live_meta.get('rejected_by_surface_class') or {}),
        'rejected_nonforest': int(live_meta.get('rejected_by_surface', 0) or 0),
        'rejected_by_class': dict(live_meta.get('rejected_by_surface_class') or {}),
        'building_mask': live_meta.get('building_mask') if live_ran else 'n/a (no live run; product apices pre-filtered at build time)',
        'surface_keep_classes': sorted(t3.SURFACE_KEEP_CLASSES),
        'n_edge': n_edge,
        'grid_anchor': raster_io.GRID_ANCHOR,
        'tree_id_note': ('tree_id names the BEV source pixel (integer-metre EPSG:3035 grid, pixel '
                         'centre) identically for products and live calls; tree_id_product = the id a '
                         '2.1 product stored before re-anchoring; tree_id_v2 (legacy_ids=1) = the id a '
                         'pre-2026-09-20 live v2 call over THIS AOI reported'),
        'acquisition': _tree_v3_acquisition(used, geom_3035, eff['dataset']),
        '_gpkg_paths': paths,
    }
    return rows, grid, meta, live_canopy_m2, live_geom


def _tree_v3_crowns(rows, meta, eff, task_id):
    """{tree_id: Polygon 3035} for ``crown_geometry=polygon`` from the 2.2
    ``tree_crowns`` layers of the products used (live rows: none — the live
    label raster is not kept; use /api/v2/trees for live crowns)."""
    import trees_v3 as t3
    if eff.get('crown_geometry') != 'polygon' or not rows:
        return {}
    _progress_set(task_id, 'crowns', 'Reading crown polygons…')
    crowns = {}
    by_code = {}
    for r in rows:
        if r.get('product_code'):
            by_code.setdefault(r['product_code'], set()).add(r['tree_id_product'] if r.get('tree_id_product') else r['tree_id'])
    for code, ids in by_code.items():
        path = (meta.get('_gpkg_paths') or {}).get(code)
        if not path:
            continue
        try:
            got = t3.read_crowns(path, ids)
        except Exception as e:  # noqa: BLE001
            log.warning('trees_v3: crowns %s: %s', code, e)
            continue
        crowns.update(got)
    # crowns are keyed by the id stored in the product; map to the canonical id
    out = {}
    for r in rows:
        key = r.get('tree_id_product') or r['tree_id']
        g = crowns.get(key)
        if g is not None:
            if r.get('_pos_off'):                   # ne_pos_fix: crown follows its apex
                from shapely.affinity import translate
                g = translate(g, r['_pos_off'][0], r['_pos_off'][1])
            out[r['tree_id']] = g
    return out


def _tree_v3_meta(eff, meta, t0):
    import tree_inventory as tv
    import trees_v3 as t3
    import v21_products
    eff_meta = {k: v for k, v in eff.items() if k != 'detection_mode'}
    pub = {k: v for k, v in meta.items() if not k.startswith('_')}
    return {
        'tree_algo_version': t3.ALGO_VERSION,
        'product_algo_version': tv.TREE_ALGO_VERSION,
        'product_version': v21_products.PRODUCT_VERSION,
        'product_versions_readable': list(v21_products.READABLE_MANIFEST_VERSIONS),
        'detection_mode': eff.get('detection_mode', 'ndsm_only'),
        'algorithm': 'product tree_apices (ndsm_only marker watershed, footprint '
                     'building mask, 2.2: per-crown ortho RGBI spectra + crown outlines) + '
                     'landcover.grid25 denominators (2.2: area-weighted canopy_frac); live v2 '
                     'fallback for uncovered parts; detection_mode=fused = whole-AOI live '
                     'v2.3 fusion enriched with product fields',
        'params_hash': tv.params_hash(eff_meta),
        **pub, **eff_meta,
        'processing_time_s': round(time.time() - t0, 2),
    }


def _trees_v3_core(task_id, features, params):
    """POST /api/v3/trees — product-backed single-tree inventory."""
    import trees_v3 as t3
    t0 = time.time()
    eff = _tree_v3_params(params)
    include_trees = str(params.get('include_trees', 'true')).lower() in ('true', '1', 'yes')
    geom_3035 = _tree_geom_prepare(features)
    rows, grid, meta, live_canopy_m2, live_geom = _tree_v3_collect(task_id, geom_3035, eff)
    _progress_set(task_id, 'summary', 'Summarising…')
    canopy = grid.canopy(geom_3035) if grid.available else None
    summary = t3.summarise(rows, geom_3035.area, canopy, live_canopy_m2, live_geom.area)
    if not grid.available and meta['source_mix']['product'] and eff.get('detection_mode') != 'fused':
        summary['canopy_denominator_note'] += (' — WARNING: no landcover.grid25 for the covering '
                                               'products (monster KG?); canopy area from live part only')
    feats = []
    if include_trees:
        crowns = _tree_v3_crowns(rows, meta, eff, task_id)
        feats = [t3.row_to_feature(r, crowns.get(r['tree_id'])) for r in rows]
        if eff.get('crown_geometry') == 'polygon':
            meta['crown_polygons'] = {'n': len(crowns), 'n_point_fallback': len(rows) - len(crowns),
                                      'note': 'from 2.2 tree_crowns (watershed outline, simplified 0.5 m); '
                                              '2.1 products and live rows fall back to the apex point'}
    return {
        'type': 'FeatureCollection', 'features': feats,
        'summary': summary,
        'meta': {**_tree_v3_meta(eff, meta, t0), 'include_trees': include_trees,
                 **params.get('_geometry_meta', {})},
    }


def _trees_v3_by_polygons_core(task_id, features, params):
    """POST /api/v3/trees/by-polygons — per-stand product-backed inventory."""
    import trees_v3 as t3
    from shapely.strtree import STRtree
    from shapely.prepared import prep
    t0 = time.time()
    eff = _tree_v3_params(params)
    include_trees = str(params.get('include_trees', 'false')).lower() in ('true', '1', 'yes')
    warnings = []
    stands, union, key_prop, merge_by_key, diag = _tree_v2_prepare_stands(features, params, warnings)
    _validate_area(union)
    rows, grid, meta, live_canopy_m2, live_geom = _tree_v3_collect(task_id, union, eff)

    crowns = _tree_v3_crowns(rows, meta, eff, task_id) if include_trees else {}
    _progress_set(task_id, 'assign', 'Assigning trees to stands…')
    pts = [Point(r['e'], r['n']) for r in rows]
    kd = STRtree(pts) if pts else None
    results = []
    n_assigned = 0
    for s in stands:
        idxs = []
        if kd is not None:
            pg = prep(s['geom'])
            idxs = [int(i) for i in kd.query(s['geom']) if pg.contains(pts[int(i)])]
        s_rows = [dict(rows[i]) for i in idxs]
        for r in s_rows:
            r['_is_edge'] = False
        t3.mark_edge(s_rows, s['geom'])           # edge against THIS stand's boundary
        if not eff.get('include_edge', True):
            s_rows = [r for r in s_rows if not r.get('_is_edge')]
        n_assigned += len(idxs)
        canopy = grid.canopy(s['geom']) if grid.available else None
        s_live_area = s_live_canopy = 0.0
        if not live_geom.is_empty and live_geom.area > 0:
            s_live_area = s['geom'].intersection(live_geom).area
            # live canopy per stand: proportional share of the union's live canopy
            s_live_canopy = live_canopy_m2 * (s_live_area / live_geom.area)
        summary = t3.summarise(s_rows, s['geom'].area, canopy, s_live_canopy, s_live_area)
        entry = {'key': s['key'], 'feature_index': s['feature_index'], 'summary': summary}
        if s.get('n_parts', 1) > 1:
            entry['n_parts'] = s['n_parts']
        if s.get('key_is_duplicate'):
            entry['key_is_duplicate'] = True
        if include_trees:
            entry['trees'] = [t3.row_to_feature(r, crowns.get(r['tree_id'])) for r in s_rows]
        results.append(entry)
    return {
        'stands': results,
        'summary': {'n_stands': len(stands), 'n_trees_total': len(rows),
                    'n_trees_assigned': n_assigned, **diag},
        'warnings': warnings,
        'meta': {**_tree_v3_meta(eff, meta, t0), 'key_property': key_prop,
                 'merge_by_key': merge_by_key, 'include_trees': include_trees},
    }


def _changes_trees_v3_core(task_id, features, params):
    """POST /api/v3/changes/trees — epoch a = product apices, epoch b = live nDSM."""
    import tree_inventory as tv
    import trees_v3 as t3
    import als_acquisition
    import kg_v2_store
    from shapely.ops import unary_union
    from datetime import date as _date
    t0 = time.time()
    eff = _tree_v3_params(params)
    eff['fallback_live'] = False          # epoch a must be the product
    date_b = params.get('date_b', params.get('dataset', ti.DEFAULT_DATASET))
    eff['dataset'] = date_b
    include_ortho = str(params.get('include_ortho', 'false')).lower() in ('true', '1', 'yes')
    match_radius_m = float(params.get('match_radius_m', tv.DEFAULT_MATCH_RADIUS_M))
    felling_min_drop_m = float(params.get('felling_min_drop_m', tv.DEFAULT_FELLING_MIN_DROP_M))
    growth_eps_m = float(params.get('growth_eps_m', tv.DEFAULT_GROWTH_EPS_M))

    geom_3035 = _tree_geom_prepare(features)
    rows, grid, meta, _, _ = _tree_v3_collect(task_id, geom_3035, eff)
    if not meta['source_mix']['product']:
        raise ValueError('No 2.1 product covers this AOI — use /api/v2/changes/trees '
                         '(live two-epoch) instead')
    boxes = [t3._bbox_wgs_to_3035(bb) for bb in
             (kg_v2_store.get_bbox(c) for c in meta['source_mix']['product']) if bb]
    prod_geom = unary_union(boxes).intersection(geom_3035) if boxes else geom_3035
    if prod_geom.is_empty:
        prod_geom = geom_3035

    _progress_set(task_id, 'lidar', f'Reading DTM/DSM for {date_b}…')
    data_b = raster_io.read_dtm_dsm(prod_geom, dataset=date_b)
    trees_b, labels_b, canopy_b, ortho_used, nir_used, det_meta_b = _tree_v2_inventory(
        data_b, eff, include_ortho, task_id)
    for t in trees_b:
        t.apex_row, t.apex_col = _tree_v2_rowcol(data_b['transform'], t.apex_e, t.apex_n, data_b['shape'])
    # epoch-a crown footprints: 2.2 tree_crowns polygons where the product
    # has them, mean-radius discs otherwise → label raster for crown-overlap
    # (pass 2) matching + the h_m-painted nDSM proxy for apex evidence and
    # coarse felling patches (FEEDBACK-5 §8)
    crowns_a = _tree_v3_crowns(rows, meta, {**eff, 'crown_geometry': 'polygon'}, task_id)
    labels_a, n_poly = t3.crown_label_raster(rows, crowns_a, data_b['transform'], data_b['shape'])
    trees_a = t3.rows_to_trees(rows, data_b['transform'], data_b['shape'], with_labels=True)
    ndsm_a = t3.crown_proxy_ndsm(rows, data_b['transform'], data_b['shape'], labels_a)
    ndsm_b_arr = np.nan_to_num(data_b['ndsm'], nan=0.0)

    _progress_set(task_id, 'match', 'Matching product apices against live epoch…')
    recs = tv.match_trees(trees_a, trees_b, ndsm_a, ndsm_b_arr,
                          match_radius_m=match_radius_m, felling_min_drop_m=felling_min_drop_m,
                          growth_eps_m=growth_eps_m, a=eff['crown_radius_a'], b=eff['crown_radius_b'],
                          labels_a=labels_a, labels_b=labels_b)

    _progress_set(task_id, 'patches', 'Deriving felling patches (crown footprints vs live nDSM)…')
    min_patch_sqm = float(params.get('min_patch_sqm', 25.0))
    patches = []
    patch_stats = {}
    try:
        from rasterio.features import geometry_mask
        pmask = geometry_mask([mapping(prod_geom)], out_shape=data_b['shape'],
                              transform=data_b['transform'], invert=True) & data_b['mask']
        raw, patch_stats = t3.felling_patches_from_crowns(
            rows, labels_a, ndsm_b_arr, data_b['transform'], felling_min_drop_m, min_patch_sqm, pmask)
        for pt in raw:
            g3035 = pt.pop('geometry_3035')
            props = dict(pt)
            props['height_before_mean_m'] = props.get('height_a_mean_m')
            patches.append({'type': 'Feature', 'properties': props,
                            'geometry': mapping(ti.geometry_from_3035(g3035))})
    except Exception as e:  # noqa: BLE001
        log.warning('changes v3: felling_patches failed: %s', e)

    year_a = t3.product_als_year(rows)
    acq_b = als_acquisition.lookup(prod_geom, date_b)
    years = None
    if year_a and acq_b.get('known'):
        years = (_date.fromisoformat(acq_b['effective_date']) - _date(year_a, 7, 1)).days / 365.25
    same_flight_epoch = years is not None and abs(years) < 0.5

    by_status = {}
    growth_rates = []
    feats = []
    for r in recs:
        r.pop('_ta'); r.pop('_tb')
        props = {k: v for k, v in r.items() if k not in ('apex_a', 'apex_b')}
        if r['status'] in ('unmatched_a_canopy_intact', 'unmatched_b_canopy_preexisting'):
            props['match_status'] = 'unmatched_recall'
        if years and years > 0.5 and r['status'] in ('grown', 'stable', 'shrunk') \
                and r.get('height_change_m') is not None:
            gcy = 100.0 * r['height_change_m'] / years
            props['growth_cm_yr'] = round(gcy, 1)
            if r['status'] in ('grown', 'stable'):
                growth_rates.append(gcy)
        for key, pt in (('apex_a', r.get('apex_a')), ('apex_b', r.get('apex_b'))):
            if pt is not None:
                wgs = ti.geometry_from_3035(Point(*pt))
                props[f'{key}_lon'] = round(wgs.x, 7); props[f'{key}_lat'] = round(wgs.y, 7)
        pt = r.get('apex_b') or r.get('apex_a')
        feats.append({'type': 'Feature', 'properties': props,
                      'geometry': mapping(ti.geometry_from_3035(Point(*pt)))})
        by_status[r['status']] = by_status.get(r['status'], 0) + 1
    gr = np.array(growth_rates, np.float32)
    growth_pct = ({f'p{p}': round(float(np.percentile(gr, p)), 1) for p in (10, 25, 50, 75, 90)}
                  if gr.size else {})
    felled_volume = round(sum((f['properties'].get('volume_m3_est') or 0.0)
                              for f in feats if f['properties']['status'] == 'felled'), 1)
    eff_meta = dict(eff, date_b=date_b, match_radius_m=match_radius_m,
                    felling_min_drop_m=felling_min_drop_m, growth_eps_m=growth_eps_m)
    if same_flight_epoch:
        growth_note = ('WARNING: product epoch (als_year) and date_b flight year coincide — '
                       'height changes are processing noise, not growth')
    elif years is None:
        growth_note = 'growth_cm_yr omitted: product als_year or date_b flight year unknown'
    elif years <= 0.5:
        growth_note = (f'growth_cm_yr omitted: date_b flight year ({acq_b.get("effective_date")}) '
                       f'is not later than the product epoch (als_year {year_a})')
    else:
        growth_note = (f'normalised by {years:.2f} years between product als_year {year_a} '
                       f'(mid-year) and date_b effective date {acq_b.get("effective_date")}')
    return {
        'type': 'FeatureCollection', 'features': feats,
        'felling_patches': {'type': 'FeatureCollection', 'features': patches},
        'felling_patches_note': (
            f'CROWN-LEVEL (coarse): epoch-a footprints = product crowns ({n_poly} polygon outlines '
            f'from 2.2 tree_crowns, {len(rows) - n_poly} mean-radius discs) — the product carries no '
            'epoch-a 1 m raster (disk rule). A crown is felled when crown h_m - p90(live nDSM inside '
            f'the footprint) >= {felling_min_drop_m} m; adjacent felled footprints merge into patches '
            f'>= {min_patch_sqm} m2 ({patch_stats.get("n_crowns_felled", 0)} of '
            f'{patch_stats.get("n_crowns_judged", 0)} crowns felled). height_before_mean_m = mean '
            'crown apex height, drop_mean_m = mean (h_m - p90_live) over the patch crowns, so the '
            'fresh/old split via height_before_mean_m - drop_mean_m is valid. Patch edges are '
            'crown-outline-true at best, disc-approximate at worst; for pixel-true nDSM-drop patches '
            'use /api/v2/changes/trees.'),
        'summary': {
            'by_status': by_status, 'n_records': len(feats),
            'n_trees_a': len(trees_a), 'n_trees_b': len(trees_b),
            'felled_volume_m3_est': felled_volume,
            'growth_cm_yr_percentiles': growth_pct,
            'growth_cm_yr_is_nominal': years is None,
            'growth_cm_yr_note': growth_note,
            'n_felling_patches': len(patches),
            'felling_patches_area_m2': round(sum(float(f['properties'].get('area_sqm') or 0.0)
                                                 for f in patches), 1),
            'epoch_a_note': (f'epoch a = frozen product apices; crown footprints = {n_poly} tree_crowns '
                             f'polygons + {len(rows) - n_poly} mean-radius discs; 3 m apex evidence uses '
                             'the h_m-painted crown proxy, so unmatched_a sub-classes are coarser than '
                             'the live v2 engine; crown-overlap (pass 2) matching IS active on the '
                             'proxy labels'),
        },
        'epoch_dates': {'a': f'product als_year {year_a}' if year_a else 'product (als_year unknown)',
                        'b': date_b,
                        'years_effective': round(years, 2) if years is not None else None,
                        'same_flight_epoch': same_flight_epoch},
        'meta': {
            **_tree_v3_meta(eff_meta, meta, t0),
            'acquisition': {'a': {'als_year': year_a,
                                  'source': 'product tree_apices.als_year (median)'},
                            'b': acq_b},
            'ortho_used': ortho_used, 'nir_used': nir_used,
            **_tree_v2_det_meta(det_meta_b, nir_used),
            **params.get('_geometry_meta', {}),
        },
    }


def _v3_method_not_allowed():
    return _error('POST a geometry (GeoJSON / KML / WKT / bbox) with optional params; '
                  'see /api/v1/docs/llm.txt § v3 tree service', 405)


@app.route('/api/v3/trees', methods=['GET'])
@app.route('/api/v3/trees/by-polygons', methods=['GET'])
@app.route('/api/v3/changes/trees', methods=['GET'])
def trees_v3_get():
    return _v3_method_not_allowed()


@app.route('/api/v3/trees', methods=['POST'])
def trees_inventory_v3():
    """Product-backed single-tree inventory (2.1 ``tree_apices`` + grid25).

    Reads apices from the frozen light GPKG products covering the AOI — no
    live detection unless part of the AOI has no 2.1 product
    (``fallback_live``, default true). Params: min_tree_height,
    min_tree_likelihood, stand_context=tree,orchard,… (filter),
    include_trees (default true), fallback_live, dataset (live part), async.
    """
    return _tree_endpoint(_trees_v3_core)


@app.route('/api/v3/trees/by-polygons', methods=['POST'])
def trees_by_polygons_v3():
    """Per-stand product-backed inventory. Params: key_property, merge_by_key,
    include_trees (default false), + /api/v3/trees params."""
    return _tree_endpoint(_trees_v3_by_polygons_core, geometry_fn=_get_geometry_multi)


@app.route('/api/v3/changes/trees', methods=['POST'])
def changes_trees_v3():
    """Epoch a = product apices, epoch b = live nDSM at ``date_b``.
    Params: date_b, match_radius_m, felling_min_drop_m, growth_eps_m,
    include_ortho, + /api/v2/trees detector params for epoch b."""
    return _tree_endpoint(_changes_trees_v3_core)


# === SECTION: Multi-epoch summary ===

@app.route('/api/v1/changes/summary', methods=['POST'])
def changes_summary():
    """Multi-epoch change summary across all available dates."""
    try:
        t0 = time.time()
        features = _get_geometry()
        params = _get_params()
        dates = params.get('dates', None)
        if isinstance(dates, str):
            dates = [d.strip() for d in dates.split(',')]

        feat = features[0]
        geom = feat['geometry']
        geom_3035 = ti.geometry_to_3035(geom)
        if geom.geom_type == 'Point':
            geom_3035 = geom_3035.buffer(200)
        _validate_area(geom_3035)

        result = tca.temporal_summary(geom_3035, dates=dates)
        result["meta"] = {"processing_time_s": round(time.time()-t0, 2), **_geometry_meta()}
        return jsonify(result)
    except ValueError as e:
        return _error(str(e))
    except Exception as e:
        log.error(traceback.format_exc())
        return _error(f"Internal error: {e}", 500)


# === SECTION: /api/v1/info endpoint ===

# === SECTION: LiDAR/ortho/DTM/CIR/Hansen overlay + GeoTIFF download ===

def _extract_single_geom(features_or_geom):
    """Extract a single shapely geometry from _get_geometry() output."""
    if isinstance(features_or_geom, list):
        if not features_or_geom:
            raise ValueError("No geometry provided.")
        feat = features_or_geom[0]
        if isinstance(feat, dict) and 'geometry' in feat:
            return feat['geometry']
        return shape(feat) if isinstance(feat, dict) else feat
    return features_or_geom


def _geometry_to_3035_bbox(features_or_geom):
    """Convert WGS84 geometry to EPSG:3035 and return (geom_3035, bbox_3035, bbox_wgs84)."""
    geom_wgs84 = _extract_single_geom(features_or_geom)
    geom_3035 = ti.geometry_to_3035(geom_wgs84)
    _validate_area(geom_3035)
    b = geom_3035.bounds  # (minx, miny, maxx, maxy)
    bw = geom_wgs84.bounds
    return geom_3035, b, bw


def _get_cached_raster(geom_3035, dataset):
    """Return DTM/DSM data from cache if available, else read from remote."""
    cache_key = f"{geom_3035.bounds}_{dataset}"
    if _raster_cache["key"] == cache_key and _raster_cache["data"] is not None:
        log.info("raster cache hit for %s", cache_key)
        return _raster_cache["data"]
    log.info("raster cache miss, reading from remote")
    data = raster_io.read_dtm_dsm(geom_3035, dataset)
    _raster_cache.update({"key": cache_key, "data": data})
    return data


def _hillshade(elevation, azimuth=315, altitude=45, z_factor=1.0):
    """Compute hillshade from an elevation array."""
    dy, dx = np.gradient(elevation, 1.0)
    dx *= z_factor
    dy *= z_factor
    slope = np.arctan(np.sqrt(dx**2 + dy**2))
    aspect = np.arctan2(-dx, dy)
    az_rad = np.radians(azimuth)
    alt_rad = np.radians(altitude)
    hs = (np.sin(alt_rad) * np.cos(slope) +
          np.cos(alt_rad) * np.sin(slope) * np.cos(az_rad - aspect))
    return np.clip(hs, 0, 1).astype(np.float32)


def _dtm_rgba(dtm, mask):
    """Render DTM as hillshade relief with hypsometric tinting.

    Shows actual terrain: valleys, ridges, slopes — the relief you see on
    a good topographic map.
    """
    import matplotlib
    from matplotlib.colors import LinearSegmentedColormap

    h, w = dtm.shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)

    # --- Multi-directional hillshade for rich relief ---
    hs1 = _hillshade(dtm, azimuth=315, altitude=40)
    hs2 = _hillshade(dtm, azimuth=90, altitude=55)
    hs_combined = np.clip(0.65 * hs1 + 0.35 * hs2, 0, 1)

    # --- Hypsometric tint based on DTM elevation ---
    vmin = float(np.nanpercentile(dtm[mask], 2)) if mask.any() else 0
    vmax = float(np.nanpercentile(dtm[mask], 98)) if mask.any() else 1000
    if vmax - vmin < 10:
        vmax = vmin + 10

    hypso_colors = [
        (0.0, '#2d6a2e'),   # valley: deep green
        (0.15, '#5a9e3c'),  # lower slopes: green
        (0.3, '#8ebb4a'),   # mid-low: yellow-green
        (0.45, '#c4b85c'),  # mid: olive/tan
        (0.6, '#b8956a'),   # upper mid: brown
        (0.75, '#a08070'),  # upper slopes: grey-brown
        (0.9, '#c8c0b8'),   # near summit: light grey
        (1.0, '#f0ece8'),   # summit: near-white
    ]
    cmap_hypso = LinearSegmentedColormap.from_list('hypso', hypso_colors)
    norm = matplotlib.colors.Normalize(vmin=vmin, vmax=vmax)
    hypso = cmap_hypso(norm(np.clip(dtm, vmin, vmax)))[:, :, :3]  # (H,W,3) float

    # Modulate by hillshade
    for c in range(3):
        hypso[:, :, c] = hypso[:, :, c] * (0.25 + 0.75 * hs_combined)

    rgba[:, :, :3] = (np.clip(hypso, 0, 1) * 255).astype(np.uint8)
    rgba[:, :, 3] = np.where(mask, 255, 0)
    return rgba


def _ndsm_rgba(ndsm, dsm, mask, vmax=45):
    """Render nDSM as viridis height coloring with DSM hillshade for 3D effect.

    Uses sqrt scaling to better distinguish old-growth forest (25-45m).
    Ground (ndsm < 0.3) is transparent so it can layer over the DTM relief.
    """
    import matplotlib
    import matplotlib.cm as cm

    h, w = ndsm.shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)

    hs_dsm = _hillshade(dsm, azimuth=315, altitude=40)

    colormap = cm.get_cmap('viridis')
    ndsm_clamped = np.clip(ndsm, 0, vmax)
    # sqrt scaling: spreads upper range for better old-growth forest distinction
    ndsm_sqrt = np.sqrt(ndsm_clamped / vmax)
    rgb_float = colormap(ndsm_sqrt)[:, :, :3]  # (H,W,3)

    # Modulate by DSM hillshade
    for c in range(3):
        rgb_float[:, :, c] = rgb_float[:, :, c] * (0.3 + 0.7 * hs_dsm)

    elevated = mask & (ndsm > 0.3)
    rgba[:, :, :3] = (np.clip(rgb_float, 0, 1) * 255).astype(np.uint8)
    rgba[:, :, 3] = np.where(elevated, 220, 0)
    return rgba


def _reproject_rasters_to_wgs84(arrays_3035, transform_3035, shape_3035, mask_3035=None):
    """Reproject raw float32 rasters from EPSG:3035 to EPSG:4326.

    Parameters
    ----------
    arrays_3035 : dict[str, np.ndarray]
        Named 2D float32 arrays in EPSG:3035 (e.g. dtm, dsm, ndsm).
    transform_3035 : Affine
        Source rasterio transform.
    shape_3035 : (int, int)
        Source (rows, cols).
    mask_3035 : np.ndarray or None
        Boolean mask. Reprojected as nearest-neighbour.

    Returns
    -------
    (arrays_wgs, mask_wgs, transform_wgs, bounds_wgs)
        arrays_wgs: dict with same keys, reprojected.
        mask_wgs: boolean mask in WGS84 grid.
        transform_wgs: rasterio Affine for the WGS84 grid.
        bounds_wgs: (south, west, north, east) for Leaflet.
    """
    from rasterio.warp import calculate_default_transform, reproject, Resampling
    from rasterio.crs import CRS
    from rasterio.transform import array_bounds

    src_crs = CRS.from_epsg(3035)
    dst_crs = CRS.from_epsg(4326)
    h, w = shape_3035

    dst_transform, dst_width, dst_height = calculate_default_transform(
        src_crs, dst_crs, w, h, *array_bounds(h, w, transform_3035),
    )

    arrays_wgs = {}
    for name, src in arrays_3035.items():
        dst = np.full((dst_height, dst_width), np.nan, dtype=np.float32)
        reproject(
            source=src.astype(np.float32),
            destination=dst,
            src_transform=transform_3035,
            src_crs=src_crs,
            dst_transform=dst_transform,
            dst_crs=dst_crs,
            resampling=Resampling.bilinear,
            src_nodata=np.nan,
            dst_nodata=np.nan,
        )
        arrays_wgs[name] = dst

    # Reproject mask
    if mask_3035 is not None:
        mask_src = mask_3035.astype(np.uint8)
        mask_dst = np.zeros((dst_height, dst_width), dtype=np.uint8)
        reproject(
            source=mask_src,
            destination=mask_dst,
            src_transform=transform_3035,
            src_crs=src_crs,
            dst_transform=dst_transform,
            dst_crs=dst_crs,
            resampling=Resampling.nearest,
        )
        mask_wgs = mask_dst > 0
    else:
        # Derive mask from any reprojected array (non-NaN)
        first = next(iter(arrays_wgs.values()))
        mask_wgs = ~np.isnan(first)

    bounds = array_bounds(dst_height, dst_width, dst_transform)
    # (left, bottom, right, top) = (west, south, east, north)
    bounds_wgs = (bounds[1], bounds[0], bounds[3], bounds[2])  # south, west, north, east

    return arrays_wgs, mask_wgs, dst_transform, bounds_wgs


def _reproject_rgb_to_wgs84(rgb_3035, transform_3035, shape_3035):
    """Reproject a (3,H,W) uint8 RGB array from EPSG:3035 to EPSG:4326.

    Returns (rgb_wgs, mask_wgs, bounds_wgs).
    """
    from rasterio.warp import calculate_default_transform, reproject, Resampling
    from rasterio.crs import CRS
    from rasterio.transform import array_bounds

    src_crs = CRS.from_epsg(3035)
    dst_crs = CRS.from_epsg(4326)
    h, w = shape_3035

    dst_transform, dst_width, dst_height = calculate_default_transform(
        src_crs, dst_crs, w, h, *array_bounds(h, w, transform_3035),
    )

    rgb_wgs = np.zeros((3, dst_height, dst_width), dtype=np.uint8)
    for band in range(3):
        reproject(
            source=rgb_3035[band],
            destination=rgb_wgs[band],
            src_transform=transform_3035,
            src_crs=src_crs,
            dst_transform=dst_transform,
            dst_crs=dst_crs,
            resampling=Resampling.bilinear,
        )

    mask_wgs = (rgb_wgs[0] > 0) | (rgb_wgs[1] > 0) | (rgb_wgs[2] > 0)

    bounds = array_bounds(dst_height, dst_width, dst_transform)
    bounds_wgs = (bounds[1], bounds[0], bounds[3], bounds[2])

    return rgb_wgs, mask_wgs, bounds_wgs


def _send_rgba_overlay(rgba, bounds_wgs):
    """Encode RGBA array as PNG and return Flask response with bounds header."""
    from PIL import Image
    img = Image.fromarray(rgba, 'RGBA')
    buf = io.BytesIO()
    img.save(buf, 'PNG', optimize=True)
    buf.seek(0)
    resp = send_file(buf, mimetype='image/png')
    south, west, north, east = bounds_wgs
    resp.headers['X-Bounds'] = f'{south},{west},{north},{east}'
    resp.headers['Access-Control-Expose-Headers'] = 'X-Bounds'
    return resp


@app.route('/api/v1/dtm/overlay', methods=['POST'])
def dtm_overlay():
    """Return DTM hillshade relief as a PNG overlay (reprojected to WGS84)."""
    try:
        geom_wgs84 = _get_geometry()
        params = _get_params()
        dataset = params.get('dataset', '20240915')
        geom_3035, b3035, bwgs = _geometry_to_3035_bbox(geom_wgs84)

        data = _get_cached_raster(geom_3035, dataset)

        # Reproject raw elevation to WGS84 *before* computing hillshade
        arrays_wgs, mask_wgs, tf_wgs, bounds_wgs = _reproject_rasters_to_wgs84(
            {'dtm': data['dtm']},
            data['transform'], data['shape'], data['mask'],
        )
        dtm_wgs = arrays_wgs['dtm']
        # Fill NaN for hillshade computation
        dtm_wgs = np.nan_to_num(dtm_wgs, nan=float(np.nanmedian(dtm_wgs[mask_wgs])) if mask_wgs.any() else 0)

        rgba = _dtm_rgba(dtm_wgs, mask_wgs)
        return _send_rgba_overlay(rgba, bounds_wgs)
    except Exception as e:
        log.error("dtm overlay: %s", traceback.format_exc())
        return _error(str(e))


@app.route('/api/v1/lidar/overlay', methods=['POST'])
def lidar_overlay():
    """Return nDSM as a PNG overlay (viridis + hillshade, reprojected to WGS84)."""
    try:
        geom_wgs84 = _get_geometry()
        params = _get_params()
        dataset = params.get('dataset', '20240915')
        geom_3035, b3035, bwgs = _geometry_to_3035_bbox(geom_wgs84)

        data = _get_cached_raster(geom_3035, dataset)

        # Reproject raw elevation to WGS84 before rendering
        arrays_wgs, mask_wgs, tf_wgs, bounds_wgs = _reproject_rasters_to_wgs84(
            {'ndsm': data['ndsm'], 'dsm': data['dsm']},
            data['transform'], data['shape'], data['mask'],
        )
        ndsm_wgs = np.nan_to_num(arrays_wgs['ndsm'], nan=0)
        dsm_wgs = np.nan_to_num(arrays_wgs['dsm'], nan=0)

        rgba = _ndsm_rgba(ndsm_wgs, dsm_wgs, mask_wgs)
        return _send_rgba_overlay(rgba, bounds_wgs)
    except Exception as e:
        log.error("lidar overlay: %s", traceback.format_exc())
        return _error(str(e))


@app.route('/api/v1/ortho/overlay', methods=['POST'])
def ortho_overlay():
    """Return orthophoto as a PNG overlay (reprojected to WGS84)."""
    try:
        import ortho_io
        geom_wgs84 = _get_geometry()
        params = _get_params()
        dataset = params.get('dataset', '20240915')
        geom_3035, b3035, bwgs = _geometry_to_3035_bbox(geom_wgs84)

        ortho_year = params.get('ortho_year')
        if ortho_year:
            ortho_year = int(ortho_year)
        data = _get_cached_raster(geom_3035, dataset)

        # Use cached ortho if available and matches (same geometry, default year)
        raster_cache_key = f"{geom_3035.bounds}_{dataset}"
        if (not ortho_year and _raster_cache.get("ortho") is not None
                and _raster_cache.get("ortho_key") == raster_cache_key):
            log.info("ortho overlay: using cached ortho")
            rgb = _raster_cache["ortho"]
            nir = None  # nir not needed for RGB overlay
        else:
            rgb, nir = ortho_io.read_ortho_for_als(data, year=ortho_year)

        # Reproject RGB to WGS84
        rgb_wgs, mask_wgs, bounds_wgs = _reproject_rgb_to_wgs84(
            rgb, data['transform'], data['shape'],
        )

        h, w = rgb_wgs.shape[1], rgb_wgs.shape[2]
        rgba = np.zeros((h, w, 4), dtype=np.uint8)
        rgba[:, :, 0] = rgb_wgs[0]
        rgba[:, :, 1] = rgb_wgs[1]
        rgba[:, :, 2] = rgb_wgs[2]
        rgba[:, :, 3] = np.where(mask_wgs, 255, 0)

        return _send_rgba_overlay(rgba, bounds_wgs)
    except Exception as e:
        log.error("ortho overlay: %s", traceback.format_exc())
        return _error(str(e))


@app.route('/api/v1/cir/overlay', methods=['POST'])
def cir_overlay():
    """Return Color Infrared (CIR) false-color overlay.

    CIR maps NIR→Red, Red→Green, Green→Blue, highlighting vegetation
    health (bright red = vigorous vegetation, dark = bare/water).
    """
    try:
        import ortho_io
        geom_wgs84 = _get_geometry()
        params = _get_params()
        dataset = params.get('dataset', '20240915')
        geom_3035, b3035, bwgs = _geometry_to_3035_bbox(geom_wgs84)

        ortho_year = params.get('ortho_year')
        if ortho_year:
            ortho_year = int(ortho_year)
        data = _get_cached_raster(geom_3035, dataset)

        rgb, nir = ortho_io.read_ortho_for_als(data, year=ortho_year)
        if nir is None:
            return _error('NIR band not available for this area (no RGBI operate coverage)', 404)

        # CIR: NIR→R, Red→G, Green→B
        cir = np.stack([nir, rgb[0], rgb[1]], axis=0)  # (3,H,W) uint8

        cir_wgs, mask_wgs, bounds_wgs = _reproject_rgb_to_wgs84(
            cir, data['transform'], data['shape'],
        )

        h, w = cir_wgs.shape[1], cir_wgs.shape[2]
        rgba = np.zeros((h, w, 4), dtype=np.uint8)
        rgba[:, :, 0] = cir_wgs[0]
        rgba[:, :, 1] = cir_wgs[1]
        rgba[:, :, 2] = cir_wgs[2]
        rgba[:, :, 3] = np.where(mask_wgs, 255, 0)

        return _send_rgba_overlay(rgba, bounds_wgs)
    except Exception as e:
        log.error("cir overlay: %s", traceback.format_exc())
        return _error(str(e))


@app.route('/api/v1/hansen/overlay', methods=['POST'])
def hansen_overlay():
    """Return Hansen forest loss as a coloured PNG overlay.

    Green = current forest, magenta = loss (brighter = more recent),
    cyan = forest gain.
    """
    try:
        geom_wgs84 = _get_geometry()
        params = _get_params()
        dataset = params.get('dataset', '20240915')
        geom_3035, b3035, bwgs = _geometry_to_3035_bbox(geom_wgs84)

        data = raster_io.read_dtm_dsm(geom_3035, dataset)
        geom_wgs = _extract_single_geom(geom_wgs84)
        bbox_wgs = geom_wgs.bounds

        prior = hansen.get_forest_prior(
            bbox_wgs, data['transform'], data['shape'],
        )

        h, w = data['shape']
        rgba = np.zeros((h, w, 4), dtype=np.uint8)

        # Current forest: green
        forest = prior['current_forest']
        rgba[:, :, 0][forest] = 20
        rgba[:, :, 1][forest] = 120
        rgba[:, :, 2][forest] = 20
        rgba[:, :, 3][forest] = 140

        # Forest gain: cyan
        gain = prior['gain']
        rgba[:, :, 0][gain] = 0
        rgba[:, :, 1][gain] = 200
        rgba[:, :, 2][gain] = 200
        rgba[:, :, 3][gain] = 180

        # Loss: magenta, brightness by recency (year 1=2001 dark, 24=2024 bright)
        ly = prior['loss_year']
        loss = ly > 0
        brightness = np.clip(80 + (ly.astype(np.float32) / 24.0) * 175, 80, 255).astype(np.uint8)
        rgba[:, :, 0][loss] = brightness[loss]
        rgba[:, :, 1][loss] = 0
        rgba[:, :, 2][loss] = brightness[loss]
        rgba[:, :, 3][loss] = 200

        # Transparent where no data
        rgba[:, :, 3][~data['mask']] = 0

        from rasterio.warp import calculate_default_transform, reproject as rp, Resampling
        from rasterio.crs import CRS
        from rasterio.transform import array_bounds

        src_crs = CRS.from_epsg(3035)
        dst_crs = CRS.from_epsg(4326)
        dst_tf, dst_w, dst_h = calculate_default_transform(
            src_crs, dst_crs, w, h, *array_bounds(h, w, data['transform']),
        )
        rgba_wgs = np.zeros((4, dst_h, dst_w), dtype=np.uint8)
        for band in range(4):
            rp(
                source=rgba[:, :, band],
                destination=rgba_wgs[band],
                src_transform=data['transform'],
                src_crs=src_crs,
                dst_transform=dst_tf,
                dst_crs=dst_crs,
                resampling=Resampling.nearest,
            )
        rgba_out = np.transpose(rgba_wgs, (1, 2, 0))
        bounds = array_bounds(dst_h, dst_w, dst_tf)
        bounds_wgs = (bounds[1], bounds[0], bounds[3], bounds[2])
        return _send_rgba_overlay(rgba_out, bounds_wgs)
    except Exception as e:
        log.error("hansen overlay: %s", traceback.format_exc())
        return _error(str(e))


@app.route('/api/v1/lidar/geotiff', methods=['POST'])
def lidar_geotiff():
    """Download DTM/DSM/nDSM as a georeferenced GeoTIFF.

    Params: dataset, band=dtm|dsm|ndsm|all (default all → 3-band stack:
    band 1 = DTM, band 2 = DSM, band 3 = nDSM). Single-band requests return
    a 1-band file. NoData = -9999 (masked outside the AOI / BEV voids).
    """
    try:
        geom_wgs84 = _extract_single_geom(_get_geometry())
        params = _get_params()
        dataset = params.get('dataset', '20240915')
        band = str(params.get('band', request.args.get('band', 'all'))).lower()
        if band not in ('all', 'dtm', 'dsm', 'ndsm'):
            return _error(f"Unknown band {band!r}. Use dtm|dsm|ndsm|all.")
        geom_3035 = ti.geometry_to_3035(geom_wgs84)
        _validate_area(geom_3035)

        data = raster_io.read_dtm_dsm(geom_3035, dataset)
        ndsm = data['ndsm']
        dtm = data['dtm']
        dsm = data['dsm'] if 'dsm' in data else dtm + ndsm
        tf = data['transform']
        h, w = data['shape']
        mask = data['mask']
        NODATA = -9999.0

        def _prep(arr):
            a = arr.astype(np.float32)
            a = np.where(mask & np.isfinite(a), a, NODATA)
            return a

        layers = {'dtm': ('DTM', _prep(dtm)), 'dsm': ('DSM', _prep(dsm)),
                  'ndsm': ('nDSM', _prep(ndsm))}
        selected = ['dtm', 'dsm', 'ndsm'] if band == 'all' else [band]

        tmp = tempfile.NamedTemporaryFile(suffix='.tif', delete=False)
        with rasterio.open(tmp.name, 'w', driver='GTiff', width=w, height=h,
                           count=len(selected), dtype='float32', crs='EPSG:3035',
                           transform=tf, compress='deflate',
                           nodata=NODATA) as dst:
            for i, key in enumerate(selected, start=1):
                name, arr = layers[key]
                dst.write(arr, i)
                dst.set_band_description(i, name)

        fname = ('lidar_dtm_dsm_ndsm.tif' if band == 'all'
                 else f'lidar_{band}_{dataset}.tif')
        return send_file(tmp.name, mimetype='image/tiff', as_attachment=True,
                         download_name=fname)
    except Exception as e:
        log.error("lidar geotiff: %s", traceback.format_exc())
        return _error(str(e))


@app.route('/api/v1/ortho/geotiff', methods=['POST'])
def ortho_geotiff():
    """Download orthophoto as a georeferenced GeoTIFF (RGB + NIR if available).

    Params: dataset, ortho_year (RGBI operate year, e.g. 2024),
    resolution (m/px, default 1.0, min 0.2 = native DOP/RGBI GSD) or
    res=native|1m (v2.2 alias: native → 0.2 m).
    High-resolution requests are capped at 100 Mpx — shrink the AOI or
    raise `resolution` if you hit the cap.
    GeoTIFF tags carry ortho provenance (ORTHO_RES_M, ORTHO_EPOCH,
    ORTHO_OPERATE_ID) when an RGBI operate was read.
    """
    try:
        import ortho_io
        from rasterio.transform import from_origin as _from_origin
        geom_wgs84 = _extract_single_geom(_get_geometry())
        params = _get_params()
        dataset = params.get('dataset', '20240915')
        year = params.get('ortho_year')
        year = int(year) if year not in (None, '', 'null') else None
        resolution = max(0.2, float(params.get('resolution', 1.0)))
        res_alias = str(params.get('res', '')).lower()
        if res_alias == 'native':
            resolution = 0.2
        elif res_alias in ('1m', '1'):
            resolution = 1.0
        geom_3035 = ti.geometry_to_3035(geom_wgs84)
        _validate_area(geom_3035)

        min_e, min_n, max_e, max_n = geom_3035.bounds
        w = int(np.ceil((max_e - min_e) / resolution))
        h = int(np.ceil((max_n - min_n) / resolution))
        if h * w > 100_000_000:
            return _error(
                f"Requested raster is {h}x{w} px ({h*w/1e6:.0f} Mpx) at "
                f"{resolution} m — cap is 100 Mpx. Shrink the AOI or raise "
                f"'resolution'.")
        tf = _from_origin(min_e, max_n, resolution, resolution)
        als_like = {'transform': tf, 'shape': (h, w), 'crs': 'EPSG:3035'}
        rgb, nir = ortho_io.read_ortho_for_als(als_like, year=year)

        n_bands = 4 if nir is not None else 3
        tmp = tempfile.NamedTemporaryFile(suffix='.tif', delete=False)
        with rasterio.open(tmp.name, 'w', driver='GTiff', width=w, height=h,
                           count=n_bands, dtype='uint8', crs='EPSG:3035',
                           transform=tf, compress='deflate') as dst:
            dst.write(rgb[0], 1)
            dst.write(rgb[1], 2)
            dst.write(rgb[2], 3)
            dst.set_band_description(1, 'Red')
            dst.set_band_description(2, 'Green')
            dst.set_band_description(3, 'Blue')
            if nir is not None:
                dst.write(nir, 4)
                dst.set_band_description(4, 'NIR')
            # v2.2 provenance tags (FEEDBACK-3 §5.4)
            try:
                meta_prov = _tree_v2_ortho_meta(
                    {'transform': tf, 'shape': (h, w)}, year=year)
                tags = {'ORTHO_RES_M': str(resolution)}
                if meta_prov.get('ortho_epoch'):
                    tags['ORTHO_EPOCH'] = str(meta_prov['ortho_epoch'])
                if meta_prov.get('ortho_operate_id'):
                    tags['ORTHO_OPERATE_ID'] = str(meta_prov['ortho_operate_id'])
                dst.update_tags(**tags)
            except Exception:
                pass

        return send_file(tmp.name, mimetype='image/tiff', as_attachment=True,
                         download_name='orthophoto_rgbi.tif')
    except Exception as e:
        log.error("ortho geotiff: %s", traceback.format_exc())
        return _error(str(e))


# === SECTION: RF classifier training endpoints ===



@app.route('/api/v1/classifier/status', methods=['GET'])
def classifier_status():
    """Check if a trained RF model exists."""
    try:
        import learned_classifier as lc
        clf = lc.get_classifier()
        # Report which model source is active
        if lc.BEST_MODEL_PATH.exists() and lc.BEST_META_PATH.exists():
            model_source = "best_model"
        elif lc.MODEL_PATH.exists():
            model_source = "live"
        else:
            model_source = "none"
        return jsonify({
            "trained": clf.is_trained,
            "trained_at": clf.trained_at,
            "n_kgs": clf.n_kgs,
            "n_train": clf.n_train,
            "oob_score": clf.oob_score,
            "n_classes": len(clf.classes),
            "classes": clf.classes,
            "model_source": model_source,
            "top_features": dict(sorted(
                clf.feature_importances.items(),
                key=lambda x: -x[1]
            )[:15]) if clf.feature_importances else {},
        })
    except Exception as e:
        return _error(str(e))


# === SECTION: /api/v1/docs + share endpoints ===

@app.route('/api/v1/ping', methods=['GET'])
def ping():
    """Cheap liveness probe — NEVER blocks on disk/network.

    Used by the local watchdog (`systemd/srv_watchdog.sh`) and the director to
    distinguish 'gunicorn is alive' from 'gunicorn is wedged'.  Must stay
    fast (no FS I/O, no subprocess, no requests).
    """
    import time as _t
    return jsonify({'pong': True, 'ts': _t.time()})


def _ortho_datasets_info():
    """Authoritative ortho epoch listing for /api/v1/info.

    RGBI operates (0.2 m RGB+NIR) cover different regions per flight year;
    per-AOI availability comes from /api/v1/layers?bbox=. The DOP 50 km RGB
    tiles (20220128) are the Austria-wide fallback (no NIR).
    """
    import ortho_io
    years = {}
    for opid, info_ in ortho_io.RGBI_OPERATES.items():
        years.setdefault(int(opid[:4]), 0)
        years[int(opid[:4])] += 1
    return {
        "rgbi_operates": {str(y): f"{n} operate(s), 0.2m RGB+NIR, partial coverage"
                          for y, n in sorted(years.items())},
        "dop_rgb_tiles": {k: "0.2m RGB, Austria-wide, no NIR"
                          for k in sorted(ortho_io.ORTHO_DATASETS)},
    }


@app.route('/api/v1/info', methods=['GET'])
def info():
    return jsonify({
        "name": "Austrian LIDAR & Orthophoto Analysis API",
        "version": "3.0.0",
        "description": "Landscape transformation analysis: LIDAR DTM/DSM time series + Sentinel-2",
        "classifier": "landscape_v2 — 10 types focused on human transformation of terrain",
        "source": "data.bev.gv.at",
        "resolution_lidar": "1m",
        "resolution_ortho": "0.2m (1m for analysis, 0.5m for GLCM texture)",
        "crs": "EPSG:3035",
        "datasets_als": {k: {"dtm": True, "dsm": True} for k in sorted(ti.DATASETS.keys())},
        "datasets_ortho": _ortho_datasets_info(),
        "datasets_ortho_note": ("Per-AOI availability: GET /api/v1/layers?bbox= "
                                 "is the authoritative oracle (RGBI operates "
                                 "only cover parts of Austria per year)."),
        "tiles": len(ti.TILE_COORDS),
        "git_commit": getattr(__import__('peer_director'), '_LOCAL_GIT_COMMIT', ''),
        # Runtime deps beyond the core (lightgbm / h3 — see requirements.txt):
        # lets the operator confirm a peer can build segv2 / v2.4 NE cells
        # without shell access.
        "deps": {m: __import__('importlib.util').util.find_spec(m) is not None
                 for m in ('lightgbm', 'h3')},
        "landscape_types": seg.OBJECT_TYPES,
        "data_sources": {
            "bev_als_dtm_dsm": "1m resolution, 3 dates (2022/2023/2024)",
            "bev_dop_rgbi": "0.2m orthophoto, 47 RGBI operates",
            "copernicus_sentinel2": "10m NDVI growing-season composite (via openEO)",
            "copernicus_worldcover": "10m ESA land cover classification",
            "copernicus_sentinel1_sar": "SAR backscatter (VV+VH)",
        },
        "change_event_types": tca.EVENT_TYPES,
        # Licence + attribution obligations for every source we redistribute
        # (BEV CC BY 4.0, Copernicus, ESA WorldCover, Hansen, OSM ODbL).
        "license": __import__('attributions').OUTPUT_LICENSE,
        "license_url": __import__('attributions').OUTPUT_LICENSE_URL,
        "attribution": __import__('attributions').attribution_dict(),
        "attribution_short": __import__('attributions').attribution_short(),
        "endpoints": {
            "POST /api/v1/elevation": "Enrich features with DSM/DTM elevation",
            "POST /api/v1/terrain": "Terrain characterisation (slope, ruggedness, etc.)",
            "POST /api/v1/segment": "Watershed segmentation: 25 object types + 11 group types (Felzenszwalb+RAG)",
            "POST /api/v1/changes": "Temporal change detection (earthworks, trees, buildings, roads)",
            "POST /api/v1/changes/trees": "Per-tree growth / felling analysis (async + crown polygons)",
            "POST /api/v1/trees": "Single-date per-tree inventory (crowns, leaf type, stems/ha, h_dom)",
            "POST /api/v2/trees": "Apex-based forestry inventory (stable tree IDs, explicit denominators)",
            "POST /api/v2/changes/trees": "Apex-matched tree changes + raster veto + felling patches",
            "POST /api/v2/trees/by-polygons": "Per-stand batch inventory (union raster, apex containment)",
            "POST /api/v3/trees": "Product-backed inventory from 2.1 tree_apices + grid25 (no live detection where covered)",
            "POST /api/v3/trees/by-polygons": "Per-stand product-backed inventory",
            "POST /api/v3/changes/trees": "Product apices (epoch a) vs live nDSM (epoch b)",
            "POST /api/v1/changes/summary": "Multi-epoch change summary (2022→2023→2024)",
            "GET /api/v1/info": "This endpoint",
            "GET /api/v1/attribution": "Licence + attribution text for all data sources (CC BY 4.0 / ODbL)",
            "GET /api/v1/docs/llm.txt": "Machine-readable API reference",
        },
        "max_area_sqkm": MAX_AREA_SQM / 1e6,
        "proxy_pool": __import__('bev_proxy').status(),
        # Capability flags. The director uses these to decide whether to
        # send features the peer supports (graceful upgrade path).
        "capabilities": [
            'cred_subset_env',     # honors COPERNICUS_CRED_INDICES
            'lat_strip_filter',    # honors KG_LAT_STRIP_FILTER
            'cell_filter',         # honors KG_CELL_FILTER (1° lat × 2° lon)
            'cred_api_v1',         # /api/v1/credentials available
            'parallel_frontiers',  # safe to run alongside other frontiers
        ],
        "capability_version": 1,
    })


# === SECTION: /api/v1/attribution endpoint ===

@app.route('/api/v1/model/v2', methods=['GET'])
def model_v2_info():
    """segv2 model card: meta.json (classes, CV metrics, feature list,
    trained_at) + local availability + primary-side rollout counters
    (``v2_ingest.status()``). Cheap; meta is a 3 KB file."""
    out = {'model_version': 'v2'}
    try:
        from segv2 import model_v2 as _mv2
        mp, metap = _mv2._resolve(_mv2.DEFAULT_MODEL)
        out.update({
            'model': _mv2.DEFAULT_MODEL, 'path': str(mp),
            'present': mp.exists() and metap.exists(),
            'available': _mv2.available(),
            'zenodo': _mv2.MODEL_ZENODO.get(str(_mv2.DEFAULT_MODEL)),
            'size': mp.stat().st_size if mp.exists() else None,
        })
        if metap.exists():
            out['meta'] = json.loads(metap.read_text())
    except Exception as e:
        out['error'] = str(e)
    try:
        import lightgbm as _lgb
        out['lightgbm'] = _lgb.__version__
    except Exception:
        out['lightgbm'] = None
    if request.args.get('rollout') in ('1', 'true'):
        try:
            import v2_ingest as _v2i
            out['rollout'] = _v2i.status()
        except Exception as e:
            out['rollout'] = {'error': str(e)}
    return jsonify(out)


@app.route('/api/v1/attribution', methods=['GET'])
def attribution_endpoint():
    """Licence + attribution for every upstream data source.

    ``?format=text`` returns the plain-text block suitable for a README /
    map footer; default is structured JSON.  Wording is the single source
    of truth in ``attributions.py`` (mirrored into Zenodo deposit metadata,
    GPKG ``gpkg_metadata`` and KG JSON summaries).
    """
    import attributions as _attr
    if request.args.get('format') == 'text':
        return Response(_attr.attribution_text(), mimetype='text/plain; charset=utf-8')
    d = _attr.attribution_dict()
    d['short'] = _attr.attribution_short()
    d['text'] = _attr.attribution_text()
    return jsonify(d)


# === SECTION: /api/v1/layers endpoint (layer availability check) ===

@app.route('/api/v1/layers', methods=['GET'])
def layers_availability():
    """Return which data layers are available for a given bounding box.

    Query params:
      bbox=lon_min,lat_min,lon_max,lat_max   (WGS84)
    """
    try:
        import ortho_io
        bbox_str = request.args.get('bbox', '')
        if not bbox_str:
            return _error('bbox parameter required (lon_min,lat_min,lon_max,lat_max)')
        parts = [float(x.strip()) for x in bbox_str.split(',')]
        if len(parts) != 4:
            return _error('bbox must have 4 values: lon_min,lat_min,lon_max,lat_max')
        lon_min, lat_min, lon_max, lat_max = parts

        # Tile coverage check
        from shapely.geometry import box as shp_box
        bbox_wgs = shp_box(lon_min, lat_min, lon_max, lat_max)
        geom_3035 = ti.geometry_to_3035(bbox_wgs)
        b = geom_3035.bounds
        tiles = ti.find_tiles_for_bbox(b[0], b[1], b[2], b[3])
        has_tiles = len(tiles) > 0

        # RGBI operates per year (needed for CIR; ortho falls back to DOP)
        rgbi_by_year = {}
        for year in (2024, 2023):
            try:
                operates = ortho_io.find_rgbi_operates(
                    lat_min, lon_min, lat_max, lon_max, year=year,
                )
                rgbi_by_year[str(year)] = len(operates) > 0
            except Exception:
                rgbi_by_year[str(year)] = False
        # The "~2020" slot covers the 20221027 series (years 2018-2021)
        try:
            old_ops = ortho_io.find_rgbi_operates(
                lat_min, lon_min, lat_max, lon_max,
            )
            # Filter to operates from the 20221027 series
            rgbi_by_year["2020"] = any(
                ortho_io.RGBI_OPERATES[o]["series"] == "20221027"
                for o in old_ops
            )
        except Exception:
            rgbi_by_year["2020"] = False

        # Ortho: RGBI operates preferred, but DOP (2022) is the fallback
        # So ortho is available if tiles exist (DOP covers all Austria)
        # We mark the year that has RGBI as "best" but the ~2020 slot
        # also covers the DOP 2022 fallback.
        ortho_result = {
            "2024": rgbi_by_year.get("2024", False) or has_tiles,
            "2023": rgbi_by_year.get("2023", False),
            "2020": has_tiles,  # DOP ~2022 always available where tiles exist
        }

        # CIR requires NIR from RGBI operates — no DOP fallback
        cir_result = {
            "2024": rgbi_by_year.get("2024", False),
            "2023": rgbi_by_year.get("2023", False),
            "2020": rgbi_by_year.get("2020", False),
        }

        dtm_result = {y: has_tiles for y in ('2024', '2023', '2022')}
        dsm_result = {y: has_tiles for y in ('2024', '2023', '2022')}
        hansen_available = has_tiles

        resp = {
            "ortho": ortho_result,
            "cir": cir_result,
            "dtm": dtm_result,
            "dsm": dsm_result,
            "hansen": hansen_available,
        }
        if _is_processor_running():
            # Check if tile cache covers this bbox — if so, Copernicus is
            # still available from cache even while processor runs.
            try:
                from tile_cache import CopernicusTileCache
                _cop_cache = CopernicusTileCache()
                _cop_bbox = {"west": lon_min, "south": lat_min,
                             "east": lon_max, "north": lat_max}
                if not _cop_cache.has_cached(_cop_bbox, ndvi=True, landcover=True,
                                            sar=True, harmonics=True):
                    resp["copernicus_disabled"] = True
            except Exception:
                resp["copernicus_disabled"] = True
        return jsonify(resp)
    except ValueError as e:
        return _error(str(e))
    except Exception as e:
        log.error("layers endpoint: %s", traceback.format_exc())
        return _error(f"Internal error: {e}", 500)


# === SECTION: /api/v1/onestop endpoint (single-URL segment + download) ===

@app.route('/api/v1/onestop', methods=['GET'])
def onestop():
    """One-stop URL: trigger segmentation and get result/download from a single GET.

    Designed for users on limited connections who want a bookmarkable URL that
    runs analysis and produces a downloadable result.

    Query params (all via URL):
      bbox=lon_min,lat_min,lon_max,lat_max   Bounding box (required)
      name=MySave                            Save name / share ID (slug, 1-80 chars, [A-Za-z0-9_-])
      min_object_size=10                     Min segment area in m² (default: 10)
      include_ortho=true                     Include orthophoto (default: true)
      include_temporal=false                 Include temporal analysis
      include_copernicus=false               Include Sentinel-2/SAR
      include_hansen=false                   Include Hansen forest change
      include_infra=true                     Include infrastructure spatial match
      types=tree,road                        Object type filter
      height_min=X                           Height filter: >= X metres
      height_max=X                           Height filter: <= X metres
      height_op=gt|lt|between                Height filter operator
      format=json|gpkg|kml                   Output format (default: json)
      layers=segments                        GPKG layers (default: segments)
      include_segments_vector=true            GPKG vector polygons (default: true)
      segment_geometry=point|polygon         Feature geometry in KML/GPKG (default: point for KML, polygon for GPKG)
      segment_geometry_style=type|height      Colour scheme: by object type or height ramp (default: type)
      group_by=type|height_class             KML folder grouping

    Returns:
      - If no task running: starts analysis, returns 202 JSON with task_id + poll URL
      - Poll with same URL + task_id=X or via /api/v1/segment/progress?task_id=X
      - When done: returns the file (gpkg/kml) or JSON, plus auto_share_id
      - Add &task_id=X to check/download a previously started task

    The result is auto-saved as a share for later access.
    Processing is queued (max 2 concurrent, 4 in queue) to prevent overload.

    Timing estimates (< 1 km², ortho=true):
      ~30-60s with ortho only, ~60-90s with ortho+temporal,
      ~90-120s with all sources. GPKG/KML adds ~5-10s.
    """
    try:
        bbox_str = request.args.get('bbox', '')
        task_id = request.args.get('task_id', '')
        fmt = request.args.get('format', 'json').lower().strip()

        # If task_id provided, check its status
        if task_id:
            return _onestop_check(task_id, fmt, dict(request.args))

        # Parse bbox
        if not bbox_str:
            return _error('bbox parameter required (lon_min,lat_min,lon_max,lat_max)', 400)
        parts = [x.strip() for x in bbox_str.split(',')]
        if len(parts) != 4:
            return _error('bbox must have 4 values: lon_min,lat_min,lon_max,lat_max', 400)
        try:
            lon_min, lat_min, lon_max, lat_max = [float(x) for x in parts]
        except ValueError:
            return _error('bbox values must be numbers', 400)

        # Build polygon from bbox
        from shapely.geometry import box as shapely_box
        geom = shapely_box(lon_min, lat_min, lon_max, lat_max)
        features = [{'geometry': geom}]
        geo_parse.validate_austria_bounds(geom)
        geom_3035 = ti.geometry_to_3035(geom)
        _validate_area(geom_3035)

        # Build params
        params = {}
        for key in ('dataset', 'min_object_size', 'include_ortho', 'include_temporal',
                    'include_copernicus', 'include_hansen', 'include_infra',
                    'types', 'groups', 'felz_scale', 'rag_threshold',
                    'height_min', 'height_max', 'height_op',
                    'top_n_classes', 'top_n_objects', 'min_height_m'):
            val = request.args.get(key)
            if val is not None:
                params[key] = val
        # Sensible defaults for one-stop
        params.setdefault('min_object_size', '10')
        params.setdefault('include_ortho', 'true')

        geometry_text = json.dumps(mapping(geom))

        # Queue check
        with _TASK_QUEUE_LOCK:
            if _TASK_QUEUE_SIZE >= MAX_QUEUE_SIZE:
                return jsonify({
                    'error': 'Server busy — too many tasks queued. Try again in a few minutes.',
                    'queue_size': _TASK_QUEUE_SIZE,
                    'retry_after_seconds': 120,
                }), 503

        # Start async task
        task_id = str(uuid.uuid4())
        _progress_start(task_id)
        _cleanup_old_results()

        # Store onestop params so we can produce the right format on completion
        onestop_meta = {
            'format': fmt,
            'params': {k: request.args.get(k) for k in request.args if k != 'task_id'},
        }
        (_PROGRESS_DIR / f"{task_id}.onestop.json").write_text(
            json.dumps(onestop_meta))

        thread = threading.Thread(
            target=_segment_worker,
            args=(task_id, features, params, geometry_text),
            daemon=True,
        )
        thread.start()

        est_seconds = _estimate_time(geom_3035, params)

        # Browser: return auto-polling HTML page
        if _wants_html():
            return _onestop_poll_page(task_id, fmt, step='queued',
                                     detail='Starting analysis…', est=est_seconds)

        host = request.headers.get('X-Forwarded-Host', request.host)
        proto = request.headers.get('X-Forwarded-Proto', request.scheme)
        base = f"{proto}://{host}"
        poll_url = f"{base}/api/v1/onestop?task_id={task_id}&format={fmt}"
        progress_url = f"{base}/api/v1/segment/progress?task_id={task_id}"

        return jsonify({
            'task_id': task_id,
            'status': 'running',
            'queue_size': _TASK_QUEUE_SIZE,
            'poll_url': poll_url,
            'progress_url': progress_url,
            'estimated_seconds': est_seconds,
            'message': 'Analysis started. Poll poll_url until status=done, then the final response will contain the download.',
        }), 202

    except ValueError as e:
        return _error(str(e))
    except Exception as e:
        log.error("onestop: %s", traceback.format_exc())
        return _error(f"Internal error: {e}", 500)


def _estimate_time(geom_3035, params: dict) -> int:
    """Rough estimate of processing time in seconds for a given area + options."""
    area_sqm = geom_3035.area
    area_ha = area_sqm / 10000
    base = 20 + area_ha * 0.5  # ~20s base + 0.5s per hectare
    if str(params.get('include_ortho', 'true')).lower() in ('true', '1', 'yes'):
        base += 10 + area_ha * 0.3
    if str(params.get('include_temporal', 'false')).lower() in ('true', '1', 'yes'):
        base += 15 + area_ha * 0.4
    if str(params.get('include_copernicus', 'false')).lower() in ('true', '1', 'yes'):
        base += 20
    if str(params.get('include_hansen', 'false')).lower() in ('true', '1', 'yes'):
        base += 10
    return int(base)


def _wants_html():
    """Return True if the client prefers HTML (i.e. a browser)."""
    accept = request.headers.get('Accept', '')
    # Browsers send text/html first; curl/programmatic clients send */* or application/json
    return 'text/html' in accept and 'application/json' not in accept


def _onestop_poll_page(task_id: str, fmt: str, step: str = '', detail: str = '',
                       elapsed: int = 0, est: int = 0):
    """Return an HTML page that auto-polls onestop and redirects to the download."""
    host = request.headers.get('X-Forwarded-Host', request.host)
    proto = request.headers.get('X-Forwarded-Proto', request.scheme)
    base = f"{proto}://{host}"
    progress_url = f"{base}/api/v1/segment/progress?task_id={task_id}"
    download_url = f"{base}/api/v1/onestop?task_id={task_id}&format={fmt}"
    pct = min(95, int(elapsed / max(est, 1) * 100)) if est else 0
    html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Processing…</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
         display: flex; justify-content: center; align-items: center; min-height: 100vh;
         margin: 0; background: #f5f7fa; color: #333; }}
  .card {{ background: #fff; border-radius: 12px; padding: 40px 48px; text-align: center;
           box-shadow: 0 2px 12px rgba(0,0,0,.08); max-width: 480px; width: 90%; }}
  h2 {{ margin: 0 0 8px; font-size: 20px; }}
  .sub {{ color: #888; font-size: 14px; margin-bottom: 24px; }}
  .bar-bg {{ background: #e9ecef; border-radius: 8px; height: 8px; overflow: hidden; margin: 16px 0; }}
  .bar {{ background: linear-gradient(90deg, #4361ee, #3a86ff); height: 100%; border-radius: 8px;
          transition: width .5s ease; }}
  .status {{ font-size: 14px; color: #555; min-height: 20px; }}
  .elapsed {{ font-size: 12px; color: #aaa; margin-top: 8px; }}
  .err {{ color: #dc3545; font-weight: 600; }}
</style>
</head><body><div class="card">
  <h2>⚙️ Processing</h2>
  <p class="sub">Your analysis is running. This page will auto-download when ready.</p>
  <div class="bar-bg"><div class="bar" id="bar" style="width:{pct}%"></div></div>
  <div class="status" id="status">{_html_esc(step)}: {_html_esc(detail)}</div>
  <div class="elapsed" id="elapsed">{elapsed}s elapsed{f' / ~{est}s est.' if est else ''}</div>
</div>
<script>
const progressUrl = "{progress_url}";
const downloadUrl = "{download_url}";
const est = {est};
let t0 = Date.now() - {elapsed * 1000};

async function poll() {{
  try {{
    const r = await fetch(progressUrl);
    const d = await r.json();
    const el = Math.round((Date.now() - t0) / 1000);
    document.getElementById('elapsed').textContent = el + 's elapsed' + (est ? ' / ~' + est + 's est.' : '');
    if (d.error) {{
      document.getElementById('status').innerHTML = '<span class="err">❌ ' + d.error + '</span>';
      document.getElementById('bar').style.background = '#dc3545';
      return;
    }}
    if (d.done) {{
      document.getElementById('bar').style.width = '100%';
      document.getElementById('status').textContent = 'Downloading…';
      window.location.href = downloadUrl;
      setTimeout(function() {{
        document.querySelector('h2').textContent = '✅ Done';
        document.getElementById('status').textContent = 'Download started. You can close this page.';
        document.querySelector('.sub').textContent = el + 's total processing time.';
      }}, 2000);
      return;
    }}
    const pct = Math.min(95, est ? Math.round(el / est * 100) : 50);
    document.getElementById('bar').style.width = pct + '%';
    document.getElementById('status').textContent = (d.step || '') + (d.detail ? ': ' + d.detail : '');
  }} catch(e) {{ /* retry */ }}
  setTimeout(poll, 3000);
}}
setTimeout(poll, 2000);
</script></body></html>"""
    return html, 200, {'Content-Type': 'text/html; charset=utf-8'}


def _html_esc(s):
    return str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;')


def _onestop_check(task_id: str, fmt: str, url_params: dict):
    """Check status of a one-stop task. Return result when done."""
    if not task_id or not re.match(r'^[a-f0-9\-]+$', task_id):
        return _error('Invalid task_id', 400)

    p = _PROGRESS_DIR / f"{task_id}.json"
    if not p.exists():
        return _error('Task not found', 404)

    progress = json.loads(p.read_text())
    t0 = progress.get('t0', 0)
    elapsed = round(time.time() - t0) if t0 else 0

    if progress.get('step') == 'error':
        return jsonify({
            'task_id': task_id,
            'status': 'error',
            'error': progress.get('detail', 'Unknown error'),
            'elapsed_seconds': elapsed,
        }), 500

    host = request.headers.get('X-Forwarded-Host', request.host)
    proto = request.headers.get('X-Forwarded-Proto', request.scheme)
    base = f"{proto}://{host}"

    if progress.get('step') != 'done':
        if _wants_html():
            return _onestop_poll_page(task_id, fmt,
                                     step=progress.get('step', ''),
                                     detail=progress.get('detail', ''),
                                     elapsed=elapsed)
        return jsonify({
            'task_id': task_id,
            'status': 'running',
            'step': progress.get('step', ''),
            'detail': progress.get('detail', ''),
            'elapsed_seconds': elapsed,
            'poll_url': f"{base}/api/v1/onestop?task_id={task_id}&format={fmt}",
        }), 202

    # Done! Return result in requested format
    auto_share_id = progress.get('auto_share_id')
    result = _get_result(task_id)
    if not result:
        if auto_share_id:
            # Load from auto-save share
            share_path = _share_path(auto_share_id)
            if share_path.exists():
                share_data = json.loads(gzip.decompress(share_path.read_bytes()))
                result = share_data.get('result')
        if not result:
            return _error('Result expired. Re-run the analysis.', 410)

    share_url = f"{base}/?share={auto_share_id}" if auto_share_id else None

    if fmt == 'json':
        result['_onestop'] = {
            'task_id': task_id,
            'elapsed_seconds': elapsed,
            'auto_share_id': auto_share_id,
            'share_url': share_url,
        }
        return jsonify(result)

    # For gpkg/kml, we need to build the export from the result
    obj_features = result.get('features', [])

    # Apply type filter
    type_filter_str = url_params.get('types')
    if type_filter_str:
        type_set = set(t.strip() for t in type_filter_str.split(','))
        obj_features = [f for f in obj_features
                       if f.get('properties', {}).get('type') in type_set]

    # Apply height filter
    obj_features = _apply_height_filter_features(obj_features, url_params)

    if fmt == 'kml':
        group_by = url_params.get('group_by', 'type')
        seg_geom = url_params.get('segment_geometry', 'point').lower().strip()

        kml_features = obj_features
        if seg_geom == 'polygon':
            # Vectorise segment raster into polygon features
            try:
                onestop_meta_path = _PROGRESS_DIR / f"{task_id}.onestop.json"
                meta_params = {}
                if onestop_meta_path.exists():
                    meta_params = json.loads(onestop_meta_path.read_text()).get('params', {})
                bbox_str = meta_params.get('bbox', url_params.get('bbox', ''))
                parts = [float(x.strip()) for x in bbox_str.split(',')]
                lon_min, lat_min, lon_max, lat_max = parts
                from shapely.geometry import box as shapely_box
                geom_wgs = shapely_box(lon_min, lat_min, lon_max, lat_max)
                dataset = meta_params.get('dataset', ti.DEFAULT_DATASET)
                type_filter = set(t.strip() for t in url_params['types'].split(',')) if url_params.get('types') else None
                poly_features = _vectorise_segments_to_geojson(
                    geom_wgs, dataset, type_filter=type_filter,
                    height_params=url_params)
                if poly_features:
                    kml_features = poly_features
                else:
                    log.warning('onestop kml polygon: vectorisation returned 0 features, falling back to points')
            except Exception as e:
                log.warning('onestop kml polygon fallback to points: %s', e)

        style_mode = url_params.get('segment_geometry_style', 'type').lower().strip()
        kml = _build_kml(kml_features, group_by, style_mode=style_mode)
        tmp = tempfile.NamedTemporaryFile(suffix='.kml', delete=False, mode='w', encoding='utf-8')
        tmp.write(kml)
        tmp.close()
        resp = send_file(tmp.name, mimetype='application/vnd.google-earth.kml+xml',
                        as_attachment=True, download_name='onestop_export.kml')
        resp.headers['X-Auto-Share-Id'] = auto_share_id or ''
        resp.headers['X-Elapsed-Seconds'] = str(elapsed)
        return resp

    if fmt == 'gpkg':
        # Re-run GPKG export using the segment result's geometry
        try:
            onestop_meta_path = _PROGRESS_DIR / f"{task_id}.onestop.json"
            meta_params = {}
            if onestop_meta_path.exists():
                meta_params = json.loads(onestop_meta_path.read_text()).get('params', {})

            bbox_str = meta_params.get('bbox', url_params.get('bbox', ''))
            parts = [float(x.strip()) for x in bbox_str.split(',')]
            lon_min, lat_min, lon_max, lat_max = parts
            from shapely.geometry import box as shapely_box
            geom = shapely_box(lon_min, lat_min, lon_max, lat_max)
            features = [{'geometry': geom}]

            # Merge: meta_params as defaults, url_params as overrides
            def _mp(key, default=''):
                return url_params.get(key) or meta_params.get(key, default)

            # Map segment_geometry / segment_geometry_style to GPKG params
            seg_geom = _mp('segment_geometry', 'polygon').lower().strip()
            seg_style = _mp('segment_geometry_style', '') or _mp('color_mode', 'type')

            gpkg_params = {
                'include_segments': 'true',
                'include_segments_vector': _mp('include_segments_vector',
                    'false' if seg_geom == 'point' else 'true'),
                'include_dtm': _mp('include_dtm', 'false'),
                'types': _mp('types'),
                'height_min': _mp('height_min'),
                'height_max': _mp('height_max'),
                'height_op': _mp('height_op'),
                'color_mode': seg_style if seg_style in ('type', 'height') else 'type',
            }
            # Override layers param
            layers_str = _mp('layers', 'segments')
            if layers_str and layers_str != 'segments':
                layer_set = set(l.strip() for l in layers_str.split(',') if l.strip())
                _resolve_layer_set(layer_set, gpkg_params)
            else:
                gpkg_params['include_segments'] = 'true'
                if seg_geom != 'point':
                    gpkg_params['include_segments_vector'] = 'true'

            tmp_path, table_count, gpkg_elapsed = _gpkg_core(features, gpkg_params)
            if table_count == 0:
                return _error('No layers produced')

            resp = send_file(tmp_path, mimetype='application/geopackage+sqlite3',
                            as_attachment=True, download_name='onestop_export.gpkg')
            resp.headers['X-Auto-Share-Id'] = auto_share_id or ''
            resp.headers['X-Elapsed-Seconds'] = str(elapsed)
            return resp
        except Exception as e:
            log.error("onestop gpkg: %s", traceback.format_exc())
            return _error(f"GPKG export failed: {e}", 500)

    return _error(f"Unknown format: {fmt}. Use json, gpkg, or kml.", 400)


def _enrich_top_features_with_flags(result: dict, feature_type: str,
                                    exclude_flagged: bool = False,
                                    min_severity: str = None):
    """Attach flags + community overrides to top_features rows. Layered
    on top of frozen JSONs — no rewrite of the source data."""
    items = result.get('results') or []
    if not items: return
    # Recreate the canonical obj_ref to look up flags/overrides
    refs = []
    for i, it in enumerate(items):
        kg = it.get('kg_code')
        if not kg: refs.append(None); continue
        if feature_type == 'trees':
            ref = f'{kg}:top_tree:{i}'  # only valid if items list mirrors top_10_trees order
        elif feature_type == 'objects':
            ref = f'{kg}:top_obj:{i}'
        elif feature_type == 'new_buildings':
            ref = f'{kg}:new_building:{i}'
        elif feature_type == 'infrastructure':
            ref = None  # infra needs (otype, idx); fall through to coord-resolve below
        else:
            ref = None
        refs.append(ref)
    # For items that don't have an obvious ref (cross-KG sort), resolve by coord.
    coord_keys = []
    for i, it in enumerate(items):
        if refs[i]: continue
        coord = it.get('coordinate') or {}
        lon = coord.get('lon') or it.get('centroid_lon')
        lat = coord.get('lat') or it.get('centroid_lat')
        if lon is None or lat is None: continue
        try:
            r = feedback_db.resolve_point(lon, lat,
                hint={'predicted_type': it.get('type') or it.get('rf_type'),
                      'height_max_m': it.get('height_m') or it.get('height_max_m') or it.get('max_height_m'),
                      'area_sqm': it.get('area_sqm')},
                kg_code=it.get('kg_code'), radius_m=10)
            if r.get('obj_ref'): refs[i] = r['obj_ref']
        except Exception: pass
    # Bulk fetch flags + overrides
    valid_refs = [r for r in refs if r]
    overrides = feedback_db.effective_overrides(valid_refs) if valid_refs else {}
    flags_by_ref = {}
    if valid_refs:
        feedback_db.ensure_schema()
        import sqlite3 as _s
        c = _s.connect(feedback_db.DB_PATH); c.row_factory = _s.Row
        qm = ','.join(['?'] * len(valid_refs))
        for row in c.execute(f'SELECT obj_ref, flag_code, severity, message FROM flags WHERE obj_ref IN ({qm})',
                              valid_refs):
            flags_by_ref.setdefault(row['obj_ref'], []).append({
                'flag_code': row['flag_code'], 'severity': row['severity'],
                'message': row['message']})
        c.close()
    # Attach + filter
    sev_rank = {'low': 0, 'medium': 1, 'high': 2, 'critical': 3}
    min_rank = sev_rank.get((min_severity or '').lower(), 0)
    out = []
    for it, ref in zip(items, refs):
        if ref:
            it['obj_ref'] = ref
            fl = flags_by_ref.get(ref) or []
            if fl: it['flags'] = fl
            ov = overrides.get(ref)
            if ov and (ov.get('effective_type') or ov.get('community_verified')):
                if ov.get('effective_type'):
                    it['predicted_type'] = it.get('type')
                    it['type'] = ov['effective_type']
                    it['effective_type'] = ov['effective_type']
                it['community_verified'] = bool(ov.get('community_verified'))
                it['n_confirms'] = ov.get('n_confirms')
                it['n_rejects'] = ov.get('n_rejects')
                it['n_corrections'] = ov.get('n_corrections')
        if exclude_flagged:
            cur_max = max((sev_rank.get(f['severity'], 0) for f in it.get('flags', [])), default=-1)
            threshold = sev_rank.get((min_severity or 'medium').lower(), 1)
            if cur_max >= threshold:
                continue
        out.append(it)
    if exclude_flagged:
        result['results'] = out
        result['filtered_count'] = len(out)


# === SECTION: Quality flags + feedback ============================

def _bbox_arg(s):
    if not s: return None
    try:
        parts = [float(x) for x in s.split(',')]
        return parts if len(parts) == 4 else None
    except Exception: return None


@app.route('/api/v1/flags', methods=['GET'])
def api_flags_list():
    """List quality flags. Filterable + paginated.

    Params: kg, severity (low|medium|high|critical), code, type, kind,
            bbox=w,s,e,n, min_value, order=severity|value|recent,
            limit (default 200, max 1000), offset.
    """
    a = request.args
    try:
        # Split-KG handling: when caller asks for a parent KG (e.g. '63304')
        # but only block JSONs exist on disk ('63304-south.json'), compute
        # flags on-the-fly from the merged JSON. Persisted block flags use
        # block-keyed obj_refs ('63304-south:top_obj:5') AND block-relative
        # indices, neither of which match what the dashboard renders from
        # the merged record. Re-scanning the merged dict produces parent-
        # keyed obj_refs with indices aligned to the merged top_10 / top_by_type.
        kg_arg = a.get('kg')
        if kg_arg:
            jdir = Path('data/austria_processor/json')
            plain = jdir / f'{kg_arg}.json'
            blocks = sorted(jdir.glob(f'{kg_arg}-*.json'))
            if (not plain.exists()) and blocks:
                try:
                    idx = si.get_index()
                    merged = idx.merged_kg_json(kg_arg)
                except Exception:
                    merged = None
                if merged is not None:
                    res = quality_flags.scan_kg_data(merged, kg_arg)
                    flags = res['flags']
                    # Apply same filters list_flags supports
                    sev = a.get('severity'); code = a.get('code')
                    typ = a.get('type'); kind = a.get('kind')
                    bbox = _bbox_arg(a.get('bbox'))
                    obj_ref = a.get('obj_ref')
                    min_value = float(a['min_value']) if a.get('min_value') else None
                    obj_by_ref = {o['obj_ref']: o for o in res['objects']}
                    out = []
                    for f in flags:
                        if obj_ref and f['obj_ref'] != obj_ref: continue
                        if sev and f.get('severity') != sev: continue
                        if code and f.get('flag_code') != code: continue
                        o = obj_by_ref.get(f['obj_ref']) or {}
                        if typ and o.get('obj_type') != typ: continue
                        if kind and o.get('kind') != kind: continue
                        if bbox:
                            w,s,e,n = bbox
                            lon = f.get('centroid_lon'); lat = f.get('centroid_lat')
                            if lon is None or lat is None or not (w<=lon<=e and s<=lat<=n):
                                continue
                        if min_value is not None:
                            v = (f.get('attrs') or {}).get('value')
                            try:
                                if v is None or float(v) < min_value: continue
                            except Exception:
                                continue
                        # Decorate with object fields for parity with /flags rows
                        f = dict(f)
                        f['obj_type'] = o.get('obj_type')
                        f['kind'] = o.get('kind')
                        f['height_max_m'] = o.get('height_max_m')
                        f['area_sqm'] = o.get('area_sqm')
                        f['rf_confidence'] = o.get('rf_confidence')
                        f['confidence'] = o.get('confidence')
                        out.append(f)
                    # Sort + paginate
                    order = a.get('order', 'severity')
                    sev_rank = {'critical':0,'high':1,'medium':2,'low':3}
                    if order == 'severity':
                        out.sort(key=lambda r: (sev_rank.get(r.get('severity'), 9),
                                                -(r.get('height_max_m') or 0)))
                    elif order == 'value':
                        out.sort(key=lambda r: -((r.get('attrs') or {}).get('value') or 0))
                    elif order == 'recent':
                        out.sort(key=lambda r: -(r.get('computed_at') or 0))
                    limit = min(int(a.get('limit', 200)), 1000)
                    offset = int(a.get('offset', 0))
                    out = out[offset:offset+limit]
                    # Aggregates per obj_ref (within this on-the-fly set)
                    agg = {}
                    for f in flags:
                        a_ = agg.setdefault(f['obj_ref'], {'total_weight':0.0,'n_flags':0,'codes':set(),'sevs':[]})
                        a_['total_weight'] += float(f.get('weight') or 0)
                        a_['n_flags'] += 1
                        a_['codes'].add(f.get('flag_code'))
                        a_['sevs'].append(f.get('severity'))
                    sev_order = {'low':0,'medium':1,'high':2,'critical':3}
                    for k,v in agg.items():
                        rank = max((sev_order.get(s,-1) for s in v['sevs']), default=-1)
                        v['max_severity'] = next((s for s,r in sev_order.items() if r==rank), None)
                        v['codes'] = sorted(v['codes'])
                        v.pop('sevs', None)
                    for r in out:
                        r['aggregate'] = agg.get(r['obj_ref'])
                    return jsonify({'count': len(out), 'flags': out, 'split': True})
        rows = feedback_db.list_flags(
            kg_code=a.get('kg'), severity=a.get('severity'),
            flag_code=a.get('code'), obj_type=a.get('type'),
            kind=a.get('kind'), obj_ref=a.get('obj_ref'),
            bbox=_bbox_arg(a.get('bbox')),
            min_value=float(a['min_value']) if a.get('min_value') else None,
            limit=min(int(a.get('limit', 200)), 1000),
            offset=int(a.get('offset', 0)),
            order=a.get('order', 'severity'))
        # Attach per-object aggregate (total_weight, n_flags, codes)
        refs = list({r['obj_ref'] for r in rows if r.get('obj_ref')})
        aggs = feedback_db.object_aggregates(refs) if refs else {}
        for r in rows:
            r['aggregate'] = aggs.get(r.get('obj_ref'))
        return jsonify({'count': len(rows), 'flags': rows})
    except Exception as e:
        log.exception('flags list')
        return jsonify({'error': str(e)}), 500


@app.route('/api/v1/flags/stats', methods=['GET'])
def api_flags_stats():
    return jsonify(feedback_db.flag_stats())


@app.route('/api/v1/flags/match', methods=['GET', 'POST'])
def api_flags_match():
    """Match a free-text snippet (e.g. '102.2m tree') and/or coordinates
    to known objects so the user can flag/correct without an ID.

    Params (GET) or JSON (POST):
        text=<snippet>     e.g. '102.2m tree'
        kg=<kg_code>       optional KG scope
        lon=, lat=         optional coordinate (improves resolution)
        radius_m=<m>       default 200
    """
    if request.method == 'POST':
        body = request.get_json(silent=True) or {}
    else:
        body = {}
    a = request.args
    text = body.get('text') or a.get('text') or ''
    kg   = body.get('kg')   or a.get('kg')
    lon  = body.get('lon')  or a.get('lon')
    lat  = body.get('lat')  or a.get('lat')
    radius = body.get('radius_m') or a.get('radius_m') or 200
    try:
        lon = float(lon) if lon not in (None, '') else None
        lat = float(lat) if lat not in (None, '') else None
        radius = float(radius)
    except Exception:
        lon = lat = None
    try:
        result = feedback_db.match_text(text, kg_code=kg, lon=lon, lat=lat, radius_m=radius)
        # If a candidate exists, attach its known flags + nearby flags + agg
        cand_refs = [c.get('obj_ref') for c in (result.get('candidates') or []) if c.get('obj_ref')]
        # include any aliases collapsed during dedup
        for c in (result.get('candidates') or []):
            for al in (c.get('aliases') or []):
                if al: cand_refs.append(al)
        if result.get('obj_ref') and result['obj_ref'] not in cand_refs:
            cand_refs.append(result['obj_ref'])
        agg = feedback_db.object_aggregates(cand_refs) if cand_refs else {}
        # Aggregate per *unique* (alias-collapsed) object: dedupe flags by
        # flag_code, take the max weight, so summing across aliases
        # doesn't triple-count when top_tree/top_obj/top_by_type point to
        # the same physical segment.
        import sqlite3 as _s2
        feedback_db.ensure_schema()
        _conn2 = _s2.connect(feedback_db.DB_PATH); _conn2.row_factory = _s2.Row
        for c in (result.get('candidates') or []):
            ref_pool = [c.get('obj_ref')] + (c.get('aliases') or [])
            ref_pool = [r for r in ref_pool if r]
            if not ref_pool:
                c['agg'] = None; continue
            qm = ','.join(['?'] * len(ref_pool))
            rows = _conn2.execute(
                f'SELECT flag_code, MAX(weight) AS w, severity FROM flags '
                f'WHERE obj_ref IN ({qm}) GROUP BY flag_code', ref_pool).fetchall()
            wsum = sum(r['w'] for r in rows)
            codes = sorted({r['flag_code'] for r in rows})
            max_sev = None; rank = -1
            for r in rows:
                ms = r['severity']
                if ms and feedback_db.SEV_ORDER.get(ms, -1) > rank:
                    rank = feedback_db.SEV_ORDER[ms]; max_sev = ms
            c['agg'] = {'total_weight': round(wsum, 2),
                        'codes': codes,
                        'max_severity': max_sev}
        _conn2.close()
        if result.get('obj_ref'):
            obj_flags = feedback_db.list_flags(limit=200, kg_code=result.get('kg_code'))
            primary_pool = set([result['obj_ref']])
            for c in (result.get('candidates') or []):
                if c.get('obj_ref') == result['obj_ref']:
                    primary_pool.update(c.get('aliases') or [])
                    break
            result['flags'] = [f for f in obj_flags if f['obj_ref'] in primary_pool]
            # Prediction previews for each action button
            result['action_predictions'] = {
                k: feedback_db.predict_action_impact(result['obj_ref'], kind=k)
                for k in ('confirm', 'reject', 'correct_type')
            }
        return jsonify(result)
    except Exception as e:
        log.exception('flags match')
        return jsonify({'error': str(e)}), 500


@app.route('/api/v1/flags/predict', methods=['GET'])
def api_flags_predict():
    """Forecast the effect of submitting `kind` on `obj_ref`. Used by the
    flag widget to show users what their action will entail before they
    commit. Read-only; nothing is persisted.
    """
    a = request.args
    ref = a.get('obj_ref')
    if not ref: return jsonify({'error': 'obj_ref required'}), 400
    return jsonify(feedback_db.predict_action_impact(
        ref, kind=a.get('kind', 'reject'),
        corrected_type=a.get('corrected_type'),
        user_role=a.get('role', 'student')))


@app.route('/api/v1/flags/events', methods=['GET'])
def api_flag_events():
    """Audit log of every rule-based flag created/changed/removed.

    Useful for resampling or for explaining model drift. Filter by kg,
    obj_ref, kind, since=epoch.
    """
    a = request.args
    rows = feedback_db.list_flag_events(
        kg_code=a.get('kg'), obj_ref=a.get('obj_ref'),
        since=a.get('since'), kind=a.get('kind'),
        limit=min(int(a.get('limit', 200)), 1000),
        offset=int(a.get('offset', 0)))
    return jsonify({'count': len(rows), 'events': rows})


@app.route('/api/v1/feedback/events', methods=['GET'])
def api_feedback_events():
    """Audit log of every user feedback submission/supersession."""
    a = request.args
    rows = feedback_db.list_feedback_events(
        kg_code=a.get('kg'), obj_ref=a.get('obj_ref'),
        since=a.get('since'), user_id=a.get('user'),
        limit=min(int(a.get('limit', 200)), 1000),
        offset=int(a.get('offset', 0)))
    return jsonify({'count': len(rows), 'events': rows})


@app.route('/api/v1/flags/object/<path:obj_ref>', methods=['GET'])
def api_flag_object(obj_ref):
    """Return the object record + all its flags + any feedback."""
    feedback_db.ensure_schema()
    # Objects live in the KG document (JSON / v2 store), not in feedback.sqlite.
    obj = feedback_db.get_object(obj_ref)
    if not obj:
        return jsonify({'error': 'unknown obj_ref'}), 404
    obj = dict(obj)
    flags = feedback_db.list_flags(obj_ref=obj_ref, limit=200)
    fb = feedback_db.list_feedback(obj_ref=obj_ref, limit=50)
    overrides = feedback_db.effective_overrides([obj_ref])
    agg = feedback_db.object_aggregates([obj_ref]).get(obj_ref)
    flag_events = feedback_db.list_flag_events(obj_ref=obj_ref, limit=50)
    fb_events = feedback_db.list_feedback_events(obj_ref=obj_ref, limit=50)
    return jsonify({'object': obj, 'flags': flags, 'feedback': fb,
                    'override': overrides.get(obj_ref),
                    'aggregate': agg,
                    'flag_events': flag_events,
                    'feedback_events': fb_events,
                    'predictions': {
                        k: feedback_db.predict_action_impact(obj_ref, kind=k)
                        for k in ('confirm', 'reject', 'correct_type')
                    }})


@app.route('/api/v1/flags/rebuild', methods=['POST'])
def api_flags_rebuild():
    """Re-run quality_flags. ?kg=CODE for one KG, otherwise all local JSONs."""
    kg = request.args.get('kg')
    json_dir = Path('data/austria_processor/json')
    if kg:
        jp = json_dir / f'{kg}.json'
        if not jp.exists(): return jsonify({'error': 'no JSON for that KG'}), 404
        r = quality_flags.scan_json(jp)
        return jsonify({'kg_code': kg, 'objects': len(r['objects']), 'flags': len(r['flags'])})
    n_obj = n_flag = 0
    for jp in json_dir.glob('*.json'):
        try:
            r = quality_flags.scan_json(jp)
            n_obj += len(r['objects']); n_flag += len(r['flags'])
        except Exception as e:
            log.warning('rebuild %s: %s', jp.name, e)
    return jsonify({'objects': n_obj, 'flags': n_flag})


def _feedback_user(req):
    """Resolve user from header/body. Anonymous fallback."""
    user_id = (req.get_json(silent=True) or {}).get('user') or req.args.get('user') or 'anon'
    role = 'student'
    # Trivial role mapping; tighten later via data/feedback_users.json if needed
    return user_id, role


@app.route('/api/v1/feedback', methods=['POST'])
def api_feedback_submit():
    """Record one feedback item.

    Accepts ANY of:
      {"obj_ref":"...", "kind":"confirm|reject|correct_type|report_missing", ...}
      {"point":{"lon":...,"lat":...}, "context_text":"102.2m tree", ...}
      {"selected_text":"...", "kg_code":"...", ...}    # text-only (for embedded JS widget)

    Returns the resolved obj_ref + status.
    """
    payload = request.get_json(silent=True) or {}
    user, role = _feedback_user(request)
    src = payload.get('source_app') or 'web'
    try:
        result = feedback_db.record_feedback(payload, user_id=user, user_role=role,
                                              source_app=src)
        return jsonify({'ok': True, **result})
    except Exception as e:
        log.exception('feedback submit')
        return jsonify({'error': str(e)}), 500


@app.route('/api/v1/feedback', methods=['GET'])
def api_feedback_list():
    a = request.args
    rows = feedback_db.list_feedback(
        kg_code=a.get('kg'), user=a.get('user'),
        since=a.get('since'), obj_ref=a.get('obj_ref'),
        limit=min(int(a.get('limit', 200)), 1000),
        offset=int(a.get('offset', 0)))
    return jsonify({'count': len(rows), 'feedback': rows})


@app.route('/api/v1/feedback/resolve', methods=['GET', 'POST'])
def api_feedback_resolve():
    """Preview-only. Same matching logic as /flags/match — doesn't save."""
    return api_flags_match()


# === END SECTION ===================================================

@app.route('/docs')
def docs_page():
    return send_from_directory('static', 'docs.html')

@app.route('/api/v1/docs/llm.txt', methods=['GET'])
def llm_docs():
    p = Path(__file__).parent / 'llm.txt'
    if p.exists():
        return Response(p.read_text(), mimetype='text/plain')
    return Response("Documentation not yet generated.", mimetype='text/plain')


# === SECTION: /api/v1/parse-geometry endpoint ===

_UPLOAD_INFLATE_CAP = app.config['MAX_CONTENT_LENGTH']   # inflated upload bytes (gzip / zip) — same as the body cap


@app.route('/api/v1/parse-geometry', methods=['POST'])
def parse_geometry_file():
    """Parse an uploaded geometry file (Shapefile ZIP, GeoPackage, GeoJSON, KML, GPX, WKT, etc).
    Returns GeoJSON FeatureCollection with all features.
    """
    import fiona
    import fiona.io
    import zipfile
    from shapely.geometry import shape as shp_shape, mapping as shp_mapping
    from shapely.ops import unary_union
    try:
        if 'file' not in request.files:
            return _error('No file uploaded', 400)
        f = request.files['file']
        fname = (f.filename or '').lower()
        raw = f.read()
        if not raw:
            return _error('Empty file', 400)

        # Auto-decompress gzipped uploads (client may gzip text files)
        if fname.endswith('.gz') or (len(raw) >= 2 and raw[:2] == b'\x1f\x8b'):
            import gzip as _gzip
            try:
                # bounded inflate: a gzip bomb must not exceed the upload cap
                with _gzip.GzipFile(fileobj=io.BytesIO(raw)) as _gz:
                    inflated = _gz.read(_UPLOAD_INFLATE_CAP + 1)
                if len(inflated) > _UPLOAD_INFLATE_CAP:
                    return _error('Uploaded file too large after decompression', 413)
                raw = inflated
                if fname.endswith('.gz'):
                    fname = fname[:-3]
            except Exception:
                pass  # not actually gzipped, use raw

        features = []

        # Content-sniff: detect KML/GeoJSON/WKT regardless of file extension
        text_raw = None
        try:
            text_raw = raw.decode('utf-8', errors='replace')
        except Exception:
            pass

        is_kml = fname.endswith(('.kml', '.xml'))
        is_json = fname.endswith(('.geojson', '.json'))
        is_wkt = fname.endswith('.wkt')

        # Sniff content for unknown extensions (e.g. .txt)
        if text_raw and not (is_kml or is_json or is_wkt):
            stripped = text_raw.strip()[:500]
            if '<?xml' in stripped or '<kml' in stripped.lower():
                is_kml = True
            elif stripped.startswith('{') and '"type"' in stripped:
                is_json = True
            elif re.match(r'^(POINT|LINESTRING|POLYGON|MULTIPOINT|MULTILINESTRING|MULTIPOLYGON|GEOMETRYCOLLECTION)\s*\(', stripped, re.IGNORECASE):
                is_wkt = True

        # Try text-based formats first
        if is_json:
            gj = json.loads(raw)
            return jsonify(gj if gj.get('type') == 'FeatureCollection' else {
                'type': 'FeatureCollection',
                'features': gj.get('features', [{'type': 'Feature', 'geometry': gj, 'properties': {}}])
            })

        if is_kml:
            parsed = geo_parse.parse_input(text_raw or raw.decode('utf-8', errors='replace'))
            # Convert non-polygon geometries (lines from road boundaries etc)
            for feat in parsed:
                geom = feat['geometry']
                if geom.geom_type not in ('Polygon', 'MultiPolygon'):
                    feat['geometry'] = _non_polygon_to_polygon(geom)
            return jsonify(geo_parse.features_to_geojson(parsed))

        if is_wkt:
            from shapely import wkt
            geom = wkt.loads(raw.decode('utf-8', errors='replace').strip())
            return jsonify({'type': 'FeatureCollection', 'features': [
                {'type': 'Feature', 'geometry': shp_mapping(geom), 'properties': {}}
            ]})

        # Binary formats via fiona
        tmp_dir = tempfile.mkdtemp(prefix='geo_upload_')
        try:
            # Shapefile in ZIP
            if fname.endswith('.zip'):
                zpath = os.path.join(tmp_dir, 'upload.zip')
                with open(zpath, 'wb') as wf:
                    wf.write(raw)
                # Find .shp inside zip.  ``extractall`` already strips absolute
                # paths and ``..`` members; cap member count and inflated size
                # so a zip bomb cannot fill the disk.
                with zipfile.ZipFile(zpath) as zf:
                    _members = zf.infolist()
                    if len(_members) > 200:
                        return _error('ZIP has too many members', 400)
                    if sum(int(m.file_size) for m in _members) > _UPLOAD_INFLATE_CAP:
                        return _error('ZIP too large after decompression', 413)
                    zf.extractall(tmp_dir)
                # Find shp file
                shp_files = []
                for root, dirs, files in os.walk(tmp_dir):
                    for fn in files:
                        if fn.lower().endswith('.shp'):
                            shp_files.append(os.path.join(root, fn))
                if not shp_files:
                    # Try as GPKG or other format inside zip
                    for root, dirs, files in os.walk(tmp_dir):
                        for fn in files:
                            if fn.lower().endswith(('.gpkg', '.geojson', '.json', '.kml', '.gpx')):
                                shp_files.append(os.path.join(root, fn))
                if not shp_files:
                    return _error('No shapefile (.shp) or supported file found in ZIP', 400)
                src_path = shp_files[0]
            else:
                # Single file (gpkg, gpx, shp, etc)
                ext = os.path.splitext(fname)[1] or '.gpkg'
                src_path = os.path.join(tmp_dir, 'upload' + ext)
                with open(src_path, 'wb') as wf:
                    wf.write(raw)

            with fiona.open(src_path) as src:
                src_crs = src.crs
                # Reproject to WGS84 if needed
                need_reproject = False
                if src_crs and str(src_crs).upper() not in ('EPSG:4326', '{"INIT": "EPSG:4326"}'):
                    try:
                        from pyproj import CRS, Transformer
                        c = CRS(src_crs)
                        if c.to_epsg() != 4326:
                            need_reproject = True
                            transformer = Transformer.from_crs(c, CRS.from_epsg(4326), always_xy=True)
                    except Exception:
                        pass

                for feat in src:
                    geom = shp_shape(feat['geometry'])
                    if need_reproject:
                        from shapely.ops import transform
                        geom = transform(transformer.transform, geom)
                    props = dict(feat.get('properties', {}))
                    # Convert non-serializable values
                    for k, v in list(props.items()):
                        if v is not None and not isinstance(v, (str, int, float, bool)):
                            props[k] = str(v)
                    features.append({
                        'type': 'Feature',
                        'geometry': shp_mapping(geom),
                        'properties': props,
                    })
        finally:
            import shutil
            shutil.rmtree(tmp_dir, ignore_errors=True)

        if not features:
            return _error('No features found in file', 400)

        log.info("parse-geometry: %s → %d features", fname, len(features))
        return jsonify({'type': 'FeatureCollection', 'features': features})

    except Exception as e:
        log.error("parse-geometry: %s", traceback.format_exc())
        return _error(f'Failed to parse file: {e}')


# === SECTION: /api/v1/share endpoints (save/load/rename/list) ===

SHARE_DIR = Path('data/shares')
SHARE_DIR.mkdir(parents=True, exist_ok=True)
PUBLIC_SHARE_DIR = SHARE_DIR / 'public'   # public-tier namespace (docs/api-tiers.md → /segmentation)
PUBLIC_SHARE_DIR.mkdir(parents=True, exist_ok=True)


def _share_page() -> str:
    return '/segmentation' if _public_request() else '/'


def _share_dir(public: bool | None = None) -> Path:
    """Share store for this request: public-tier relays (``X-Srtm-Public``)
    get their own namespace so the tokenless UI can neither list nor load the
    owner's shares, and vice versa.
    Async workers pass ``params['_public']`` explicitly."""
    if public is None:
        public = _public_request()
    return PUBLIC_SHARE_DIR if public else SHARE_DIR
SHARE_MAX_BYTES = _config.SHARE_CAP_BYTES  # SRTM_SHARE_CAP_MB (default 1 GB)

_SHARE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,80}$')  # hex hashes or named slugs
def _valid_share_id(s):
    return bool(s and _SHARE_ID_RE.match(s))


def _share_path(share_id: str, public: bool | None = None) -> Path:
    """``<share dir>/<id>.json.gz`` via _safe_child (secure_filename + prefix check)."""
    return _safe_child(_share_dir(public), share_id, '.json.gz')

def _resolve_share(share_id):
    """Resolve a share ID, following redirect stubs from renames.
    Returns (resolved_id, path) or (None, None) if not found."""
    p = _share_path(share_id)
    if not p.exists():
        return None, None
    # Check for redirect alias (small file left after rename)
    if p.stat().st_size < 200:
        try:
            stub = json.loads(gzip.decompress(p.read_bytes()))
            if 'redirect' in stub:
                new_id = stub['redirect']
                new_p = _share_path(new_id)
                if new_p.exists():
                    return new_id, new_p
                return None, None
        except Exception:
            pass
    return share_id, p


def _share_eviction_tier(path: Path) -> int:
    """Classify a share into eviction tiers (lower = evicted first).

    Tier 0: unnamed auto-saves and hex-hash shares (evict first)
    Tier 1: redirect stubs (tiny, but keep them to preserve old links)
    Tier 2: shares with a user-set name inside the payload (e.g. name='Westbahnhof')
    Tier 3: shares with a user-renamed ID (e.g. 'Wienwest', 'Kohlschwarz90') — evict last
    """
    try:
        share_id = path.stem.replace('.json', '')
        sz = path.stat().st_size
        id_is_hex = bool(re.fullmatch(r'[0-9a-f]{12}', share_id))
        id_is_auto = share_id.startswith('auto-')

        # Redirect stubs: small files that alias old IDs → new named share.
        # Protect them (tier 1) so old links keep working.
        if sz < 200:
            try:
                stub = json.loads(gzip.decompress(path.read_bytes()))
                if 'redirect' in stub:
                    return 1
            except Exception:
                pass
            # Other tiny files (empty state etc.) are low-value
            return 0

        # User-renamed ID: the share filename is a human-readable slug.
        # These are the most valuable — user deliberately chose the name.
        if not id_is_hex and not id_is_auto:
            return 3

        # Check the name field inside the payload (only first ~2KB for speed)
        # Shares that have a name set but still have hex/auto IDs (user set name
        # but didn't rename the ID).
        try:
            raw = gzip.decompress(path.read_bytes())
            data = json.loads(raw)
            name = data.get('name', '')
            if name and name != share_id and not name.startswith('Auto-save '):
                return 2
        except Exception:
            pass

        return 0
    except Exception:
        return 0


MAX_AUTO_SAVES = 15  # keep at most this many tier-0 auto-saves

def _share_evict():
    """Remove shares until total size < SHARE_MAX_BYTES.

    Also caps the number of tier-0 (auto-save / hex-hash) shares to
    MAX_AUTO_SAVES so they don't crowd out named shares in the UI.

    Eviction tiers (lower evicted first):
      0: unnamed auto-saves and hex-hash shares
      1: redirect stubs (preserve old links)
      2: shares with user-set name field
      3: shares with user-renamed ID slug (most protected)
    Within each tier, oldest (by mtime) evicted first.
    """
    all_files = list(_share_dir().glob('*.json.gz'))
    total = sum(f.stat().st_size for f in all_files)

    # --- Phase 1: cap tier-0 auto-saves to MAX_AUTO_SAVES ---
    tier0 = sorted(
        [f for f in all_files if _share_eviction_tier(f) == 0],
        key=lambda f: f.stat().st_mtime, reverse=True  # newest first
    )
    for victim in tier0[MAX_AUTO_SAVES:]:
        total -= victim.stat().st_size
        victim.unlink(missing_ok=True)
        all_files.remove(victim)
        log.info("share: evicted excess auto-save %s (total now %d MB)", victim.name, total // 1_000_000)

    # --- Phase 2: size-based eviction ---
    if total <= SHARE_MAX_BYTES:
        return
    # Sort by (tier, mtime) — lowest tier and oldest files evicted first
    evict_order = sorted(all_files, key=lambda f: (_share_eviction_tier(f), f.stat().st_mtime))
    while total > SHARE_MAX_BYTES and evict_order:
        victim = evict_order.pop(0)
        tier = _share_eviction_tier(victim)
        total -= victim.stat().st_size
        victim.unlink(missing_ok=True)
        log.info("share: evicted %s (tier %d, total now %d MB)", victim.name, tier, total // 1_000_000)


@app.route('/api/v1/shares', methods=['GET'])
def share_list():
    """List saved shares with metadata.

    Ordering: user-renamed shares first (tier 3), then named (tier 2),
    then auto-saves/hex (tier 0).  Within each group, most recent first.
    This ensures manually-named shares are always visible regardless of
    how many auto-saves accumulate.
    """
    try:
        all_files = list(_share_dir().glob('*.json.gz'))
        # Sort by (-tier, -mtime) so high-tier (named) shares come first
        files = sorted(all_files, key=lambda f: (-_share_eviction_tier(f), -f.stat().st_mtime))
        limit = int(request.args.get('limit', 30))
        items = []
        for f in files[:limit]:
            share_id = f.stem.replace('.json', '')
            try:
                data = json.loads(gzip.decompress(f.read_bytes()))
                # Skip redirect stubs (left after rename for old-link compat)
                if 'redirect' in data and 'state' not in data:
                    continue
                state = data.get('state', {})
                stored_name = data.get('name', '')
                # Prefer share ID as display name if it's a human-readable slug
                # (i.e. user-renamed, not a hex hash or auto- prefix)
                id_is_hex = bool(re.fullmatch(r'[0-9a-f]{12}', share_id))
                id_is_auto = share_id.startswith('auto-')
                if not id_is_hex and not id_is_auto:
                    name = share_id  # user-renamed ID IS the name
                else:
                    name = stored_name or share_id
                endpoint = state.get('endpoint', '')
                has_result = 'result' in data and bool(data['result'])
                has_geometry = bool(state.get('geometry', ''))
                # Build a short description
                tags = []
                if endpoint:
                    tags.append(endpoint)
                if has_result:
                    # Try to get object count from result
                    result = data.get('result', {})
                    n_features = len(result.get('features', []))
                    if n_features:
                        tags.append(f"{n_features} objects")
                elif has_geometry:
                    tags.append('geometry only')
                is_onestop = 'onestop' in data
                items.append(dict(
                    id=share_id,
                    name=name,
                    description=', '.join(tags) if tags else '',
                    has_result=has_result,
                    has_geometry=has_geometry,
                    endpoint=endpoint,
                    updated=f.stat().st_mtime,
                    size_kb=round(f.stat().st_size / 1024, 1),
                    onestop=is_onestop,
                ))
            except Exception:
                items.append(dict(id=share_id, name=share_id, description='', has_result=False,
                                  has_geometry=False, endpoint='', updated=f.stat().st_mtime, size_kb=0))
        return jsonify(items)
    except Exception as e:
        return _error(str(e))


@app.route('/api/v1/share', methods=['POST'])
def share_save():
    """Save analysis result + UI state for sharing. Returns {id, url}.
    
    Content-hash dedup: if payload matches an existing share, reuse its ID.
    Client can also send {reuse_id: "abc123"} to update an existing share in-place.
    Overlays (base64 PNG images) are included in the stored payload for instant restore.
    """
    try:
        import hashlib
        payload = request.get_json(force=True)
        if not payload:
            return _error('Empty payload')
        
        host = request.headers.get('X-Forwarded-Host', request.host)
        proto = request.headers.get('X-Forwarded-Proto', 'https')
        
        # Extract reuse_id (not stored)
        reuse_id = payload.pop('reuse_id', None)
        
        # Hash based on state+result only (exclude overlays and name — they're metadata)
        hash_payload = {k: v for k, v in payload.items() if k not in ('overlays', 'name')}
        hash_json = json.dumps(hash_payload, separators=(',', ':'), sort_keys=True)
        content_hash = hashlib.sha256(hash_json.encode()).hexdigest()[:24]
        
        # Full payload including overlays for storage
        data_json = json.dumps(payload, separators=(',', ':'), sort_keys=True)
        data = gzip.compress(data_json.encode())
        
        # Check if client wants to reuse an existing share ID (update in-place)
        if reuse_id and _valid_share_id(reuse_id):
            existing = _share_path(reuse_id)
            if existing.exists():
                # Merge: keep existing result/overlays if not provided in new payload
                try:
                    existing_obj = json.loads(gzip.decompress(existing.read_bytes()).decode())
                except Exception:
                    existing_obj = {}
                if 'result' not in payload and 'result' in existing_obj:
                    payload['result'] = existing_obj['result']
                if 'overlays' not in payload and 'overlays' in existing_obj:
                    payload['overlays'] = existing_obj['overlays']
                if 'name' not in payload and 'name' in existing_obj:
                    payload['name'] = existing_obj['name']
                merged_json = json.dumps(payload, separators=(',', ':'), sort_keys=True)
                existing.write_bytes(gzip.compress(merged_json.encode()))
                existing.touch()
                url = f'{proto}://{host}{_share_page()}?share={reuse_id}'
                ovl_count = len(payload.get('overlays', {}))
                log.info("share: updated existing %s (%d KB, %d overlays)",
                         reuse_id, len(gzip.compress(merged_json.encode())) // 1024, ovl_count)
                return jsonify({'id': reuse_id, 'url': url, 'reused': True})
        
        # Content-hash dedup: check existing shares (state+result match)
        # If overlays differ but state+result same, update overlays in existing share
        for existing_file in _share_dir().glob('*.json.gz'):
            try:
                existing_data = gzip.decompress(existing_file.read_bytes()).decode()
                existing_obj = json.loads(existing_data)
                existing_hash_payload = {k: v for k, v in existing_obj.items() if k not in ('overlays', 'name')}
                existing_hash = hashlib.sha256(
                    json.dumps(existing_hash_payload, separators=(',', ':'), sort_keys=True).encode()
                ).hexdigest()[:24]
                if existing_hash == content_hash:
                    share_id = existing_file.stem.split('.')[0]
                    # If new payload has overlays/name changes, update stored data
                    new_ovl = payload.get('overlays', {})
                    old_ovl = existing_obj.get('overlays', {})
                    new_name = payload.get('name')
                    old_name = existing_obj.get('name')
                    if len(new_ovl) > len(old_ovl) or new_name != old_name:
                        existing_file.write_bytes(data)
                        log.info("share: dedup hit %s, updated (overlays %d→%d, name=%s)",
                                 share_id, len(old_ovl), len(new_ovl), new_name)
                    else:
                        log.info("share: dedup hit %s", share_id)
                    existing_file.touch()
                    url = f'{proto}://{host}{_share_page()}?share={share_id}'
                    return jsonify({'id': share_id, 'url': url, 'reused': True, 'name': new_name})
            except Exception:
                continue
        
        # New share
        share_id = uuid.uuid4().hex[:12]
        (_share_path(share_id)).write_bytes(data)
        _share_evict()
        ovl_count = len(payload.get('overlays', {}))
        url = f'{proto}://{host}{_share_page()}?share={share_id}'
        log.info("share: saved %s (%d KB, %d overlays)", share_id, len(data) // 1024, ovl_count)
        return jsonify({'id': share_id, 'url': url, 'reused': False})
    except Exception as e:
        log.error("share save: %s", traceback.format_exc())
        return _error(str(e))


@app.route('/api/v1/share/<share_id>', methods=['GET'])
def share_load(share_id):
    """Retrieve a saved share. Serves gzip-compressed if client accepts it.
    
    Follows redirect aliases: if a share was renamed, the old ID contains
    a small {"redirect": "new_id"} stub that points to the new location.
    """
    try:
        if not _valid_share_id(share_id):
            return _error('Invalid share ID', 400)
        share_id, p = _resolve_share(share_id)
        if not p or not p.exists():
            return _error('Share not found', 404)
        raw = p.read_bytes()
        # Touch file to keep it alive (LRU)
        p.touch()
        # Header to let the client know the resolved ID (may differ if redirect followed)
        extra_headers = {'X-Share-Id': share_id}
        # Serve pre-compressed gzip if client accepts it (saves bandwidth, critical for mobile)
        accept_enc = request.headers.get('Accept-Encoding', '')
        if 'gzip' in accept_enc:
            return Response(raw, mimetype='application/json',
                            headers={'Content-Encoding': 'gzip',
                                     'Vary': 'Accept-Encoding',
                                     **extra_headers})
        data = gzip.decompress(raw)
        return Response(data, mimetype='application/json', headers=extra_headers)
    except Exception as e:
        log.error("share load: %s", traceback.format_exc())
        return _error(str(e))


def _resolve_layer_set(layer_set: set, params: dict, state: dict = None):
    """Translate UI layer IDs into _gpkg_core params.

    Layer IDs match the UI data-lyr attributes:
      dtm, segments, raster, hansen,
      ortho-YYYY, cir-YYYY, dtm-YYYY, dsm-YYYY
    """
    if 'dtm' in layer_set:
        params['include_dtm'] = 'true'
        layer_set.discard('dtm')
    if 'segments' in layer_set:
        params['include_segments'] = 'true'
        layer_set.discard('segments')
    layer_set.discard('base')  # basemap tile layer, not exportable

    # ortho-YYYY → ortho_years (raw RGBI raster)
    ortho_yrs = []
    for lid in list(layer_set):
        if lid.startswith('ortho-') and lid[6:].isdigit():
            ortho_yrs.append(lid[6:])
            layer_set.discard(lid)
    if ortho_yrs:
        params['ortho_years'] = ','.join(sorted(ortho_yrs))

    # Everything else (raster, hansen, dtm-YYYY, dsm-YYYY, cir-YYYY)
    # goes to raster_layers for RGBA overlay rendering
    if layer_set:
        params['raster_layers'] = ','.join(sorted(layer_set))


@app.route('/api/v1/share/<share_id>/download.gpkg', methods=['GET'])
def share_download_gpkg(share_id):
    """Direct GeoPackage download from a share — usable as QGIS data source URL.

    Reads the share's geometry, runs GPKG export.

    Query params:
      layers=all         Include DTM/DSM/nDSM + ortho + segments (default)
      layers=active      Only layers that were active in the share's UI state
      layers=dtm,ortho-2024,segments,raster,hansen  Comma-separated layer IDs:
                         dtm        → DTM + DSM + nDSM (raw 1m float32)
                         segments   → Segment type + height rasters
                         ortho-YYYY → Orthophoto RGBI for that year
                         cir-YYYY   → CIR false-colour for that year
                         raster     → Coloured segment overlay (RGBA)
                         hansen     → Hansen forest change overlay (RGBA)
                         dtm-YYYY   → DTM hillshade overlay (RGBA)
                         dsm-YYYY   → DSM hillshade overlay (RGBA)
      types=tree,road    Filter segment types
      color_mode=type    Segment colour mode (type or height)
    """
    try:
        if not _valid_share_id(share_id):
            return _error('Invalid share ID', 400)
        share_id, p = _resolve_share(share_id)
        if not p or not p.exists():
            return _error('Share not found', 404)
        share_data = json.loads(gzip.decompress(p.read_bytes()).decode())
        state = share_data.get('state', {})
        geom_str = state.get('geometry', '')
        if not geom_str:
            return _error('Share has no geometry', 400)

        # Parse geometry
        features = geo_parse.parse_input(geom_str)
        features = geo_parse.union_features(features)
        for feat in features:
            geom = feat['geometry']
            if geom.geom_type not in ('Polygon', 'MultiPolygon'):
                feat['geometry'] = _non_polygon_to_polygon(geom)

        # --- Resolve layers param ---
        layers_raw = request.args.get('layers', 'all').strip().lower()
        params = {}

        if layers_raw == 'all':
            params['include_dtm'] = 'true'
            params['include_segments'] = 'true'
            params['ortho_years'] = str(ti.dataset_to_year(ti.DEFAULT_DATASET))

        elif layers_raw == 'active':
            # Use only layers the user had enabled in the share's UI
            active = set(state.get('layers', []))
            _resolve_layer_set(active, params, state)

        else:
            # Explicit comma-separated list
            layer_set = set(l.strip() for l in layers_raw.split(',') if l.strip())
            _resolve_layer_set(layer_set, params, state)

        # Allow extra query-string overrides
        for key in ('types', 'color_mode', 'dataset', 'height_min', 'height_max', 'height_op'):
            val = request.args.get(key)
            if val is not None:
                params[key] = val

        tmp_path, table_count, elapsed = _gpkg_core(features, params)
        if table_count == 0:
            return _error('No layers produced')
        log.info("share GPKG download %s: %d tables, %.1fs, layers=%s",
                 share_id, table_count, elapsed, layers_raw)
        return send_file(
            tmp_path, mimetype='application/geopackage+sqlite3',
            as_attachment=True, download_name=f'{share_id}.gpkg',
        )
    except ValueError as e:
        return _error(str(e))
    except Exception as e:
        log.error("share gpkg download: %s", traceback.format_exc())
        return _error(f"Internal error: {e}", 500)


@app.route('/api/v1/share/<old_id>/rename', methods=['POST'])
def share_rename(old_id):
    """Rename a share: move file from old_id to new slug.
    Body: {"new_id": "MySlug"}
    Returns: {"id": "MySlug", "old_id": "abc123def456"}
    """
    try:
        if not _valid_share_id(old_id):
            return _error('Invalid share ID', 400)
        body = request.get_json(force=True)
        new_id = (body.get('new_id') or '').strip()
        if not new_id:
            return _error('new_id required', 400)
        # Sanitise: replace spaces/special chars with hyphens
        new_id = re.sub(r'[^A-Za-z0-9_-]+', '-', new_id).strip('-')[:80]
        if not _valid_share_id(new_id):
            return _error('Invalid new ID', 400)
        old_path = _share_path(old_id)
        if not old_path.exists():
            return _error('Share not found', 404)
        new_path = _share_path(new_id)
        if new_path.exists() and new_id != old_id:
            return _error('Name already taken', 409)
        # Update the name field inside the JSON to match the new ID
        try:
            payload = json.loads(gzip.decompress(old_path.read_bytes()))
            payload['name'] = new_id
            # Track rename history so old links keep working
            aliases = payload.get('aliases', [])
            if old_id not in aliases:
                aliases.append(old_id)
            payload['aliases'] = aliases
            new_data = gzip.compress(json.dumps(payload, separators=(',', ':'), sort_keys=True).encode())
            new_path.write_bytes(new_data)
            if old_path != new_path:
                old_path.unlink()
        except Exception:
            # Fallback: just move the file
            if not new_path.exists():
                old_path.rename(new_path)
        # Leave a small redirect file at old path so old links still resolve
        if old_id != new_id:
            try:
                alias_data = json.dumps({'redirect': new_id}, separators=(',', ':'))
                (_share_path(old_id)).write_bytes(
                    gzip.compress(alias_data.encode()))
            except Exception:
                pass  # best-effort
        new_path.touch()
        log.info("share: renamed %s → %s", old_id, new_id)
        return jsonify({'id': new_id, 'old_id': old_id})
    except Exception as e:
        log.error("share rename: %s", traceback.format_exc())
        return _error(str(e))


# Shared classifier: "BEV proxy-lane noise" — GDAL-internal range-retry
# chatter and our own bev_retry per-attempt log lines. These ALWAYS
# resolve via the outer wrapper (or one of its proxy lanes), so they
# are not a fleet-outage signal — they're just visible churn on a flaky
# upstream day. We mirror austria_processor._classify_warning's token
# logic exactly so the two stay in sync.
#
# Used by both /process.txt (filtered out unless ?verbose=1) and the
# /process.html log renderer (filtered out when 'compact' chip is on,
# which is the default).
_BEV_NOISE_BEV_TOKENS = (
    'data.bev.gv.at', 'rasterio._err', 'bev_retry', 'als_dtm', 'als_dsm',
)
_BEV_NOISE_INTERNAL_TOKENS = (
    'http error code: 0',
    'http response code on',
    'retrying again in',
    'retrying in ',
)
_BEV_NOISE_EXHAUSTED = 'attempts exhausted'

def _is_bev_proxy_noise(msg: str) -> bool:
    """True if the log msg is GDAL-internal / bev_retry per-attempt churn.

    These are by definition transient: the outer ``bev_retry`` wrapper has
    not yet given up. Once it does, the message contains
    ``attempts exhausted`` (handled first) and we let that through.
    """
    if not msg:
        return False
    m = msg.lower()
    if _BEV_NOISE_EXHAUSTED in m:
        return False
    if not any(t in m for t in _BEV_NOISE_BEV_TOKENS):
        return False
    return any(t in m for t in _BEV_NOISE_INTERNAL_TOKENS)


# --- /process.txt rendering helpers (layout, log compaction, warn_top) ---
_PTXT_GROUPS = (
    ('director', ('director:', 'cells:', 'shadow:', 'cache_pipeline:',
                  'throttle:', 'versions:', 'rollout:', 'frontier plan',
                  'primary_net:')),
    ('progress', ('progress:', 'products:', 'zenodo:', 'zen_stall:', 'v2:',
                  'v2_verify_fails', 'v2_regen:', 'qc:', 'qc worst', 'qc key', 'qc_reprocess', 'label_mix:', 'stale_blocks:', 'json_heal:', 'repair:',
                  'chkpt_registry:', 'zen_cache:', 'hansen_cover:', 'cache_reconcile:',
                  'priority queue', 'recent failures')),
    ('upstreams', ('warn_top', 'zenodo_circuit:', 'zenodo_uploads:',
                   'zenodo_lock:', 'zenodo_fetch:', 'openeo:',
                   'bev_pause', 'ip_pools', 'copernicus credentials',
                   'fleet_proxy:')),
    ('fleet', ('fleet_cpu:', 'fleet_pools:', 'fleet_load:', 'fleet_bw:',
               'bw_learn:', 'peers (', 'zenodo uploads active',
               'active zenodo uploads', 'disk pressure')),
    ('log', ('recent director events', 'merged log')),
)
_PTXT_WRAP_SKIP = ('peers (', 'merged log', 'copernicus credentials',
                   'active zenodo uploads', 'recent director events',
                   'recent failures', 'disk pressure', 'warn_top')


def _ptxt_group_of(line: str) -> tuple:
    """(group, rank) — rank orders blocks inside a group by prefix
    position so e.g. warn_top / zenodo_circuit lead the upstreams
    group regardless of render order in the code."""
    for g, prefixes in _PTXT_GROUPS:
        for i, pre in enumerate(prefixes):
            if line.startswith(pre):
                return g, i
    return 'progress', 999


def _ptxt_wrap(line: str, width: int = 118, indent: str = '    ') -> list:
    """Soft-wrap a long ``key: a · b · c`` line at ``·`` separators.

    Keeps each token group intact so a phone-width viewer (which
    hard-wraps at ~45 cols anyway) and a desktop terminal both see the
    fields start at a line boundary. Costs one newline + indent per
    break — a handful of tokens per long line.
    """
    if len(line) <= width or ' · ' not in line:
        return [line]
    parts = line.split(' · ')
    outl, cur = [], parts[0]
    for part in parts[1:]:
        if len(cur) + 3 + len(part) > width and cur:
            outl.append(cur)
            cur = indent + part
        else:
            cur += ' · ' + part
    outl.append(cur)
    return outl


def _ptxt_layout(out: list) -> list:
    """Regroup rendered blocks under ``## section`` headers.

    Input is the flat ``out`` list (title first, then blocks). A block
    is a non-indented line plus its indented continuation rows. Blocks
    are bucketed by prefix into a fixed, importance-ordered set of
    groups so a human scrolls director → progress → upstreams → fleet
    → log, and an agent can ``sed -n '/^## fleet/,/^## /p'``. Lines
    beginning with ``#`` (title / params footer) stay in place.
    """
    if not out:
        return out
    title = out[0]
    footer = [l for l in out[1:] if l.startswith('# params')]
    health = [l for l in out[1:] if l.startswith('health:')]
    body = [l for l in out[1:]
            if not l.startswith(('# params', 'health:'))]
    blocks, cur = [], None
    for l in body:
        if not l.strip():
            continue
        if l.startswith((' ', '\t')) and cur is not None:
            cur.append(l)
        else:
            cur = [l]
            blocks.append(cur)
    grouped: dict = {g: [] for g, _ in _PTXT_GROUPS}
    for n, b in enumerate(blocks):
        g, rank = _ptxt_group_of(b[0])
        grouped[g].append((rank, n, b))
    res = [title]
    for h in health:
        res.extend(_ptxt_wrap(h))
    for g, _ in _PTXT_GROUPS:
        bl = grouped[g]
        if not bl:
            continue
        res.append('')
        res.append(f'## {g}')
        for _, _, b in sorted(bl, key=lambda x: (x[0], x[1])):
            head = b[0]
            if not head.startswith(_PTXT_WRAP_SKIP):
                res.extend(_ptxt_wrap(head))
            else:
                res.append(head)
            res.extend(b[1:])
    if footer:
        res.append('')
        res.extend(footer)
    return res


_PTXT_RE_POOL = re.compile(
    r"HTTPS?ConnectionPool\(host='([^']+)', port=\d+\): ")
_PTXT_RE_URL = re.compile(r'Max retries exceeded with url: (\S+)')
_PTXT_RE_UUID = re.compile(
    r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
_PTXT_RE_CAUSED = re.compile(r' \(Caused by .*$')


def _ptxt_compact_msg(msg: str, kg: str = '') -> str:
    """Strip boilerplate from a merged-log message (non-verbose mode).

    * ``[62133] KG 62133: …`` → the ``KG 62133:`` echo is dropped when it
      repeats the bracketed kg column.
    * urllib3 ``HTTPSConnectionPool(host='zenodo.org', port=443): Max
      retries exceeded with url: /api/files/<uuid>/x.gpkg (Caused by …)``
      → ``zenodo.org: max retries (x.gpkg)``.
    Saves ~40 % of the characters on a bad-Zenodo day without losing
    any fact an operator acts on.
    """
    if not msg:
        return msg
    if kg:
        _echo = f'KG {kg}: '
        if msg.startswith(_echo):
            msg = msg[len(_echo):]
        else:
            # ``austria_processor: KG 62133: …`` — module prefix first.
            _i = msg.find(': ' + _echo)
            if 0 < _i < 40:
                msg = msg[:_i + 2] + msg[_i + 2 + len(_echo):]
    if 'ConnectionPool(' in msg:
        msg = _PTXT_RE_CAUSED.sub('', msg)
        m = _PTXT_RE_URL.search(msg)
        if m:
            tail = m.group(1).rstrip('/').rsplit('/', 1)[-1]
            msg = _PTXT_RE_URL.sub(f'max retries ({tail})', msg)
        msg = _PTXT_RE_POOL.sub(lambda mm: mm.group(1) + ': ', msg)
    return msg


_PTXT_RE_NUM = re.compile(r'\d+(\.\d+)?')
_PTXT_RE_KGCODE = re.compile(r'\b\d{5}(-[a-z]+(-\d+)?)?')


def _ptxt_warn_signature(msg: str) -> str:
    """Collapse a warning into a cluster key (numbers / codes / ids → #)."""
    m = _ptxt_compact_msg(msg or '')
    m = re.sub(r'^KG \S+: ', '', m)
    m = re.sub(r'KG \S+: ', '', m, count=1)
    m = _PTXT_RE_UUID.sub('#', m)
    m = _PTXT_RE_KGCODE.sub('#', m)
    m = re.sub(r"'[^']*'", "'…'", m)
    m = _PTXT_RE_NUM.sub('#', m)
    m = re.sub(r'\s+', ' ', m).strip()
    return m[:90]


_V2_VF_CACHE: dict = {'t': 0.0, 'v': {}}


def _v2_verify_fail_histogram(hours: float = 24.0, ttl: float = 60.0) -> dict:
    """Histogram of failing ``v2verify`` gates from the merged 24h log.

    Scans ``data/combined_log_24h.jsonl`` for ``v2verify: <code> FAIL n/m
    checks | <check>: <detail>; <check2>: … | warn: … | hint: …`` rows,
    keeps the *fatal* segment only (before ``| warn:`` / ``| hint:``),
    dedupes per KG code (a code strikes twice on two peers with identical
    numbers) and returns ``{codes, rows, checks: [(name, n_codes)…],
    examples: {name: [codes…]}}``.  TTL-cached; rendered as the
    ``v2_verify_fails(24h):`` line in ``/process.txt``.
    """
    import re as _re
    now = time.time()
    if now - _V2_VF_CACHE['t'] < ttl:
        return _V2_VF_CACHE['v']
    pat = _re.compile(r'v2verify: (\S+) FAIL \d+/\d+ checks \| (.*)$')
    per_code: dict[str, set] = {}
    rows = 0
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    try:
        with _COMBINED_LOG_PATH.open() as fh:
            for line in fh:
                if 'v2verify:' not in line or 'FAIL' not in line:
                    continue
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if (e.get('ts') or '') < cutoff:
                    continue
                m = pat.search(e.get('msg') or e.get('message') or '')
                if not m:
                    continue
                rows += 1
                fatal = _re.split(r' \| (?:warn|hint):', m.group(2), maxsplit=1)[0]
                names = {part.split(':', 1)[0].strip() for part in fatal.split(';') if ':' in part}
                per_code.setdefault(m.group(1), set()).update(n for n in names if n)
    except FileNotFoundError:
        pass
    except Exception:
        log.exception('v2 verify-fail histogram scan failed')
    hist: dict[str, int] = {}
    ex: dict[str, list] = {}
    for code, names in per_code.items():
        for n in names:
            hist[n] = hist.get(n, 0) + 1
            ex.setdefault(n, []).append(code)
    checks = sorted(hist.items(), key=lambda kv: -kv[1])
    v = {'codes': len(per_code), 'rows': rows, 'checks': checks,
         'examples': {n: sorted(ex[n]) for n, _ in checks}}
    _V2_VF_CACHE.update(t=now, v=v)
    return v


_OPENEO_HEALTH_CACHE: dict = {'t': 0.0, 'v': {}}
_OOM_HEALTH_CACHE: dict = {'t': 0.0, 'v': {}}


def _oom_health(hours: float = 24.0, ttl: float = 120.0) -> dict:
    """KG worker OOM kills from the merged log (last *hours*), by step.

    ``worker killed (OOM?) at <step>`` is the parent's verdict after the
    oneshot worker died (cgroup / VM OOM). Each one costs a strike →
    the KG is re-split and re-run, so they never show up as
    ``failed_kgs`` — before this line (Oct 2026) 58 gpkg_full kills in
    4 days hid behind ``kg_fail=0.0/h``. Rendered as ``oom_kills:`` in
    ``/process.txt``; grep ``?q=OOM&warn=1&hours=96`` for the rows.
    """
    import re as _re
    now = time.time()
    if now - _OOM_HEALTH_CACHE['t'] < ttl and _OOM_HEALTH_CACHE['v'].get('hours') == hours:
        return _OOM_HEALTH_CACHE['v']
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    rx = _re.compile(r'KG (\S+) failed \((\d)/3\) at (\w+): worker killed \(OOM\?\)')
    pk = _re.compile(r'peak=(\d+)M')
    v: dict = {'hours': hours, 'n': 0, 'by_step': {}, 'peers': set(),
               'codes': set(), 'peak_max': 0, 'peak_min': 0, 'last': ''}
    try:
        with _COMBINED_LOG_PATH.open() as fh:
            for line in fh:
                if 'worker killed (OOM?)' not in line:
                    continue
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if (e.get('ts') or '') < cutoff:
                    continue
                m = rx.search(e.get('msg') or '')
                if not m:
                    continue
                v['n'] += 1
                v['by_step'][m.group(3)] = v['by_step'].get(m.group(3), 0) + 1
                v['peers'].add(e.get('peer') or '?')
                v['codes'].add(m.group(1))
                _p = pk.search(e.get('msg') or '')
                if _p:
                    _pv = int(_p.group(1))
                    v['peak_max'] = max(v['peak_max'], _pv)
                    v['peak_min'] = _pv if not v['peak_min'] else min(v['peak_min'], _pv)
                if (e.get('ts') or '') > v['last']:
                    v['last'] = e.get('ts') or ''
    except Exception:
        pass
    _OOM_HEALTH_CACHE['t'] = now
    _OOM_HEALTH_CACHE['v'] = v
    return v
_ZENODO_UPLOAD_HEALTH_CACHE: dict = {'t': 0.0, 'v': {}}


def _zenodo_upload_health(hours: float = 1.0, ttl: float = 60.0) -> dict:
    """Fleet Zenodo *upload* health for the ``zenodo_uploads:`` line.

    Successes come from ``zenodo_manifest.json`` (``uploaded_at`` within
    the window, ``*_error`` keys excluded) — the only authoritative
    "bytes actually committed" signal; peers' success INFO never reaches
    the merged log.  Failures come from the merged log: per-attempt
    ``PUT … failed (attempt k/N)`` lines (``final`` = k == N),
    ``Zenodo network — re-queued`` KG deferrals and
    ``zenodo_lock … acquire timeout`` leaseless proceeds.  Pairs with
    ``zenodo_circuit:`` (which only knows *that* peers failed) so an
    operator can tell "degraded but still committing 8 GB/h" from
    "nothing lands".  TTL-cached.
    """
    import re as _re
    now = time.time()
    if now - _ZENODO_UPLOAD_HEALTH_CACHE['t'] < ttl:
        return _ZENODO_UPLOAD_HEALTH_CACHE['v']
    v = {'hours': hours, 'ok_files': 0, 'ok_bytes': 0, 'ok_files_24h': 0,
         'ok_bytes_24h': 0, 'put_fail': 0, 'put_final': 0, 'requeued': 0,
         'lock_timeouts': 0, 'wd_aborts': 0, 'peers_fail': set(), 'peers_ok': set()}
    cutoff_dt = datetime.now(timezone.utc) - timedelta(hours=hours)
    cutoff_24 = datetime.now(timezone.utc) - timedelta(hours=24)
    cutoff = cutoff_dt.isoformat()
    try:
        _m = json.loads(Path('data/austria_processor/zenodo_manifest.json').read_text())
        for k, e in (_m.get('entries') or {}).items():
            if not isinstance(e, dict) or k.endswith('_error'):
                continue
            ts = e.get('uploaded_at') or ''
            try:
                dt = datetime.fromisoformat(ts.replace('Z', '+00:00'))
            except Exception:
                continue
            if dt >= cutoff_24:
                v['ok_files_24h'] += 1; v['ok_bytes_24h'] += int(e.get('size') or 0)
                if dt >= cutoff_dt:
                    v['ok_files'] += 1; v['ok_bytes'] += int(e.get('size') or 0)
    except Exception:
        pass
    att = _re.compile(r'\(attempt (\d+)/(\d+)\)')
    mult = _re.compile(r'×(\d+)$')
    try:
        with _COMBINED_LOG_PATH.open() as fh:
            for line in fh:
                if 'zenodo' not in line and 'Zenodo' not in line:
                    continue
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if (e.get('ts') or '') < cutoff:
                    continue
                msg = e.get('msg') or ''
                peer = e.get('peer') or '?'
                m = mult.search(msg)
                n = int(m.group(1)) if m else 1
                if 'aborted by throughput watchdog' in msg:
                    v['wd_aborts'] += n
                elif 'zenodo_client: PUT' in msg and ('failed' in msg or 'error' in msg):
                    v['put_fail'] += n; v['peers_fail'].add(peer)
                    a = att.search(msg)
                    if a and a.group(1) == a.group(2):
                        v['put_final'] += n
                elif 'Zenodo network — re-queued' in msg:
                    v['requeued'] += n; v['peers_fail'].add(peer)
                elif 'zenodo_lock' in msg and 'acquire timeout' in msg:
                    v['lock_timeouts'] += n
    except FileNotFoundError:
        pass
    except Exception:
        log.exception('zenodo upload health scan failed')
    for k in ('peers_fail', 'peers_ok'):
        v[k] = sorted(v[k])
    _ZENODO_UPLOAD_HEALTH_CACHE.update(t=now, v=v)
    return v


def _openeo_health(hours: float = 1.0, ttl: float = 60.0) -> dict:
    """Fleet openEO sync-path health from the merged log (last *hours*).

    Counts per peer: ``NDVI … Read timed out`` month failures,
    ``openEO sync path slow`` split-mode arms, ``Upstream-stress
    cascade`` KG deferrals and ``mosaicked N/4 quadrants`` successes.
    Rendered as the ``openeo:`` line in ``/process.txt`` so an operator
    can tell "openEO slow, split mode coping" from "openEO down, KGs
    being deferred" without grepping. TTL-cached.
    """
    import re as _re
    now = time.time()
    if now - _OPENEO_HEALTH_CACHE['t'] < ttl:
        return _OPENEO_HEALTH_CACHE['v']
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    mult = _re.compile(r'×(\d+)$')
    v = {'timeouts': 0, 'split_arms': 0, 'cascades': 0, 'defers': 0,
         'quad_ok': 0, 'months_ok': 0, 'burned_s': 0,
         'peers_timeout': set(), 'peers_split': set(),
         'peers_cascade': set(), 'peers_defer': set(), 'peers_ok': set(),
         'hours': hours}
    to_re = _re.compile(r'read timeout=(\d+)')
    try:
        with _COMBINED_LOG_PATH.open() as fh:
            for line in fh:
                if 'openeo' not in line and 'openEO' not in line \
                        and 'Upstream-stress' not in line and 'quadrants' not in line \
                        and 'Copernicus throttle' not in line \
                        and 'downloaded OK' not in line:
                    continue
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if (e.get('ts') or '') < cutoff:
                    continue
                msg = e.get('msg') or e.get('message') or ''
                peer = e.get('peer') or '?'
                m = mult.search(msg)
                n = int(m.group(1)) if m else 1
                if 'Read timed out' in msg and 'NDVI' in msg:
                    v['timeouts'] += n; v['peers_timeout'].add(peer)
                    _tm = to_re.search(msg)
                    v['burned_s'] += n * (int(_tm.group(1)) if _tm else 240)
                elif 'downloaded OK' in msg and 'NDVI' in msg:
                    # copernicus._relay_info month success (2c51c80+)
                    v['months_ok'] += n; v['peers_ok'].add(peer)
                elif 'openEO sync path slow' in msg:
                    v['split_arms'] += n; v['peers_split'].add(peer)
                elif 'Upstream-stress cascade' in msg:
                    v['cascades'] += n; v['peers_cascade'].add(peer)
                elif 'due to Copernicus throttle' in msg or \
                        ('aborting after tile' in msg and 'Copernicus batch/server failure' in msg):
                    # austria_processor "aborting after tile i/n due to
                    # Copernicus throttle" — the KG was ACTUALLY deferred.
                    # `cascades` alone only proves copernicus raised; a
                    # swallowing caller (ndvi_harmonics, pre 1a0017e) made
                    # that count lie for a whole day.
                    v['defers'] += n; v['peers_defer'].add(peer)
                elif 'mosaicked' in msg and 'quadrants' in msg:
                    v['quad_ok'] += n
    except FileNotFoundError:
        pass
    except Exception:
        log.exception('openeo health scan failed')
    for k in ('peers_timeout', 'peers_split', 'peers_cascade', 'peers_defer',
              'peers_ok'):
        v[k] = sorted(v[k])
    _OPENEO_HEALTH_CACHE.update(t=now, v=v)
    return v


@app.route('/process.txt')
@app.route('/api/v1/dashboard.txt')
def process_txt():
    """Token-cheap, text-only dashboard for agents (and quick eyeballs).

    Renders the *same* live state as ``/process.html`` — director
    summary, peer roster (one peer per line, fixed-width columns), the
    merged 24h log filtered to the most useful slice, current Zenodo
    upload state, recent failures, top of priority queue — in a
    monospace ASCII layout that costs <10x fewer tokens to ingest than
    the JS-rendered HTML page.

    Query params:
      ``log``    int, number of merged-log lines to include (default 60,
                 max 500). Newest first.
      ``warn``   ``1`` to filter the log to warnings + errors only.
      ``hidden`` ``1`` to include stopped/idle/complete peers (off by
                 default; attention-state peers are always shown).
      ``peer``   substring filter on peer id (applies to roster + log).
      ``q``      free-text substring filter on log msg.
      ``hours``  float, look back this many hours into the persistent
                 log (live 24h ring + per-day gzipped archive in
                 ``data/log_archive/``). Default 24. Use e.g. ``hours=168``
                 (7d) to mine the long-term forensic record.
    """
    import time as _t
    if request.args.get('help') in ('1', 'true', 'yes'):
        return Response(
            '# /process.txt query params\n'
            'log=N      merged-log lines (default 60, max 500; 0 = suppress '
            'block + skip disk read)\n'
            'warn=1     log restricted to warnings + errors\n'
            'hidden=1   include stopped/idle/complete peers in roster\n'
            'attn=1     roster collapsed to attention-state peers only\n'
            'roster=0   drop the peer table entirely\n'
            'creds=1    full per-credential listing incl. 7d per-day s/e '
            'sparklines (default: histogram + rows for held/unhealthy only)\n'
            'bw=1       show bandwidth telemetry (fleet_bw/bw_learn lines, '
            'roster bw columns + canary extras). Off by default — the '
            'fleet is no longer bandwidth-constrained\n'
            'uploads=1  full active-upload table (default: one summary line; '
            'the roster step column already shows who is uploading)\n'
            'peer=X     substring filter on peer id (roster + log)\n'
            'q=X        substring filter on log msg body\n'
            'hours=H    log lookback (default 24; >24 reads per-day gzipped '
            'archive in data/log_archive/)\n'
            'stall=N    stalled/partial product-triple rows under zen_stall: '
            '(default: only action-needed rows — GAP + orphan*; '
            'stall=N shows up to N rows of all kinds, max 100, '
            '0 = summary only)\n'
            'verbose=1  keep GDAL/bev_retry chatter + full-length log msgs '
            '(default: noise hidden, msgs capped at 220 chars, consecutive '
            'duplicates collapsed as \xd7N)\n'
            'sweep=N    sliver-sweep drill-down: one row per swept parent '
            '(done -> confirmed/posted/queued, unswept/held units + '
            'the openEO cells they wait for); implies roster=0&log=0\n'
            'qc=N       QC ledger drill-down: the N worst products (fault '
            'classes, open rows, WHEN: upload / v1 build / peer / sidecar '
            're-reads) with their manifest keys; qc=<manifest key or product '
            'code> = every ledger row behind that key; implies roster=0&log=0 '
            '(qc_ledger.py, docs/qc-lessons.md)\n'
            'greenfix=N green-fix override drill-down: fixed/confirmed/queued '
            'parents, budget, oldest unconfirmed rows; implies roster=0&log=0\n'
            '\n'
            '# cheap combos\n'
            'roster=0&log=0   banner + fleet lines only (~3k tokens)\n'
            'attn=1&warn=1    triage view\n'
            'warn=1&log=120   read the warn_top(1h) clusters in context\n'
            '\n'
            '# structured equivalents\n'
            '/api/v1/director/status, /api/v1/director/log/history?hours=H\n'
            '\n'
            '# sections\n'
            'health/director/throttle banners \xb7 bev_pause \xb7 ip_pools \xb7 '
            'progress \xb7 zenodo \xb7 fleet_bw/bw_learn \xb7 fleet_proxy \xb7 '
            'chkpt_registry \xb7 fleet_cpu/pools \xb7 versions/rollout \xb7 '
            'copernicus credentials \xb7 frontier plan \xb7 peer roster \xb7 '
            'disk pressure \xb7 director events \xb7 recent failures \xb7 '
            'priority queue \xb7 merged log\n',
            mimetype='text/plain; charset=utf-8')
    try:
        nlog = max(0, min(500, int(request.args.get('log', '60'))))
    except ValueError:
        nlog = 60
    warn_only = request.args.get('warn') in ('1', 'true', 'yes')
    show_hidden = request.args.get('hidden') in ('1', 'true', 'yes')
    # ``verbose=1`` opts BACK IN to the GDAL-internal / bev_retry per-attempt
    # chatter (the "BEV is flaky today" noise). Default is filtered — those
    # lines are pure proxy-lane churn that resolves on its own, and they
    # otherwise dominate the log on bad-upstream days.
    verbose = request.args.get('verbose') in ('1', 'true', 'yes')
    # attn=1: collapse the roster to attention-state peers only (offline,
    #   needs-update, stale, paused, parked-mid-KG). The interesting rows
    #   are otherwise buried under dozens of near-identical CACHE peers.
    # roster=0: drop the peer table entirely (director/health/log only).
    # log=0: drop the merged-log block (fleet+peer state only).
    attn_only = request.args.get('attn') in ('1', 'true', 'yes')
    show_roster = request.args.get('roster') not in ('0', 'false', 'no')
    # creds=1: full per-credential listing (all 100+ rows). Default is a
    #   compact view: health histogram + detail rows only for creds that
    #   are held by a frontier, used in the last 24h, or unhealthy.
    creds_full = request.args.get('creds') in ('1', 'true', 'yes')
    # bw=1: bandwidth telemetry (fleet_bw / bw_learn lines, roster bw
    #   columns, canary extras). Hidden by default since Sep 2026 — the
    #   fleet is no longer bandwidth-constrained and the columns were
    #   ~0% / 0.0/200G noise on every roster row.
    show_bw = request.args.get('bw') in ('1', 'true', 'yes')
    # uploads=1: full per-peer active-upload table. Default is a single
    #   summary line (the roster's step column already carries it).
    uploads_full = request.args.get('uploads') in ('1', 'true', 'yes')
    peer_q = (request.args.get('peer') or '').strip().lower()
    msg_q = (request.args.get('q') or '').strip().lower()
    try:
        hours_back = float(request.args.get('hours', '24') or '24')
    except ValueError:
        hours_back = 24.0
    if hours_back <= 0:
        hours_back = 24.0
    # Focus views (token-cheap subsystem drill-downs, docs/sliver-sweep.md /
    # docs/ne-public-api.md → Green-ground override):
    #   sweep=N    per-parent sliver-sweep rows (done → contrib round-trip,
    #              held/failed units + the cells they wait for); N rows
    #   greenfix=N green-fix override: fixed/confirmed/queued parents + rows
    # Either implies roster=0 and log=0 unless given explicitly.
    def _focus_n(name):
        v = request.args.get(name)
        if v in (None, '', '0', 'false', 'no'):
            return 0
        try:
            return max(1, min(100, int(v)))
        except ValueError:
            return 30
    sweep_n = _focus_n('sweep')
    greenfix_n = _focus_n('greenfix')
    # qc=N → worst products of the QC ledger; qc=<manifest key | code> → its rows
    qc_arg = (request.args.get('qc') or '').strip()[:60]
    if qc_arg in ('0', 'false', 'no'):
        qc_arg = ''
    if sweep_n or greenfix_n or qc_arg:
        if 'roster' not in request.args:
            show_roster = False
        if 'log' not in request.args:
            nlog = 0

    # Render cache: per-worker, keyed on the (effective) query, TTL 10 s.
    # Multiple gunicorn workers each maintain their own cache; the
    # underlying director status is already cross-worker cached so the
    # work avoided here is pure Python text formatting + log scanning.
    _cache_key = (nlog, warn_only, show_hidden, peer_q, msg_q, hours_back,
                  attn_only, show_roster, creds_full, show_bw,
                  uploads_full, verbose, sweep_n, greenfix_n, qc_arg,
                  request.args.get('stall', '10'))
    _now_t = _t.time()
    cache = getattr(process_txt, '_render_cache', None)
    if cache is None:
        cache = {}
        process_txt._render_cache = cache
    cached = cache.get(_cache_key)
    if cached and (_now_t - cached[0]) < 10.0:
        return Response(cached[1], mimetype='text/plain; charset=utf-8',
                        headers={'X-Cache': 'hit'})

    def _short(s, n):
        s = '' if s is None else str(s)
        return s if len(s) <= n else (s[:n - 1] + '…')

    def _hms(seconds):
        try:
            seconds = int(seconds)
        except Exception:
            return '-'
        if seconds < 0:
            return '-'
        d, rem = divmod(seconds, 86400)
        h, rem = divmod(rem, 3600)
        m, _ = divmod(rem, 60)
        if d:
            return f'{d}d{h:02d}h'
        if h:
            return f'{h}h{m:02d}m'
        return f'{m}m'

    class _StopLogRead(Exception):
        """Sentinel: short-circuit the merged-log read when log=0."""

    out = []
    # Signals collected by the sections below; distilled into a one-line
    # ``health:`` banner inserted just under the title so an agent can
    # triage fleet state at a glance without reading the whole dump.
    _health = {}
    now_iso = datetime.now(timezone.utc).isoformat(timespec='seconds')
    out.append(f'# srtm-lidar process dashboard (text) — {now_iso}')

    # --- Director status -----------------------------------------
    try:
        d = pd.get_director().get_status()
    except Exception as e:
        d = {'_error': str(e), 'peers': []}
    mode = d.get('mode', '?')
    active = d.get('active_peer') or '-'
    cap = d.get('capacity_factor')
    cap_s = f'{cap:.2f}' if isinstance(cap, (int, float)) else '?'
    is_dir = 'yes' if d.get('is_director_local') else 'no'
    self_id = d.get('self_id') or '?'
    valid_creds = len(d.get('valid_credentials') or [])
    total_creds = len(d.get('credentials') or [])
    max_par = d.get('max_parallel_frontiers', 0)
    par_active = (d.get('parallel_frontiers_active') or [])
    strips = (d.get('cached_lat_strips') or [])
    aus_strips = (d.get('austria_lat_strips') or [])
    out.append(
        f'director: self={self_id} is_director={is_dir} mode={mode} '
        f'active={active} cap={cap_s} '
        f'creds={valid_creds}/{total_creds} '
        f'parallel={len(par_active)}/{max_par} '
        f'cache_strips={len(strips)}/{len(aus_strips)}'
    )
    # Cells with pending work vs the full Austria grid, plus any cells
    # quarantined by the no-work restart-loop watchdog. A shrinking
    # frontier_cells count is the late-run signal that peers are about
    # to run out of assignable regions.
    try:
        _fc = d.get('frontier_cells')
        _ac = d.get('austria_cells') or []
        if _fc is not None and _ac:
            _bc = d.get('barren_cells') or []
            _line = f'cells: work={len(_fc)}/{len(_ac)}'
            if len(_fc) < len(_ac):
                _dead = [c for c in _ac if list(c) not in [list(x) for x in _fc]]
                _line += ' exhausted=' + ','.join(
                    '%g-%g/%g-%g' % tuple(c) for c in _dead)
            if _bc:
                _line += ' quarantined=' + ','.join(
                    '%g-%g/%g-%g' % tuple(c) for c in _bc)
            out.append(_line)
            if _bc:
                # Make the quarantine self-explanatory for the next
                # agent: who tripped it, when it lifts, how to clear.
                _det = d.get('barren_cells_detail') or []
                _bits = []
                for r in _det:
                    try:
                        _cell = r.get('cell', '?').split('/')
                        _cell = '%s-%s/%s-%s' % tuple(_cell) if len(_cell) == 4 else r.get('cell')
                        _bits.append('%s(by %s, lifts in %dm)' % (
                            _cell, r.get('peer', '?'),
                            int(r.get('expires_in_s', 0)) // 60))
                    except Exception:
                        continue
                out.append(
                    '    quarantined = "no-work restart loop" watchdog: a '
                    'frontier restarted 6x/30min with the same cell plan '
                    'and no progress, so the cells were assumed empty for '
                    '6h. NOT an error state — auto-heals: TTL expiry, or '
                    'released early the moment a cache-only peer records '
                    'a cache miss inside the cell (= proof of pending '
                    'work). Loops on unhealthy peers (disk<6GB / error) '
                    'do not quarantine. Verify with ?q=quarantin ; clear: '
                    'POST /api/v1/director/barren_cells/clear')
                if _bits:
                    out.append('    ' + ' '.join(_bits))
    except Exception:
        pass
    _dorm = d.get('fleet_dormant') or {}
    if _dorm.get('active'):
        _health['dormant'] = _dorm
        out.append(
            f'dormant:  ALL remote peers unreachable since '
            f'{_dorm.get("since", "?")} — director on hold '
            f'(ping mode, probe every 5m; wakes on first peer return)'
        )
    elif _dorm.get('woke_at'):
        out.append(
            f'dormant:  woke {_dorm.get("woke_at")} '
            f'(by {",".join(_dorm.get("woken_by") or [])}; '
            f'was dormant since {_dorm.get("since", "?")})'
        )
    _rc = d.get('run_complete') or {}
    if _rc.get('active'):
        _health['run_complete'] = _rc
        out.append(
            f'run_complete: since {_rc.get("since", "?")} — nothing left to orchestrate '
            f'(KGs, queue, sweep, viewfill, v2 dispatch, repairs clear); director on hold, '
            f'peer fanout + cache_manifest sync suspended; re-checks every 5m, wakes on new work '
            f'(last check {(_rc.get("last_check") or {}).get("at", "?")})'
        )
    elif _rc.get('woke_at'):
        out.append(
            f'run_complete: woke {_rc.get("woke_at")} on {json.dumps(_rc.get("woken_by") or {}, default=str)[:160]} '
            f'(hold since {_rc.get("since", "?")})'
        )
    elif (_rc.get('last_check') or {}).get('open'):
        out.append(
            f'run_complete: not yet — open: {json.dumps(_rc["last_check"]["open"], default=str)[:200]} '
            f'(checked {_rc["last_check"].get("at", "?")})'
        )
    sh = d.get('shadow_peer')
    if sh:
        _sp_ts = d.get('shadow_last_push_ts') or 0
        try:
            _sp_age = _hms(int(_t.time() - float(_sp_ts))) if _sp_ts else '-'
        except Exception:
            _sp_age = '-'
        out.append(
            f'shadow:   {sh} ok={d.get("shadow_last_push_ok")} '
            f'push_age={_sp_age}'
            + (f' kind={d.get("shadow_last_push_kind")}'
               if d.get('shadow_last_push_kind') else '')
            + (f' raw={int(d["shadow_last_push_bytes"]) // 1024}KB'
               if d.get('shadow_last_push_bytes') else '')
            + (f' log_delta={d["shadow_log_delta_last"].get("sent", 0)}'
               if isinstance(d.get('shadow_log_delta_last'), dict) else '')
        )
    # --- Edge reachability (out-of-band probe of our public URL) ---
    _ep = d.get('edge_probe') or {}
    if _ep.get('last'):
        _ok = sum(1 for x in _ep['last'] if x.get('ok'))
        _line = (f'edge:     public URL reachable from peers {_ok}/{len(_ep["last"])} '
                 f'(last: ' + ' '.join(
                     f'{x.get("peer")}={"ok" if x.get("ok") else "FAIL"}'
                     for x in _ep['last'][-4:]) + ')')
        if _ep.get('unreachable_since'):
            _health['edge_unreachable'] = _ep
            _line += (f' UNREACHABLE since {_ep["unreachable_since"]} '
                      f'consec_fail={_ep.get("consecutive_fail", 0)}')
        out.append(_line)

    # --- Cache conveyor (frontier → cache-only pipeline) ---------
    # cache_ready=0 with many eligible peers idle = frontier-starved
    # fleet (the July 2026 CDSE outage read exactly like this). One
    # line answers "why are N peers idle?" without pulling JSON.
    try:
        _cr = d.get('cache_ready_kgs')
        _cr_n = len(_cr) if isinstance(_cr, (list, dict)) else (_cr or 0)
        out.append(
            f'cache_pipeline: ready_kgs={_cr_n} '
            f'running={d.get("cache_only_running", "-")}'
            f'/{d.get("max_cache_only_peers", "-")}max '
            f'eligible={d.get("cache_only_eligible", "-")} '
            f'miss_count={d.get("cache_miss_count", "-")}'
        )
    except Exception:
        pass

    # --- Throttle / director efficiency history ------------------
    # capacity_history is a ~2h ring (240 × 30s ticks) persisted via
    # director_state.json so it survives handover + both gunicorn
    # workers. Surface a compact summary here so an offline forensic
    # read (process.txt mining) tells you *why* the director ran at
    # whatever capacity it did: which upstream was loud (BEV/Zen/Cop)
    # AND how much CPU the host actually had (steal).
    try:
        hist = d.get('capacity_history') or []
        comp = d.get('capacity_components') or {}
        if hist:
            def _stats(key):
                # Only consider entries that actually carry the key —
                # pre-2026-05-19 history written before the steal/cpu
                # fields existed must not contaminate the min/med with
                # 0.0 placeholders. The director emits a per-entry
                # `v>=1` marker for records that carry real stl/cpu;
                # for the steal/cpu keys we require it. Other keys
                # (f / bev / zen / cop) are present in every entry.
                _gated = key in ('stl', 'cpu')
                vals = [float(e[key]) for e in hist
                        if isinstance(e, dict) and key in e
                        and isinstance(e[key], (int, float))
                        and (not _gated or (e.get('v') or 0) >= 1)]
                if not vals:
                    return None
                vals_s = sorted(vals)
                n = len(vals_s)
                med = (vals_s[n // 2] if n % 2
                        else (vals_s[n // 2 - 1] + vals_s[n // 2]) / 2)
                return (vals_s[0], med, vals_s[-1], vals[-1], len(vals))
            span_min = max(1, (int(hist[-1].get('t') or 0)
                                - int(hist[0].get('t') or 0)) // 60)
            f_s = _stats('f')
            stl_s = _stats('stl')
            cpu_s = _stats('cpu')
            b_s = _stats('bev')
            z_s = _stats('zen')
            c_s = _stats('cop')
            # cur values come from comp where available (more recent
            # than the last history sample).
            r_now = comp.get('rates') or {}
            steal_now = comp.get('steal_median')
            steal_n = comp.get('steal_n') or 0
            cpu_now = comp.get('cpu_factor', 1.0)
            parts = [f'throttle: window={span_min}m n={len(hist)}']
            if f_s:
                parts.append(
                    f'cap_factor: now={f_s[3]:.2f} '
                    f'min/med/max={f_s[0]:.2f}/{f_s[1]:.2f}/{f_s[2]:.2f}')
            if stl_s:
                _sn = f'{steal_now:.0f}%' if isinstance(steal_now, (int, float)) else '?'
                _cov = '' if stl_s[4] == len(hist) else f'/{stl_s[4]}'
                parts.append(
                    f'steal_med: now={_sn}(n={steal_n}) '
                    f'min/med/max={stl_s[0]:.0f}/{stl_s[1]:.0f}/{stl_s[2]:.0f}%'
                    f'{_cov}')
            if cpu_s:
                parts.append(
                    f'cpu_factor: now={cpu_now:.2f} '
                    f'min/med={cpu_s[0]:.2f}/{cpu_s[1]:.2f}')
            if b_s:
                parts.append(
                    f'warns/min B={float(r_now.get("bev", 0) or 0):.1f}(max={b_s[2]:.1f}) '
                    f'Z={float(r_now.get("zenodo", 0) or 0):.1f}(max={z_s[2]:.1f}) '
                    f'C={float(r_now.get("copernicus", 0) or 0):.1f}(max={c_s[2]:.1f})')
            # KG-outcome rate (v>=2 entries only). Cumulative
            # counters → delta/window → per-hour rate. Surfaces the
            # KG-permanent-failure and partial-completion throughput
            # so a future BEV outage's downstream impact is visible
            # right next to the upstream warning rates that caused it.
            try:
                v2 = [e for e in hist
                      if isinstance(e, dict) and (e.get('v') or 0) >= 2]
                if len(v2) >= 2:
                    t0 = int(v2[0].get('t') or 0)
                    tN = int(v2[-1].get('t') or 0)
                    win_h = max(1e-6, (tN - t0) / 3600.0)
                    fk0 = int(v2[0].get('fk') or 0)
                    fkN = int(v2[-1].get('fk') or 0)
                    pk0 = int(v2[0].get('pk') or 0)
                    pkN = int(v2[-1].get('pk') or 0)
                    d_fk = max(0, fkN - fk0)
                    d_pk = max(0, pkN - pk0)
                    _health['kg_fail'] = {'fk_per_h': d_fk / win_h,
                                          'pk_per_h': d_pk / win_h}
                    parts.append(
                        f'kg_outcome: failed={fkN}(+{d_fk}, '
                        f'{d_fk/win_h:.2f}/h) partial={pkN}(+{d_pk}, '
                        f'{d_pk/win_h:.2f}/h) over {win_h*60:.0f}m')
            except Exception:
                pass
            # Render as two lines so the dashboard text wraps cleanly.
            out.append(parts[0] + ' · ' + ' · '.join(parts[1:3] if len(parts) >= 3 else parts[1:]))
            if len(parts) > 3:
                out.append('          ' + ' · '.join(parts[3:]))
    except Exception:
        log.exception('process.txt throttle block failed')

    # --- openEO sync-path health (1h, from merged log) -----------
    try:
        _oh = _openeo_health()
        if _oh.get('timeouts') or _oh.get('split_arms') or _oh.get('cascades') \
                or _oh.get('months_ok'):
            _ok, _to = _oh.get('months_ok', 0), _oh['timeouts']
            _state = ('DEGRADED — KGs being deferred' if _oh.get('defers')
                      else 'DEGRADED — cascades NOT deferring (check swallow)'
                      if _oh['cascades']
                      else 'SLOW — quadrant split mode' if _oh['split_arms']
                      else 'timeouts' if _to
                      else 'OK')
            if _ok and _to and _ok >= _to:
                _state += ' (serving: more months OK than timed out)'
            try:
                import copernicus as _cop_mod
                _tos = (f"{_cop_mod._MONTH_SYNC_TIMEOUT_FULL}/"
                        f"{_cop_mod._MONTH_SYNC_TIMEOUT_QUAD}s")
            except Exception:
                _tos = '?'
            out.append(
                f"openeo:   {_state} · 1h: months_ok={_ok} (peers={len(_oh.get('peers_ok', []))}) "
                f"month_timeouts={_to} (≈{_oh.get('burned_s', 0) // 60}min burned, "
                f"peers={len(_oh['peers_timeout'])}) "
                f"split_arms={_oh['split_arms']} quad_mosaics_ok={_oh['quad_ok']} "
                f"cascades={_oh['cascades']} kg_defers={_oh.get('defers', 0)}"
                + (f" [{','.join(_oh['peers_cascade'][:6])}]" if _oh['peers_cascade'] else '')
                + f" · sync_timeout full/quad={_tos} (months_ok/quad_ok need ≥2c51c80 peers)"
                + " · debug: ?q=openeo&warn=1"
            )
    except Exception:
        log.exception('process.txt openeo line failed')

    # --- BEV outage state + IP-pool egress ---------------------
    # Surfaced compactly so an agent curl-ing process.txt can see at
    # a glance whether the fleet is in a BEV-outage cooldown and which
    # egress /24 (if any) is currently being shaped/blocked. Also
    # combines IP-pool aggregation with the steal signal so the same
    # line tells you whether a /24 is network-shaped (high wpm) or
    # hypervisor-contended (high steal) — the two flavours of "this
    # pool is unhealthy".
    try:
        from datetime import datetime as _dt
        bp = d.get('bev_pause') or {}
        if bp.get('active'):
            try:
                _u = _dt.fromisoformat(bp.get('until') or '')
                _rem = max(0, int((_u - _dt.now(_u.tzinfo)).total_seconds()))
            except Exception:
                _rem = int(bp.get('cooldown_s') or 0)
            _scope = bp.get('scope') or 'fleet'
            _pool_tag = f' pool={bp.get("pool")}' if _scope == 'pool' else ''
            out.append(
                f'bev_pause: ACTIVE scope={_scope}{_pool_tag} '
                f'level={bp.get("level")}/4 remaining={_hms(_rem)} '
                f'since={bp.get("since") or "?"} '
                f'reason={bp.get("reason") or "?"}'
            )
        else:
            _last_up = bp.get('last_unpause_ts')
            _prev_level = bp.get('level')
            if _last_up and _prev_level:
                _age = int(max(0, time.time() - float(_last_up)))
                out.append(
                    f'bev_pause: clear (last unpause {_hms(_age)} ago, '
                    f'prev level {_prev_level}/4 — escalates within 48h)'
                )

        # Recent pause-event history (24h ring). Show up to 6 most-
        # recent events as a single compact line so the agent gets a
        # picture of pool flapping over the last day without parsing
        # the full director_state.json.
        bph = d.get('bev_pause_history') or []
        if bph:
            evs = bph[-6:]
            parts = []
            for ev in evs:
                _scope = ev.get('scope') or 'fleet'
                _pool = ev.get('pool')
                _lvl = ev.get('level')
                _since = ev.get('since') or ''
                # Compact HH:MM-HH:MM (UTC) span.
                _from = _since.split('T')[-1][:5] if 'T' in _since else '?'
                _end = (ev.get('ended') or '').split('T')[-1][:5] or '?'
                _why = (ev.get('end_reason') or '').replace('cooldown', 'cd')
                _tag = (f'{_scope}={_pool}'
                        if _scope == 'pool' and _pool else _scope)
                parts.append(
                    f'{_tag}/L{_lvl}/{_from}-{_end}({_why})'
                )
            out.append('bev_pause_history: ' + ' · '.join(parts))

        pools = d.get('ip_pools') or {}
        if pools:
            # Sort by avg_wpm desc so the noisiest pool shows first.
            items = sorted(pools.items(),
                           key=lambda kv: -float(kv[1].get('avg_wpm') or 0))
            parts = []
            for key, v in items[:6]:  # top 6 pools is plenty
                _avg = float(v.get('avg_wpm') or 0)
                _stl = v.get('steal_med')
                _stl_mx = v.get('steal_max')
                _stl_tag = ''
                if isinstance(_stl, (int, float)):
                    if (isinstance(_stl_mx, (int, float))
                            and float(_stl_mx) >= max(15.0, float(_stl) + 5)):
                        _stl_tag = f' stl={_stl:.0f}%(mx={_stl_mx:.0f}%)'
                    else:
                        _stl_tag = f' stl={_stl:.0f}%'
                _parked = int(v.get('parked') or 0)
                _pk_tag = ''
                if _parked:
                    _by = v.get('parked_by_reason') or {}
                    # Compact "3p(bev_pool=2,steal=1)" style. Skip the
                    # breakdown if there's only one reason.
                    if len(_by) == 1:
                        _r = next(iter(_by.keys()))
                        _pk_tag = f' parked={_parked}({_r})'
                    elif _by:
                        _breakdown = ','.join(
                            f'{r}={c}' for r, c in sorted(_by.items()))
                        _pk_tag = f' parked={_parked}({_breakdown})'
                    else:
                        _pk_tag = f' parked={_parked}'
                parts.append(
                    f'{key}:n={v.get("n")} avg={_avg:.1f}wpm{_stl_tag}{_pk_tag}'
                )
            out.append('ip_pools: ' + ' · '.join(parts))

        # 24h per-pool peak (from ip_pools_history). One line summarising
        # which pools had the worst BEV moments in the last 24h, plus
        # peak steal. Skips pools that never went above ~1 wpm AND
        # ~10% steal so quiet pools don't clutter the line.
        iph = d.get('ip_pools_history') or []
        if iph:
            agg: dict = {}
            for sample in iph:
                for key, v in (sample.get('pools') or {}).items():
                    a = agg.setdefault(
                        key, {'wpm_max': 0.0, 'wpm_sum': 0.0,
                              'stl_max': 0.0, 'pk_max': 0, 'n': 0})
                    _w = float(v.get('avg_wpm') or 0)
                    if _w > a['wpm_max']:
                        a['wpm_max'] = _w
                    a['wpm_sum'] += _w
                    _s = v.get('steal_med')
                    if isinstance(_s, (int, float)) and _s > a['stl_max']:
                        a['stl_max'] = float(_s)
                    _pk = int(v.get('parked') or 0)
                    if _pk > a['pk_max']:
                        a['pk_max'] = _pk
                    a['n'] += 1
            if agg:
                items = sorted(
                    agg.items(),
                    key=lambda kv: (-kv[1]['wpm_max'], -kv[1]['stl_max'],
                                    -kv[1]['pk_max']),
                )
                pp = []
                for key, a in items[:6]:
                    if (a['wpm_max'] < 1.0 and a['stl_max'] < 10
                            and a['pk_max'] == 0):
                        continue
                    _avg = a['wpm_sum'] / max(1, a['n'])
                    _pk_tag = (f' parked_peak={a["pk_max"]}'
                               if a['pk_max'] else '')
                    pp.append(
                        f'{key}:peak={a["wpm_max"]:.1f}wpm '
                        f'avg={_avg:.1f}wpm stl_peak={a["stl_max"]:.0f}%'
                        f'{_pk_tag}'
                    )
                if pp:
                    _span_h = int((iph[-1]['ts'] - iph[0]['ts']) / 3600) \
                        if len(iph) > 1 else 0
                    out.append(
                        f'ip_pools_24h ({_span_h}h, n={len(iph)}): '
                        + ' · '.join(pp)
                    )
    except Exception:
        log.exception('process.txt bev_pause / ip_pools block failed')

    # --- Processing summary --------------------------------------
    try:
        prog_path = Path('data/austria_processor/progress.json')
        prog = json.loads(prog_path.read_text()) if prog_path.exists() else {}
    except Exception:
        prog = {}
    # Source of truth: the search index — one row per PARENT KG, so split
    # blocks (``45631-northeast``) don't double count, and the rate/ETA
    # come from fresh ``_json`` upload timestamps only (v2.1/v2.2 upgrade
    # re-uploads of already-done KGs are reported on the ``v2:`` line and
    # must NOT inflate fresh-completion progress — before this, the
    # ``progress:`` rate mirrored the upgrade rate almost exactly).
    # ``total_kgs`` in progress.json reflects the *current run* (often 1
    # for the primary's parked director job), NOT the fleet → kg_universe.expected_total().
    state_p = prog.get('state', '?')
    _ps = None
    try:
        _mfp = Path('data/austria_processor/zenodo_manifest.json')
        _mf = json.loads(_mfp.read_text()) if _mfp.exists() else {}
        _ents = (_mf.get('entries') or {}) if isinstance(_mf, dict) else {}
        _ps = si.get_index().progress_summary(_ents)
    except Exception:
        log.exception('process.txt progress_summary failed')
    if _ps:
        db_done = _ps['done']
        total_kgs = _ps['total']
        rate_h = _ps['rate_per_h']
        eta_s = _ps['eta_s']
        win_n = _ps['window_n']
        src_tag = '' if _ps.get('source') == 'index' else f" src={_ps.get('source')}"
    else:
        try:
            db_done = len({c.split('-', 1)[0] for c in _get_completed_kgs()})
        except Exception:
            db_done = prog.get('completed') or 0
        run_total = prog.get('total_kgs') or 0
        total_kgs = _kg_universe.expected_total() if (0 < run_total < 200 or run_total > _kg_universe.KG_TOTAL) else (run_total or _kg_universe.expected_total())
        rate_h = prog.get('rate_kgs_per_hour') or 0
        eta_s = prog.get('eta_seconds') or 0
        win_n = 0
        src_tag = ' src=progress.json'
    pct = (db_done / total_kgs * 100.0) if total_kgs else 0.0
    win_tag = f' (last {win_n} fresh uploads)' if win_n else ''
    out.append(
        f'progress: done={db_done}/{total_kgs} '
        f'({pct:.1f}%) rate={rate_h:.2f}/h eta={_hms(eta_s)} '
        f'failed={len(prog.get("failed_kgs") or [])}{win_tag}{src_tag}'
        f' · primary_proc={state_p} (parked by design)'
    )
    _health['progress'] = {'pct': pct, 'rate': rate_h,
                           'eta': eta_s, 'done': db_done,
                           'total': total_kgs}
    if _ps:
        _v2p = _ps['v2']
        _bv = ' '.join(f'{k}={v}' for k, v in _v2p['by_version'].items())
        out.append(
            f'products: by_version[{_bv}] current={_v2p["current_version"]} '
            f'at_current={_v2p["upgraded_current"]}/{total_kgs} '
            f'stale_v2={_v2p["stale_total"]} (re-upgrade pending) '
            f'v1_only={db_done - _v2p["upgraded_any"]}'
        )
        _health['v2'] = _v2p

    # --- Zenodo manifest summary ---------------------------------
    try:
        mf_path = Path('data/austria_processor/zenodo_manifest.json')
        mf = json.loads(mf_path.read_text()) if mf_path.exists() else {}
    except Exception:
        mf = {}
    # Manifest schema: {entries: {key: {depo_id, size, ...}}}.
    # `*_error` keys are retry markers — exclude from totals (matches
    # /api/v1/processing/manifest + the process.html badge logic).
    entries = mf.get('entries') or {} if isinstance(mf, dict) else {}
    real = {k: v for k, v in entries.items() if not k.endswith('_error')}
    n_files = len(real)
    total_b = 0
    kg_codes = set()
    depos = set()
    for k, e in real.items():
        try:
            total_b += int(e.get('size') or 0)
        except Exception:
            pass
        kg_codes.add(k.split('_')[0].split('-')[0])
        if e.get('depo_id'):
            depos.add(e['depo_id'])
    depo_s = (f'depo={next(iter(depos))}' if len(depos) == 1
              else (f'depos={len(depos)}' if depos else 'depo=-'))
    out.append(
        f'zenodo:   kgs_uploaded={len(kg_codes)} files={n_files} '
        f'bytes={total_b/1e9:.2f}GB {depo_s}'
    )
    # --- Stalled / partial product triples (mirrors process.html chips) --
    # A code is *done* when json + full_gpkg + light_gpkg are all
    # committed; *partial* while something is missing and the first
    # product is < 48h old (in flight); *stalled* past 48h. "Went
    # stale" is DERIVED (first_upload + 48h) so no history ring or
    # tombstones are needed; failed/partial EVENT-rate history already
    # lives in capacity_history (fk/pk -> kg_outcome line above).
    # Each row carries a pickup verdict from the coverage oracle:
    #   hole+queued  parent bbox uncovered AND in retry_queue -> imminent
    #   hole         parent bbox uncovered -> auto-repicked by the
    #                pending sweep at next processor start (no action)
    #   orphan       coverage OK, code itself has no _json (old-split
    #                residue / superseded block) -> NEVER auto-repicked;
    #                cosmetic unless products are wanted per-code
    #   requeued     coverage OK but the code sits in retry_queue with a
    #                keep_products tombstone (v2_regen / operator) -> the
    #                re-run replaces the products in place; auto
    #   v2heal       own _json + _full_gpkg, light missing -> healed by
    #                the v2 upgrade fill (ranked first); 'v2heal!' = the
    #                code is struck out fleet-wide (v2_strikes_fleet.json)
    #                so NOTHING dispatches it until the strike amnesty
    #                (v2_verify.py changed / 14 d) or an operator clear.
    #                Lost-but-landed uploads (file on Zenodo, record never
    #                written) are re-adopted by the director's lost-upload
    #                reconciler (peer_director._adopt_lost_uploads).
    #   orphan*      coverage OK and this code's own _json is LOAD-
    #                BEARING (excluding it leaves a coverage hole) but
    #                GPKG(s) missing -> the oracle prunes it from every
    #                queue, so it will NEVER requeue on its own; needs
    #                the manual re-queue recipe in AGENTS.md
    #                (tombstone-aware POST /processing/queue).
    #                Codes whose own _json is REDUNDANT (parent bbox
    #                still covered without it -> split-window-drift
    #                residue, superseded by current-layout blocks) are
    #                legitimate leftovers: counted as drift in the
    #                summary, suppressed from the row list. Likewise
    #                out_of_coverage jsons (block fully outside BEV
    #                LiDAR, e.g. high-Alps border blocks): no GPKG will
    #                ever exist by design -> counted as ooc, suppressed.
    # ?stall=N rows (default: only action-needed rows — GAP + orphan*;
    # explicit stall=N lists all kinds up to N, max 100, 0 = summary only).
    _stall_arg = request.args.get('stall')
    try:
        _stall_lim = max(0, min(int(_stall_arg), 100)) \
            if _stall_arg is not None else 100
    except Exception:
        _stall_arg, _stall_lim = None, 100
    try:
        _sv = getattr(process_txt, '_stall_view', None)
        _mf_mt = int(mf_path.stat().st_mtime) if mf_path.exists() else 0
        if not _sv or _sv.get('mt') != _mf_mt or \
                _t.time() - _sv.get('ts', 0) > 300:
            import re as _re
            _PRODS = ('json', 'full_gpkg', 'light_gpkg')
            # v2 products: a fresh v2 KG writes _light_gpkg_v2 instead of
            # _light_gpkg (rasters identical, so no second full GPKG) —
            # accept it as the light leg of the triple. _json_v2 is an
            # add-on (upgrade or fresh), never part of the triple.
            _rx = _re.compile(
                r'^(\d+(?:-[a-z][-a-z0-9]*)?)_(json|full_gpkg|light_gpkg|light_gpkg_v2)$')
            from kg_splitter import is_sweep_code as _is_sweep_code
            _trip = {}
            for k, e in real.items():
                m = _rx.match(k)
                if not m:
                    continue
                c, prod = m.groups()
                if _is_sweep_code(c):
                    continue   # sliver-sweep add-on: light_v2 + json_v2 only, by design
                if str(e.get('status') or '') == 'removed' or \
                        not int(e.get('size') or 0):
                    continue   # retired record (stale_blocks / legacy) = absent
                if prod == 'light_gpkg_v2':
                    prod = 'light_gpkg'
                g = _trip.setdefault(c, {'p': set(), 'first': None,
                                         'last': 0})
                g['p'].add(prod)
                ts = e.get('uploaded_at')
                if ts:
                    try:
                        tt = datetime.fromisoformat(
                            ts.replace('Z', '+00:00')).timestamp()
                        if g['first'] is None or tt < g['first']:
                            g['first'] = tt
                        if tt > g['last']:
                            g['last'] = tt
                    except Exception:
                        pass
            try:
                _rq = set(json.loads(Path(
                    'data/austria_processor/retry_queue.json').read_text()))
            except Exception:
                _rq = set()
            _now2 = _t.time()
            _cov_cache = {}
            # v2heal is only "auto" while the code can still be dispatched:
            # a fleet-wide strike-out (verify FAIL ×2 across peers) parks it
            # until the strike amnesty (austria_processor._v2_strike_amnesty:
            # v2_verify.py changed, or 14 d) or an operator clear releases it.
            try:
                import peer_director as _pdx
                _struck = _pdx.v2_fleet_struck_out()
            except Exception:
                _struck = set()
            rows = []  # (kind, stale_ts, code, missing, verdict)
            n_settling = 0
            for c, g in _trip.items():
                miss = [p for p in _PRODS if p not in g['p']]
                if not miss:
                    continue
                # Upload sequence still in flight (full -> light -> h3b ->
                # json_v2 -> json takes minutes) or a best-effort
                # /manifest/push was lost and the 5-min peer sync has not
                # backfilled it yet: the primary manifest briefly shows
                # e.g. _json without _full_gpkg. Don't render a scary
                # 'orphan*' for that (seen 2026-10-28, KG 21019).
                if _now2 - g['last'] < 600:
                    n_settling += 1
                    continue
                first = g['first'] or 0
                stale_at = first + 48 * 3600
                kind = 'stalled' if (not first or _now2 >= stale_at) \
                    else 'partial'
                parent = c.split('-')[0]
                if parent not in _cov_cache:
                    try:
                        _cov_cache[parent] = _kg_coverage_complete(
                            parent, real)[0]
                    except Exception:
                        _cov_cache[parent] = True  # conservative: no noise
                if _cov_cache[parent]:
                    verdict = 'orphan'
                    if 'json' in g['p']:
                        # Own _json satisfies the oracle -> never
                        # requeued automatically. Is that json load-
                        # bearing, or drift residue superseded by the
                        # current split layout? Re-run the oracle with
                        # this code's _json excluded.
                        try:
                            _sans = dict(real)
                            _sans.pop(c + '_json', None)
                            _still, _ = _kg_coverage_complete(
                                parent, _sans)
                        except Exception:
                            _still = False  # conservative: surface it
                        if _still:
                            verdict = 'drift'
                        elif c in _rq or parent in _rq:
                            # keep_products re-queue (v2_regen after the
                            # _full_gpkg went missing, or an operator
                            # tombstone-aware POST): the fresh run lands
                            # in place -> auto, nothing to do.
                            verdict = 'requeued'
                        else:
                            # Tiny json + out_of_coverage flag => block
                            # entirely outside BEV LiDAR; GPKGs will
                            # never exist. Legit, suppress as 'ooc'.
                            verdict = 'orphan*'
                            # Own _json + committed _full_gpkg, light
                            # missing: the v2 upgrade heals this (it
                            # writes json_v2 + light_gpkg_v2 straight
                            # from the full GPKG) and the director
                            # ranks such codes FIRST among upgrade
                            # candidates -> auto, no operator action.
                            _fg = real.get(c + '_full_gpkg')
                            if 'light_gpkg' in miss and \
                                    isinstance(_fg, dict) and \
                                    int(_fg.get('size') or 0) > 0 and \
                                    'error' not in str(_fg.get('status', '')):
                                verdict = 'v2heal!' if c in _struck else 'v2heal'
                            try:
                                if int(real[c + '_json'].get('size')
                                       or 0) < 20000:
                                    _jd = json.loads(Path(
                                        'data/austria_processor/json/'
                                        f'{c}.json').read_text())
                                    if _jd.get('out_of_coverage'):
                                        verdict = 'ooc'
                            except Exception:
                                pass
                elif c in _rq or parent in _rq:
                    verdict = 'hole+queued'
                else:
                    # Non-queued hole: normally picked up by the pending
                    # sweep (parent/blocks still schedulable). If the
                    # split layout drifted so that every current-layout
                    # block code is already in completed_codes while the
                    # geometry has a hole, NOTHING will ever schedule it
                    # and it's not in the queue for the director's
                    # wedge-repair either -> label GAP (needs follow-up:
                    # queue it so _repair_split_drift_wedges can act).
                    try:
                        _wed, _ = _split_drift_wedged(parent, real)
                    except Exception:
                        _wed = False
                    verdict = 'GAP' if _wed else 'hole'
                rows.append((kind, stale_at, c, miss, verdict))
            process_txt._stall_view = _sv = {
                'mt': _mf_mt, 'ts': _t.time(), 'rows': rows,
                'settling': n_settling,
                'done': sum(1 for g in _trip.values()
                            if len(g['p']) == 3)}
        rows = _sv['rows']
        n_part = sum(1 for r in rows if r[0] == 'partial')
        n_stal = len(rows) - n_part
        n_hole = sum(1 for r in rows
                     if not r[4].startswith('orphan')
                     and r[4] not in ('drift', 'ooc', 'requeued'))
        n_q = sum(1 for r in rows if r[4] == 'hole+queued')
        n_gap = sum(1 for r in rows if r[4] == 'GAP')
        n_orph_manual = sum(1 for r in rows if r[4] == 'orphan*')
        n_heal = sum(1 for r in rows if r[4].startswith('v2heal'))
        n_requeued = sum(1 for r in rows if r[4] == 'requeued')
        n_heal_struck = sum(1 for r in rows if r[4] == 'v2heal!')
        n_drift = sum(1 for r in rows if r[4] == 'drift')
        n_ooc = sum(1 for r in rows if r[4] == 'ooc')
        out.append(
            f'zen_stall: done={_sv["done"]} partial={n_part} '
            f'stalled={n_stal - n_drift - n_ooc} | holes={n_hole} ({n_q} queued, '
            f'{n_hole - n_q - n_gap} pending-sweep'
            + (f', {n_gap} GAP' if n_gap else '') + ') '
            f'orphans={len(rows) - n_hole - n_drift - n_ooc - n_requeued}'
            + (f' ({n_orph_manual}* never-requeue, manual only)'
               if n_orph_manual else ' (old-split residue)')
            + (f' v2heal={n_heal} (light missing, auto via v2 upgrade'
               + (f'; {n_heal_struck}! struck-out fleet-wide — waits for '
                  f'strike amnesty, or scripts/clear_v2_strikes_fleet.py'
                  if n_heal_struck else '') + ')'
               if n_heal else '')
            + (f' requeued={n_requeued} (keep_products re-run in flight, auto)'
               if n_requeued else '')
            + (f' drift={n_drift}' if n_drift else '')
            + (f' ooc={n_ooc}' if n_ooc else '')
            + (' (suppressed)' if n_drift or n_ooc else '')
            + (f' settling={_sv.get("settling", 0)} (<10 min, upload in flight)'
               if _sv.get('settling') else ''))
        if _stall_lim and rows:
            # partial first (active), then GAPs and never-requeue
            # orphan* rows (both need follow-up), then stalled
            # newest-stale first. drift rows (legit split-window
            # residue) and ooc rows (outside BEV coverage) are
            # suppressed entirely. Default (no ?stall=): token-lean —
            # only rows needing operator action (GAP + orphan*).
            _vis = [r for r in rows if r[4] not in ('drift', 'ooc')]
            if _stall_arg is None:
                _vis = [r for r in _vis if r[4] in ('GAP', 'orphan*', 'v2heal', 'v2heal!')]
            _ord = sorted(_vis, key=lambda r: (
                r[0] != 'partial', r[4] != 'GAP',
                r[4] != 'orphan*', r[4] != 'v2heal!', r[4] != 'v2heal', -r[1]))
            _now3 = _t.time()
            for kind, stale_at, c, miss, verdict in _ord[:_stall_lim]:
                if kind == 'partial':
                    when = f'stale-in={_hms(max(stale_at - _now3, 0))}'
                else:
                    when = ('stale-since=' + datetime.fromtimestamp(
                        stale_at).strftime('%m-%d') if stale_at > 1e9
                        else 'stale-since=?')
                _miss_s = ','.join(m.split('_')[0] for m in miss)
                out.append(
                    f'  {kind:<7} {c:<18} miss={_miss_s:<12} '
                    f'{when:<18} {verdict}')
            if len(_vis) > _stall_lim:
                out.append(f'  … +{len(_vis) - _stall_lim} more '
                           f'(?stall=N, max 100)')
            elif _stall_arg is None and len(_vis) < len(rows):
                out.append(f'  … +{len(rows) - len(_vis)} routine rows '
                           f'hidden (?stall=N to list)')
    except Exception:
        log.exception('process.txt zen_stall block failed')
    # Fleet bandwidth summary (canary-by-default).
    try:
        fb = (d.get('fleet_bw') or {}) if show_bw else {}
        if fb:
            cap_med = fb.get('observed_cap_gb_median')
            cap_min = fb.get('observed_cap_gb_min')
            cap_n = fb.get('observed_cap_gb_count') or 0
            if isinstance(cap_med, (int, float)):
                cap_s = f'wall~{cap_med}GB(min={cap_min},n={cap_n})'
            elif cap_n > 0:
                cap_s = f'wall=? (gathering, {cap_n} quality obs)'
            else:
                cap_s = 'wall=? (no quality obs yet)'
            # Fleet-wide slowdown indicator (DNS-ping equivalent: cheap
            # cross-peer correlation that distinguishes a Zenodo/BEV
            # outage from real per-account shaping).
            try:
                fs = ((d.get('canary_fleet_slowdown') or {}))
                if fs.get('with_canary'):
                    cap_s += (f' · slowdown {fs.get("in_slowdown", 0)}/'
                              f'{fs.get("with_canary", 0)}'
                              + (' [FLEET-WIDE]' if fs.get('fleet_wide') else ''))
            except Exception:
                pass
            _used = fb.get('used_gb', 0) or 0
            _budnom = fb.get('budget_gb_nominal', 0) or 0
            out.append(
                f'fleet_bw: used={_used:.1f}GB '
                f'budget_nominal={_budnom:.0f}GB '
                f'peers={fb.get("peers_enabled", 0)} '
                f'parked={fb.get("peers_parked", 0)} '
                f'next_renew={fb.get("next_renew_in_days", "?")}d '
                f'{cap_s}'
            )
            _health['bw'] = {
                'used': _used, 'nominal': _budnom,
                'parked': fb.get('peers_parked', 0),
                'enabled': fb.get('peers_enabled', 0),
                'next_renew': fb.get('next_renew_in_days'),
                'cap_obs': cap_n,
            }
        # Learned per-peer renew_days (empirical, from observed BW
        # drops). Anchors eligibility math on real cycles instead of
        # the first_seen day-of-month heuristic.
        bl = (d.get('bw_learn') or {}) if show_bw else {}
        if bl:
            obs = bl.get('observed') or []
            by_day = bl.get('by_day') or {}
            by_day_s = ' '.join(
                f'd{k}={v}' for k, v in sorted(by_day.items()))
            recent = obs[:5]
            recent_s = ''
            if recent:
                bits = []
                for e in recent:
                    bits.append(
                        f'{e["peer_id"]}@d{e["day"]}'
                        f'({e["prev_gb"]:.0f}→{e["new_gb"]:.0f}GB)')
                recent_s = ' · recent: ' + ', '.join(bits)
            # Source breakdown: makes it obvious when the
            # ``by_renew_day`` histogram is dominated by first_seen-
            # day fallbacks (i.e. guesses) vs actual learned/override
            # anchors. Without this the dashboard reads as
            # "the fleet has anchors" even when 89/89 peers are
            # guessing off the first_seen day-of-month.
            srcs = bl.get('sources') or {}
            src_order = ('override', 'learned', 'stored',
                         'first_seen', 'global')
            src_s = ' '.join(
                f'{k}={srcs[k]}' for k in src_order
                if srcs.get(k)
            )
            src_tail = f' sources=[{src_s}]' if src_s else ''
            out.append(
                f'bw_learn: peers_with_history={bl.get("peers_with_history", 0)} '
                f'learned={bl.get("peers_learned", 0)} '
                f'by_renew_day=[{by_day_s}]'
                f'{src_tail}'
                f'{recent_s}'
            )
    except Exception:
        log.exception('process.txt fleet_bw block failed')

    # Fleet BEV-proxy-pool summary. Aggregated from the proxy_pool slim
    # dict each peer ships via /api/v1/director/peer_status (~200 B/peer).
    # See bev_proxy.summary() and _fleet_proxy_summary in peer_director.
    try:
        fp = d.get('fleet_proxy') or {}
        if fp and fp.get('peers_reporting'):
            age_med = fp.get('last_refresh_age_min_median')
            age_max = fp.get('last_refresh_age_min_max')
            age_s = ''
            if age_med is not None:
                age_s = f' refresh_age_med={age_med:.0f}m'
                if age_max is not None and age_max > 60:
                    age_s += f' max={age_max:.0f}m'
            ph2 = fp.get('last_phase2_median')
            ph2_s = f' phase2_med={ph2}' if isinstance(ph2, (int, float)) else ''
            no_prx = fp.get('peers_no_proxies') or 0
            no_s = f' no_proxies={no_prx}' if no_prx else ''
            stale = fp.get('peers_stale') or 0
            st_s = f' stale={stale}' if stale else ''
            # Compact history strip (min/med/max across the ring) so
            # an agent grepping process.txt sees trend at a glance.
            hist_s = ''
            try:
                hist = d.get('fleet_proxy_history') or []
                if hist:
                    medians = [int(e.get('md') or 0) for e in hist]
                    nrep = [int(e.get('n') or 0) for e in hist]
                    if medians:
                        span_h = max(
                            0.0,
                            (hist[-1]['t'] - hist[0]['t']) / 3600.0,
                        ) if len(hist) > 1 else 0.0
                        hist_s = (
                            f' hist[{span_h:.1f}h n={len(hist)}'
                            f' med_min={min(medians)}'
                            f' med_med={sorted(medians)[len(medians)//2]}'
                            f' med_max={max(medians)}'
                            f' peers_med={sorted(nrep)[len(nrep)//2]}]'
                        )
            except Exception:
                pass
            out.append(
                f'fleet_proxy: peers={fp.get("peers_reporting", 0)}'
                f' proxies(min/med/max)='
                f'{fp.get("proxies_min", 0)}/'
                f'{fp.get("proxies_median", 0)}/'
                f'{fp.get("proxies_max", 0)}'
                f' total={fp.get("proxies_total", 0)}'
                f'{ph2_s}{age_s}{no_s}{st_s}{hist_s}'
            )
    except Exception:
        log.exception('process.txt fleet_proxy line failed')

    # zenodo_lock line: the :8001 broker's lease table (kg_upload pool +
    # cache-class leases). Since 340f616 kg_upload leases are tracked but
    # unbounded by default (shared_slots=None); a long-idle lease here
    # (idle_s near ttl) means a peer is about to be orphan-reaped.
    try:
        import requests as _rq
        _lk = _rq.get(_BROKER_BASE + '/api/v1/zenodo/lock', timeout=0.8).json()
        _ls = _lk.get('leases') or []
        _byp: dict = {}
        for _l in _ls:
            _k = _l.get('purpose') or '?'
            _byp[_k] = _byp.get(_k, 0) + 1
        _byp_s = ' '.join(f'{k}={v}' for k, v in
                          sorted(_byp.items(), key=lambda kv: -kv[1]))
        _old = max((_l.get('age_s') or 0) for _l in _ls) if _ls else 0
        _idle = max((_l.get('idle_s') or 0) for _l in _ls) if _ls else 0
        _slots = _lk.get('shared_slots')
        _cache = [_l for _l in _ls if _l.get('cls') != 'shared']
        _cache_s = ''
        if _cache:
            _cache_s = ' · cache_held_by=' + ','.join(
                f"{str(_l.get('holder') or '?').replace('srtm-lidar-', '')}"
                f"[{_l.get('purpose')}/{_hms(_l.get('age_s') or 0)}]"
                for _l in _cache[:3])
        out.append(
            f'zenodo_lock: leases={len(_ls)} shared={_lk.get("shared_used", 0)}/'
            f'{_slots if _slots else "∞"} [{_byp_s or "-"}]'
            f' oldest={_hms(_old)} max_idle={_idle:.0f}s/ttl{_lk.get("ttl_s", 0):.0f}s'
            f'{_cache_s}'
        )
    except Exception:
        out.append(f'zenodo_lock: broker unreachable (:{_config.APP_PORT + 1})')

    # zenodo_fetch line: in-flight product downloads (both workers) +
    # recent-hour throughput / ZENODO-SLOW verdict. Structured twin at
    # /api/v1/zenodo/fetches.
    try:
        import zenodo_fetch as _zf
        _zs = _zf.stats()
        if _zs['inflight'] or _zs['recent_1h'] or _zs['recent_1h_failed']:
            out.append(_zf.text_line())
    except Exception:
        log.exception('process.txt zenodo_fetch line failed')

    # v2 rollout line (primary-local: kg_v2_store + manifest + json dir).
    # See v2_ingest.text_line(); structured twin at director/status.v2.
    try:
        import v2_ingest as _v2i
        _v2l = _v2i.text_line(_v2i.status(total_kgs=_kg_universe.expected_total()))
        _dsp = ((d.get('v2') or {}).get('dispatch') or {})
        if _dsp:
            _v2l += (f" · dispatch={len(_dsp.get('assigned') or [])}"
                     f"/{_dsp.get('candidates_total', 0)}cand"
                     f" ({'v24_first' if _dsp.get('v24_first') else 'fill<%s ready' % _dsp.get('fill_below_ready')}, cap {_dsp.get('max_peers')})")
            _fg = _dsp.get('v24_fast') or {}
            if _dsp.get('fast_total') or _fg.get('running'):
                _v2l += (f" · fast_cand={_dsp.get('fast_total', 0)}"
                         f" fast_running={_fg.get('running', 0)}/{_fg.get('max')}"
                         f" (+{_fg.get('new', 0)} new)")
            if _dsp.get('ne_wait'):
                _v2l += f" · ne_wait={_dsp.get('ne_wait')} (built={_dsp.get('ne_built')})"
            _pri = _dsp.get('priority') or []
            if _pri:
                _v2l += (f" · priority_pinned={len(_pri)}"
                         f" [{','.join(map(str, _pri[:6]))}"
                         f"{',…' if len(_pri) > 6 else ''}]")
            _fs = _dsp.get('fleet_strikes') or {}
            if _fs.get('codes'):
                _v2l += (f" · strikes_fleet={_fs.get('codes')}codes"
                         f" struck_out={_fs.get('struck_out')} peers={_fs.get('peers')}")
        out.append(_v2l)
        # v2.4 rollout: legacy-file audit + NE cells lines
        # + primary h3b ingest (docs/v2.4-rollout.md, docs/ne-primary-api.md).
        try:
            import ne_rollout as _ner
            out.extend(_ner.process_txt_lines())
        except Exception as _e:  # noqa: BLE001
            log.debug('process.txt legacy/ne lines: %s', _e)
        try:
            import ne_ingest as _nei
            out.append(_nei.text_line())
        except Exception as _e:  # noqa: BLE001
            log.debug('process.txt ne_ingest line: %s', _e)
        # Real ALS acquisition years per KG / cell (als_years.py): cache
        # backfill progress + newest-year histogram.
        try:
            import als_years as _aly
            out.append(_aly.text_line())
        except Exception as _e:  # noqa: BLE001
            log.debug('process.txt als_years line: %s', _e)
        # Sliver sweep (docs/sliver-sweep.md): bbox revision 2 strips
        # → scan / dispatch / integrate / re-post progress + sweep peers.
        try:
            import sliver_sweep as _sls
            out.extend(_sls.text_lines())
            if sweep_n:
                out.extend(_sls.detail_lines(limit=sweep_n))
        except Exception as _e:  # noqa: BLE001
            log.debug('process.txt sweep lines: %s', _e)
            if sweep_n:
                out.append(f'sweep detail: unavailable ({_e})')
        if greenfix_n:
            try:
                import ne_ingest as _nei2
                out.extend(_nei2.green_fix_lines(limit=greenfix_n))
            except Exception as _e:  # noqa: BLE001
                out.append(f'green_fix detail: unavailable ({_e})')
        # VTC pilot (docs/vct-pilot.md): which peers, bevdirect bandwidth,
        # agreement vs declared, /contrib report outcomes, obs round-trip and
        # split-parent assembly for every pilot KG.
        try:
            import zenodo_meta_refresh as _zmr
            out.append(_zmr.text_line())
        except Exception as _e:  # noqa: BLE001
            log.debug('process.txt meta_refresh line: %s', _e)
        # v2_verify_fails: which gate trips, fleet-wide, last 24h (deduped per
        # code).  Turns "verify_fail=5" into an actionable breakdown + hint.
        try:
            _vf = _v2_verify_fail_histogram()
            if _vf.get('codes'):
                _line = (f"v2_verify_fails(24h): codes={_vf['codes']} rows={_vf['rows']} · "
                         + ' '.join(f"{k}={v}" for k, v in _vf['checks'][:6]))
                _ex = _vf.get('examples') or {}
                if _ex:
                    _line += ' · e.g. ' + ' '.join(f"{k}:{','.join(v[:3])}" for k, v in list(_ex.items())[:3])
                _line += (" · debug: ?q=v2verify&warn=1&log=100 (row carries per-check detail + hint), "
                          "?q=anchor-weak (cross-tile demotions), peer log via director/proxy/log?peer_id=")
                out.append(_line)
        except Exception:
            log.exception('process.txt v2_verify_fails line failed')
        # v2_regen: KGs whose v1 full GPKG is (suspected) gone on Zenodo.
        # Read from disk so the non-director gunicorn worker agrees with
        # the loop worker; grep `?q=v2regen` for the transition events.
        try:
            import peer_director as _pd_rg
            _rg = _pd_rg.v2_regen_summary()
            if _rg.get('total'):
                _cnt = _rg.get('counts') or {}
                _line = ('v2_regen: ' + ' '.join(f'{k}={v}' for k, v in sorted(_cnt.items()))
                         + f' (gate: zenodo circuit clear, {_pd_rg.V2_REGEN_CONFIRMATIONS} gone-checks '
                           f'≥{_pd_rg.V2_REGEN_CONFIRM_GAP_S // 60}m apart; v1 json/light kept until v2.2 lands)')
                _rows = [r for r in (_rg.get('rows') or []) if r.get('state') != 'dismissed']
                if _rows:
                    _line += ' · ' + ' '.join(
                        f"{r['code']}@{r['state']}"
                        + (f"[{r['checks']}chk]" if r.get('checks') else '')
                        for r in _rows[:12])
                    if len(_rows) > 12:
                        _line += f' … +{len(_rows) - 12}'
                out.append(_line)
        except Exception as _e:
            out.append(f'v2_regen: unavailable ({_e})')
        # tree_mod: contributors of the public tree reports (counts only; handles stay on the CLI)
        try:
            import tree_mod as _tm
            out.append(_tm.text_line())
        except Exception as _e:
            out.append(f'tree_mod: unavailable ({_e})')
        # tree_qa: apices hidden from the cell products (= /trees/bbox default set)
        try:
            import tree_qa as _tq
            out.append(_tq.text_line())
        except Exception as _e:
            out.append(f'tree_qa: unavailable ({_e})')
        # national_build: incremental cells_national / tree-stand build (units reused vs rebuilt, live progress)
        try:
            import cells_national as _cnat
            out.append(_cnat.text_line())
        except Exception as _e:
            out.append(f'national_build: unavailable ({_e})')
        # cells index: corpus files newer than their index rows (served from the live header until the
        # hourly cells-bins pass re-indexes them; cells_api.lagging_files) — only shown when there are any
        try:
            import cells_api as _ca
            _lag = _ca.lagging_files(0)
            if _lag:
                out.append(f"cells_index: {len(_lag)} file(s) newer than their index rows ({' '.join(_lag[:8])}) — "
                           'served from the live header; re-indexed by the next cells-bins pass')
        except Exception as _e:
            out.append(f'cells_index: unavailable ({_e})')
        # rebin: off-file apices of cell rule rb1 → added trees / twins (rebin_added.py)
        try:
            import rebin_added as _ra
            out.append(_ra.text_line())
        except Exception as _e:
            out.append(f'rebin: unavailable ({_e})')
        # qc: ONE ledger over the read-time fault detectors (qc_ledger.py) —
        # reads a ~6 KB summary JSON (mtime-cached); the drill-down opens the
        # ledger SQLite read-only.  Never builds on the request path.
        try:
            import qc_ledger as _qc
            out.append(_qc.text_line())
            if qc_arg:
                out.extend(_qc.detail_lines(limit=max(1, min(100, int(qc_arg))))
                           if qc_arg.isdigit() else _qc.key_lines(qc_arg))
        except Exception as _e:
            out.append(f'qc: unavailable ({_e})')
        # dsm_void: BEV DSM == DTM on sloping ground (no canopy / trees in the
        # product; upstream).  Two small read-only SQLite queries; monthly
        # BEV recheck + auto-enrol on heal live in dsm_void.py --run.
        try:
            import dsm_void as _dv
            out.append(_dv.status_line())
        except Exception as _e:
            out.append(f'dsm_void: unavailable ({_e})')
        # label_mix: products stitched with colliding label ids (restored
        # tile checkpoints, Oct 2026) — detected from the NE cells, auto-
        # requeued for a full rerun (label_mix.py); grep `?q=label_mix`.
        try:
            import label_mix as _lm
            _lml = _lm.status_line()
            if _lml:
                out.append(_lml)
        except Exception as _e:
            out.append(f'label_mix: unavailable ({_e})')
        # qc_reprocess: operator-enrolled reprocess list (director-paced,
        # products stay served) + product generations documented on
        # ingest (qc_generation.py, docs/qc-lessons.md -> Generations).
        try:
            import qc_generation as _qg
            _qgl = _qg.status_line()
            if _qgl:
                out.append(_qgl)
        except Exception as _e:
            out.append(f'qc_reprocess: unavailable ({_e})')
        # stale_blocks: old-split-layout residue still carrying live
        # products while the current layout covers the parent on its own
        # (stale_blocks.py scan|apply); 5-min cache, manifest-only scan.
        try:
            import stale_blocks as _sbk
            _sbs = _sbk.status()
            if _sbs.get('error'):
                out.append(f"stale_blocks: unavailable ({_sbs['error']})")
            else:
                _dk = " ".join(f"{k}={v}" for k, v in sorted((_sbs.get('drift_kinds') or {}).items()))
                if _sbs['stale_parents']:
                    out.append(f"stale_blocks: parents={_sbs['stale_parents']} codes={_sbs['stale_codes']} "
                               f"(old layout residue overlapping the live layout; `python3 stale_blocks.py apply`) "
                               f"· benign drift={_sbs['drift_parents']}" + (f" [{_dk}]" if _dk else '')
                               + (f" · {' '.join(_sbs['sample'])}" if _sbs['sample'] else ''))
                else:
                    # nothing actionable: drift = valid coverage the current
                    # layout alone would not give (stale_blocks.DRIFT_KINDS)
                    out.append(f"stale_blocks: clean (0 stale · benign drift={_sbs['drift_parents']}"
                               + (f" [{_dk}]" if _dk else '') + ")")
        except Exception as _e:
            out.append(f'stale_blocks: unavailable ({_e})')
        # json_heal: missing v1 _json completion markers rebuilt from
        # _json_v2 by the director (json_heal.py); grep `?q=json_heal`.
        try:
            import peer_director as _pd_jh
            if _pd_jh.JSON_HEAL_STATE.exists():
                _jh = json.loads(_pd_jh.JSON_HEAL_STATE.read_text())
                if _jh.get('candidates') or _jh.get('healed') or _jh.get('failed'):
                    out.append(
                        f"json_heal: candidates={_jh.get('candidates', 0)} "
                        f"remaining={_jh.get('remaining', _jh.get('candidates', 0))} "
                        f"busy={_jh.get('skipped_busy', 0)} last_tick="
                        f"+{len(_jh.get('healed') or [])}/-{len(_jh.get('failed') or [])} "
                        f"age={int((_t.time() - float(_jh.get('t') or 0)) // 60)}m "
                        f"(v1 _json rebuilt from _json_v2 — role-eviction purge bug, Oct 2026)")
        except Exception as _e:
            out.append(f'json_heal: unavailable ({_e})')
        # oom_kills: KG workers OOM-killed in the last 24h (by step). Not
        # in kg_fail — each kill is a strike + re-split, not a failure.
        try:
            _oh = _oom_health(24.0)
            if _oh.get('n'):
                _steps = ' '.join(f'{k}={n}' for k, n in sorted(
                    _oh['by_step'].items(), key=lambda kv: -kv[1]))
                out.append(
                    f"oom_kills(24h): n={_oh['n']} codes={len(_oh['codes'])} "
                    f"peers={len(_oh['peers'])} by_step[{_steps}] "
                    f"peak={_oh['peak_min']}-{_oh['peak_max']}M "
                    f"last={(_oh['last'] or '')[11:16]}Z "
                    f"(VM RAM ~7.9 GB, no swap: effective worker ceiling ≈6.5 GB, "
                    f"not the 8 GB cgroup; each kill = strike → re-split, never in kg_fail; "
                    f"gpkg_full ≥40 Mpx was the Oct 2026 cliff → float32 accumulators)")
        except Exception as _e:
            out.append(f'oom_kills: unavailable ({_e})')
        # repair: products labelled '<ver>-partial' (repairable layer gaps,
        # product_repair.py) → re-upgraded once their cells are cached.
        try:
            import product_repair as _prl
            _rl = _prl.process_txt_line()
            if _rl:
                _pw = {}
                try:
                    _pw = (json.loads((Path('data/austria_processor/cache_manifest.json')).read_text())
                           .get('prewarm') or {})
                except Exception:
                    pass
                _gate = ''
                try:
                    _g = (pd.load_director_state_ro() or {}).get('_product_repair_gate') or {}
                    if _g and not _pw.get('repair_cells'):
                        _gate = ' gate=' + ('cop' if not _g.get('cop_ok') else
                                            'openeo' if not _g.get('openeo_ok') else 'none-planned')
                except Exception:
                    pass
                _rl += (f" · plan: cells={len(_pw.get('repair_cells') or [])} "
                        f"codes={len(_pw.get('repair_codes') or [])}{_gate} · debug: ?q=repair")
                out.append(_rl)
                # Repair probe (docs/product-repair.md → Repair probe)
                try:
                    _rp = (pd.load_director_state_ro() or {}).get('repair_probe') or {}
                    _ra = _rp.get('active') or {}
                    _rlast = _rp.get('last') or {}
                    _rsk = _rp.get('skip') or {}
                    _base = pd.knob(None, 'repair_probe_h', pd.REPAIR_PROBE_INTERVAL_H)
                    _ivl = pd.repair_probe_interval_h(_rp)
                    _on = pd.knob(None, 'repair_probe', True)
                    _nxt = ''
                    if _rp.get('last_at'):
                        _nxt = f" next≈{max(0, (float(_rp['last_at']) + float(_ivl) * 3600 - time.time()) / 60):.0f}m"
                    _s = f"  probe:   {'on' if _on else 'OFF'} every {_base:g}h"
                    if float(_ivl) > float(_base):
                        _s += f" (backed off to {_ivl:g}h: {_rp.get('zero_streak')} zero-fill runs, resets on a fill or new cells)"
                    _s += _nxt
                    if _ra:
                        _s += (f" · ACTIVE {_ra.get('peer')} cells={_ra.get('n_cells')} creds={_ra.get('creds')} "
                               f"{(time.time() - float(_ra.get('started_at') or 0)) / 60:.0f}m")
                    if _rlast:
                        _s += (f" · last {_rlast.get('peer')} filled={_rlast.get('filled')} failed={_rlast.get('failed')} "
                               f"skipped={_rlast.get('skipped')} stop={_rlast.get('stop')} "
                               f"{(time.time() - float(_rlast.get('finished_at') or 0)) / 3600:.1f}h ago")
                    if _rsk and not _ra:
                        _s += f" · skip: {_rsk.get('why')}"
                    _st = {k: v for k, v in (_rp.get('cell_strikes') or {}).items() if int(v.get('n') or 0) >= 3}
                    if _st:
                        _s += f" · struck-out cells={len(_st)} ({', '.join(sorted(_st)[:4])})"
                    _s += f" · runs={len(_rp.get('history') or [])}"
                    out.append(_s)
                except Exception as _e:
                    out.append(f'  probe:   unavailable ({_e})')
        except Exception as _e:
            out.append(f'repair:   unavailable ({_e})')
    except Exception as _e:
        out.append(f'v2: unavailable ({_e})')

    # Cross-peer tile checkpoint registry (Zenodo-backed metadata pickles
    # uploaded by aborting peers, downloaded by the next peer to pick
    # up the KG). Operational visibility for the "BEV-expensive aborts
    # are not wasted" mechanism. We read the FLEET view from the
    # cache_manifest.json mirror (synced primary<->all 89 peers every
    # 5 min by app._sync_peer_data) — the local checkpoint_registry.json
    # is only ever written by the *uploading* peer, so on the primary
    # (which never processes) it's always empty. cache_manifest.json is
    # the only file that has the full fleet view here. mtime cache
    # below avoids re-parsing the JSON on every text-dashboard hit
    # (the endpoint also has a 10s outer cache).
    try:
        cmf_path = Path('data/austria_processor/cache_manifest.json')
        if cmf_path.exists():
            mtime = cmf_path.stat().st_mtime
            cache = getattr(process_txt, '_chkpt_view', None)
            if cache is None or cache.get('mtime') != mtime:
                cmf_data = json.loads(cmf_path.read_text())
                files = (cmf_data.get('files') or {}) \
                    if isinstance(cmf_data, dict) else {}
                chkpt = []
                for fname, e in files.items():
                    if not fname.startswith('chkpt_'):
                        continue
                    sz = int(e.get('size') or 0)
                    if sz <= 0:
                        continue  # tombstone (peer signalled delete)
                    chkpt.append(e)
                cache = {
                    'mtime': mtime,
                    'kgs': len(chkpt),
                    'bytes': sum(int(e.get('size') or 0) for e in chkpt),
                    'tiles': sum(int(e.get('tile_count') or 0) for e in chkpt),
                    'oldest_iso': min((e.get('updated_at') or '')
                                      for e in chkpt) if chkpt else '',
                }
                process_txt._chkpt_view = cache
            if cache.get('kgs'):
                _age_h = 0.0
                try:
                    from datetime import datetime as _dt
                    iso = cache.get('oldest_iso') or ''
                    if iso:
                        _dt_oldest = _dt.fromisoformat(iso.replace('Z', '+00:00'))
                        _age_h = (time.time() - _dt_oldest.timestamp()) / 3600.0
                except Exception:
                    pass
                out.append(
                    f'chkpt_registry: kgs={cache["kgs"]} '
                    f'tiles={cache["tiles"]} '
                    f'bytes={cache["bytes"] / 1e6:.1f}MB '
                    f'oldest={_age_h:.1f}h'
                )
    except Exception:
        pass

    # Split-layout-drift wedges: queued parent KGs that LOOK complete on the
    # dashboard (every block label has a product) but whose block bboxes leave
    # a geometric hole, so the coverage oracle never prunes them and no peer
    # has anything schedulable. The director auto-repairs these
    # (_repair_split_drift_wedges); this line makes the state visible while a
    # repair round-trips (the invalidated blocks must re-process + upload).
    # Cached on the manifest+queue mtimes -- the scan reads bbox heads from
    # every block JSON, so it must not run on every render.
    try:
        _qp = Path('data/austria_processor/retry_queue.json')
        _mp = Path('data/austria_processor/zenodo_manifest.json')
        _key = (_qp.stat().st_mtime if _qp.exists() else 0,
                _mp.stat().st_mtime if _mp.exists() else 0)
        _wv = getattr(process_txt, '_wedge_view', None)
        if not _wv or _wv.get('key') != _key:
            _rows = []
            try:
                _q = json.loads(_qp.read_text()) if _qp.exists() else []
                _mraw = json.loads(_mp.read_text()) if _mp.exists() else {}
                _me = _mraw.get('entries', _mraw) or {}
                for _c in _q:
                    _wed, _plan = _split_drift_wedged(_c, _me)
                    if _wed:
                        _rows.append((_c, _plan))
            except Exception:
                _rows = []
            _wv = {'key': _key, 'rows': _rows}
            process_txt._wedge_view = _wv
        if _wv.get('rows'):
            _parts = []
            for _c, _plan in _wv['rows'][:6]:
                _parts.append(f'{_c}→{",".join(_plan) if _plan else "MANUAL"}')
            out.append('queue_wedged: n=%d split-layout-drift (repair: %s)'
                       % (len(_wv['rows']), ' · '.join(_parts)))
    except Exception:
        pass

    # Fleet vCPU-steal summary (resource-pool profiling).
    # exe.dev runs peers on multiple shared hypervisor pools; steal %
    # is the cheapest signal that distinguishes them. Aggregate over
    # all running peers that supplied a perf sample in the last push.
    try:
        running_perf = []
        for _p in (d.get('peers') or []):
            if (_p.get('processor_state') or '') not in ('running', 'processing'):
                continue
            _sys = _p.get('system') or {}
            _perf = _sys.get('perf') or {}
            _steal = _perf.get('cpu_steal_ewma')
            if _steal is None:
                _steal = _sys.get('cpu_steal')
            _iow = _perf.get('cpu_iowait_ewma')
            if _iow is None:
                _iow = _sys.get('cpu_iowait')
            if isinstance(_steal, (int, float)):
                running_perf.append({
                    'id': _p.get('id'),
                    'steal': float(_steal),
                    'iowait': float(_iow) if isinstance(_iow, (int, float)) else 0.0,
                    'busy': float(_perf.get('cpu_total_ewma',
                                            _sys.get('cpu_total', 0)) or 0),
                })
        if running_perf:
            steals = sorted(p['steal'] for p in running_perf)
            iows = sorted(p['iowait'] for p in running_perf)
            busies = sorted(p['busy'] for p in running_perf)
            n = len(steals)
            _med = lambda xs: xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2
            n_throttled = sum(1 for s in steals if s >= 15)
            n_warm = sum(1 for s in steals if 5 <= s < 15)
            _health['cpu'] = {'n': n, 'steal_med': _med(steals),
                              'throttled': n_throttled}
            worst = sorted(running_perf, key=lambda p: -p['steal'])[:3]
            worst_s = ' '.join(f'{p["id"]}:{p["steal"]:.0f}%' for p in worst)
            out.append(
                f'fleet_cpu: peers_running={n} '
                f'steal_med={_med(steals):.1f}% (max={steals[-1]:.0f}%) '
                f'iowait_med={_med(iows):.1f}% '
                f'busy_med={_med(busies):.0f}% '
                f'throttled(≥15%)={n_throttled} '
                f'warm(5-15%)={n_warm}'
                + (f' · worst: {worst_s}' if n_throttled or n_warm else '')
            )
            # Pool histogram: bucket peers by host_profile fingerprint
            # so we can see at a glance whether exe.dev landed us on
            # one congested pool or several. Peers with no host_profile
            # (telemetry not yet pushed, e.g. fresh srv restart) land
            # in the '?' bucket.
            try:
                from collections import defaultdict as _dd
                pools = _dd(list)
                for _p in (d.get('peers') or []):
                    if (_p.get('processor_state') or '') not in (
                            'running', 'processing'):
                        continue
                    _s = _p.get('system') or {}
                    _perf = _s.get('perf') or {}
                    _stl = _perf.get('cpu_steal_ewma')
                    if _stl is None:
                        _stl = _s.get('cpu_steal')
                    if not isinstance(_stl, (int, float)):
                        continue
                    _host = _s.get('host') or {}
                    # Compact pool key: vendor + cpu_model_short. Fits
                    # ~30 chars on the dashboard line.
                    _model = (_host.get('cpu_model') or '?')
                    # Strip frequency tail / vendor prefix noise.
                    for _kill in ('Intel(R) ', 'Xeon(R) ', 'CPU ',
                                  ' @ 2.00GHz', ' @ 2.20GHz',
                                  ' @ 2.30GHz', ' @ 2.50GHz',
                                  ' @ 2.60GHz', ' @ 2.80GHz',
                                  ' @ 3.00GHz', 'Processor '):
                        _model = _model.replace(_kill, '')
                    _model = _model.strip()[:30] or '?'
                    pools[_model].append(float(_stl))
                if pools and len(pools) > 1 or (
                        len(pools) == 1 and '?' not in pools):
                    bits = []
                    for _k, _vs in sorted(pools.items(),
                                          key=lambda kv: -len(kv[1])):
                        _vs_s = sorted(_vs)
                        _n = len(_vs_s)
                        _m = (_vs_s[_n // 2] if _n % 2
                              else (_vs_s[_n // 2 - 1]
                                    + _vs_s[_n // 2]) / 2)
                        bits.append(f'{_k}:n={_n} steal_med={_m:.0f}%')
                    out.append('fleet_pools: ' + ' · '.join(bits[:6]))
            except Exception:
                pass
    except Exception:
        pass

    # Cache-only LPT partition load summary: surfaces how well-
    # diversified the current weighted KG assignment is. Reads the
    # peers' current_kg_n_tiles (when available) as a proxy for
    # in-flight load.
    try:
        cache_loads = []
        for _p in (d.get('peers') or []):
            if not _p.get('cache_only_run'):
                continue
            if (_p.get('processor_state') or '') not in (
                    'running', 'processing'):
                continue
            _nt = _p.get('current_kg_n_tiles') or 0
            _stl = (_p.get('system') or {}).get('perf', {}).get(
                'cpu_steal_ewma')
            if _stl is None:
                _stl = (_p.get('system') or {}).get('cpu_steal')
            cap = 1.0
            if isinstance(_stl, (int, float)):
                cap = max(0.10, 1.0 - float(_stl) / 100.0)
            cache_loads.append({'id': _p.get('id'), 'n_tiles': _nt,
                                'cap': cap, 'eff': _nt / cap})
        if cache_loads:
            _eff_total = sum(c['eff'] for c in cache_loads)
            _cap_sum = sum(c['cap'] for c in cache_loads)
            _tile_sum = sum(c['n_tiles'] for c in cache_loads)
            _heavy = sorted(cache_loads,
                            key=lambda c: -c['eff'])[:3]
            _heavy_s = ' '.join(
                f'{h["id"]}={h["n_tiles"]}t/cap{h["cap"]:.2f}'
                for h in _heavy if h['n_tiles'] > 0)
            out.append(
                f'fleet_load: cache_peers={len(cache_loads)} '
                f'tiles_in_flight={_tile_sum} '
                f'eff_cpu={_cap_sum:.1f} '
                f'cpu_weighted_load={_eff_total:.0f}'
                + (f' · heaviest: {_heavy_s}' if _heavy_s else '')
            )
    except Exception:
        pass
    # Cache deposit
    try:
        cmf_path = Path('data/austria_processor/cache_manifest.json')
        cmf = json.loads(cmf_path.read_text()) if cmf_path.exists() else {}
        # Schema: {depo_id, files: {fname: {tile_count, size, ...}}}.
        # Exclude chkpt_* entries — those are the tile-tar registry
        # (surfaced as its own chkpt_registry: line above), not tile-cache
        # ZIPs. They share the deposit but the dashboard tile-cache count
        # should match what cache-only peers consume.
        files_d = {k: v for k, v in (cmf.get('files') or {}).items()
                   if isinstance(cmf, dict) and not k.startswith('chkpt_')}
        cache_tiles = sum(int(v.get('tile_count') or 0)
                          for v in files_d.values())
        cache_bytes = sum(int(v.get('size') or 0) for v in files_d.values())
        depo = (cmf.get('depo_id') or cmf.get('deposition_id')
                if isinstance(cmf, dict) else None)
        _tomb = sum(1 for v in files_d.values() if not int(v.get('size') or 0))
        _unv = sum(1 for v in files_d.values() if v.get('unverified'))
        # Tile store v2 (zenodo_tiles): per-tile objects in shard deposits.
        _tv2 = {k: v for k, v in files_d.items() if v.get('kind') == 'tile'}
        _tv2_live = {k: v for k, v in _tv2.items() if int(v.get('size') or 0)}
        _tv2_prod: dict = {}
        for v in _tv2_live.values():
            _tv2_prod[v.get('product', '?')] = _tv2_prod.get(v.get('product', '?'), 0) + 1
        _v1 = {k: v for k, v in files_d.items() if k not in _tv2}
        out.append(
            f'zen_cache: depo={depo or "-"} '
            f'files={len(files_d)} tiles={cache_tiles} '
            f'bytes={cache_bytes/1e9:.2f}GB'
            + (f' tombstoned={_tomb}' if _tomb else '')
            + (f' unverified={_unv}' if _unv else '')
            + (f' · v1_zips={len([k for k in _v1 if k.endswith(".zip")])}'
               f' · tile_store: tiles={len(_tv2_live)} shards={len(cmf.get("shards") or {})} '
               f'bytes={sum(int(v.get("size") or 0) for v in _tv2_live.values())/1e9:.2f}GB '
               f'by_product[{" ".join(f"{k}={n}" for k, n in sorted(_tv2_prod.items()))}]'
               + (f' tombstoned={len(_tv2) - len(_tv2_live)}' if len(_tv2) != len(_tv2_live) else ''))
        )
        # Hansen 0.5° tile gaps vs. what KGs need (hansen_coverage.py;
        # hourly refresh from the on-disk ZIP indices, no network in
        # steady state). Persistent gaps raise HANSEN-GAPS in the banner.
        try:
            import hansen_coverage as _hc
            _hc_st = _hc.summary(background=True)  # never block on Zenodo here
            _hc_lines, _hc_flag = _hc.render_lines(_hc_st)
            out.extend(_hc_lines)
            if _hc_flag:
                _health['hansen_gaps'] = _hc_flag
        except Exception as _hce:
            out.append(f'hansen_cover: n/a ({_hce})')
        # Zenodo-degraded circuit (director-written, rides this manifest
        # to peers) + last cache_manifest ↔ deposit reconcile summary.
        _zc = d.get('zenodo_circuit') or (
            cmf.get('zenodo_circuit') if isinstance(cmf, dict) else None) or {}
        # Evidence check (2026-09-23): the circuit only knows that peers
        # *reported failures*; it said DEGRADED for 17 h while ~8 GB/h of
        # GPKGs were still landing (Zenodo closing some PUT streams with
        # SSLEOFError, retry ladder absorbing it). Committed bytes in the
        # manifest are the ground truth — if uploads land, the banner
        # says LOSSY (circuit still gates cache-cell replacements), and
        # only a truly dry hour is DEGRADED.
        try:
            _zu_pre = _zenodo_upload_health()
            _zen_landing = (_zu_pre['ok_files'] >= 5
                            and _zu_pre['ok_bytes'] >= 1e9)
        except Exception:
            _zu_pre, _zen_landing = {}, False
        if _zc:
            if _zc.get('degraded'):
                if _zen_landing:
                    _health['zenodo_lossy'] = dict(
                        _zc, gb_h=_zu_pre['ok_bytes'] / 1e9,
                        put_final=_zu_pre['put_final'])
                else:
                    _health['zenodo_degraded'] = _zc
                out.append(
                    f'zenodo_circuit: {"TRIPPED (lossy — uploads still landing)" if _zen_landing else "DEGRADED"} '
                    f'since {_zc.get("since", "?")} '
                    f'peers_15m={_zc.get("n_peers_15m", "?")} '
                    f'peers_since_trip={_zc.get("n_peers_since_trip", "?")} '
                    f'last_failure={_zc.get("last_failure_at", "?")} '
                    f'trips={_zc.get("trip_count", 0)} — peers defer cache-cell '
                    f'replacement uploads, no tombstones; clears after 30m quiet'
                )
            else:
                out.append(
                    f'zenodo_circuit: ok peers_15m={_zc.get("n_peers_15m", 0)}'
                    f'/{3} trips={_zc.get("trip_count", 0)}'
                    + (f' cleared_at={_zc["cleared_at"]}' if _zc.get('cleared_at') else '')
                    + (f' last_failure={_zc["last_failure_at"]}' if _zc.get('last_failure_at') else '')
                )
        try:
            _zu = _zenodo_upload_health()
            try:
                import zenodo_client as _zcl
                _zcfg = (f"send_timeout={_zcl.Client._SEND_TIMEOUT_S}s "
                         f"large_put≥{_zcl.Client._LARGE_PUT_BYTES // (1024*1024)}MB")
            except Exception:
                _zcfg = ''
            _gbh = _zu['ok_bytes'] / 1e9 / max(_zu['hours'], 1e-6)
            try:
                import peer_director as _pdw
                _fp = _pdw.fleet_put_rate()
                _wd = (f"watchdog: floor={_fp['floor_bps'] / 1024:.0f} KB/s "
                       f"fleet_med={(f"{_fp['fleet_med_bps'] / 1024:.0f} KB/s" if _fp['fleet_med_bps'] else 'n/a')} "
                       f"(n={_fp['n']}) aborts_1h={_zu['wd_aborts']}")
            except Exception:
                _wd = f"watchdog: aborts_1h={_zu['wd_aborts']}"
            _zstate = ('STALLED — nothing committed' if not _zu['ok_files'] and _zu['put_fail']
                       else 'lossy — most PUT attempts fail' if _zu['put_fail'] > 2 * max(_zu['ok_files'], 1)
                       else 'ok')
            out.append(
                f"zenodo_uploads: {_zstate} · 1h: committed={_zu['ok_files']} files "
                f"{_zu['ok_bytes']/1e9:.1f}GB ({_gbh:.1f}GB/h) "
                f"put_attempts_failed={_zu['put_fail']} (final={_zu['put_final']}, "
                f"peers={len(_zu['peers_fail'])}) kg_requeued={_zu['requeued']} "
                f"lock_timeouts={_zu['lock_timeouts']} · 24h: {_zu['ok_files_24h']} files "
                f"{_zu['ok_bytes_24h']/1e9:.0f}GB"
                + (f" · {_zcfg}" if _zcfg else '')
                + f" · {_wd}"
                + " · debug: ?q=zenodo_client&warn=1"
            )
        except Exception:
            log.exception('process.txt zenodo_uploads line failed')
        _cr = d.get('cache_reconcile') or {}
        if not _cr:
            try:
                _crp = Path('data/austria_processor/cache_reconcile_last.json')
                if _crp.exists():
                    _cr = json.loads(_crp.read_text())
            except Exception:
                _cr = {}
        if _cr:
            out.append(
                f'cache_reconcile: at={_cr.get("at", "?")} '
                f'tombstoned={_cr.get("tombstoned", 0)} '
                f'restored={_cr.get("restored", 0)} '
                f'corrupt={_cr.get("corrupt", 0)} '
                f'unknown={_cr.get("unknown", 0)} '
                f'unverified_cleared={_cr.get("unverified_cleared", 0)} '
                f'drift_fixed={_cr.get("drift_fixed", 0)} '
                f'deposit_files={_cr.get("deposit_files", "?")}/100 '
                f'chkpt_files={_cr.get("chkpt_files", "?")} '
                f'chkpt_gc={_cr.get("chkpt_gc", 0)}'
                + (f' junk_deleted={_cr["junk_deleted"]}' if _cr.get('junk_deleted') else '')
                + (' DEPOSIT-NEAR-CAP' if int(_cr.get('deposit_files') or 0) >= 90 else '')
                + (f' took={_cr["took_s"]}s' if _cr.get('took_s') is not None else '')
                + (' (forced by circuit clear)' if _cr.get('forced') else '')
                + (f' ERROR={_cr["error"]}' if _cr.get('error') else '')
            )
        else:
            out.append('cache_reconcile: (never run) — hourly on director; '
                       'python3 zenodo_cache.py reconcile for a dry run')
    except Exception:
        pass

    # --- Rollout / version distribution -------------------------
    # Cheap one-line summary so an agent can immediately see whether a
    # fleet-wide update has actually landed everywhere. Format:
    #   versions: c705b81=42 1213f67=15 29fa0f1=2  (target=c705b81)
    _rollout_target = ''
    try:
        from collections import Counter as _Ctr
        target = (d.get('director_commit') or d.get('local_git_commit')
                  or d.get('self_commit') or '')
        if not target:
            try:
                import peer_director as _pd_mod
                target = getattr(_pd_mod, '_LOCAL_GIT_COMMIT', '') or ''
            except Exception:
                target = ''
        target = (target or '')[:7]
        _rollout_target = target  # reused by the roster's ver column
        ver_ct = _Ctr()
        for p in (d.get('peers') or []):
            v = (p.get('git_commit') or '-')[:7] or '-'
            ver_ct[v] += 1
        top = ver_ct.most_common()
        ver_s = ' '.join(f'{v}={n}' for v, n in top)
        out.append(f'versions: {ver_s}'
                   + (f'  (target={target})' if target else ''))
        # Peers stuck on a stale commit while idle — these are the
        # candidates auto-update should be rolling. Surface count + a
        # few ids so we can spot stuck rollouts at a glance.
        stale_idle = []
        stale_running = []
        manual_needed = []
        # Treat peers whose commit is ahead-of (or equal to) the
        # director target as caught up: pulling them would be a
        # downgrade. peer_director._peer_commit_is_ahead_or_equal()
        # is cached + cheap (git merge-base).
        try:
            import peer_director as _pd_mod_r
            _is_ahead = _pd_mod_r._peer_commit_is_ahead_or_equal
        except Exception:
            _is_ahead = lambda _c: False  # noqa: E731
        for p in (d.get('peers') or []):
            v = (p.get('git_commit') or '')[:7]
            full_v = (p.get('git_commit') or '')
            if not v or (target and v == target):
                continue
            if full_v and _is_ahead(full_v):
                continue
            us = p.get('update_state') or {}
            if us.get('needs_manual_update'):
                manual_needed.append(p['id'])
                continue
            ps = (p.get('processor_state') or '').lower()
            if ps in ('running', 'processing', 'paused_zenodo'):
                stale_running.append(p['id'])
            else:
                stale_idle.append(p['id'])
        if stale_idle or stale_running or manual_needed:
            parts = []
            if stale_idle:
                parts.append(f'idle={len(stale_idle)} ('
                             + ','.join(sorted(stale_idle)[:6])
                             + (',…' if len(stale_idle) > 6 else '') + ')')
            if stale_running:
                parts.append(f'mid-KG={len(stale_running)} ('
                             + ','.join(sorted(stale_running)[:6])
                             + (',…' if len(stale_running) > 6 else '') + ')')
            if manual_needed:
                parts.append('NEEDS-MANUAL=' + ','.join(sorted(manual_needed)))
            out.append('rollout:  ' + '  '.join(parts))
    except Exception as _e:
        out.append(f'versions: (error: {_e})')

    # primary_net: the primary VM is metered (target < 50 MB/h, see
    # AGENTS.md → Bandwidth). One line from net_meter (all gunicorn
    # workers merged) + the top outbound endpoints so a regression in
    # a fanout (Sep 2026 passes 1-3) is visible without curling
    # /api/v1/net_stats. This is *primary egress*, not peer budgets.
    _PRIMARY_NET_LIMIT_MBH = 200  # out+in, MB/h
    try:
        import net_meter as _nm
        _ns = _nm.snapshot(top=3)
        _o = _ns.get('outbound_total_mb_per_h', 0) or 0
        _i = _ns.get('inbound_total_mb_per_h', 0) or 0
        _top = ' '.join(
            f"{r['key'].replace('<peer>:8000/api/v1/', 'peer:')}"
            f"={r['mb_per_h']:.1f}"
            for r in (_ns.get('outbound') or [])[:3])
        # Threshold raised 50→200 MB/h (2026-10-22): the v2 ingest
        # (peer:processing/product) + NE obs posting + peers fanout sit
        # at ~120+60 MB/h steady state since Oct 2026 — accepted.
        _flag = ' PRIMARY-NET-HIGH' if (_o + _i) > _PRIMARY_NET_LIMIT_MBH else ''
        out.append(
            f'primary_net: out={_o:.1f}MB/h in={_i:.1f}MB/h '
            f'(window {_hms(_ns.get("window_s", 0))}, target<{_PRIMARY_NET_LIMIT_MBH}){_flag}'
            f' · top_out: {_top or "-"}'
        )
        if _flag:
            _health['primary_net'] = {'out': _o, 'in': _i}
    except Exception:
        log.exception('process.txt primary_net line failed')

    # --- Copernicus credential snapshot --------------------------
    # Includes recent usage so we can spot creds that aren't being
    # touched (often the symptom of a frontier-cred-plan that's only
    # using a subset). One line per cred:
    #   #i id--health  hold=peer  s/e/r=12/0/0(7d)  last=2h
    try:
        cred_pool = d.get('credentials') or []
        # which peer currently holds each index (per frontier_cred_plan)?
        held_by_idx = {}
        for pid, idxs in (d.get('frontier_cred_plan') or {}).items():
            for i in (idxs or []):
                held_by_idx[int(i)] = pid
        out.append('')
        now_ts = _t.time()
        # Pre-compute per-credential 7d daily aggregates (oldest → newest).
        # Buckets are per-hour; we collapse to 7 daily slots aligned to the
        # current local day boundary so the "today" slot is the right edge.
        now_h = int(now_ts // 3600)
        # Day index: hours since (now_h - 24*7 + 1) bucketed by 24.
        def _daily_se(buckets) -> list[tuple[int, int]]:
            days = [[0, 0] for _ in range(7)]  # [s, e]
            for b in (buckets or []):
                try:
                    h = int(b.get('h', 0))
                except Exception:
                    continue
                d_back = (now_h - h) // 24  # 0 = today, 6 = oldest
                if d_back < 0 or d_back >= 7:
                    continue
                slot = 6 - d_back  # right-most slot is today
                days[slot][0] += int(b.get('s', 0) or 0)
                days[slot][1] += int(b.get('e', 0) or 0)
            return [(s, e) for s, e in days]
        # Default (compact) view: health histogram + fleet 7d totals +
        # detail rows ONLY for creds that matter right now — held by a
        # frontier, used/errored in the last 24h, or unhealthy. The
        # 100+ healthy-idle rows are pure token waste for an agent;
        # ?creds=1 restores the full listing.
        hist: dict = {}
        tot_s7 = tot_e7 = tot_r7 = 0
        active_rows = []
        for c in cred_pool:
            i = c.get('index')
            label = (c.get('health', {}).get('label') or '-')
            hist[label] = hist.get(label, 0) + 1
            u = c.get('usage') or {}
            s7 = u.get('success_7d') or 0
            e7 = u.get('error_7d') or 0
            tot_s7 += s7
            tot_e7 += e7
            tot_r7 += u.get('rotated_7d') or 0
            lu_ts = u.get('last_use') or 0
            le_ts = u.get('last_error') or 0
            recent = max(float(lu_ts or 0), float(le_ts or 0))
            # Default: held by a frontier, or unhealthy. "Used in the
            # last 24h" used to qualify too, but with 100+ creds and
            # ~20 frontiers that matched ~80% of the pool (~11 KB, a
            # third of the whole page) — pure noise for triage.
            _unhealthy = label not in ('healthy', 'warm', 'hot', '-')
            _err24 = le_ts and (now_ts - float(le_ts)) < 24 * 3600
            if creds_full or _unhealthy or (i in held_by_idx and _err24):
                active_rows.append((i, c, u, s7, e7, label))
        hist_s = ' '.join(f'{k}={v}' for k, v in
                          sorted(hist.items(), key=lambda kv: -kv[1]))
        out.append(f'copernicus credentials ({len(cred_pool)}): {hist_s} '
                   f'· 7d s/e/r={tot_s7}/{tot_e7}/{tot_r7}'
                   + ('' if creds_full else
                      f' · showing {len(active_rows)} unhealthy or '
                      f'held+errored<24h (creds=1 for all + 7d sparklines)'))
        if active_rows:
            out.append('  # id              health  held_by  s/e/r 7d   last_use   last_err')
        def _ago(ts):
            if not ts:
                return '   never'
            age = max(0, int(now_ts - float(ts)))
            return _hms(age).rjust(8)
        for i, c, u, s7, e7, label in active_rows:
            cid_short = (c.get('client_id_short') or '')[:14].ljust(14)
            health = label[:7].ljust(7)
            held = (held_by_idx.get(i) or '-')[:7].ljust(7)
            r7 = u.get('rotated_7d') or 0
            ser = (f'{s7}/{e7}/{r7}').ljust(11)
            lu = _ago(u.get('last_use'))
            le = _ago(u.get('last_error'))
            out.append(f'  {i} {cid_short} {health} {held} {ser} {lu}  {le}')
            # Per-cred daily 7d sparkline (oldest .. today). Compact:
            #   D-6..D0 success / error counts.
            try:
                # Sparkline row only in the full view — it doubles the
                # row count and rarely changes a triage decision.
                daily = _daily_se(u.get('buckets')) if creds_full else []
                if any(s or e for s, e in daily):
                    cells = ' '.join(f'{s}/{e}' for s, e in daily)
                    out.append(f'      7d s/e per day (D-6→D0): {cells}')
            except Exception:
                pass
        # Frontier plan: cred[i] -> peer[id]
        plan = d.get('frontier_cred_plan') or {}
        if plan:
            pp = ' '.join(f'{pid}={",".join(map(str, idxs))}'
                          for pid, idxs in sorted(plan.items()))
            par = ','.join(d.get('parallel_frontiers_active') or [])
            # Active set == plan keys in steady state; only spell out
            # the difference (planned-but-not-active / active-but-unplanned).
            _act = set(d.get('parallel_frontiers_active') or [])
            _pl = set(plan.keys())
            _diff = ''
            if _act - _pl:
                _diff += f' active_unplanned={",".join(sorted(_act - _pl))}'
            if _pl - _act:
                _diff += f' planned_inactive={",".join(sorted(_pl - _act))}'
            out.append(f'frontier plan ({len(_act)} active): {pp}{_diff}')
    except Exception as _e:
        out.append(f'(credentials snapshot error: {_e})')

    # --- Peer roster --------------------------------------------
    peers = list(d.get('peers') or [])
    if peer_q:
        peers = [p for p in peers if peer_q in str(p.get('id', '')).lower()]

    def _peer_role(p):
        st = (p.get('processor_state') or '').lower()
        running = (p.get('online') and st in ('running', 'processing'))
        if not p.get('online'):
            return 'OFFLINE'
        if p.get('is_active') and running:
            return 'FRONTIER'
        if running and p.get('cache_only_run'):
            return 'CACHE'
        if running:
            return 'RUN'
        if st == 'paused':
            return 'PAUSED'
        if p.get('reserved_kg'):
            return 'OWNER'
        if st == 'stopped':
            return 'STOPPED'
        return st.upper() or '-'

    def _is_attn(p):
        if not p.get('online'):
            return True
        us = p.get('update_state') or {}
        if us.get('needs_manual_update'):
            return True
        if p.get('stale_status'):
            return True
        if p.get('processor_state') == 'paused':
            return True
        running = (p.get('processor_state') in ('running', 'processing'))
        if not running and p.get('current_kg'):
            return True
        return False

    def _is_quiet(p):
        if p.get('is_active') or p.get('reserved_kg'):
            return False
        running = (p.get('online') and
                   p.get('processor_state') in ('running', 'processing'))
        if running:
            return False
        if _is_attn(p):
            return False
        return True



    hidden = [p for p in peers if _is_quiet(p)]
    if attn_only:
        # Only peers in an attention state (plus active/owner so the
        # frontier is never silently dropped). Everything else collapses
        # into the trailing hidden count.
        visible = [p for p in peers
                   if _is_attn(p) or p.get('is_active')
                   or p.get('reserved_kg')]
        hidden = [p for p in peers if p not in visible]
    elif show_hidden:
        visible = peers
    else:
        visible = [p for p in peers if not _is_quiet(p)]

    # Sort: running peers (oldest current_kg first) > owners > rest by id.
    def _peer_sort_key(p):
        running = (p.get('online') and
                   p.get('processor_state') in ('running', 'processing'))
        if running and p.get('current_kg_started_at'):
            try:
                ts = datetime.fromisoformat(p['current_kg_started_at']).timestamp()
                return (0, ts, p.get('id', ''))
            except Exception:
                pass
        if running:
            return (1, 0, p.get('id', ''))
        if p.get('reserved_kg'):
            return (2, 0, p.get('id', ''))
        return (3, 0, p.get('id', ''))
    visible.sort(key=_peer_sort_key)

    out.append('')
    if not show_roster:
        out.append(f'peers ({len(peers)} total, roster suppressed: roster=0)')
        visible = []
    else:
        out.append(
            'peers (' + str(len(visible)) + ' shown'
            + (', attn-only' if attn_only else '')
            + (', ' + str(len(hidden)) + ' hidden'
               + (' idle' if not attn_only else '')
               if hidden and not show_hidden else '')
            + '):'
        )
    # Token-cheap commit recovery: rather than fan out HTTPS probes to
    # 60 peers (which is what causes the director to load up during
    # diagnostic moments — exactly when we *least* want extra fan-out),
    # mine the merged 24h log for the most recent
    #     "<graceful|hard> update → <commit> (peer on <prev>; attempt N)"
    # event per peer. The director emits one of these every time it
    # decides a peer must move to a new commit, and the receiving peer's
    # /admin/update is synchronous-ish (graceful waits for KG boundary).
    # If we observe a graceful/hard update event on COMMIT_X for peer P,
    # then either P already runs COMMIT_X (hard) or P will after the
    # current KG (graceful). Either way it's a tighter signal than the
    # peer_meta cache, which can be hours stale.
    import re as _re
    commit_from_log: dict[str, str] = {}
    try:
        log_path = Path('data') / 'combined_log_24h.jsonl'
        if log_path.exists():
            pat = _re.compile(r'(graceful|hard) update → (\w+)')
            with log_path.open() as _lf:
                for line in _lf:
                    try:
                        ent = json.loads(line)
                    except Exception:
                        continue
                    pid = ent.get('peer') or ent.get('peer_id')
                    msg = ent.get('msg') or ent.get('message') or ''
                    if not pid or not msg:
                        continue
                    m = pat.search(msg)
                    if m:
                        # Last write wins (events are appended chronologically).
                        commit_from_log[pid] = m.group(2)[:7]
    except Exception:
        pass
    if commit_from_log:
        for p in visible:
            if not (p.get('git_commit') or '').strip():
                v = commit_from_log.get(p.get('id'))
                if v:
                    p['git_commit'] = v
    if not visible:
        pass
    elif show_bw:
        out.append('  id     role     kg     name                 step          elapsed  bw%   used/bud   ver     creds  last_kg  extras')
    else:
        out.append('  id     role     kg     name                 step          elapsed ver     creds  last_kg  extras')
    for p in visible:
        pid = _short(p.get('id', '?'), 6).ljust(6)
        role_v = _peer_role(p)
        role = _short(role_v, 8).ljust(8)
        # 'state' column dropped — role encodes it; surface only when the
        # raw state adds info beyond the role (e.g. paused_zenodo).
        _state_v = (p.get('processor_state') or '').lower()
        _implied = {
            'FRONTIER': ('running', 'processing'),
            'CACHE': ('running', 'processing'),
            'RUN': ('running', 'processing'),
            'STOPPED': ('stopped',), 'PAUSED': ('paused',),
        }.get(role_v, (_state_v,))
        kg = _short(p.get('current_kg') or p.get('reserved_kg') or '-', 6).ljust(6)
        name = _short(p.get('current_kg_name') or '', 20).ljust(20)
        step = _short(p.get('current_kg_step') or '-', 13).ljust(13)
        try:
            if p.get('current_kg_started_at'):
                el = int(_t.time() -
                         datetime.fromisoformat(p['current_kg_started_at']).timestamp())
                el_s = _hms(el)
            else:
                el_s = '-'
        except Exception:
            el_s = '-'
        el_col = el_s.ljust(7)
        bw = p.get('bandwidth') or {}
        used_gb = bw.get('used_gb') or 0
        budget_gb = bw.get('effective_budget_gb') or bw.get('budget_gb') or 0
        bw_pct = ('%3d%%' % min(99, int(100 * used_gb / max(0.01, budget_gb)))).rjust(4) \
            if budget_gb else ' -  '
        bw_ub = (f'{used_gb:.1f}/{budget_gb:.0f}G').rjust(10)
        # bw_extras: canary ratio + observed cap + park / renewal info.
        extras = []
        c = (p.get('canary') or {}) if show_bw else {}
        if c:
            ratio = c.get('ratio')
            if isinstance(ratio, (int, float)):
                extras.append(f'r={ratio:.2f}')
            if c.get('override'):
                extras.append('CANARY')
        cap = p.get('observed_cap_gb') if show_bw else None
        if isinstance(cap, (int, float)):
            extras.append(f'cap={cap:.0f}G')
        # not_before / days-to-renewal
        nb = p.get('not_before')
        if nb and p.get('scheduled'):
            try:
                nbt = datetime.fromisoformat(nb)
                if nbt.tzinfo is None:
                    nbt = nbt.replace(tzinfo=timezone.utc)
                dleft = (nbt - datetime.now(timezone.utc)).total_seconds()
                if dleft > 0:
                    if dleft >= 86400:
                        extras.append(f'parked→{dleft/86400:.1f}d')
                    else:
                        extras.append(f'parked→{dleft/3600:.1f}h')
            except Exception:
                extras.append('parked')
        rd = p.get('renew_day') if show_bw else None
        if rd:
            extras.append(f'rd={rd}')
        # CPU steal / iowait chips — only flag when material so the
        # line stays readable. steal≥5% = noisy neighbour; iowait≥5%
        # = slow disk pool.
        _sysd = p.get('system') or {}
        _perfd = _sysd.get('perf') or {}
        _stl = _perfd.get('cpu_steal_ewma')
        if _stl is None:
            _stl = _sysd.get('cpu_steal')
        if isinstance(_stl, (int, float)) and _stl >= 5:
            tag = 'STEAL' if _stl >= 15 else 'steal'
            extras.append(f'{tag}={_stl:.0f}%')
        _iow = _perfd.get('cpu_iowait_ewma')
        if _iow is None:
            _iow = _sysd.get('cpu_iowait')
        if isinstance(_iow, (int, float)) and _iow >= 5:
            extras.append(f'iow={_iow:.0f}%')
        # Odd state (e.g. paused_zenodo, interrupted) not implied by role
        # → surface it as an extras token instead of a fixed column.
        if _state_v and _state_v not in _implied:
            extras.insert(0, f'state={_state_v}')
        bw_extra_s = ' '.join(extras) if extras else ''
        # ver: '·' when at rollout target — only stale commits stand out.
        _pv = (p.get('git_commit') or '-')[:7]
        ver = ('·' if (_pv and _pv == _rollout_target) else _pv).ljust(7)
        # Surface assigned credential indices so we can verify each
        # frontier peer is actually on its slice (the recent index-
        # mismatch incident was diagnosed by spotting blank creds here).
        ci = p.get('cred_indices')
        if isinstance(ci, list):
            ci_s = ','.join(str(int(x)) for x in ci)
        else:
            ci_s = '-'
        ci_col = _short(ci_s, 6).ljust(6)
        last = _short(p.get('last_kg_name') or p.get('last_kg_code') or '-', 14)
        flags = ''
        us = p.get('update_state') or {}
        if us.get('needs_manual_update'):
            flags += ' ⚠upd'
        if p.get('stale_status'):
            flags += ' ⚠cached'
        if not p.get('online'):
            flags += ' ⚠off'
        _bwcols = f' {bw_pct} {bw_ub}' if show_bw else ''
        out.append(
            f'  {pid} {role} {kg} {name} {step} {el_col}{_bwcols} {ver} {ci_col} {last}'
            + (f'  {bw_extra_s}' if bw_extra_s else '')
            + flags
        )

    # --- Active Zenodo uploads (peers in *upload* steps) ---------
    upl = []
    disk_warn = []
    for p in (d.get('peers') or []):
        ps = (p.get('processor_state') or '').lower()
        step = (p.get('current_kg_step') or '').lower()
        if ps in ('running', 'processing') and ('upload' in step
                                                 or step in ('zenodo',)):
            cs = p.get('current_kg_step_detail') or '-'
            upl.append((p.get('id'), p.get('current_kg'),
                        p.get('current_kg_name'), step, cs))
        # Disk pressure (some statuses include `disk_free_gb`).
        df = p.get('disk_free_gb')
        if df is None:
            df = (p.get('system') or {}).get('disk_free_gb')
        if isinstance(df, (int, float)) and df < 5:
            disk_warn.append((p.get('id'), df))
    if upl:
        out.append('')
        if uploads_full:
            out.append(f'active zenodo uploads ({len(upl)}):')
            for pid, kg, name, step, detail in upl:
                out.append(f'  {(pid or "?")[:6].ljust(6)} kg={kg or "-":<8} '
                           f'{(name or "")[:20].ljust(20)} {step:<14} '
                           f'{(detail or "")[:80]}')
        else:
            # One line: step histogram + peer ids. The roster's step
            # column already names the KG per peer; ?uploads=1 restores
            # the full table.
            _sh: dict = {}
            for _, _, _, step, _ in upl:
                k = step.replace('upload_', '').replace('_gpkg', '')
                k = k.strip('_') or 'v1'
                _sh[k] = _sh.get(k, 0) + 1
            _sh_s = ' '.join(f'{k}={v}' for k, v in
                             sorted(_sh.items(), key=lambda kv: -kv[1]))
            _ids = ','.join(str(x[0]) for x in upl)
            out.append(f'zenodo uploads active: {len(upl)}/'
                       f'{sum(1 for p in (d.get("peers") or []) if (p.get("processor_state") or "").lower() in ("running", "processing"))}'
                       f' running · {_sh_s} · {_ids} (uploads=1 for table)')
    if disk_warn:
        out.append('')
        out.append('disk pressure (<5 GB free):')
        for pid, df in sorted(disk_warn, key=lambda x: x[1]):
            out.append(f'  {pid:<6} {df:.1f} GB')

    # --- Recent stale-peer / rollout events ----------------------
    # Pull the last few "director" peer events (graceful update,
    # hard update, queue sync of newly added peers, capacity drift)
    # so the agent can see whether the auto-update wave is making
    # progress without grepping the full 24h log.
    try:
        if _COMBINED_LOG_PATH.exists():
            with open(_COMBINED_LOG_PATH, 'r', encoding='utf-8') as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - 256 * 1024))
                tail2 = fh.read()
            evs = []
            # warn_top(1h): cluster warnings/errors from the same tail
            # read into signatures so the dominant failure mode is one
            # line, not 40 log rows. (Reads the same 256 KB tail.)
            _wt_since = (datetime.now(timezone.utc)
                         - timedelta(hours=1)).isoformat()
            _wt: dict = {}
            for line in tail2.split('\n'):
                if not line.strip():
                    continue
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                _lv = (e.get('level') or '').lower()
                if _lv in ('warning', 'error') and \
                        (e.get('ts') or '') >= _wt_since and \
                        not _is_bev_proxy_noise(e.get('msg', '')):
                    _sig = _ptxt_warn_signature(e.get('msg', ''))
                    _ent = _wt.setdefault(_sig, [0, set()])
                    _ent[0] += 1
                    _ent[1].add(e.get('peer') or '?')
                if e.get('peer') != 'director':
                    continue
                msg = (e.get('msg') or '').lower()
                if not any(kw in msg for kw in (
                        'graceful update', 'hard update', 'auto-retry',
                        'rollout', 'cred ', 'capacity', 'park', 'plan drift')):
                    continue
                evs.append(e)
            if _wt:
                _top = sorted(_wt.items(), key=lambda kv: -kv[1][0])[:8]
                _tot = sum(v[0] for v in _wt.values())
                out.append('')
                out.append(f'warn_top(1h): {_tot} warn/err in '
                           f'{len(_wt)} clusters (top {len(_top)}; '
                           f'count×peers → signature):')
                for _sig, (_n, _peers) in _top:
                    out.append(f'  {_n:4d}×{len(_peers):<3d} {_sig}')
            if evs:
                out.append('')
                out.append('recent director events (rollout/creds, last 12):')
                for e in evs[-12:]:
                    ts = (e.get('ts') or '')[5:19].replace('T', ' ')
                    out.append(f'  {ts} {(e.get("msg") or "")[:120]}')
    except Exception:
        pass

    # --- Failed KGs ---------------------------------------------
    fk = (prog.get('failed_kgs') or [])[:8]
    if fk:
        out.append('')
        out.append('recent failures:')
        for f in fk:
            out.append(
                '  ' + _short(f.get('code', ''), 6).ljust(6) + '  '
                + _short(f.get('step', '-'), 12).ljust(12) + '  '
                + _short(f.get('error', '-'), 90)
            )

    # --- Priority queue head ------------------------------------
    try:
        pq_path = Path('data/austria_processor/priority_queue.json')
        pq = json.loads(pq_path.read_text()) if pq_path.exists() else []
    except Exception:
        pq = []
    if pq:
        out.append('')
        head = pq[:6]
        codes = ', '.join(str(x.get('code') if isinstance(x, dict) else x)
                          for x in head)
        out.append(f'priority queue ({len(pq)}): {codes}'
                   + (' …' if len(pq) > len(head) else ''))

    # --- Merged log (live 24h ring + per-day archive) -----------
    _skip_log = (nlog <= 0)
    out.append('')
    if _skip_log:
        out.append('merged log: suppressed (log=0)')
    else:
        out.append(f'merged log (last {nlog}'
               + (f', {hours_back:g}h back' if hours_back != 24.0 else '')
               + (' warn+err' if warn_only else '')
               + (', peer~' + peer_q if peer_q else '')
               + (', q~' + msg_q if msg_q else '')
               + ('' if verbose else ', bev-proxy-noise hidden')
               + ', newest first):')
    log_lines = []
    since_iso = (datetime.now(timezone.utc)
                 - timedelta(hours=hours_back)).isoformat()

    def _accept(e):
        if e.get('ts', '') < since_iso:
            return False
        lvl = (e.get('level') or 'info').lower()
        if warn_only and lvl not in ('warning', 'error'):
            return False
        if peer_q and peer_q not in str(e.get('peer', '')).lower():
            return False
        if msg_q and msg_q not in str(e.get('msg', '')).lower():
            return False
        if not verbose and _is_bev_proxy_noise(e.get('msg', '')):
            return False
        return True

    try:
        if _skip_log:
            raise _StopLogRead
        # Pull from per-day archive when the requested window predates
        # the live ring (or when the ring's first ts is later than
        # ``since_iso``). Cheap: archives are gzipped and we only iterate
        # files for days that overlap the window.
        ring_first = ''
        if _COMBINED_LOG_PATH.exists():
            with open(_COMBINED_LOG_PATH, 'r', encoding='utf-8') as fh:
                first = fh.readline()
            try:
                ring_first = json.loads(first).get('ts', '') if first else ''
            except Exception:
                ring_first = ''
        if (not ring_first) or since_iso < ring_first:
            for line in _read_archive_range(since_iso, ''):
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if _accept(e):
                    log_lines.append(e)
        if _COMBINED_LOG_PATH.exists():
            with open(_COMBINED_LOG_PATH, 'rb') as fh:
                # Read tail directly to avoid loading large files when
                # the window is short (default 24h fits in <2 MB).
                # Binary mode: a text-mode seek can land inside a
                # multi-byte UTF-8 sequence and the whole read then
                # dies with "can't decode byte 0x80 in position 0"
                # (seen 2026-10-19 — every /process.txt log block
                # blank). The partial first line is dropped by the
                # json.loads() guard below.
                fh.seek(0, 2)
                size = fh.tell()
                # Adaptive tail: start at 1 MiB and double until the
                # oldest complete line predates the requested window
                # (or the whole file is read). The ring is ~25 MB at
                # 50 peers (1 MiB ≈ 2 h), so a fixed 1 MiB tail
                # silently blanked every `?q=<kg>&hours=12` query
                # (seen 2026-10-30).
                tail_bytes = size if hours_back > 24 else 1024 * 1024
                while True:
                    fh.seek(max(0, size - tail_bytes))
                    tail = fh.read().decode('utf-8', errors='replace')
                    if tail_bytes >= size:
                        break
                    _nl = tail.find('\n')
                    try:
                        _first_ts = json.loads(
                            tail[_nl + 1:tail.find('\n', _nl + 1)]
                        ).get('ts', '')
                    except Exception:
                        _first_ts = ''
                    if _first_ts and _first_ts <= since_iso:
                        break
                    tail_bytes *= 2
            for line in tail.split('\n'):
                if not line.strip():
                    continue
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if _accept(e):
                    log_lines.append(e)
    except _StopLogRead:
        pass
    except Exception as _e:
        out.append(f'  (log read error: {_e})')
    log_lines.sort(key=lambda e: e.get('ts', ''), reverse=True)
    # Collapse consecutive identical (peer, msg) pairs — retry loops
    # produce dozens of near-identical lines; one line + ×N suffices.
    _prev_key = None
    _dup_n = 0
    _rendered = 0
    for e in log_lines:
        if _rendered >= nlog:
            break
        msg = e.get('msg', '')
        key = (e.get('peer'), msg)
        if key == _prev_key:
            _dup_n += 1
            continue
        if _dup_n:
            out[-1] += f' ×{_dup_n + 1}'
            _dup_n = 0
        _prev_key = key
        # MM-DD HH:MM — seconds never matter for triage and the date
        # disambiguates midnight crossings / archive reads.
        ts = (e.get('ts') or '')[5:16].replace('T', ' ')
        peer = _short(e.get('peer', '-'), 8).ljust(8)
        lvl = (e.get('level') or 'info')[0].upper()
        kg = e.get('kg') or ''
        kg_s = f' [{kg}]' if kg else ''
        if not verbose:
            msg = _ptxt_compact_msg(msg, str(kg))
        # Cap message length — 'creds revalidated' style lines carry a
        # 400+ char per-cred tail that costs ~100 tokens each. Verbose
        # mode keeps the full text.
        if not verbose and len(msg) > 220:
            msg = msg[:219] + '…'
        out.append(f'  {ts} {lvl} {peer}{kg_s} {msg}')
        _rendered += 1
    if _dup_n:
        out[-1] += f' ×{_dup_n + 1}'

    out.append('')
    out.append(
        '# params: log=N|0 warn=1 hidden=1 attn=1 roster=0 creds=1 bw=1 sweep=N greenfix=N qc=N|key '
        'uploads=1 stall=N peer=<substr> q=<substr> hours=H verbose=1 help=1'
    )
    # --- Distil health banner (inserted just under the title) ----
    try:
        _hb = []
        _flags = []
        if _health.get('dormant'):
            _flags.append(
                'FLEET-DORMANT(since '
                + str(_health['dormant'].get('since', '?')) + ')')
        if _health.get('run_complete'):
            _flags.append(
                'RUN-COMPLETE(hold since '
                + str(_health['run_complete'].get('since', '?')) + ')')
        if _health.get('edge_unreachable'):
            _flags.append(
                'EDGE-INBOUND-UNREACHABLE(since '
                + str(_health['edge_unreachable'].get('unreachable_since', '?'))
                + ', peers cannot reach director public URL)')
        if _health.get('ha_flapping'):
            _flags.append(f'HA-FLAPPING({_health["ha_flapping"]} takeovers/6h)')
        if _health.get('zenodo_lossy'):
            _zl = _health['zenodo_lossy']
            _flags.append(
                f'ZENODO-LOSSY({_zl["gb_h"]:.1f}GB/h landing, '
                f'{_zl.get("put_final", 0)} PUTs gave up/1h, '
                f'{_zl.get("n_peers_15m", "?")} peers/15m)')
        if _health.get('zenodo_degraded'):
            _flags.append(
                'ZENODO-DEGRADED(since '
                + str(_health['zenodo_degraded'].get('since', '?'))
                + f', {_health["zenodo_degraded"].get("n_peers_15m", "?")} peers/15m, '
                + f'{_health["zenodo_degraded"].get("n_peers_since_trip", "?")} since trip)')
        cpu = _health.get('cpu')
        if cpu and cpu.get('n'):
            _frac = cpu['throttled'] / cpu['n']
            if _frac >= 0.5 or cpu['steal_med'] >= 40:
                _flags.append(
                    f'CPU-STARVED({cpu["throttled"]}/{cpu["n"]} '
                    f'thr, steal_med={cpu["steal_med"]:.0f}%)')
            else:
                _hb.append(
                    f'cpu {cpu["throttled"]}/{cpu["n"]} thr '
                    f'({cpu["steal_med"]:.0f}% steal)')
        bw = _health.get('bw') if show_bw else None
        if bw and bw.get('nominal'):
            # Loud flag only when there is *evidence* of a real wall
            # (≥1 quality-grade observed_cap across the fleet). The
            # nominal budget is a guess and per-peer vnstat cycles don't
            # match renew_day, so used_gb legitimately exceeds nominal
            # on long-lived VMs — same evidence-only doctrine as
            # _peer_bw_depleted. Without this gate the banner reads
            # BW-OVER-NOMINAL permanently and drowns real signals
            # (tripped the moment the Aug-2026 shutdown shrank the
            # roster from 101 to 8, dividing nominal by ~13 while
            # used_gb stayed cumulative).
            if bw['used'] >= bw['nominal'] and bw.get('cap_obs'):
                _flags.append(
                    f'BW-OVER-NOMINAL({bw["used"]:.0f}/'
                    f'{bw["nominal"]:.0f}GB, parked={bw["parked"]})')
            else:
                _hb.append(
                    f'bw {bw["used"]:.0f}/{bw["nominal"]:.0f}GB '
                    f'parked={bw["parked"]}')
        if _health.get('primary_net'):
            _pn = _health['primary_net']
            _flags.append(
                f'PRIMARY-NET-HIGH({_pn["out"]:.0f}+{_pn["in"]:.0f}MB/h)')
        if _health.get('hansen_gaps'):
            _flags.append(_health['hansen_gaps'])
        kgf = _health.get('kg_fail')
        if kgf:
            if kgf['fk_per_h'] >= 1.0 or kgf['pk_per_h'] >= 2.0:
                _flags.append(
                    f'KG-FAILURES(fail={kgf["fk_per_h"]:.1f}/h '
                    f'partial={kgf["pk_per_h"]:.1f}/h)')
            else:
                _hb.append(
                    f'kg_fail={kgf["fk_per_h"]:.1f}/h')
        pr = _health.get('progress')
        if pr:
            _hb.insert(0,
                       f'{pr["done"]}/{pr["total"]} ({pr["pct"]:.0f}%) '
                       f'@{pr["rate"]:.2f}/h eta {_hms(pr["eta"])}')
            _v2h = _health.get('v2')
            if _v2h:
                _hb.insert(1,
                           f'{_v2h["current_version"]}='
                           f'{_v2h["upgraded_current"]}/{pr["total"]} '
                           f'@{_v2h["rate_per_h"]:.1f}/h '
                           f'(stale_v2={_v2h["stale_total"]})')
        _status = 'OK' if not _flags else ' '.join(_flags)
        _banner = 'health:   ' + _status
        if _hb:
            _banner += ' · ' + ' · '.join(_hb)
        out.insert(1, _banner)
    except Exception:
        log.exception('process.txt health banner failed')

    try:
        out = _ptxt_layout(out)
    except Exception:
        log.exception('process.txt layout pass failed')
    body = '\n'.join(out) + '\n'
    try:
        cache[_cache_key] = (_now_t, body)
        # Bound cache size so unique query strings can't blow it up.
        if len(cache) > 64:
            for _k in list(cache.keys())[: len(cache) - 64]:
                cache.pop(_k, None)
    except Exception:
        pass
    return Response(body, mimetype='text/plain; charset=utf-8',
                    headers={'X-Cache': 'miss'})


@app.route('/process.html')
def process_html():
    """Processor / director dashboard.  Served from the operator tier only
    (loopback by default — ssh-tunnel to ``config.APP_PORT`` or set
    ``SRTM_APP_BIND``); the mutating calls it makes are gated by
    ``_enforce_operator_gate``.  The public tier never relays it."""
    if _public_request():
        return jsonify({'error': 'not_found'}), 404
    return app.send_static_file('process.html')


@app.route('/')
def index():
    # ?share=X&dl=gpkg → redirect to GPKG download
    share_id = request.args.get('share', '')
    dl = request.args.get('dl', '').lower()
    if share_id and dl in ('gpkg', 'geopackage'):
        qs = '&'.join(f'{k}={v}' for k, v in request.args.items()
                       if k not in ('share', 'dl'))
        url = f'/api/v1/share/{share_id}/download.gpkg'
        if qs:
            url += '?' + qs
        return redirect(url)
    return app.send_static_file('index.html')


def _orphan_sweep_thread():
    time.sleep(15)   # let the old gunicorn workers finish dying first
    _resume_orphaned_tasks_once()


_start_bg(_orphan_sweep_thread, name='task-orphan-sweep')


if __name__ == '__main__':
    app.run(host=_config.APP_BIND, port=_config.APP_PORT, debug=False, threaded=True)

"""Tree apices and structures for ``/api/v1/trees/bbox`` — read straight from
the NE cells corpus (``data/ne/<kg>.h3b``, NET1 / NEB1 rows), no second copy
on disk.

Why: the legacy ``search_index.kg_trees`` table (sampled, h ≥ 20 m) stopped
being written with the Kataster purge (2026-10-13) and was emptied by the
next force rebuild — ``/trees/bbox`` then answered ``ready:true, count:0``
nationwide.  The NE corpus already carries EVERY apex (all heights) and
every structure, so the endpoint now queries it directly.

Tallest-first with a limit needs an accelerator: ``cells.sqlite`` ``chunk``
gets ``hmax`` / ``bmax`` columns (quarter-metres, 0–255) = tallest apex /
structure per res-10 chunk, filled by ``cells_api.index_file`` (ingest) and
``backfill_hmax`` (one-off / lazy).  A query walks the chunks of the bbox
by that max desc and stops as soon as the next chunk cannot beat the
limit-th object found.  Chunks whose max is unknown (NULL) are scanned first.

``realistic`` (default on) removes what the QA rules / flag stores call
unrealistic: data-derived height rules (see ``TREE_*`` constants), apices / structures with a high-or-
critical row in ``feedback.sqlite`` (``flags``), the apices of linear-noise
runs (``ne_linear.py`` — per apex, machine-flagged), and anything in a res-12
cell that carries an open / confirmed public flag with a negative claim
(``public_flags``: too_tall, spurious, artifact, misplaced, wrong_height).
"""
from __future__ import annotations

import logging
import math
import hashlib
import threading
import time

import numpy as np

import cells_api as ca
import ne_pos_fix as _pos_fix
import ne_rebin as _rebin
import tree_rule
import tree_slope

log = logging.getLogger('ne_trees')

KINDS = ('trees', 'structures')
# Tree plausibility rules, derived from 18 M apices in 250 random KGs (2026-11):
# counts per 5 m band decay ~x0.1 above 40 m (52k/4k/405/149) then jump to 448 in
# the saturated >= 60 m bin -> that bin is ~90 % masts / wind turbines / cranes.
# A "spike" (tallest apex of its res-10 chunk with h/p90 > 1.6, or > 15 m above
# the second tallest) occurs in 0.2-0.4 % of ordinary trees but in 27 / 48 / 69 %
# of the 50-55 / 55-60 / >= 60 m bands.  Below 45 m spikes are real trees.
# The rule itself lives in tree_rule.py (shared with ne_h3.write_h3b); files whose header lists
# the hidden rows (net1.tree_rule) are read from it, never evaluated twice.  Files keep every apex.
TREE_H_SATURATED = tree_rule.H_SATURATED
TREE_SPIKE_H = tree_rule.SPIKE_H
TREE_SPIKE_RATIO = tree_rule.SPIKE_RATIO
TREE_SPIKE_GAP = tree_rule.SPIKE_GAP
STRUCT_H_MAX = {                # per type, metres (realistic=1)
    'roof': 250.0, 'greenhouse': 15.0, 'solar_panel': 12.0, 'mast': 350.0, 'wind_turbine': 260.0,
    'substation': 40.0, 'bridge': 200.0, 'wall': 12.0, 'fence': 6.0,
}
STRUCT_CONF_MIN = 0.2
NEGATIVE_CLAIMS = ('too_tall', 'spurious', 'artifact', 'misplaced', 'wrong_height')
FLAG_LAYERS = {'trees': ('trees', 'cells.trees'), 'structures': ('structures', 'cells.structures', 'landmarks', 'buildings')}
LEGACY_FLAG_KIND = {'trees': 'top_tree', 'structures': 'top_by_type'}
MAX_LIMIT = 20000              # hard cap; default 2000 (a 5 km² alpine tile holds >2000 apices ≥ 35 m)
DEFAULT_LIMIT = 2000
DEFAULT_MIN_H = 3.0            # the cell products' apex population (NET1 min_h_m)
MAX_AREA_DEG2 = 0.25
CHUNK_BUDGET = 6000             # hard cap on chunk inflations per request (~1.5 s cold)
EDGE_PAD_DEG = 0.0015           # ~110 m: r10 cells whose centre is just outside still hold bbox objects
_COL = {'trees': 'hmax', 'structures': 'bmax'}
_CNT = {'trees': 'trees', 'structures': 'bld'}


# ── index column (hmax / bmax) ─────────────────────────────────────────

def ensure_schema(conn=None) -> None:
    c = conn or ca._idx_conn(write=True)
    if c is None:
        return
    cols = {r[1] for r in c.execute('PRAGMA table_info(chunk)')}
    with ca._idx_write_lock:
        for col in ('hmax', 'bmax'):
            if col not in cols:
                c.execute(f'ALTER TABLE chunk ADD COLUMN {col} INTEGER')
        c.commit()


def _have_cols(c) -> bool:
    cols = {r[1] for r in c.execute('PRAGMA table_info(chunk)')}
    return 'hmax' in cols and 'bmax' in cols


def chunk_max_from_file(kg: str, hdr: dict | None = None) -> dict[int, tuple[int, int]]:
    """{r10: (hmax_q, bmax_q)} for every chunk of ``<kg>.h3b`` (q = m*4; 0 = none) — of the
    chunk AS SERVED (after ``ne_rebin``: an apex counts under the chunk of its served cell)."""
    kg = str(kg).zfill(5)
    h = hdr or ca.header(kg, with_chunks=True)
    out: dict = {}
    if not h:
        return out
    live = _rebin.live_r10s(int(c['r10'], 16) for c in h.get('chunks') or [] if int(c.get('trees') or 0))
    for hrow in h.get('chunks') or []:
        r10 = int(hrow['r10'], 16)
        nt, nb = int(hrow.get('trees') or 0), int(hrow.get('bld') or 0)
        if r10 not in live and not nb:       # no apex stored here or next door (ne_rebin moves at most one chunk)
            out[r10] = (0, 0)
            continue
        row = dict(hrow, r10=r10, trees=nt, bld=nb)
        try:
            ch = ca._load_chunk(kg, row, h, qa=False)
        except Exception as ex:  # noqa: BLE001
            log.warning('ne_trees: chunk %s/%x unreadable for hmax: %s', kg, r10, ex)
            continue
        tw = ch.trees.astype(np.uint32); bw = ch.bld.astype(np.uint64)
        hq = int(((tw >> 10) & 255).max()) if tw.size else 0
        bq = int(((bw >> np.uint64(10)) & np.uint64(255)).max()) if bw.size else 0
        out[r10] = (hq, bq)
    return out


def write_max(kg: str, hm: dict, conn=None) -> int:
    c = conn or ca._idx_conn(write=True)
    if c is None or not hm:
        return 0
    ensure_schema(c)
    kg = str(kg).zfill(5)
    with ca._idx_write_lock:
        c.executemany('UPDATE chunk SET hmax=?, bmax=? WHERE r10=? AND kg=?',
                      [(v[0], v[1], k, kg) for k, v in hm.items()])
        c.commit()
    return len(hm)


def index_kg(kg: str, hdr: dict | None = None) -> int:
    """Hook for ``cells_api.index_file``: fill hmax/bmax for a freshly (re)indexed file."""
    n = write_max(kg, chunk_max_from_file(kg, hdr))
    c = ca._idx_conn(write=True)
    if c is not None and n:
        with ca._idx_write_lock:
            c.execute('INSERT OR REPLACE INTO meta VALUES (?, ?)', ('hmax_exact:' + str(kg).zfill(5), _rebin.REBIN_ID)); c.commit()
    return n


def backfill_hmax(limit: int | None = None, log_every: int = 200, force: bool = False) -> dict:
    """Fill ``chunk.hmax/bmax`` for every KG that still has NULLs.  Idempotent;
    safe to run while serving (short write transactions per KG).  ``force``: every file not
    yet recomputed under the current ``ne_rebin.REBIN_ID`` (resumable: meta ``hmax_exact:<kg>``)
    — replaces the upper bounds of ``ne_rebin.bound_hmax`` by exact values."""
    c = ca._idx_conn(write=True)
    ensure_schema(c)
    kgs = [r[0] for r in c.execute('SELECT DISTINCT kg FROM chunk WHERE hmax IS NULL OR bmax IS NULL ORDER BY kg')]
    if force:
        done = {r[0][11:] for r in c.execute("SELECT k FROM meta WHERE k LIKE 'hmax_exact:%' AND v=?", (_rebin.REBIN_ID,))}
        kgs = sorted(set(kgs) | ({r[0] for r in c.execute('SELECT kg FROM file')} - done))
    if limit:
        kgs = kgs[:limit]
    t0 = time.time(); n = 0
    for i, kg in enumerate(kgs, 1):
        try:
            n += write_max(kg, chunk_max_from_file(kg), c)
            if force:
                with ca._idx_write_lock:
                    c.execute('INSERT OR REPLACE INTO meta VALUES (?, ?)', ('hmax_exact:' + kg, _rebin.REBIN_ID)); c.commit()
        except Exception as ex:  # noqa: BLE001
            log.warning('ne_trees backfill %s: %s', kg, ex)
        ca._chunk_lru.pop_if(lambda k, _kg=kg: k[0] == _kg)   # don't let the scan evict hot chunks
        if log_every and i % log_every == 0:
            log.info('ne_trees backfill: %d/%d KGs, %d chunks, %.0fs', i, len(kgs), n, time.time() - t0)
    return {'kgs': len(kgs), 'chunks': n, 'seconds': round(time.time() - t0, 1)}


_bf_lock = threading.Lock()
_bf_state = {'running': False, 'last': None}


def backfill_in_background() -> bool:
    """Start one lazy backfill thread per process if the index has NULLs."""
    st = status()
    if not st['ok'] or not st['missing']:
        return False
    with _bf_lock:
        if _bf_state['running']:
            return False
        _bf_state['running'] = True

    def run():
        try:
            _bf_state['last'] = backfill_hmax()
        except Exception as ex:  # noqa: BLE001
            log.warning('ne_trees background backfill: %s', ex)
        finally:
            _bf_state['running'] = False

    threading.Thread(target=run, name='ne_trees_backfill', daemon=True).start()
    return True


def status() -> dict:
    """Health block: is the apex path answerable at all?"""
    c = ca._idx_conn()
    if c is None:
        return {'ok': False, 'files': 0, 'chunks': 0, 'trees': 0, 'structures': 0, 'missing': 0,
                'error': 'no cells index'}
    files, chunks, trees, bld = c.execute('SELECT (SELECT count(*) FROM file), count(*), sum(trees), sum(bld) FROM chunk').fetchone()
    miss = -1
    if _have_cols(c):
        miss = int(c.execute('SELECT sum(hmax IS NULL OR bmax IS NULL) FROM chunk').fetchone()[0] or 0)
    out = {'ok': bool(files and trees), 'files': int(files or 0), 'chunks': int(chunks or 0),
           'trees': int(trees or 0), 'structures': int(bld or 0), 'missing': miss,
           'backfill_running': _bf_state['running']}
    if not out['ok']:
        out['error'] = 'cells index has no files/trees — ne_ingest / cells_api.rebuild_index()'
    return out


# ── QA: "realistic" filter ─────────────────────────────────────────────

_pf_cache: dict = {}
_pf_lock = threading.Lock()
_PF_TTL = 600.0


FLAG_APEX_M = 2.5            # a point report on a tree hides the apex within this distance of it


_fr_cache: dict = {}


def flag_rev(kg: str) -> str:
    """State token of the reader flags of one KG file ('' = none) — part of the /trees/bbox ETag and the
    validity key of :func:`_flags`, so a flag / retract / moderation shows on the next request in every
    worker.  Machine rows (auto-linear, auto-slope) are left out: ``ne_linear`` / ``tree_slope.state_token`` cover them.
    A hash of what the rows say (not of when / how often: a folded repeat changes nothing).
    One tiny indexed query per KG, and only when the DB changed since the last look (data_version)."""
    try:
        import public_flags as pf
        c = pf._conn()
        gt = (str(pf.DB_PATH), c.execute('PRAGMA data_version').fetchone()[0], c.total_changes)
        key = (id(c), str(kg))
        hit = _fr_cache.get(key)
        if hit and hit[0] == gt:
            return hit[1]
        pf._load_dict(c)
        h = hashlib.sha1(); n = 0
        for row in c.execute('SELECT skey, cell, layer, claim, status, lon_e6, lat_e6, observed, expected, epoch FROM report '
                             f'WHERE kg=? AND cell IS NOT NULL AND {pf.tree_qc_sql()} AND {pf.PUB_SQL} ORDER BY id', (str(kg),)):
            h.update(repr(tuple(row)).encode()); n += 1
        tok = f'{n}.{h.hexdigest()[:12]}' if n else ''
        if len(_fr_cache) > 20000:
            _fr_cache.clear()
        _fr_cache[key] = (gt, tok)
        return tok
    except Exception as ex:  # noqa: BLE001
        log.debug('ne_trees flag_rev %s: %s', kg, ex)
        return ''


def flags_token(kgs) -> str:
    """'' when no KG of ``kgs`` has a reader flag, else 'kg:rev|…' (ETag component)."""
    return '|'.join(f'{k}:{t}' for k, t in ((k, flag_rev(k)) for k in sorted(map(str, kgs))) if t)


def _flags(kg: str, kind: str) -> tuple:
    """(cells, points) of ``kg`` with an open / confirmed negative public flag on this kind's layers.

    A report on the ``trees`` layer that carries a point is about ONE tree: it becomes a row
    of ``points`` ([x, y, h_m | nan] in EPSG:3035) and hides only the apex it names
    (:func:`_flag_hits`).  Everything else (cell-keyed reports, ``cells.trees``, structures)
    hides the res-12 cell as before."""
    key = (kg, kind); now = time.time(); rev = flag_rev(kg)
    with _pf_lock:
        hit = _pf_cache.get(key)
        if hit and now - hit[0] < _PF_TTL and hit[2] == rev:
            return hit[1]
    cells: set[int] = set(); pts = []; mrg = None; tops = []
    try:
        import json
        import public_flags as pf
        c = pf._conn()
        pf._load_dict(c)
        lay = [pf._DICT.get(('layer', l)) for l in FLAG_LAYERS[kind]]
        clm = [pf._DICT.get(('claim', x)) for x in NEGATIVE_CLAIMS]
        lay = [x for x in lay if x is not None]; clm = [x for x in clm if x is not None]
        if lay and clm:
            # machine reports of the tree QCs never hide a cell: ne_linear hides single apices itself, tree_slope none
            tree_layer = pf._DICT.get(('layer', 'trees')) if kind == 'trees' else None
            ok_id = pf._DICT.get(('claim', 'looks_right'))
            q = ('SELECT cell, layer, lon_e6, lat_e6, observed, skey, expected, epoch, status, claim FROM report WHERE kg=? AND cell IS NOT NULL '
                 'AND status IN (0,1) AND layer IN (%s) AND (claim IN (%s) OR (claim=? AND skey < ?))'
                 % (','.join('?' * len(lay)), ','.join('?' * len(clm)))) + f' AND {pf.tree_qc_sql()} AND {pf.PUB_SQL}'
            ll = []; crows = []
            for cell, layer, lo, la, obs, skey, exp, ep, stt, clid in c.execute(
                    q, (kg, *lay, *clm, -1 if ok_id is None else ok_id, -(1 << 32))):
                if skey < -(1 << 32):
                    # "same tree" flag (tree_crown.py) or the objection to one: keyed by the extra apex itself
                    if tree_layer is not None and layer == tree_layer:
                        crows.append((skey, exp, obs, ep, stt, clid == ok_id))
                elif tree_layer is not None and layer == tree_layer and lo is not None and la is not None:
                    h = None
                    try:
                        o = json.loads(obs) if obs else {}
                        h = o.get('h_m', (o.get('nearest') or {}).get('h_m'))
                    except Exception:  # noqa: BLE001
                        pass
                    ll.append((lo / 1e6, la / 1e6, float('nan') if h is None else float(h)))
                else:
                    cells.add(int(cell))
            if ll:
                xs, ys = ca._tf('EPSG:4326', 'EPSG:3035').transform([p[0] for p in ll], [p[1] for p in ll])
                pts = [(x, y, p[2]) for x, y, p in zip(xs, ys, ll)]
            if crows:
                # hide exactly the merged tops, hand their crown area to the tree they belong to
                import tree_crown
                mrg, tops, hide = tree_crown.resolve(crows, pf._epoch_now(kg))
                pts = list(pts) + [(float(x), float(y), float('nan')) for x, y in hide]
    except Exception as ex:  # noqa: BLE001
        log.debug('ne_trees flags %s: %s', kg, ex)
    val = (cells, np.array(pts, np.float64).reshape(-1, 3), mrg, tops)
    with _pf_lock:
        _pf_cache[key] = (now, val, rev)
        if len(_pf_cache) > 4000:
            _pf_cache.pop(next(iter(_pf_cache)))
    return val


def flagged_cells(kg: str, kind: str) -> set[int]:
    return _flags(kg, kind)[0]


def _flag_hits(d: dict, pts: np.ndarray) -> list:
    """Indices of the apices of chunk ``d`` that the point reports ``pts`` name: per report
    the nearest apex within FLAG_APEX_M, preferring one of the reported height."""
    out = []
    x = d['x']; y = d['y']
    for px, py, ph in pts:
        dd = np.hypot(x - px, y - py)
        near = np.flatnonzero(dd <= FLAG_APEX_M)
        if not near.size:
            continue
        if ph == ph:
            same = near[np.abs(d['h'][near] - ph) <= 0.26]
            if same.size:
                near = same
        out.append(int(near[np.argmin(dd[near])]))
    return out


def legacy_flagged_points(kg: str, kind: str) -> set:
    try:
        import landscape_query as lq
        # QA centroids were recorded in the product's stored frame (ne_pos_fix)
        return _pos_fix.shift_lonlat_points(kg, lq.flagged_points(kg, LEGACY_FLAG_KIND[kind]))
    except Exception:  # noqa: BLE001
        return set()


# ── query ──────────────────────────────────────────────────────────────

def _chunk_rows_bbox(w, s, e, n, kind: str) -> list[dict]:
    """chunk rows (with hmax/bmax when known) for the res-10 cells of the padded bbox."""
    r10s = ca.ids_in_bbox(w - EDGE_PAD_DEG, s - EDGE_PAD_DEG, e + EDGE_PAD_DEG, n + EDGE_PAD_DEG, res=10)
    c = ca._idx_conn()
    if r10s.size == 0 or c is None:
        return []
    col = _COL[kind] if _have_cols(c) else 'NULL'
    sel = f'c.r10, c.kg, c.off, c.len, c.raw_len, c.cells, c.trees, c.bld, f.mtime, {col}'
    ids = [int(x) for x in np.unique(r10s).tolist()]
    out = []; idx_mtime = {}
    for i in range(0, len(ids), ca.MAX_SQL_IN):
        part = ids[i:i + ca.MAX_SQL_IN]
        q = f'SELECT {sel} FROM chunk c LEFT JOIN file f ON f.kg = c.kg WHERE c.r10 IN (%s)' % ','.join('?' * len(part))
        for row in c.execute(q, part):
            d = dict(zip(('r10', 'kg', 'off', 'len', 'raw_len', 'cells', 'trees', 'bld'), row[:8]))
            d['max'] = row[9]
            out.append(d); idx_mtime[row[1]] = row[8]
    rows = ca._reconcile_stale_rows(out, idx_mtime, set(ids))
    for d in rows:
        d.setdefault('max', None)
    return rows


def _decode(kind: str, ch) -> tuple[np.ndarray, np.ndarray, dict]:
    """→ (heights, per-object cell row index, decoded columns) for one chunk."""
    if kind == 'trees':
        d = ca.decode_trees(ch.trees)
        cnt = ch.obs['tn'].astype(np.int64); n = ch.trees.size; h = d['h_m']
    else:
        d = ca.decode_structures(ch.bld)
        cnt = ch.obs['sn'].astype(np.int64); n = ch.bld.size; h = d['h_max_m']
    cell_idx = np.repeat(np.arange(ch.cells), cnt)[:n]
    return h, cell_idx, d


# ── decoded-chunk cache ────────────────────────────────────────────────
# One fully decoded, reprojected chunk per (kg, digest, r10, kind): lon/lat,
# heights, attributes and the *height-independent* part of the realistic
# rule (saturation / spike / per-type caps / confidence).  A band request
# (3–8, 8–14 …) over an already-seen tile is then a boolean mask per chunk —
# no inflate, no decode, no pyproj — so a client's 4 parallel bands cost
# roughly one scan.  The bbox / min_h / max_h / flag filters stay per request.

def _dec_bytes(d: dict) -> int:
    return sum(int(v.nbytes) for v in d.values() if hasattr(v, 'nbytes')) + 256


import mem_lru as _mem_lru
_dec_lru = _mem_lru.ByteLRU('ne_trees_decoded', 96, sizer=_dec_bytes, env='NE_TREES_DECODED_MB')
_STRUCT_CAP = None


def _struct_cap() -> np.ndarray:
    global _STRUCT_CAP
    if _STRUCT_CAP is None:
        _STRUCT_CAP = np.array([STRUCT_H_MAX.get(t, 300.0) for t in ca.STRUCTURE_TYPES]
                               + [300.0] * (16 - len(ca.STRUCTURE_TYPES)))
    return _STRUCT_CAP


_dec_locks = [threading.Lock() for _ in range(256)]   # striped single-flight: concurrent bands of a cold
                                                        # tile decode each chunk once, not once per request


def _decoded_chunk(kg: str, r: dict, hdr: dict, kind: str) -> dict | None:
    key = (kg, hdr['neo1_digest'] + _pos_fix.tag(kg), int(r['r10']), kind)
    d = _dec_lru.get(key)
    if d is not None:
        return d
    with _dec_locks[hash(key) & 255]:
        d = _dec_lru.get(key)
        if d is not None:
            return d
        return _decode_chunk_uncached(key, kg, r, hdr, kind)


def _decode_chunk_uncached(key, kg: str, r: dict, hdr: dict, kind: str) -> dict:
    ch = ca._load_chunk(kg, r, hdr, qa=False)        # the stored inventory — QA is applied per request
    hs, cell_idx, dec = _decode(kind, ch)
    if hs.size == 0:
        d = {'n': 0}
        _dec_lru.put(key, d)
        return d
    cen = ch.centres()
    x = cen[cell_idx, 0] + dec['dx']; y = cen[cell_idx, 1] + dec['dy']
    lon, lat = ca._tf('EPSG:3035', 'EPSG:4326').transform(x, y)
    d = {'n': int(hs.size), 'lon': np.asarray(lon, np.float64), 'lat': np.asarray(lat, np.float64),
         'x': x.astype(np.int32), 'y': y.astype(np.int32), 'h': hs.astype(np.float32),
         'cell': ch.ids[cell_idx].astype(np.uint64)}
    if kind == 'trees':
        d['s90'] = ch.obs['s90'][cell_idx]           # cell slope: tree_slope stage 1
        ok = _rebin.marker_keep(hdr, int(r['r10']), hs, ch.t_src)   # header verdict, else tree_rule.keep_mask(
        d.update(crown_m2=dec['crown_m2'].astype(np.float32), species=dec['species'].astype(np.uint8),
                 vitality=dec['vitality'].astype(np.uint8), ndsm_only=dec['ndsm_only'].astype(bool))
    else:
        ok = (hs <= _struct_cap()[dec['type']]) & (dec['conf'] >= STRUCT_CONF_MIN)
        d.update(type=dec['type'].astype(np.uint8), h_robust_m=dec['h_robust_m'].astype(np.float32),
                 area_m2=dec['area_m2'].astype(np.int32), conf=dec['conf'].astype(np.float32),
                 dh_m=dec['dh_m'].astype(np.float32))
    d['ok'] = ok
    _dec_lru.put(key, d)
    return d


# ── KG-overlap dedupe: a cell stored in several KG files is served from its owner only ──
# (owner = cells_api.gather's rule, via ca.lost_cells — the cell products' copy)

OWN_ID = 'own1'
_own_lru: 'OrderedDict' = None
_own_lock = threading.Lock()
OWN_LRU_N = 50000


def _own_mask(d: dict, kg: str, r10: int, copies: list[dict]):
    """Per-object bool mask of the decoded chunk *d* — False where the object's cell is owned by
    another KG file's copy of this res-10 chunk; None = all owned.  Cached per (kg, r10, kind)
    under the digests of every copy."""
    global _own_lru
    if len(copies) < 2:
        return None
    files = ca._files()
    sig = (ca._green_fix.FIX_ID,) + tuple(sorted((c['kg'], str((files.get(c['kg']) or {}).get('neo1_digest'))) for c in copies))
    key = (kg, int(r10))
    with _own_lock:
        if _own_lru is None:
            from collections import OrderedDict
            _own_lru = OrderedDict()
        hit = _own_lru.get(key)
        if hit is not None and hit[0] == sig:
            _own_lru.move_to_end(key)
            lost = hit[1]
        else:
            hit = None
    if hit is None:
        lost = ca.lost_cells(kg, copies)
        with _own_lock:
            _own_lru[key] = (sig, lost)
            while len(_own_lru) > OWN_LRU_N:
                _own_lru.popitem(last=False)
    if lost is None:
        return None
    m = ~np.isin(d['cell'], lost)
    return None if m.all() else m


# ── per-request state (ETag / Last-Modified) ───────────────────────────

def bbox_state(w, s, e, n) -> dict:
    """What the answer for this bbox depends on: the NE files of the
    intersecting KGs (neo1_digest changes only when a KG is reprocessed /
    re-ingested) + the newest of their mtimes.  Cheap (index only) — the
    public route hashes ``digests`` into the ETag *before* scanning so a
    matching If-None-Match costs no chunk work."""
    kgs_all = ca._kgs_intersecting(w, s, e, n)
    files = ca._files()
    have = [k for k in kgs_all if k in files]
    pending, not_proc = ca.split_missing([k for k in kgs_all if k not in files])
    digs = sorted(f'{k}:{files[k].get("neo1_digest")}{_pos_fix.tag(k)}' for k in have)
    digs.append('ts=' + tree_slope.state_token(have))      # height-risk rule, 1 m measurements, human verdicts
    if len(have) > 1:
        digs.append(OWN_ID)      # KG-overlap dedupe (2026-11-22): bodies changed only where KGs meet
    mt = max([float(files[k].get('mtime') or 0) for k in have] or [0.0])
    # ready = nothing of the bbox is still on its way: a bbox that intersects
    # no KG at all (outside Austria) is a stable, cacheable empty answer.
    try:
        import ne_linear
        lin_tok = ne_linear.state_token(have)
    except Exception:  # noqa: BLE001
        lin_tok = ''
    return {'kgs': have, 'pending': pending, 'not_processed': not_proc, 'digests': digs, 'mtime': mt, 'linear': lin_tok,
            'n_kgs': len(kgs_all), 'ready': not pending and (bool(have) or not kgs_all)}


# ── query ──────────────────────────────────────────────────────────────

MAX_LIMIT_COLUMNS = 100000      # format=columns: one call carries a whole 0.025° tile (≈ 31k apices ≥ 3 m)
_TREE_FIELDS = ('lon', 'lat', 'h_m', 'crown_m2', 'species', 'vitality', 'ndsm_only', 'cell', 'kg_code', 'x', 'y', 'h_up', 'h_risk', 'h_risk_source', 'als_year', 'taxon', 'h_user_m', 'dbh_cm', 'tree_id', 'state', 'state_date', 'note')
_STRUCT_FIELDS = ('lon', 'lat', 'h_m', 'type', 'h_robust_m', 'area_m2', 'confidence', 'dh_m', 'cell', 'kg_code', 'x', 'y')
DEFAULT_COLUMNS = {'trees': ('lon', 'lat', 'h_m', 'crown_m2'), 'structures': ('lon', 'lat', 'h_m', 'type')}
COLUMN_FIELDS = {'trees': _TREE_FIELDS, 'structures': _STRUCT_FIELDS}


def _chunk_ext(d: dict) -> dict:
    """Scalar extents of a decoded chunk (see collect)."""
    lon, lat, hs, cell = d['lon'], d['lat'], d['h'], d['cell']
    ext = {'w': float(lon.min()), 'e': float(lon.max()), 's': float(lat.min()), 'n': float(lat.max()),
           'hmin': float(hs.min()), 'hmax': float(hs.max()), 'all_ok': bool(d['ok'].all()),
           'c0': np.uint64(cell.min()), 'c1': np.uint64(cell.max()), 'grid': frozenset(),
           'x0': int(d['x'].min()), 'x1': int(d['x'].max()), 'y0': int(d['y'].min()), 'y1': int(d['y'].max())}
    if True:
        try:
            import ne_linear
            ext['grid'] = ne_linear.grid_ids(d['x'], d['y'])
        except Exception:  # noqa: BLE001
            pass
    return ext


def _qa_state(kgs, kind: str = 'trees') -> dict:
    """Per-request state of the realistic filter (:func:`_qa_mask`)."""
    q = {'kind': kind, 'lin': np.zeros(0, np.uint64), 'lin_grid': frozenset(), 'fcs': {}, 'legacy': {},
         'crown_add': [], 'crown_tops': [], 'dropped': 0, 'dropped_lin': 0}
    if kind == 'trees':
        try:                                # apices of detected linear-noise runs (ne_linear.py)
            import ne_linear
            q['lin'], q['lin_grid'] = ne_linear.hidden(kgs)
        except Exception as ex:  # noqa: BLE001
            log.debug('ne_trees linear keys: %s', ex)
    return q


def _qa_mask(d: dict, x_: dict, kg: str, m, q: dict):
    """THE realistic=1 predicate for one decoded chunk: ``m`` (bool mask | None = all) minus
    height rule, linear-noise apices, reader flags and legacy QA flags.  Used by ``collect``
    (/trees/bbox) and by :func:`chunk_keep` (cell products, ``cells_bins``) — one implementation."""
    kind = q['kind']
    if not x_['all_ok']:
        m = d['ok'] if m is None else m & d['ok']
    if q['lin_grid'] and not q['lin_grid'].isdisjoint(x_['grid']):
        import ne_linear
        hit = ne_linear.is_hidden(d['x'], d['y'], q['lin'], m)
        if hit.any():
            m = ~hit if m is None else m & ~hit; q['dropped_lin'] += int(hit.sum())
    if kg not in q['fcs']:
        fc, fp, fm, ft = _flags(kg, kind)
        q['crown_tops'].extend(ft)
        q['fcs'][kg] = (np.sort(np.fromiter(fc, np.uint64, len(fc))) if fc else None, fp if len(fp) else None)
        if fm is not None:
            q['crown_add'].append(fm)
    fc, fp = q['fcs'][kg]
    if fc is not None:
        i0 = int(np.searchsorted(fc, x_['c0'])); i1 = int(np.searchsorted(fc, x_['c1'], side='right'))
        if i1 > i0:
            mb = ~np.isin(d['cell'], fc[i0:i1])
            m = mb if m is None else m & mb
    if fp is not None:                           # reports about single trees: hide just that apex
        pn = fp[(fp[:, 0] >= x_['x0'] - FLAG_APEX_M) & (fp[:, 0] <= x_['x1'] + FLAG_APEX_M)
                & (fp[:, 1] >= x_['y0'] - FLAG_APEX_M) & (fp[:, 1] <= x_['y1'] + FLAG_APEX_M)]
        if len(pn):
            bad = _flag_hits(d, pn)
            if bad:
                if m is None:
                    m = np.ones(d['n'], bool)
                q['dropped'] += int(m[bad].sum()); m[bad] = False
    if kg not in q['legacy']:
        fs = legacy_flagged_points(kg, kind)
        q['legacy'][kg] = (fs, np.array([p[0] for p in fs]), np.array([p[1] for p in fs])) if fs else None
    lg = q['legacy'][kg]
    if lg is not None and ((lg[1] >= x_['w'] - 2e-5) & (lg[1] <= x_['e'] + 2e-5)
                           & (lg[2] >= x_['s'] - 2e-5) & (lg[2] <= x_['n'] + 2e-5)).any():
        fs = lg[0]
        idx = np.arange(d['n']) if m is None else np.nonzero(m)[0]
        bad = [i for i in idx.tolist() if (round(float(d['lon'][i]), 5), round(float(d['lat'][i]), 5)) in fs]
        if bad:
            if m is None:
                m = np.ones(d['n'], bool)
            m[bad] = False; q['dropped'] += len(bad)
    return m


def chunk_keep(ch, q: dict, hdr: dict | None = None):
    """Keep-mask over the NET1 rows of a loaded ``cells_api.Chunk`` = exactly the apices
    /trees/bbox returns by default (realistic=1, min_height=3).  None = every apex.
    *ch* must be the stored inventory (``_load_chunk(…, qa=False)``); used by ``tree_qa``."""
    if not ch.trees.size:
        return None
    d = _decoded_chunk(ch.kg, ch.row, hdr or ca.header(ch.kg), 'trees')
    if not d or not d['n']:
        return None
    x_ = d.get('ext')
    if x_ is None:
        x_ = d['ext'] = _chunk_ext(d)
    m = (d['h'] >= DEFAULT_MIN_H) if x_['hmin'] < DEFAULT_MIN_H else None
    m = _qa_mask(d, x_, ch.kg, m, q)
    return None if m is None or m.all() else m


def collect(w, s, e, n, kind: str = 'trees', min_height: float = 0.0, limit: int = DEFAULT_LIMIT,
            realistic: bool = True, types: set | None = None, max_height: float | None = None,
            max_limit: int = MAX_LIMIT, notes: bool = True, off_file: bool = True, include_high_risk: bool = True) -> dict:
    """Column arrays (numpy) of all objects of ``kind`` in bbox, tallest first,
    ≤ limit (+1 row when more exist, so the caller can set ``truncated``).

    ``max_height`` makes a half-open window ``min_height <= h < max_height``
    so adjacent bands partition the apices.  Chunk accelerator: chunks are
    walked by their tallest object (``chunk.hmax/bmax``); chunks whose max is
    below ``min_height`` end the scan; once ``limit`` window objects are in
    hand no chunk whose max cannot beat the limit-th one is opened.

    ``include_high_risk=False`` leaves out trees whose height is unreliable on cliffs
    (``tree_slope``); ``left_out_high_risk`` counts them among the chunks scanned."""
    if kind not in KINDS:
        raise ValueError(f'kind must be one of {KINDS}')
    t0 = time.time()
    lim = max(1, min(int(limit), max_limit))
    min_h = max(0.0, float(min_height))
    max_h = None if max_height is None else float(max_height)
    if max_h is not None and max_h <= min_h:
        raise ValueError('max_height must be greater than min_height')
    st = bbox_state(w, s, e, n)
    cnt_key = _CNT[kind]
    rows = _chunk_rows_bbox(w, s, e, n, kind)
    copies: dict = {}                                  # r10 -> every KG file's chunk row (owner rule)
    if len({r['kg'] for r in rows}) > 1:
        for r in rows:
            copies.setdefault(int(r['r10']), []).append(r)
        copies = {k: v for k, v in copies.items() if len(v) > 1}
    # trees: `max` is the tallest apex of the chunk AS SERVED (ne_rebin: a chunk without stored
    # trees can carry a neighbour's apex) — unknown (None) is scanned; structures: stored count
    rows = [r for r in rows if (int(r.get(cnt_key) or 0) > 0 if kind != 'trees'
                                else r['max'] is None or int(r['max']) > 0)]
    rows.sort(key=lambda r: -(255 if r['max'] is None else int(r['max'])))   # unknown first, then tallest
    type_codes = None
    if kind == 'structures' and types:
        type_codes = np.array(sorted(i for i, t in enumerate(ca.STRUCTURE_TYPES) if t in types), dtype=np.uint8)
    hdrs: dict = {}
    scanned = 0; exhausted = True; kth = -1.0; n_at_kth = 0
    parts: list[tuple[dict, np.ndarray, int]] = []     # (decoded chunk, selected idx | None = all, kg index)
    n_acc = 0
    kg_ix: dict = {}                                   # kg -> index into kg_names
    kg_names: list = []
    q = _qa_state(st['kgs'] if realistic else (), kind)
    no_high = kind == 'trees' and not include_high_risk; left_out = 0

    def kth_now() -> float:
        hs = np.concatenate([p[0]['h'] if p[1] is None else p[0]['h'][p[1]] for p in parts])
        return float(np.partition(hs, hs.size - lim)[hs.size - lim])

    for r in rows:
        mq = r['max']
        if mq is not None:
            hm = mq / 4.0
            if hm < min_h:
                break                       # nothing left ≥ min_height
            if n_acc >= lim:
                # a stale kth is a lower bound → still a safe cut-off; refresh when the
                # accepted set grew ≥ 10 % (np.partition over 20k+ rows per chunk is not free)
                if kth < 0 or n_acc >= n_at_kth * 1.1:
                    kth = kth_now(); n_at_kth = n_acc
                if hm <= kth:
                    break                   # cannot beat the limit-th object
        if scanned >= CHUNK_BUDGET:
            exhausted = False
            break
        kg = r['kg']
        h = hdrs.get(kg)
        if h is None:
            h = ca.header(kg)
            if h is None:
                continue
            hdrs[kg] = h
        try:
            d = _decoded_chunk(kg, r, h, kind)
        except Exception as ex:  # noqa: BLE001
            log.warning('ne_trees: chunk %s/%x unreadable: %s', kg, int(r['r10']), ex)
            continue
        scanned += 1
        if not d or not d['n']:
            continue
        # chunk extents, computed once and kept with the cached chunk: every test below
        # first asks "can this chunk be affected at all?" with plain scalars - the common
        # chunk (inside the bbox, no flag, no hidden apex) costs one or two array ops
        x_ = d.get('ext')
        if x_ is None:
            x_ = d['ext'] = _chunk_ext(d)
        hs = d['h']
        m = None                            # None = every object of the chunk
        if x_['hmin'] < min_h:
            m = hs >= min_h
        if not (x_['w'] >= w and x_['e'] <= e and x_['s'] >= s and x_['n'] <= n):
            mb = (d['lon'] >= w) & (d['lon'] <= e) & (d['lat'] >= s) & (d['lat'] <= n)
            m = mb if m is None else m & mb
        if max_h is not None and x_['hmax'] >= max_h:
            mb = hs < max_h
            m = mb if m is None else m & mb
        cp = copies.get(int(r['r10'])) if copies else None
        if cp is not None:
            mb = _own_mask(d, kg, int(r['r10']), cp)
            if mb is not None:
                m = mb if m is None else m & mb
        if realistic:
            m = _qa_mask(d, x_, kg, m, q)
        if no_high:
            hi = tree_slope.rows(kg, d['x'], d['y'], d['s90'], d['cell'])['risk'] == tree_slope.HIGH
            if hi.any():
                left_out += int((hi if m is None else hi & m).sum())
                m = ~hi if m is None else m & ~hi
        if type_codes is not None:
            mb = np.isin(d['type'], type_codes)
            m = mb if m is None else m & mb
        if m is None:
            sel = None; ns = int(d['n'])
        else:
            sel = np.flatnonzero(m); ns = int(sel.size)
            if not ns:
                continue
            if ns == d['n']:
                sel = None
        ki = kg_ix.get(kg)
        if ki is None:
            ki = kg_ix[kg] = len(kg_names); kg_names.append(kg)
        parts.append((d, sel, ki, ns))
        n_acc += ns
    if kind == 'trees' and off_file:
        # measured apices that fall outside their own file's cell set and are no twin of a served tree
        # (rebin_added.py → tree_user.system_rows): ordinary rows, the KG file that measured them as kg_code
        try:
            import tree_user as tu
            sy = tu.system_rows(w, s, e, n, st['kgs'], min_h, max_h)
        except Exception as ex:  # noqa: BLE001
            log.warning('ne_trees: system rows: %s', ex); sy = None
        if sy:
            skg = sy.pop('kg')
            for kg in sorted(set(skg.tolist())):
                sel = np.flatnonzero(skg == kg)
                ki = kg_ix.get(kg)
                if ki is None:
                    ki = kg_ix[kg] = len(kg_names); kg_names.append(kg)
                parts.append((sy, sel, ki, int(sel.size)))
                n_acc += int(sel.size)
    out: dict = {}
    if n_acc:
        cols = [k for k in parts[0][0] if k not in ('n', 'ok', 'ext')]
        # tallest first, cut to the limit BEFORE the other columns are gathered
        hcat = np.concatenate([p[0]['h'] if p[1] is None else p[0]['h'][p[1]] for p in parts])
        if hcat.size > lim + 1:
            # same rows as a stable full sort: everything above the cut height, then the
            # first ones (input order) AT the cut height
            cut = float(np.partition(hcat, hcat.size - lim - 1)[hcat.size - lim - 1])
            above = np.flatnonzero(hcat > cut)
            at = np.flatnonzero(hcat == cut)[:lim + 1 - above.size]
            keep = np.concatenate([above, at]); keep.sort()
            order = keep[np.argsort(-hcat[keep], kind='stable')]
        else:
            order = np.argsort(-hcat, kind='stable')
        for k in cols:
            if k == 'h':
                out[k] = hcat[order]
            else:
                out[k] = np.concatenate([p[0][k] if p[1] is None else p[0][k][p[1]] for p in parts])[order]
        kidx = np.repeat(np.array([p[2] for p in parts], np.int32), [p[3] for p in parts])[order]
        out['kg'] = np.array(kg_names, dtype=object)[kidx]
        if q['crown_add']:
            import tree_crown
            tree_crown.apply(out, q['crown_add'])
    n_out = int(out['h'].size) if n_acc else 0
    truncated = n_out > lim or not exhausted
    if n_out > lim:
        for k in list(out):
            out[k] = out[k][:lim]
        n_out = lim
    return {'kind': kind, 'cols': out, 'n': n_out, 'kgs': st['kgs'], 'min_height': min_h, 'max_height': max_h,
            'limit': lim, 'pending_kgs': st['pending'], 'not_processed': st['not_processed'],
            'left_out_high_risk': left_out, 'dropped_qa': q['dropped'], 'dropped_linear': q['dropped_lin'], 'realistic': bool(realistic), 'truncated': truncated,
            'chunks_scanned': scanned, 'chunks_in_bbox': len(rows), 'ms': round((time.time() - t0) * 1000, 1),
            'ready': st['ready'], 'state': st, **_frames_block(st['kgs']), **_user_blocks(kind, out if n_out else None, st['kgs'], w, s, e, n, min_h, max_h, notes),
            **_merged_block(q['crown_tops'], w, s, e, n, min_h, max_h, out if n_out else None)}


def _frames_block(kgs) -> dict:
    """``frames {kg: token}`` for KGs whose tree positions were corrected as a
    block (ne_pos_fix) — absent everywhere else, so untouched bodies stay as they were."""
    f = {k: v['frame'] for k in kgs for v in (_pos_fix.frames(k),) if v}
    return {'frames': f} if f else {}


def _merged_block(tops, w, s, e, n, min_h, max_h, cols) -> dict:
    if not tops:
        return {}
    try:
        import tree_crown
        b = tree_crown.merged_block(tops, w, s, e, n, min_h, max_h, cols)
        return {'merged': b} if b else {}
    except Exception as ex:  # noqa: BLE001
        log.warning('ne_trees: merged block: %s', ex)
        return {}


def _user_blocks(kind, cols, kgs, w, s, e, n, min_h, max_h, notes: bool = True) -> dict:
    """What people told us about trees of this result (tree_user.py): ``user``
    = sparse {i, taxon, n, v} over the result rows, ``added`` = trees we have
    no apex for.  Empty dict (zero bytes on the wire) when the KGs carry none."""
    if kind != 'trees':
        return {}
    try:
        import tree_user as tu
        d = {}
        u = tu.annotate(cols['x'], cols['y'], cols['h'], kgs) if cols else None
        if u:
            d['user'] = u
        a = tu.added(w, s, e, n, kgs, min_h, max_h)
        if a:
            d['added'] = a
        a = tu.reported(w, s, e, n, kgs, min_h, max_h)
        if a:
            d['reported'] = a
        if not notes:
            for b in d.values():
                b.pop('note', None)
        return d
    except Exception as ex:  # noqa: BLE001
        log.warning('ne_trees: user blocks: %s', ex)
        return {}


def _species(a: np.ndarray) -> list:
    return [ca.SPECIES[int(v)] if int(v) < len(ca.SPECIES) else None for v in a.tolist()]


def _vitality(a: np.ndarray) -> list:
    return [ca.VITALITY[int(v)] if int(v) < len(ca.VITALITY) else None for v in a.tolist()]


def _risk_cols(c: dict) -> tuple:
    """(h_up, h_risk, h_risk_source) lists for the result rows of :func:`collect`; None where a tree is not rated."""
    kg = c['kg']; n = len(kg); T = tree_slope
    loss = np.full(n, np.nan, np.float32); risk = np.full(n, T.UNRATED, np.uint8); src = np.zeros(n, np.uint8)
    for k in set(kg.tolist()):
        i = np.flatnonzero(kg == k); r = T.rows(k, c['x'][i], c['y'][i], c['s90'][i], c['cell'][i])
        loss[i], risk[i], src[i] = r['loss'], r['risk'], r['src']
    up = np.round(T.h_up(c['h'], loss).astype(np.float64), 2); rk = risk.tolist()
    return ([None if v != v else v for v in up.tolist()], [None if v == T.UNRATED else T.RISKS[v] for v in rk],
            [None if v == T.UNRATED else T.SOURCES[q] for v, q in zip(rk, src.tolist())])


def _als_col(c: dict) -> list:
    """Flight year of the surface each height was measured on (newest BEV mosaic); None = unknown."""
    import als_years
    y, _ = als_years.cell_years_3035(c['x'].astype(np.float64), c['y'].astype(np.float64))
    return [None if v == als_years.NULL else v for v in y.tolist()]


def _stype(a: np.ndarray) -> list:
    return [ca.STRUCTURE_TYPES[int(v)] if int(v) < len(ca.STRUCTURE_TYPES) else None for v in a.tolist()]


def columns_bbox(w, s, e, n, kind: str = 'trees', fields: tuple | None = None, **kw) -> dict:
    """``format=columns``: parallel arrays, tallest first.  Default fields
    lon, lat, h_m, crown_m2 (trees) / lon, lat, h_m, type (structures);
    ``fields=`` picks from :data:`COLUMN_FIELDS` (species, vitality, ndsm_only,
    cell, kg_code, x, y = EPSG:3035 integer metres …).  lon/lat are rounded to
    1e-6° (≈ 0.1 m, finer than the metre-snapped source), h_m to 0.25 m,
    crown_m2 to 0.1 m² — ~7 B/apex gzipped."""
    kw.setdefault('limit', MAX_LIMIT_COLUMNS)
    r = collect(w, s, e, n, kind, max_limit=MAX_LIMIT_COLUMNS, **kw)
    want = tuple(fields or DEFAULT_COLUMNS[kind])
    bad = [f for f in want if f not in COLUMN_FIELDS[kind]]
    if bad:
        raise ValueError(f'unknown fields for {kind}: {",".join(bad)} (allowed: {",".join(COLUMN_FIELDS[kind])})')
    c = r['cols']; n_out = r['n']
    cols: dict = {}
    rn = ('h_up', 'h_risk', 'h_risk_source'); rk = dict(zip(rn, _risk_cols(c))) if n_out and set(rn) & set(want) else {}
    for f in want:
        if not n_out:
            cols[f] = []; continue
        if f in ('lon', 'lat'):
            cols[f] = np.round(c[f], 6).tolist()
        elif f in rk:
            cols[f] = rk[f]
        elif f == 'als_year':
            cols[f] = _als_col(c)
        elif f == 'h_m':
            cols[f] = np.round(c['h'].astype(np.float64), 2).tolist()
        elif f in ('crown_m2', 'h_robust_m', 'dh_m'):
            cols[f] = np.round(c[f].astype(np.float64), 2).tolist()
        elif f == 'confidence':
            cols[f] = np.round(c['conf'].astype(np.float64), 2).tolist()
        elif f == 'species':
            cols[f] = _species(c['species'])
        elif f == 'vitality':
            cols[f] = _vitality(c['vitality'])
        elif f == 'type':
            cols[f] = _stype(c['type'])
        elif f == 'ndsm_only':
            cols[f] = c['ndsm_only'].astype(int).tolist()
        elif f == 'cell':
            cols[f] = [f'{int(v):x}' for v in c['cell'].tolist()]
        elif f == 'kg_code':
            cols[f] = c['kg'].tolist()
        elif f in ('x', 'y', 'area_m2'):
            cols[f] = c[f].tolist()
        elif f in ('taxon', 'h_user_m', 'dbh_cm', 'tree_id', 'state', 'state_date', 'note'):
            col = [None] * n_out
            u = r.get('user') or {}
            for i, t in zip(u.get('i', ()), u.get(f, ())):
                col[i] = t
            cols[f] = col
    r = dict(r); r.pop('cols'); r.pop('state')
    r.update(columns=cols, fields=list(want), order='height_desc')
    return r


def points_bbox(w, s, e, n, kind: str = 'trees', min_height: float = 0.0, limit: int = DEFAULT_LIMIT,
                realistic: bool = True, types: set | None = None, max_height: float | None = None, notes: bool = True,
                off_file: bool = True, include_high_risk: bool = True) -> dict:
    """All objects of ``kind`` in bbox as row dicts, tallest first, ≤ limit
    (see :func:`collect` for the scan semantics)."""
    r = collect(w, s, e, n, kind, min_height=min_height, limit=limit, realistic=realistic, types=types,
                max_height=max_height, notes=notes, off_file=off_file, include_high_risk=include_high_risk)
    c = r['cols']; out = []
    if r['n']:
        lon = np.round(c['lon'], 7).tolist(); lat = np.round(c['lat'], 7).tolist()
        hh = np.round(c['h'].astype(np.float64), 2).tolist(); cell = c['cell'].tolist(); kgs = c['kg'].tolist()
        if kind == 'trees':
            cr = c['crown_m2'].astype(np.float64).tolist(); sp = _species(c['species']); vi = _vitality(c['vitality'])
            nd = c['ndsm_only'].tolist()
            up, rk, rs = _risk_cols(c); ay = _als_col(c)
            for i in range(r['n']):
                crown_m2 = cr[i]
                out.append({'lon': lon[i], 'lat': lat[i], 'height_m': hh[i],
                            'crown_d_m': round(2.0 * math.sqrt(crown_m2 / math.pi), 1) if crown_m2 > 0 else None,
                            'crown_m2': round(crown_m2, 1), 'species': sp[i], 'vitality': vi[i], 'ndsm_only': bool(nd[i]),
                            'confidence': None, 'cell': f'{int(cell[i]):x}', 'kg_code': kgs[i],
                            'h_up': up[i], 'h_risk': rk[i], 'h_risk_source': rs[i], 'als_year': ay[i]})
        else:
            ty = _stype(c['type']); hr = np.round(c['h_robust_m'].astype(np.float64), 2).tolist()
            ar = c['area_m2'].tolist(); cf = np.round(c['conf'].astype(np.float64), 2).tolist()
            dh = np.round(c['dh_m'].astype(np.float64), 2).tolist()
            for i in range(r['n']):
                out.append({'lon': lon[i], 'lat': lat[i], 'height_m': hh[i], 'type': ty[i], 'height_robust_m': hr[i],
                            'area_m2': int(ar[i]), 'confidence': cf[i], 'dh_m': dh[i],
                            'cell': f'{int(cell[i]):x}', 'kg_code': kgs[i]})
    u = r.get('user')
    if u:
        for i, t, cnt, v in zip(u['i'], u['taxon'], u['n'], u['v']):
            out[i].update(taxon=t, taxon_n=cnt, taxon_v=v)
        for name, key_ in (('h_user_m', 'height_user_m'), ('dbh_cm', 'dbh_cm'), ('tree_id', 'tree_id'), ('state', 'state'), ('state_date', 'state_date'), ('note', 'note')):
            for i, val in zip(u['i'], u.get(name, ())):
                if val is not None:
                    out[i][key_] = val
    a = r.get('added')
    if a:
        r['added'] = [{'lon': a['lon'][i], 'lat': a['lat'][i], 'height_m': a['h_m'][i], 'taxon': a['taxon'][i],
                       'taxon_n': a['n'][i], 'taxon_v': a['v'][i], 'added': True,
                       **({'dbh_cm': a['dbh_cm'][i]} if a.get('dbh_cm') and a['dbh_cm'][i] is not None else {}),
                       **({'client_id': a['client_id'][i]} if a.get('client_id') and a['client_id'][i] else {}),
                       **{k: a[k][i] for k in ('state', 'state_date', 'note') if a.get(k) and a[k][i]}}
                      for i in range(len(a['lon']))]
    a = r.get('merged')
    if a:
        r['merged'] = [{'lon': a['lon'][i], 'lat': a['lat'][i], 'height_m': a['h_m'][i], 'crown_m2': a['crown_m2'][i],
                        'x': a['x'][i], 'y': a['y'][i], 'merged': True,
                        'of': {'x': a['of_x'][i], 'y': a['of_y'][i], 'i': a['of_i'][i]}, 'n': a['n'][i], 'against': a['against'][i]}
                       for i in range(len(a['lon']))]
    a = r.get('reported')
    if a:
        r['reported'] = [{'tree_id': a['tree_id'][i], 'lon': a['lon'][i], 'lat': a['lat'][i], 'height_user_m': a['h_m'][i],
                          'taxon': a['taxon'][i], 'taxon_n': a['n'][i], 'taxon_v': a['v'][i],
                          **({'dbh_cm': a['dbh_cm'][i]} if a.get('dbh_cm') and a['dbh_cm'][i] is not None else {}),
                          **{k: a[k][i] for k in ('state', 'state_date', 'note') if a.get(k) and a[k][i]}}
                         for i in range(len(a['lon']))]
    r = dict(r); r.pop('cols'); r.pop('state'); r.pop('user', None)
    r['trees' if kind == 'trees' else 'structures'] = out
    return r


def trees_bbox(w, s, e, n, min_height: float = 0.0, limit: int = DEFAULT_LIMIT, realistic: bool = True,
               max_height: float | None = None) -> dict:
    return points_bbox(w, s, e, n, 'trees', min_height=min_height, limit=limit, realistic=realistic, max_height=max_height)


def structures_bbox(w, s, e, n, min_height: float = 0.0, limit: int = DEFAULT_LIMIT, realistic: bool = True,
                    types: set | None = None, max_height: float | None = None) -> dict:
    return points_bbox(w, s, e, n, 'structures', min_height=min_height, limit=limit, realistic=realistic, types=types,
                       max_height=max_height)

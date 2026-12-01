#!/usr/bin/env python3
"""dsm_void — areas where BEV serves a surface model identical to the terrain model.

Fault (found 2026-12-01, KG 67318 Wörschach): inside sharp patches the BEV ALS DSM equals the DTM
pixel for pixel (all three ALS dates), on sloping, forested ground.  nDSM = 0 there, so the product
holds no canopy, no trees, `cover = gruen` and `h_max = 0` — a tree-free hole with straight edges.
The fault is in the source, not in a product step: reprocessing returns the same hole until BEV
replaces the file.

Not a void: **water**.  A lake is DSM == DTM too, but level.  The rule therefore needs relief:

    block (32 m × 32 m of 1 m pixels) is void  ⇔  ≥ 98 % of its valid pixels have DSM == DTM exactly
                                                 AND the DTM range inside the block is ≥ 1 m

(`block_stats`; the same function is the processing-time guard `raster_io.read_dtm_dsm` →
`data_quality.tiles[].dsm_void_px`).  Open ground is no void either: a meadow or bare rock has a
noisy DSM-DTM difference (exact zeros < 5 %).

Detector, cheapest step first:
  1. scan     local corpus only (data/ne/*.h3b, files whose digest changed): H3 res-10 parents in
              which every seen res-12 cell has h_max = 0, not water, mean slope ≥ 5°.
  2. group    connected parents → components (≥ MIN_PARENTS, about 9 ha).
  3. probe    1–6 BEV windows (96 m, DTM + DSM, ~0.8 MB each) per component, largest first, a
              fixed number per run; results are kept per parent cell, never read twice.
  4. verdict  void / mixed / natural per component → per-KG rows for the QC ledger (`dsm_void`).
  5. recheck  never on a timer.  A void probe is read again only when BEV publishes a new ALS
              generation (`tile_index.DEFAULT_DATASET` differs from the one the probe was read
              from) — nothing else can change the answer.  When the new data has a real surface
              the component is `healed` and the products over it go on the QC reprocess
              list by themselves (≤ ENROLL_PER_RUN per run) — the only repair there is.

    python3 dsm_void.py --status            # the dsm_void: line
    python3 dsm_void.py --run [--probes N]  # hourly (ExecStartPost of ne-linear.service)
    python3 dsm_void.py --list 30           # largest void components
    python3 dsm_void.py --kg 67318
    python3 tests/test_dsm_void.py
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
DATA = HERE / 'data'
DB_PATH = Path(os.environ.get('DSM_VOID_DB', str(DATA / 'dsm_void.sqlite')))
NE_DIR = DATA / 'ne'

BLOCK = 32              # px = m
EXACT_MIN = 0.98        # share of exact DSM == DTM pixels in a block
RELIEF_MIN = 1.0        # m of DTM range in a block; below = level = water / unknown
PROBE_HALF = 48         # m → 96 m window = 3 × 3 blocks
SLOPE_MIN = 5.0         # mean slope (deg) of a candidate parent
ZERO_MIN = 0.98         # share of seen res-12 cells with h_max = 0
CELLS_MIN = 20          # seen res-12 cells in the parent (49 = complete)
MIN_PARENTS = 6         # component size (res-10 parents, 1.5 ha each)
GRID_M = 140.0          # labelling grid (res-10 centre spacing ≈ 131 m)
ENROLL_PER_RUN = 4
R10_HA = 1.505

_SCHEMA = """
CREATE TABLE IF NOT EXISTS file (kg TEXT PRIMARY KEY, digest TEXT, parents INTEGER, ts REAL);
CREATE TABLE IF NOT EXISTS cand (p INTEGER, kg TEXT, n INTEGER, sl REAL, nm REAL, e REAL, n3 REAL, PRIMARY KEY (p, kg));
CREATE INDEX IF NOT EXISTS cand_kg ON cand (kg);
CREATE TABLE IF NOT EXISTS probe (p INTEGER PRIMARY KEY, e REAL, n3 REAL, void INTEGER, blocks INTEGER, void_blocks INTEGER,
                                  exact0 REAL, relief REAL, dataset TEXT, ts REAL, first_void_ts REAL);
CREATE TABLE IF NOT EXISTS comp (id INTEGER PRIMARY KEY, kgs TEXT, parents INTEGER, ha REAL, e REAL, n3 REAL, fill REAL,
                                 n_probe INTEGER, n_void INTEGER, verdict TEXT);
CREATE TABLE IF NOT EXISTS member (p INTEGER PRIMARY KEY, comp INTEGER, kg TEXT);
CREATE INDEX IF NOT EXISTS member_comp ON member (comp);
CREATE TABLE IF NOT EXISTS healed (p INTEGER PRIMARY KEY, kg TEXT, ts REAL, codes TEXT, enrolled_ts REAL);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


def _conn(path: Path | None = None, ro: bool = False) -> sqlite3.Connection:
    p = Path(path or DB_PATH)
    if ro:
        c = sqlite3.connect(f'file:{p}?mode=ro', uri=True, timeout=5)
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(p), timeout=30)
        c.executescript(_SCHEMA)
    c.row_factory = sqlite3.Row
    return c


# === SECTION: the rule ===

def block_stats(dtm: np.ndarray, dsm: np.ndarray, block: int = BLOCK) -> dict:
    """Void blocks of one DTM / DSM pair (1 m pixels, NaN = nodata).  Water is level → no void."""
    dtm = np.asarray(dtm, np.float32); dsm = np.asarray(dsm, np.float32)
    h = (min(dtm.shape[0], dsm.shape[0]) // block) * block
    w = (min(dtm.shape[1], dsm.shape[1]) // block) * block
    if h == 0 or w == 0:
        return {'blocks': 0, 'void_blocks': 0, 'void_px': 0, 'exact0': None, 'relief': None}
    t = dtm[:h, :w].reshape(h // block, block, w // block, block).swapaxes(1, 2).reshape(-1, block * block)
    s = dsm[:h, :w].reshape(h // block, block, w // block, block).swapaxes(1, 2).reshape(-1, block * block)
    ok = np.isfinite(t) & np.isfinite(s)
    n = ok.sum(1)
    eq = ((t == s) & ok).sum(1)
    with np.errstate(invalid='ignore'):
        rng = np.where(n > 0, np.nanmax(np.where(ok, t, -np.inf), 1) - np.nanmin(np.where(ok, t, np.inf), 1), 0.0)
    full = n >= block * block // 2
    void = full & (eq >= EXACT_MIN * np.maximum(n, 1)) & (rng >= RELIEF_MIN)
    return {'blocks': int(full.sum()), 'void_blocks': int(void.sum()), 'void_px': int(n[void].sum()),
            'exact0': round(float(eq.sum() / max(1, n.sum())), 4), 'relief': round(float(rng[full].max()), 2) if full.any() else None}


def is_void(st: dict) -> bool:
    return bool(st.get('blocks')) and st['void_blocks'] * 2 > st['blocks']


# === SECTION: scan (local corpus) ===

def scan_file(path: str) -> tuple:
    """Candidate res-10 parents of one .h3b → (kg, digest, rows[p, n, sl, nm])."""
    sys.path.insert(0, str(HERE))
    import cells_api
    import ne_h3
    kg = os.path.basename(path)[:-4]
    hdr = ne_h3.read_h3b_header(path)
    dig = str((hdr.get('neo1') or {}).get('digest') or hdr.get('neo1_digest') or '')
    rows = []
    for ch in hdr['chunks']:
        o = np.frombuffer(ne_h3.read_h3b_chunk(path, hdr, ch)['obs'], cells_api.OBS_DT)
        o = o[o['el'] != 65535]
        if o.size < CELLS_MIN or (o['hx'] == 0).sum() < ZERO_MIN * o.size:
            continue
        if (o['cover'][:, 5] > 127).sum() * 2 >= o.size:        # water
            continue
        sl = o['sl'][o['sl'] != 255]
        if sl.size == 0 or float(sl.mean()) < SLOPE_MIN:
            continue
        nm = o['nm'][o['nm'] != 255]
        rows.append((int(ch['r10'], 16), int(o.size), round(float(sl.mean()), 1), round(float(nm.mean()), 1) if nm.size else -1.0))
    return kg, dig, rows


def _digests() -> dict:
    try:
        c = sqlite3.connect(f'file:{NE_DIR / "cells.sqlite"}?mode=ro', uri=True, timeout=5)
        d = {r[0]: str(r[1]) for r in c.execute('SELECT kg, neo1_digest FROM file')}
        c.close()
        return d
    except Exception:  # noqa: BLE001
        return {}


def scan(budget_s: float = 1500, procs: int = 2, progress=None) -> dict:
    import ne_h3
    con = _conn()
    have = {r['kg']: r['digest'] for r in con.execute('SELECT kg, digest FROM file')}
    dig = _digests()
    files = sorted(NE_DIR.glob('*.h3b'))
    on_disk = {f.stem for f in files}
    todo = [str(f) for f in files if f.stem not in have or (dig.get(f.stem) and dig[f.stem] != have[f.stem])]
    gone = [k for k in have if k not in on_disk]
    for k in gone:
        con.execute('DELETE FROM cand WHERE kg=?', (k,)); con.execute('DELETE FROM file WHERE kg=?', (k,))
    t0 = time.time(); done = 0

    def store(kg, d, rows):
        con.execute('DELETE FROM cand WHERE kg=?', (kg,))
        if rows:
            ids = np.array([r[0] for r in rows], np.uint64)
            e, n = ne_h3.cell_centres_3035(ids)
            con.executemany('INSERT OR REPLACE INTO cand VALUES (?,?,?,?,?,?,?)',
                            [(r[0], kg, r[1], r[2], r[3], float(e[i]), float(n[i])) for i, r in enumerate(rows)])
        con.execute('INSERT OR REPLACE INTO file VALUES (?,?,?,?)', (kg, d, len(rows), time.time()))

    if len(todo) > 40 and procs > 1:
        from multiprocessing import Pool
        with Pool(procs) as pool:
            for kg, d, rows in pool.imap_unordered(_scan_safe, todo, chunksize=8):
                if d is not None:
                    store(kg, d, rows)
                done += 1
                if done % 500 == 0:
                    con.commit()
                    if progress:
                        progress(done, len(todo))
                if time.time() - t0 > budget_s:
                    pool.terminate(); break
    else:
        for f in todo:
            kg, d, rows = _scan_safe(f)
            if d is not None:
                store(kg, d, rows)
            done += 1
            if time.time() - t0 > budget_s:
                break
    con.commit(); con.close()
    return {'files': len(files), 'scanned': done, 'todo': len(todo) - done, 'gone': len(gone), 's': round(time.time() - t0, 1)}


def _scan_safe(path: str) -> tuple:
    try:
        return scan_file(path)
    except Exception:  # noqa: BLE001 — a file being replaced: next run
        return os.path.basename(path)[:-4], None, []


# === SECTION: components ===

def label(e: np.ndarray, n: np.ndarray) -> np.ndarray:
    """Component id (1…) per point; points on a GRID_M grid, 8-connected after one closing."""
    from scipy import ndimage as ndi
    if e.size == 0:
        return np.zeros(0, int)
    gx = np.round(e / GRID_M).astype(np.int64); gy = np.round(n / GRID_M).astype(np.int64)
    gx -= gx.min() - 2; gy -= gy.min() - 2
    g = np.zeros((int(gy.max()) + 3, int(gx.max()) + 3), bool)
    g[gy, gx] = True
    lab, _ = ndi.label(ndi.binary_closing(g, iterations=1) | g, structure=np.ones((3, 3)))
    return lab[gy, gx]


def rect_fill(e: np.ndarray, n: np.ndarray) -> float:
    """Area of the component / area of its minimum rotated rectangle (1 = a rectangle)."""
    try:
        from shapely.geometry import MultiPoint
        mp = MultiPoint(list(zip(e.tolist(), n.tolist()))).buffer(70, resolution=2)
        return round(float(mp.area / mp.minimum_rotated_rectangle.area), 2)
    except Exception:  # noqa: BLE001
        return 0.0


def pick(e: np.ndarray, n: np.ndarray, k: int) -> list:
    """k member indices: the one nearest the centroid, then farthest-point."""
    i0 = int(np.argmin((e - np.median(e)) ** 2 + (n - np.median(n)) ** 2))
    out = [i0]; d = (e - e[i0]) ** 2 + (n - n[i0]) ** 2
    while len(out) < min(k, e.size):
        j = int(np.argmax(d)); out.append(j)
        d = np.minimum(d, (e - e[j]) ** 2 + (n - n[j]) ** 2)
    return out


def n_probes(parents: int) -> int:
    return 1 if parents < 40 else 3 if parents < 400 else 6


def group(con=None) -> dict:
    """Rebuild comp / member from cand + probe."""
    own = con is None
    con = con or _conn()
    rows = con.execute('SELECT p, MIN(kg) kg, e, n3 FROM cand GROUP BY p').fetchall()
    p = np.array([r['p'] for r in rows], np.int64); kg = np.array([r['kg'] for r in rows])
    e = np.array([r['e'] for r in rows], float); n = np.array([r['n3'] for r in rows], float)
    lab = label(e, n)
    pv = {r['p']: r['void'] for r in con.execute('SELECT p, void FROM probe')}
    healed = {r['p'] for r in con.execute('SELECT p FROM healed')}
    con.execute('DELETE FROM comp'); con.execute('DELETE FROM member')
    order = np.argsort(lab, kind='stable'); cuts = np.flatnonzero(np.diff(lab[order])) + 1
    out = {'parents': int(p.size), 'components': 0}
    for idx in np.split(order, cuts):
        if idx.size < MIN_PARENTS:
            continue
        ps = p[idx]; cid = int(ps.min())
        pr = [pv[int(x)] for x in ps if int(x) in pv]
        nv = int(sum(pr))
        if any(int(x) in healed for x in ps) and nv == 0:
            vd = 'healed'
        elif not pr:
            vd = 'unprobed'
        elif len(pr) < n_probes(idx.size) and nv == len(pr):
            vd = 'void'             # every probe so far void; the remaining ones refine void / mixed
        elif nv == 0:
            vd = 'natural'
        elif nv == len(pr):
            vd = 'void'
        else:
            vd = 'mixed'
        con.execute('INSERT INTO comp VALUES (?,?,?,?,?,?,?,?,?,?)',
                    (cid, ','.join(sorted(set(kg[idx].tolist()))), int(idx.size), round(idx.size * R10_HA, 1),
                     float(np.median(e[idx])), float(np.median(n[idx])), rect_fill(e[idx], n[idx]), len(pr), nv, vd))
        con.executemany('INSERT OR REPLACE INTO member VALUES (?,?,?)', [(int(a), cid, str(b)) for a, b in zip(ps, kg[idx])])
        out['components'] += 1
    con.commit()
    if own:
        con.close()
    return out


# === SECTION: BEV probes ===

def read_probe(e: float, n: float) -> dict:
    """One 96 m DTM + DSM window from BEV (default ALS date)."""
    import raster_io
    import tile_index
    h = PROBE_HALF
    dtm, _, _ = raster_io.read_window_bbox('DTM', e - h, n - h, e + h, n + h, pad=0)
    dsm, _, _ = raster_io.read_window_bbox('DSM', e - h, n - h, e + h, n + h, pad=0)
    st = block_stats(dtm, dsm)
    st['dataset'] = str(getattr(tile_index, 'DEFAULT_DATASET', ''))
    del tile_index
    return st


def _store_probe(con, p: int, e: float, n: float, st: dict, now: float) -> int | None:
    """→ previous verdict (None = first read)."""
    old = con.execute('SELECT void, first_void_ts FROM probe WHERE p=?', (p,)).fetchone()
    v = 1 if is_void(st) else 0
    fv = (old['first_void_ts'] if old and old['first_void_ts'] else now) if v else (old['first_void_ts'] if old else None)
    con.execute('INSERT OR REPLACE INTO probe VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (p, e, n, v, st['blocks'], st['void_blocks'], st['exact0'], st['relief'], st.get('dataset'), now, fv))
    return None if old is None else int(old['void'])


def current_dataset() -> str:
    try:
        import tile_index
        return str(tile_index.DEFAULT_DATASET)
    except Exception:  # noqa: BLE001
        return ''


def probe(budget: int = 40, reader=None, now: float | None = None, workers: int = 2, dataset: str | None = None) -> dict:
    """New components first (largest first); void probes again only under a new BEV ALS generation."""
    dataset = current_dataset() if dataset is None else dataset
    reader = reader or read_probe
    now = now or time.time()
    con = _conn()
    have = {r['p'] for r in con.execute('SELECT p FROM probe')}
    jobs = []                                   # (p, e, n, kind)
    for c in con.execute("SELECT id, parents, n_probe, verdict FROM comp WHERE verdict IN ('unprobed','void','mixed') ORDER BY parents DESC").fetchall():
        k = n_probes(c['parents'])
        if c['n_probe'] >= k or len(jobs) >= budget:
            continue
        m = con.execute('SELECT m.p, c.e, c.n3 FROM member m JOIN cand c ON c.p = m.p WHERE m.comp=? GROUP BY m.p ORDER BY m.p', (c['id'],)).fetchall()
        e = np.array([r['e'] for r in m]); n = np.array([r['n3'] for r in m])
        for i in pick(e, n, k):
            if m[i]['p'] not in have and len(jobs) < budget:
                jobs.append((m[i]['p'], float(e[i]), float(n[i]), 'new')); have.add(m[i]['p'])
    n_new = len(jobs)
    for r in con.execute("SELECT p, e, n3 FROM probe WHERE void=1 AND ?<>'' AND COALESCE(dataset,'')<>? ORDER BY ts LIMIT ?",
                         (dataset, dataset, max(0, budget - n_new))).fetchall() if dataset else []:
        jobs.append((r['p'], r['e'], r['n3'], 're'))
    out = {'new': 0, 'recheck': 0, 'void': 0, 'healed': 0, 'errors': 0}

    def one(j):
        try:
            return j, reader(j[1], j[2])
        except Exception as ex:  # noqa: BLE001 — BEV hiccup: the job stays for the next run
            return j, ex
    if workers > 1 and len(jobs) > 1:
        from concurrent.futures import ThreadPoolExecutor
        pool = ThreadPoolExecutor(workers)
        res = pool.map(one, jobs)
    else:
        pool = None
        res = (one(j) for j in jobs)
    for k, ((p, e, n, kind), st) in enumerate(res):
        if k % 50 == 49:
            con.commit()            # a killed run keeps what it has read; --status shows the count
            print(f"{time.strftime('%H:%M:%S')} probes {k + 1}/{len(jobs)} void {out['void']} errors {out['errors']}", file=sys.stderr, flush=True)
        if isinstance(st, Exception) or not st.get('blocks'):
            out['errors'] += 1
            continue
        st.setdefault('dataset', dataset)
        prev = _store_probe(con, p, e, n, st, now)
        out['new' if kind == 'new' else 'recheck'] += 1
        out['void'] += 1 if is_void(st) else 0
        if prev == 1 and not is_void(st):
            kg = con.execute('SELECT kg FROM member WHERE p=?', (p,)).fetchone()
            con.execute('INSERT OR REPLACE INTO healed (p, kg, ts) VALUES (?,?,?)', (p, kg['kg'] if kg else None, now))
            out['healed'] += 1
    con.commit(); con.close()
    if pool:
        pool.shutdown()
    return out


# === SECTION: repair = reprocess once BEV serves a surface again ===

def codes_at(kg: str, e: float, n: float) -> list:
    """Stored product codes of *kg* whose bbox holds the point (parent, or the block over it)."""
    import kg_splitter
    import kg_v2_store as kvs
    import pyproj
    lon, lat = pyproj.Transformer.from_crs(3035, 4326, always_xy=True).transform(e, n)
    cs = [c for c in kvs.codes_for_parent(kg) if not kg_splitter.is_sweep_code(c)]
    hit = []
    for c in cs:
        b = kvs.get_bbox(c)
        if b and b[0] <= lon <= b[2] and b[1] <= lat <= b[3]:
            hit.append(c)
    return hit or cs


def enroll_healed(limit: int = ENROLL_PER_RUN, enroll=None, codes_fn=None, now: float | None = None) -> dict:
    """Healed probes → QC reprocess list (qc_generation: keep_products + fresh_run, director-paced)."""
    now = now or time.time()
    con = _conn()
    out = {'enrolled': [], 'skipped': {}}
    seen = set()
    for r in con.execute('SELECT h.p, h.kg, p.e, p.n3 FROM healed h JOIN probe p ON p.p = h.p WHERE h.enrolled_ts IS NULL ORDER BY h.ts').fetchall():
        if len(out['enrolled']) >= limit:
            break
        codes = [c for c in (codes_fn or codes_at)(r['kg'], r['e'], r['n3']) if c not in seen]
        seen.update(codes)
        if codes:
            if enroll is None:
                import qc_generation
                enroll = qc_generation.enroll
            res = enroll(codes, why='dsm_void healed: BEV serves a surface model again')
            out['enrolled'] += res.get('enrolled') or []
            out['skipped'].update(res.get('skipped') or {})
        con.execute('UPDATE healed SET codes=?, enrolled_ts=? WHERE p=?', (','.join(codes), now, r['p']))
    con.commit(); con.close()
    return out


# === SECTION: read side (ledger, /process.txt) ===

def kg_rows(path: Path | None = None) -> list:
    """Per KG: components with a void / mixed / healed verdict → ledger rows."""
    try:
        con = _conn(path, ro=True)
    except Exception:  # noqa: BLE001
        return []
    try:
        rows = con.execute(
            "SELECT m.kg kg, c.verdict verdict, COUNT(DISTINCT c.id) comps, COUNT(*) parents, MAX(c.fill) fill, "
            "SUM(CASE WHEN c.n_probe > 0 THEN 1.0 * c.n_void / c.n_probe ELSE 0 END) vshare, "
            "(SELECT MIN(first_void_ts) FROM probe p JOIN member m2 ON m2.p = p.p WHERE m2.kg = m.kg AND p.void = 1) first_ts "
            "FROM member m JOIN comp c ON c.id = m.comp WHERE c.verdict IN ('void','mixed','healed') GROUP BY m.kg, c.verdict").fetchall()
        return [dict(kg=r['kg'], verdict=r['verdict'], comps=r['comps'], parents=r['parents'],
                     ha=round(r['vshare'] * R10_HA, 1), ha_candidate=round(r['parents'] * R10_HA, 1), rect_fill=r['fill'],
                     first_seen=time.strftime('%Y-%m-%d', time.gmtime(r['first_ts'])) if r['first_ts'] else None) for r in rows]
    finally:
        con.close()


def summary(path: Path | None = None) -> dict:
    try:
        con = _conn(path, ro=True)
    except Exception:  # noqa: BLE001
        return {}
    try:
        s = {'files': con.execute('SELECT COUNT(*) FROM file').fetchone()[0],
             'candidates': con.execute('SELECT COUNT(DISTINCT p) FROM cand').fetchone()[0], 'verdicts': {}}
        for r in con.execute('SELECT verdict, COUNT(*) n, SUM(parents) p, SUM(CASE WHEN n_probe > 0 THEN parents * 1.0 * n_void / n_probe ELSE 0 END) vp FROM comp GROUP BY 1'):
            s['verdicts'][r['verdict']] = {'components': r['n'], 'ha': round(r['p'] * R10_HA), 'void_ha': round((r['vp'] or 0) * R10_HA)}
        s['void_kgs'] = con.execute("SELECT COUNT(DISTINCT m.kg) FROM member m JOIN comp c ON c.id = m.comp WHERE c.verdict IN ('void','mixed')").fetchone()[0]
        s['probes'] = con.execute('SELECT COUNT(*) FROM probe').fetchone()[0]
        ds = current_dataset()
        s['dataset'] = ds
        s['recheck_due'] = con.execute("SELECT COUNT(*) FROM probe WHERE void=1 AND COALESCE(dataset,'')<>?", (ds,)).fetchone()[0] if ds else 0
        s['healed'] = con.execute('SELECT COUNT(*) FROM healed').fetchone()[0]
        s['healed_enrolled'] = con.execute('SELECT COUNT(*) FROM healed WHERE enrolled_ts IS NOT NULL').fetchone()[0]
        s['rect'] = con.execute("SELECT COUNT(*) FROM comp WHERE verdict IN ('void','mixed') AND fill >= 0.55").fetchone()[0]
        m = dict(con.execute('SELECT k, v FROM meta').fetchall())
        s['last_run'] = m.get('last_run')
        return s
    finally:
        con.close()


def status_line(path: Path | None = None) -> str:
    s = summary(path)
    if not s:
        return 'dsm_void: no store yet (python3 dsm_void.py --run)'
    v = s['verdicts']

    def g(k, f='components'):
        return (v.get(k) or {}).get(f, 0)
    return (f"dsm_void: BEV DSM == DTM on sloping ground — {g('void') + g('mixed')} components in {s['void_kgs']} KGs, "
            f"~{g('void', 'void_ha') + g('mixed', 'void_ha')} ha without canopy / trees ({s['rect']} near-rectangular) · "
            f"natural {g('natural')} · unprobed {g('unprobed')} · healed {s['healed']} (enrolled {s['healed_enrolled']}) · "
            f"probes {s['probes']} (ALS {s.get('dataset') or '?'}; reread only on a new ALS generation, due {s['recheck_due']}) · candidates {s['candidates']} res-10 cells in {s['files']} files · "
            f"last run {s.get('last_run') or '-'} · water excluded (level DTM) · docs/qc-lessons.md → dsm_void")


def run(probes: int = 40, budget_s: float = 1500, quiet: bool = False) -> dict:
    out = {'scan': scan(budget_s=budget_s)}
    con = _conn()
    if out['scan']['scanned'] or out['scan']['gone'] or not con.execute('SELECT 1 FROM comp LIMIT 1').fetchone():
        out['group'] = group(con)       # steady state (no file changed): nothing to regroup
    con.close()
    out['probe'] = probe(probes)
    sm = summary()
    out['enroll'] = enroll_healed() if sm.get('healed', 0) > sm.get('healed_enrolled', 0) else {}
    con = _conn()
    if out['probe']['new'] or out['probe']['recheck'] or out['enroll']:
        out['group'] = group(con)
    con.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', ('last_run', time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime())))
    con.commit(); con.close()
    if not quiet:
        print(json.dumps(out))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--run', action='store_true'); ap.add_argument('--probes', type=int, default=40)
    ap.add_argument('--budget-s', type=float, default=1500); ap.add_argument('--quiet', action='store_true')
    ap.add_argument('--status', action='store_true'); ap.add_argument('--list', type=int, default=0)
    ap.add_argument('--kg')
    a = ap.parse_args()
    if a.run:
        run(a.probes, a.budget_s, a.quiet)
    if a.list or a.kg:
        con = _conn(ro=True)
        q = "SELECT * FROM comp WHERE verdict IN ('void','mixed','healed')" + (' AND kgs LIKE ?' if a.kg else '') + ' ORDER BY parents DESC LIMIT ?'
        for r in con.execute(q, ((f'%{a.kg}%',) if a.kg else ()) + (a.list or 50,)):
            print(f"{r['verdict']:7s} {r['ha']:8.1f} ha  fill {r['fill']:.2f}  probes {r['n_void']}/{r['n_probe']}  E {r['e']:.0f} N {r['n3']:.0f}  KG {r['kgs']}")
    if a.status or not (a.run or a.list or a.kg):
        print(status_line())


if __name__ == '__main__':
    main()

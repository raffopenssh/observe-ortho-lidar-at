#!/usr/bin/env python3
"""dsm_void: the rule (water is no void), grouping, probe budget, heal → enrol."""
import os, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import numpy as np

tmp = tempfile.mkdtemp()
os.environ['DSM_VOID_DB'] = os.path.join(tmp, 'dv.sqlite')
import dsm_void as dv


def slope(h=96, w=96, g=0.3):
    return (np.arange(h, dtype=np.float32)[:, None] * g + np.zeros((1, w), np.float32)) + 1500


def test_rule():
    rng = np.random.default_rng(1)
    t = slope()
    assert dv.is_void(dv.block_stats(t, t.copy())), 'DSM == DTM on a slope = void'
    lake = np.full((96, 96), 431.25, np.float32)
    st = dv.block_stats(lake, lake.copy())
    assert st['exact0'] == 1.0 and st['void_blocks'] == 0 and not dv.is_void(st), 'level water is no void'
    river = slope(g=0.005)                      # 0.16 m over a block
    assert not dv.is_void(dv.block_stats(river, river.copy())), 'gently falling water is no void'
    meadow = t + rng.normal(0, 0.03, t.shape).astype(np.float32)
    assert not dv.is_void(dv.block_stats(t, meadow)), 'open ground has a noisy difference'
    forest = t + rng.uniform(0, 25, t.shape).astype(np.float32)
    assert dv.block_stats(t, forest)['void_blocks'] == 0
    half = t.copy(); half[:, 64:] += 12         # 2 of 3 block columns void
    st = dv.block_stats(t, half)
    assert st['void_blocks'] == 6 and st['void_px'] == 6 * 32 * 32 and dv.is_void(st)
    nan = t.copy(); nan[:] = np.nan
    assert dv.block_stats(nan, nan)['blocks'] == 0


def _seed(con, kg, e0, n0, nx, ny, base):
    k = 0
    for i in range(nx):
        for j in range(ny):
            con.execute('INSERT INTO cand VALUES (?,?,?,?,?,?,?)', (base + k, kg, 49, 15.0, 240.0, e0 + i * 131, n0 + j * 131)); k += 1


def test_flow():
    con = dv._conn()
    _seed(con, '00001', 4_600_000, 2_700_000, 4, 7, 1000)        # rectangle, 28 parents
    _seed(con, '00002', 4_650_000, 2_700_000, 2, 2, 5000)        # too small
    _seed(con, '00003', 4_700_000, 2_700_000, 3, 4, 9000)        # natural (bare rock)
    con.commit()
    g = dv.group(con)
    assert g['components'] == 2, g
    r = con.execute('SELECT * FROM comp ORDER BY parents DESC').fetchall()
    assert r[0]['parents'] == 28 and r[0]['fill'] > 0.6 and r[0]['verdict'] == 'unprobed'
    con.close()
    calls = []

    def reader(e, n):
        calls.append((e, n))
        v = e < 4_690_000
        return {'blocks': 9, 'void_blocks': 9 if v else 0, 'void_px': 0, 'exact0': 1.0 if v else 0.0, 'relief': 9.0, 'dataset': 't'}
    assert dv.probe(1, reader, workers=1, dataset='t')['new'] == 1 and len(calls) == 1, 'budget respected'
    dv.probe(40, reader, workers=1, dataset='t')
    assert len(calls) == 2, 'one probe per small component, none read twice'
    dv.group()
    s = dv.summary()
    assert s['verdicts']['void']['components'] == 1 and s['verdicts']['natural']['components'] == 1, s
    rows = dv.kg_rows()
    assert [(x['kg'], x['verdict']) for x in rows] == [('00001', 'void')] and rows[0]['ha'] > 40
    assert 'water excluded' in dv.status_line()
    # no timer: reread only under a new ALS generation; heal → enrol once
    now = time.time()
    assert dv.probe(40, reader, now=now + 400 * 86400, workers=1, dataset='t')['recheck'] == 0
    healed = lambda e, n: {'blocks': 9, 'void_blocks': 0, 'void_px': 0, 'exact0': 0.0, 'relief': 9.0, 'dataset': 't2'}
    o = dv.probe(40, healed, workers=1, dataset='t2')
    assert o['recheck'] == 1 and o['healed'] == 1, o
    assert dv.probe(40, healed, workers=1, dataset='t2')['recheck'] == 0
    got = []
    e = dv.enroll_healed(enroll=lambda codes, why: (got.append((codes, why)) or {'enrolled': list(codes)}), codes_fn=lambda kg, e, n: [kg + '-north'])
    assert e['enrolled'] == ['00001-north'] and 'dsm_void' in got[0][1]
    assert dv.enroll_healed(enroll=lambda *a, **k: 1 / 0)['enrolled'] == [], 'enrolled once'
    dv.group()
    assert dv.summary()['verdicts']['healed']['components'] == 1
    assert dv.kg_rows()[0]['verdict'] == 'healed'


def test_ledger_class():
    import qc_ledger
    assert qc_ledger.FAULTS['dsm_void'][0] == 'dsm_void' and 'dsm_void' in qc_ledger._SHORT


if __name__ == '__main__':
    for k, f in sorted(globals().items()):
        if k.startswith('test_'):
            f(); print('ok', k)

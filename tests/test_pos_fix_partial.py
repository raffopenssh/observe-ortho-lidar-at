"""Partly shifted KGs (ne_pos_fix verdict ``partial``): the offset applies per processing tile.
Temp state, synthetic tiles — no corpus, no network."""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
tmp = Path(tempfile.mkdtemp())
os.environ['NE_POS_FIX'] = str(tmp / 'pos.json')

import numpy as np  # noqa: E402
import ne_pos_fix as n  # noqa: E402

# two 1600 m tiles overlapping 200 m (x 1400..1600); west one shifted, east one not, a third unmeasured
T = [[0, 0, 1600, 1600, 1], [1400, 0, 3000, 1600, 0], [0, 1400, 1600, 3000, -1]]


def main() -> int:
    (tmp / 'pos.json').write_text(json.dumps({'kgs': {
        '00002': {'verdict': 'partial', 'off': [-5, 5], 'tiles': T, 'ts': 50, 'tv': 2, 'windows': []},
        '00003': {'verdict': 'shift', 'off': [-5, 5], 'ts': 60, 'windows': []},
        '00004': {'verdict': 'mixed', 'windows': []}}}))
    assert n.offset('2') is None and n.any_offset('2') == (-5, 5) and n.partial('00002')[0] == (-5, 5)
    assert n.offset('3') == (-5, 5) and n.any_offset('3') == (-5, 5) and n.any_offset('4') is None
    # ownership = highest feather weight, first tile on ties, -1 outside
    t4 = np.asarray(T, float)[:, :4]
    own = n.tile_owner(t4, [800, 1450, 1500, 1550, 2500, 800, 5000], [800, 800, 800, 800, 800, 2500, 800])
    assert own.tolist() == [0, 0, 0, 1, 1, 2, -1], own
    mv = n.moved('00002', [800, 1450, 1550, 2500, 800, 5000], [800, 800, 800, 800, 2500, 800])
    assert mv.tolist() == [True, True, False, False, False, False], mv          # unmeasured / outside: not moved
    assert n.moved('00003', [1, 2], [3, 4]).all() and not n.moved('00004', [1], [1]).any()
    assert n.moves_point(['00002'], 800, 800) and not n.moves_point(['00002'], 2500, 800)
    assert n.moves_point(['00002', '00003'], 2500, 800)                           # a whole-KG frame always moves
    # tags: untouched '', whole KG as before, partial carries the tile digest
    assert n.tag('00004') == '' and n.tag('00003') == '|p-5+5' and n.tag('00002').startswith('|p-5+5~')
    f = n.frames('00002')
    assert f['frame'] == 'p-5+5' and f['partial'] and tuple(f['delta']) == (-5, 5) and 'partial' not in n.frames('00003')
    # words: 3 cells (centres), 2 + 1 + 1 trees, 1 structure in the last
    cen = np.array([[800., 800.], [2500., 800.], [1548., 800.]])
    tw = np.array([3 | (4 << 5) | (77 << 10), (32 - 2) | (1 << 5), 0, 3 | (0 << 5)], '<u4')   # last: x = 1551 → east tile
    bw = np.array([(32 - 4) | (2 << 5) | (9 << 10)], '<u8')                                    # x = 1544 → east tile too
    cells = lambda: (cen, [2, 1, 1], [0, 0, 1])     # noqa: E731
    t2, b2 = n.fix_words('00002', tw.tobytes(), bw.tobytes(), cells)
    t2 = np.frombuffer(t2, '<u4'); b2 = np.frombuffer(b2, '<u8')
    dec = lambda w: (int(n._s5(np.array([w & 31]))[0]), int(n._s5(np.array([(w >> 5) & 31]))[0]))   # noqa: E731
    assert [dec(int(w)) for w in t2] == [(-2, 9), (-7, 6), (0, 0), (3, 0)], [dec(int(w)) for w in t2]
    assert int(t2[0]) >> 10 == 77 and dec(int(b2[0])) == (-4, 2) and int(b2[0]) >> 10 == 9
    # without cell positions a partial KG is left alone; a whole KG moves every word, with or without them
    assert n.fix_words('00002', tw.tobytes(), bw.tobytes()) == (tw.tobytes(), bw.tobytes())
    t3 = np.frombuffer(n.fix_words('00003', tw.tobytes(), b'')[0], '<u4')
    assert [dec(int(w)) for w in t3] == [(-2, 9), (-7, 6), (-5, 5), (-2, 5)]
    # retire keeps the tile list (stale copies still resolve per tile); the flag payload names the tiles
    exp = {}
    import public_flags
    public_flags.auto_kg = lambda kg, src, lay, claim, expected, observed=None: exp.update(json.loads(expected)) or {'written': 1}
    n._flag('00002', json.loads((tmp / 'pos.json').read_text())['kgs']['00002'])
    assert exp['partial'] and exp['applied'] and exp['tiles'] == {'moved': 1, 'kept': 1, 'unmeasured': 1} \
        and exp['moved_tiles'] == [[0, 0, 1600, 1600]] and exp['frame'] == 'p-5+5', exp
    # terrain / pair windows carry no error pair: the flag must still be written (138 KGs kept a stale one)
    ob = {}
    public_flags.auto_kg = lambda kg, src, lay, claim, expected, observed=None: ob.update(json.loads(observed)) or {'written': 1}
    v2 = dict(json.loads((tmp / 'pos.json').read_text())['kgs']['00002'], windows=[{'v': 'shift', 'src': 'dtm', 't': 0}, {'v': 'unclear', 'src': 'pair', 'other': '00003', 't': 2}])
    n._flag('00002', v2)
    assert ob == {'windows': 2, 'shifted': 1}, ob
    # a compared partner without overlap on the unmeasured tiles is done, not todo for ever
    pr = n._rebin_pairs
    n._rebin_pairs = lambda: [['00002', '00009', 5, -5, 40, 50]]
    d2 = {'kgs': {'00002': dict(v2, tv=n.TILE_RULE, tiles_n=[1, 1, 1])}}
    assert n.tile_candidates(d2)['todo'] == ['00002', '00009']
    d2['kgs']['00002']['pairs_done'] = ['00009']; d2['kgs']['00009'] = {'verdict': 'zero', 'tv': n.TILE_RULE, 'tiles_n': [0, 3, 0]}
    assert n.tile_candidates(d2)['todo'] == [], n.tile_candidates(d2)
    n._rebin_pairs = pr
    assert n.retire('00002')
    v = json.loads((tmp / 'pos.json').read_text())['kgs']['00002']
    assert v['verdict'] == 'retired' and v['was_tiles'] == T and n.any_offset('00002') is None and n.frames('00002')['partial']
    # per-tile decision rule on recorded windows only
    assert n._clean({'v': 'shift', 'sub': [3, 0, 1]}) == 'shift' and n._clean({'v': 'shift', 'sub': [3, 1, 0]}) is None \
        and n._clean({'v': 'zero', 'sub': [0, 4, 0]}) == 'zero' and n._clean({'v': 'unclear', 'sub': [1, 0, 3]}) is None
    undecided_with_sweep_unit()
    print('ok')
    return 0


def undecided_with_sweep_unit():
    """14185 / 12328 (2026-12-01): a one-tile KG whose product tile is shifted, plus a fresh sweep unit
    merged into the same file.  The unit's true-frame apices gave one `zero` window against three
    `shift` ones → `unclear` for good.  With the unit's cells as keep set the window no longer votes."""
    import h3
    import cells_api as ca
    rng = np.random.default_rng(1)
    inv = ca._tf('EPSG:3035', 'EPSG:4326')
    X0, Y0 = 4_700_000.0, 2_700_000.0
    wins = [{'v': 'shift', 'sub': [4, 0, 0], 'c': [X0 + 375, Y0 + 375], 'kf': 1},
            {'v': 'shift', 'sub': [4, 0, 0], 'c': [X0 + 375, Y0 + 875], 'kf': 1},
            {'v': 'zero', 'sub': [0, 2, 0], 'c': [X0 + 1125, Y0 + 375], 'kf': 1}]
    xs = []; ys = []
    for w in wins:                                  # 60 product apices per window …
        xs.append(w['c'][0] + rng.uniform(-120, 120, 60)); ys.append(w['c'][1] + rng.uniform(-120, 120, 60))
    kx = wins[2]['c'][0] + rng.uniform(60, 110, 150); ky = wins[2]['c'][1] + rng.uniform(60, 110, 150)   # … + 150 of the unit
    lo, la = inv.transform(kx, ky)
    ids = np.asarray(sorted({h3.str_to_int(h3.latlng_to_cell(float(b), float(a), 12)) for a, b in zip(lo, la)}), np.uint64)
    x = np.concatenate(xs + [kx]); y = np.concatenate(ys + [ky]); h = np.full(x.size, 12.0)
    lo, la = inv.transform(x, y)
    ink = np.isin(np.fromiter((h3.str_to_int(h3.latlng_to_cell(float(b), float(a), 12)) for a, b in zip(lo, la)), np.uint64, x.size), ids)
    assert ink[-150:].all() and (~ink[:120]).all() and (~ink[120:180]).sum() >= n.MIN_TREES   # window 3 keeps enough product apices
    (tmp / 'ne_pos_keep').mkdir(exist_ok=True); np.save(tmp / 'ne_pos_keep' / '00021.npy', ids)
    ra, kt, pr = n._raw_apices, n.kg_tiles, n._rebin_pairs
    n._raw_apices = lambda kg, raw=True: (x, y, h)
    n.kg_tiles = lambda kg: np.asarray([[X0, Y0, X0 + 1600, Y0 + 1600]], float)
    n._rebin_pairs = lambda: []
    try:
        prev = {'verdict': 'unclear', 'windows': wins, 'tv': n.TILE_RULE, 'ts': 1}
        (tmp / 'pos.json').write_text(json.dumps({'kgs': {'00021': prev}}))
        assert n.verify_tiles_kg('00021', prev, read=False)['verdict'] == 'unclear'          # as it was
        keep = {'keep_units': {'00021-sw1': int(ids.size)}, 'keep_n': int(ids.size), 'keep_crc': 'feed0001'}
        r = n.verify_tiles_kg('00021', dict(prev, **keep), read=False)
        assert r['verdict'] == 'shift' and r['flags'] == [1] and len(r['windows']) == 2, r
        assert all(w['kf'] == 'feed0001' for w in r['windows'])
        # a window already filtered with THIS keep set is trusted as it is
        w3 = [dict(w, kf='feed0001') for w in wins]
        assert n.verify_tiles_kg('00021', dict(prev, windows=w3, **keep), read=False)['verdict'] == 'unclear'
    finally:
        n._raw_apices, n.kg_tiles, n._rebin_pairs = ra, kt, pr


if __name__ == '__main__':
    sys.exit(main())

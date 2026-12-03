"""requeue_rule: a tombstone the code's own _json postdates is satisfied (one rule for
the processor start-up scan, app._get_completed_kgs and the director's queue push)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import requeue_rule as rr  # noqa: E402

J = lambda ts, **kw: dict({'uploaded_at': ts, 'size': 10}, **kw)  # noqa: E731


def test_satisfied():
    assert rr.satisfied('2026-12-02T20:04:00+00:00', J('2026-12-02T21:24:10.5+00:00'))
    assert not rr.satisfied('2026-12-02T20:04:00+00:00', J('2026-11-01T00:00:00+00:00'))
    assert not rr.satisfied('2026-12-02T20:04:00+00:00', None)
    assert not rr.satisfied('', J('2026-12-02T21:24:10+00:00'))
    # records no run wrote never satisfy
    for st in ('removed', 'stripped', 'upload_error'):
        assert not rr.satisfied('2026-12-02T20:04:00', J('2026-12-02T21:24:10', status=st)), st
    assert not rr.satisfied('2026-12-02T20:04:00', J('2026-12-02T21:24:10', size=0))
    assert rr.satisfied('2026-12-02T20:04:00', J('2026-12-02T21:24:10', status='cf'))


def test_entry_objects():
    class E:  # zenodo_client.Entry look-alike
        uploaded_at = '2026-12-02T21:24:10+00:00'; size = 5; status = 'cf'
    assert rr.satisfied('2026-12-02T20:04:00+00:00', E())


def test_open_codes():
    man = {'84006-southeast-2_json': J('2026-12-02T21:24:10+00:00', status='cf'),
           '90105-north_json': J('2026-06-25T18:13:27+00:00'),
           '40016-west_json': J('2026-12-01T10:00:00+00:00')}
    tomb = {'84006-southeast-2_requeue': '2026-12-02T20:04:00+00:00',     # run done → satisfied
            '84006-southeast-2_fresh': '2026-12-02T20:04:00+00:00',
            '90105-north_requeue': '2026-12-02T21:23:07+00:00',           # old json → still open
            '40016_requeue': '2026-11-30T00:00:00+00:00',                 # parent: no own json → open
            '40016-west_full_gpkg': '2026-12-01T12:00:00+00:00',          # product tombstone newer than json → open
            '12345_requeue': '2026-12-01T00:00:00+00:00',                 # no product at all → open
            'not a key': 'x'}
    assert rr.open_codes(tomb, lambda c: man.get(c + '_json')) == {'90105-north', '40016', '40016-west', '12345'}
    # the newest tombstone of a code decides
    tomb['84006-southeast-2_requeue'] = '2026-12-02T22:00:00+00:00'
    assert '84006-southeast-2' in rr.open_codes(tomb, lambda c: man.get(c + '_json'))
    # a failing lookup keeps the code open
    def boom(c):
        raise RuntimeError
    assert '84006-southeast-2' in rr.open_codes({'84006-southeast-2_requeue': '2026-01-01T00:00:00'}, boom)
    assert rr.open_codes({}, boom) == set()


if __name__ == '__main__':
    for n, f in sorted(globals().items()):
        if n.startswith('test_'):
            f(); print('ok', n)

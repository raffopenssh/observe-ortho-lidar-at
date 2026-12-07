#!/usr/bin/env python3
"""service_guard.HeavyGate / SingleFlight / recycle turn-taking + body_cache.DiskBodyCache.
Run: python3 tests/test_heavy_gate.py"""
import os, sys, tempfile, threading, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import service_guard as sg
import body_cache


def test_gate_bounds_and_fails_fast():
    g = sg.HeavyGate('t', max_concurrent=2, max_queue=3, max_wait_s=5.0, per_client=99, per_client_friend=99)
    peak = [0]; out = []; lock = threading.Lock(); hold = threading.Event()

    def run(i):
        t = time.monotonic()
        try:
            with g.slot(f'c{i}'):
                with lock:
                    peak[0] = max(peak[0], g.active)
                hold.wait(3)
            out.append(('ok', time.monotonic() - t))
        except sg.Overloaded as e:
            out.append((e.kind, time.monotonic() - t, e.status, e.retry_after))
    th = [threading.Thread(target=run, args=(i,)) for i in range(12)]
    for t in th:
        t.start(); time.sleep(0.01)
    time.sleep(0.2)
    rej = [o for o in out if o[0] != 'ok']
    assert len(rej) == 7, out                       # 2 run + 3 queue, 7 rejected …
    assert all(o[1] < 0.05 and o[2] == 503 and o[3] >= 1 for o in rej), rej   # … at once, with Retry-After
    hold.set(); [t.join() for t in th]
    assert peak[0] == 2 and sum(o[0] == 'ok' for o in out) == 5
    s = g.stats()
    assert s['active'] == 0 and s['waiting'] == 0 and s['rejected_full'] == 7 and not g._held


def test_gate_queue_wait_expires():
    g = sg.HeavyGate('t', 1, 5, 0.2)
    hold = threading.Event(); res = []
    a = threading.Thread(target=lambda: g.slot('a').__enter__() and hold.wait(2)); a.start(); time.sleep(0.05)
    t = time.monotonic()
    try:
        with g.slot('b'):
            res.append('ran')
    except sg.Overloaded as e:
        res.append(e.kind)
    assert res == ['heavy_gate_wait'] and 0.15 < time.monotonic() - t < 0.6
    assert g._held == {'a': 1} and g.waiting == 0
    hold.set(); a.join()


def test_gate_per_client_fairness():
    g = sg.HeavyGate('t', 1, 50, 2.0, per_client=2, per_client_friend=4)
    hold = threading.Event(); out = []

    def run(c, friend):
        try:
            with g.slot(c, friend):
                hold.wait(2)
            out.append((c, 'ok'))
        except sg.Overloaded as e:
            out.append((c, e.status))
    th = [threading.Thread(target=run, args=('greedy', False)) for _ in range(5)]
    th += [threading.Thread(target=run, args=('friend', True)) for _ in range(5)]
    th += [threading.Thread(target=run, args=('other', False))]
    for t in th:
        t.start(); time.sleep(0.01)
    time.sleep(0.1)
    assert sorted(o for o in out) == [('friend', 429)] + [('greedy', 429)] * 3, out
    hold.set(); [t.join() for t in th]
    assert ('other', 'ok') in out and not g._held


def test_single_flight():
    sf = sg.SingleFlight(wait_s=3)
    n = [0]; firsts = []

    def run():
        with sf.key('k') as first:
            firsts.append(first)
            if first:
                n[0] += 1; time.sleep(0.2)
    th = [threading.Thread(target=run) for _ in range(8)]
    [t.start() for t in th]; [t.join() for t in th]
    assert n[0] == 1 and firsts.count(True) == 1 and not sf._ev
    # the leader raising must still release the followers
    try:
        with sf.key('x'):
            raise RuntimeError
    except RuntimeError:
        pass
    assert not sf._ev


def test_recycle_turns():
    d = tempfile.mkdtemp()
    a = sg.MemoryWatchdog(); b = sg.MemoryWatchdog()
    a.RECYCLE_STAMP = b.RECYCLE_STAMP = os.path.join(d, 'stamp')
    a.hard_mb = b.hard_mb = 1000
    assert a._recycle_turn(1010) is True
    assert b._recycle_turn(1010) is False            # sibling just went: wait
    assert b._recycle_turn(1400) is True             # far beyond: go anyway
    os.utime(a.RECYCLE_STAMP, (time.time() - 100,) * 2)
    assert b._recycle_turn(1010) is True


def test_disk_body_cache():
    d = tempfile.mkdtemp()
    c = body_cache.DiskBodyCache('t', max_mb=0.2, ttl_s=100, max_body=64 * 1024, root=d)
    assert c.get('"e1"') is None
    c.put('"e1"', b'x' * 1000)
    assert c.get('"e1"') == b'x' * 1000
    c.put('big', b'x' * 70000); assert c.get('big') is None          # over max_body: not stored
    p = c._path('"e1"'); os.utime(p, (time.time() - 200,) * 2)
    assert c.get('"e1"') is None and not p.exists()                   # expired → deleted on read
    for i in range(12):                                               # 12 × 60 KB > 0.2 MB budget
        c.put(f'k{i}', os.urandom(60000)); os.utime(c._path(f'k{i}'), (time.time() - 50 + i,) * 2)
    c.trim()
    st = c.stats()
    assert st['mb'] <= 0.2 and c.get('k11') is not None and c.get('k0') is None, st   # oldest went first
    assert not [n for _r, _d, f in os.walk(d) for n in f if n.endswith('.tmp')]


if __name__ == '__main__':
    for k, f in sorted(globals().items()):
        if k.startswith('test_'):
            f(); print('ok', k)

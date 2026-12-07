"""Per-request memory attribution for the public tier (``public_api``).

Why: on 2026-12-07 a ``srv_public`` worker went from < 850 MB to 1762 MB RSS,
the cgroup crossed MemoryHigh and the service wedged until ``srv-watchdog``
restarted it — and nothing recorded which request did it (no access log).

What is written (``data/public_req.jsonl``, one JSON line, rotated at 5 MB):

* ``req``   — a finished request whose worker RSS grew ≥ ``PUBLIC_REQLOG_MB``
  (50) while it ran, or that took ≥ ``PUBLIC_REQLOG_S`` (5 s), or ended 5xx.
* ``grow``  — worker RSS is ≥ 100 MB above the last mark: snapshot of every
  request in flight (catches a request that never finishes).
* ``watchdog`` — ``service_guard.MemoryWatchdog`` soft shed / hard recycle,
  with the same in-flight snapshot.

RSS is per worker and a worker runs 24 threads, so ``d_mb`` on a ``req`` line
is "growth while this request ran", not proof; ``with`` lists what else was in
flight. One ``/proc/self/statm`` read at each end of a request (~10 µs).

Privacy (``_target``): a line names the **route template** and a few
cost-shaping parameters (``SAFE_PARAMS``), nothing else. Never logged: client
address or any hash of it, user agent, headers, bodies, coordinates (a bbox
is reduced to its area), cell ids / KG codes / tile x,y / share ids, free
text, tokens, ``/k`` query strings. File is 0600, gitignored, ≤ 2 × 5 MB.

    python3 req_log.py            # last 40 lines, readable
    python3 req_log.py --top 20   # largest d_mb
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

import service_guard as sg

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'public_req.jsonl')
MAX_BYTES = 5 * 2 ** 20
MIN_MB = sg._env_f('PUBLIC_REQLOG_MB', 50)
MIN_S = sg._env_f('PUBLIC_REQLOG_S', 5)
GROW_MB = sg._env_f('PUBLIC_REQLOG_GROW_MB', 100)

_lock = threading.Lock()
_inflight: dict[int, dict] = {}
_seq = 0
_mark_mb = 0.0


# Parameters whose *values* may be logged: they shape the cost of a request and
# say nothing about who asks or where they look. Everything else is counted only.
SAFE_PARAMS = ('format', 'fields', 'min_height', 'max_height', 'limit', 'offset', 'realistic', 'objects',
               'res', 'resolution', 'layers', 'layer', 'flags', 'guard', 'sample', 'band', 'top', 'n')
_SAFE_VAL = re.compile(r'^[A-Za-z0-9_,.\-]{1,80}$')


def _bbox_km2(v: str):
    try:
        w, s, e, n = (float(x) for x in v.split(','))
        import math
        return round(abs(e - w) * 111.32 * math.cos(math.radians((s + n) / 2)) * abs(n - s) * 110.57, 2)
    except Exception:  # noqa: BLE001
        return None


def _target(request) -> str:
    """Privacy rule: the *route template* (``/api/v1/cells/<h3>``), never the
    path — so no cell id, KG code, tile x/y or share id; no coordinates (a bbox
    becomes its area); no free text; no client address, hash or user agent."""
    rule = getattr(request, 'url_rule', None)
    out = rule.rule if rule is not None else '<unmatched>'
    va = request.view_args or {}
    if 'z' in va and str(va['z']).isdigit():
        out += f' z={va["z"]}'                 # tile zoom: cost class, not a place
    if out.startswith(_private_prefix):
        return out
    extra = 0
    for k in request.args:
        v = request.args.get(k, '')
        if k == 'bbox':
            a = _bbox_km2(v)
            out += f' bbox_km2={a}' if a is not None else ' bbox=?'
        elif k in SAFE_PARAMS and _SAFE_VAL.match(v):
            out += f' {k}={v}'
        else:
            extra += 1
    if extra:
        out += f' +{extra}p'
    if request.method != 'GET':
        out = request.method + ' ' + out
    return out[:300]


_private_prefix = '/k'


def _write(rec: dict) -> None:
    rec = {'ts': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'pid': os.getpid(), **rec}
    line = (json.dumps(rec, separators=(',', ':')) + '\n').encode()
    try:
        try:
            if os.path.getsize(PATH) > MAX_BYTES:
                os.replace(PATH, PATH + '.1')
        except OSError:
            pass
        fd = os.open(PATH, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)          # one write < PIPE_BUF·n: workers do not interleave
        finally:
            os.close(fd)
    except Exception:  # noqa: BLE001 — diagnostics must never fail a request
        pass


def _snapshot(skip: int | None = None) -> list:
    now = time.monotonic()
    with _lock:
        rows = [v for k, v in _inflight.items() if k != skip]
    return [{'t': v['t'], 'age_s': round(now - v['m0'], 1), 'rss0': round(v['rss0'])}
            for v in sorted(rows, key=lambda v: v['m0'])[:30]]


def begin(request, private_prefix: str = '/k') -> int:
    """Call from ``before_request``; returns the id for :func:`end`."""
    global _seq, _mark_mb, _private_prefix
    _private_prefix = private_prefix
    rss = sg.rss_mb()
    ent = {'t': _target(request), 'm0': time.monotonic(), 'rss0': rss}
    grow = None
    with _lock:
        _seq += 1
        rid = _seq
        _inflight[rid] = ent
        if not _mark_mb or rss < _mark_mb - GROW_MB:
            _mark_mb = rss                      # first sample, or memory fell back: re-arm
        elif rss >= _mark_mb + GROW_MB:
            grow, _mark_mb = _mark_mb, rss
    if grow is not None:
        _write({'ev': 'grow', 'rss_mb': round(rss), 'from_mb': round(grow), 'inflight': _snapshot(rid)})
    return rid


def end(rid: int | None, status: int | None = None, size: int | None = None) -> None:
    """Call from ``teardown_request``."""
    if rid is None:
        return
    with _lock:
        ent = _inflight.pop(rid, None)
    if ent is None:
        return
    dur = time.monotonic() - ent['m0']
    rss = sg.rss_mb()
    d = rss - ent['rss0']
    if d >= MIN_MB or dur >= MIN_S or (status or 0) >= 500:
        _write({'ev': 'req', 't': ent['t'], 'status': status, 'bytes': size,
                's': round(dur, 2), 'rss0': round(ent['rss0']), 'rss1': round(rss), 'd_mb': round(d),
                'with': [x['t'] for x in _snapshot()][:12]})


def on_watchdog(kind: str, rss: float, after: float | None = None) -> None:
    """``service_guard.MemoryWatchdog`` hook: ``soft`` shed / ``hard`` recycle."""
    rec = {'ev': 'watchdog', 'kind': kind, 'rss_mb': round(rss), 'inflight': _snapshot()}
    if after is not None:
        rec['after_mb'] = round(after)
    _write(rec)


if on_watchdog not in sg.WATCHDOG.hooks:
    sg.WATCHDOG.hooks.append(on_watchdog)

def _fmt(r: dict) -> str:
    if r.get('ev') == 'req':
        return (f"{r['ts']} {r['pid']} req  {r.get('d_mb', 0):+5d} MB {r.get('s', 0):7.2f}s {r.get('status')} "
                f"{r.get('rss0')}→{r.get('rss1')} {r.get('t')}  (+{len(r.get('with') or [])} in flight)")
    head = f"{r['ts']} {r['pid']} {r.get('ev')} {r.get('kind', '')} rss {r.get('rss_mb')} MB" + (
        f" (from {r['from_mb']})" if 'from_mb' in r else '')
    return '\n'.join([head] + [f"      {x['age_s']:7.1f}s rss0={x['rss0']} {x['t']}" for x in r.get('inflight') or []])


if __name__ == '__main__':
    import sys
    rows = []
    for p in (PATH + '.1', PATH):
        try:
            with open(p) as fh:
                rows += [json.loads(x) for x in fh if x.strip()]
        except OSError:
            pass
    if '--top' in sys.argv:
        n = int(sys.argv[sys.argv.index('--top') + 1])
        rows = sorted((r for r in rows if r.get('ev') == 'req'), key=lambda r: -r.get('d_mb', 0))[:n]
    else:
        rows = rows[-40:]
    print('\n'.join(_fmt(r) for r in rows) or 'no records')

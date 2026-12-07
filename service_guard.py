"""service_guard — keeps the public tier answering under load.

Independent mechanisms, all per gunicorn worker, all env-tunable:

* ``Gate`` — bounded concurrency for CPU-heavy endpoints (tile rendering).
  Callers wait at most ``max_wait_s`` for a slot, then get ``Overloaded`` →
  the view answers 503 + ``Retry-After`` in a millisecond instead of holding
  a worker thread.  Without this, a tile flood pins all 24 threads in numpy
  and the cheap endpoints (status, peer heartbeats) starve.

* ``RateLimiter`` — per-client token bucket (LAST ``X-Forwarded-For`` hop —
  the one the exe.dev proxy appends; earlier hops are client-supplied).  429 + ``Retry-After`` + ``X-RateLimit-*``
  headers so well-behaved clients back off instead of retrying blindly.

* ``HeavyGate`` / ``SingleFlight`` — admission control + fairness + dedupe for the
  CPU-bound cold paths (``/trees/bbox``): fail fast with an honest Retry-After
  instead of letting 24 threads fight over one GIL (Dec 2026 soak).

* ``MemoryWatchdog`` — the Oct 2026 outage: both workers crossed the cgroup
  ``MemoryHigh`` and were reclaim-throttled into D state for hours while the
  listen backlog filled.  The watchdog samples RSS every few seconds from the
  request path; above ``soft_mb`` it sheds every ``mem_lru`` cache and GCs,
  above ``hard_mb`` it asks gunicorn to recycle this worker (SIGTERM to self
  → graceful drain, the arbiter re-spawns a fresh one).  Thresholds default
  to well under the unit's ``MemoryHigh`` so throttling can never start.
"""
from __future__ import annotations

import gc
import logging
import os
import signal
import threading
import time

log = logging.getLogger(__name__)


def _env_f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def rss_mb() -> float:
    try:
        with open('/proc/self/statm') as fh:
            return int(fh.read().split()[1]) * os.sysconf('SC_PAGE_SIZE') / 2 ** 20
    except Exception:  # noqa: BLE001
        return 0.0


def _malloc_trim() -> None:
    try:
        import ctypes
        ctypes.CDLL('libc.so.6').malloc_trim(0)
    except Exception:  # noqa: BLE001
        pass


def cgroup_memory() -> dict:
    """current/high/max of our cgroup + PSI 'some avg10' — the throttling evidence."""
    out = {}
    try:
        with open('/proc/self/cgroup') as fh:
            cg = fh.read().strip().split(':', 2)[-1]
        base = '/sys/fs/cgroup' + cg
        for k in ('current', 'high', 'max'):
            with open(f'{base}/memory.{k}') as fh:
                v = fh.read().strip()
            out[k + '_mb'] = None if v == 'max' else round(int(v) / 2 ** 20)
        with open(f'{base}/memory.pressure') as fh:
            some = fh.readline().split()
        out['pressure_some_avg10'] = float(some[1].split('=')[1])
    except Exception:  # noqa: BLE001
        pass
    return out


# --------------------------------------------------------------------------
class Overloaded(Exception):
    def __init__(self, retry_after: int = 2, kind: str = 'busy', status: int = 503):
        super().__init__(kind)
        self.retry_after = retry_after
        self.kind = kind
        self.status = status          # 503 = the service is saturated, 429 = this client holds too much of it


class Gate:
    """Bounded-concurrency semaphore with a bounded queue wait."""

    def __init__(self, name: str, max_concurrent: int, max_wait_s: float, env: str | None = None):
        if env:
            max_concurrent = int(_env_f(env, max_concurrent))
            max_wait_s = _env_f(env + '_WAIT_S', max_wait_s)
        self.name = name
        self.max_concurrent = max(1, max_concurrent)
        self.max_wait_s = max_wait_s
        self._sem = threading.BoundedSemaphore(self.max_concurrent)
        self._lock = threading.Lock()
        self.active = 0
        self.waiting = 0
        self.rejected = 0
        self.served = 0
        self.wait_total = 0.0

    def __enter__(self):
        t0 = time.monotonic()
        with self._lock:
            self.waiting += 1
        ok = self._sem.acquire(timeout=self.max_wait_s)
        with self._lock:
            self.waiting -= 1
            if not ok:
                self.rejected += 1
            else:
                self.active += 1
                self.served += 1
                self.wait_total += time.monotonic() - t0
        if not ok:
            raise Overloaded(retry_after=2, kind='render_gate')
        return self

    def __exit__(self, *exc):
        with self._lock:
            self.active -= 1
        self._sem.release()
        return False

    def stats(self) -> dict:
        return {'max': self.max_concurrent, 'active': self.active, 'waiting': self.waiting,
                'served': self.served, 'rejected': self.rejected,
                'avg_wait_ms': round(1000 * self.wait_total / self.served, 1) if self.served else 0.0}


# --------------------------------------------------------------------------
class HeavyGate:
    """Admission control for CPU-bound request paths (cold ``/trees/bbox``: ~1 s of pure
    Python per 5 km² tile, GIL-bound, so one worker finishes ~1 per second no matter how
    many threads try).

    The Dec 2026 soak (24–48 concurrent) showed what happens without it: every
    thread computes at once, each request takes 20 s+ (the client has long given up — the
    work is wasted), the cheap routes starve behind the GIL and the in-flight temporaries
    push the worker over its RSS limit → recycle.  With the gate:

    * ≤ ``max_concurrent`` compute at once; ≤ ``max_queue`` wait, FIFO-ish, ≤ ``max_wait_s``;
    * a full queue answers **503 + Retry-After** in a millisecond (Retry-After = an honest
      estimate from the measured service time and the queue ahead);
    * one client may hold ≤ ``per_client`` (friends: ``per_client_friend``) slots + queue
      places → **429 + Retry-After**, so a single crawler cannot fill the queue.

    Per worker.  Use ``with GATE.slot(client_key, friend):`` around the compute only —
    never around cache hits / 304s."""

    def __init__(self, name: str, max_concurrent: int = 2, max_queue: int = 10, max_wait_s: float = 8.0,
                 per_client: int = 6, per_client_friend: int = 10, env: str | None = None):
        if env:
            max_concurrent = int(_env_f(env, max_concurrent))
            max_queue = int(_env_f(env + '_QUEUE', max_queue))
            max_wait_s = _env_f(env + '_WAIT_S', max_wait_s)
            per_client = int(_env_f(env + '_PER_CLIENT', per_client))
            per_client_friend = int(_env_f(env + '_PER_FRIEND', per_client_friend))
        self.name = name
        self.max_concurrent = max(1, max_concurrent)
        self.max_queue = max(0, max_queue)
        self.max_wait_s = max_wait_s
        self.per_client = max(1, per_client)
        self.per_client_friend = max(self.per_client, per_client_friend)
        self._sem = threading.BoundedSemaphore(self.max_concurrent)
        self._lock = threading.Lock()
        self._held: dict[str, int] = {}
        self.active = 0
        self.waiting = 0
        self.served = 0
        self.rejected_full = 0
        self.rejected_wait = 0
        self.rejected_client = 0
        self.wait_total = 0.0
        self.svc_ewma = 1.0             # seconds per served request (compute only)

    def retry_after(self, ahead: int | None = None) -> int:
        """Seconds until a slot is plausibly free for a request arriving now."""
        if ahead is None:
            ahead = self.waiting + self.active
        return int(min(30, max(1, round(self.svc_ewma * (ahead + 1) / self.max_concurrent))))

    def slot(self, client: str | None = None, friend: bool = False):
        return _HeavySlot(self, client, friend)

    def stats(self) -> dict:
        return {'max': self.max_concurrent, 'queue_max': self.max_queue, 'max_wait_s': self.max_wait_s,
                'per_client': self.per_client, 'per_client_friend': self.per_client_friend,
                'active': self.active, 'waiting': self.waiting, 'served': self.served,
                'rejected_full': self.rejected_full, 'rejected_wait': self.rejected_wait,
                'rejected_client': self.rejected_client,
                'avg_wait_ms': round(1000 * self.wait_total / self.served, 1) if self.served else 0.0,
                'svc_ewma_s': round(self.svc_ewma, 2)}


class _HeavySlot:
    def __init__(self, gate: HeavyGate, client: str | None, friend: bool):
        self.g = gate; self.client = client; self.friend = friend
        self.t_run = 0.0

    def __enter__(self):
        g = self.g
        t0 = time.monotonic()
        with g._lock:
            if self.client is not None:
                cap = g.per_client_friend if self.friend else g.per_client
                if g._held.get(self.client, 0) >= cap:
                    g.rejected_client += 1
                    raise Overloaded(retry_after=max(1, int(round(g.svc_ewma))), kind='too_many_heavy_in_flight', status=429)
            if g.waiting >= g.max_queue and g.active >= g.max_concurrent:
                g.rejected_full += 1
                raise Overloaded(retry_after=g.retry_after(), kind='heavy_gate_full')
            g.waiting += 1
            if self.client is not None:
                g._held[self.client] = g._held.get(self.client, 0) + 1
        ok = g._sem.acquire(timeout=g.max_wait_s)
        with g._lock:
            g.waiting -= 1
            if ok:
                g.active += 1
                g.wait_total += time.monotonic() - t0
            else:
                g.rejected_wait += 1
                self._release_client()
                ra = g.retry_after()
        if not ok:
            raise Overloaded(retry_after=ra, kind='heavy_gate_wait')
        self.t_run = time.monotonic()
        return self

    def _release_client(self):
        g = self.g
        if self.client is not None:
            n = g._held.get(self.client, 0) - 1
            if n <= 0:
                g._held.pop(self.client, None)
            else:
                g._held[self.client] = n

    def __exit__(self, et, ev, tb):
        g = self.g
        dt = time.monotonic() - self.t_run
        with g._lock:
            g.active -= 1
            g.served += 1
            g.svc_ewma = 0.8 * g.svc_ewma + 0.2 * dt
            self._release_client()
        g._sem.release()
        return False


class SingleFlight:
    """N concurrent requests for the same key → one computes, the rest wait for it and then
    re-check the caller's cache.  ``with SF.key(k) as first:`` — *first* is True for the
    computing thread; a follower gets False after the leader finished (or after ``wait_s``)."""

    def __init__(self, wait_s: float = 15.0):
        self.wait_s = wait_s
        self._lock = threading.Lock()
        self._ev: dict = {}
        self.followers = 0

    def key(self, k):
        return _SFKey(self, k)


class _SFKey:
    def __init__(self, sf, k):
        self.sf = sf; self.k = k; self.first = False

    def __enter__(self):
        sf = self.sf
        with sf._lock:
            ev = sf._ev.get(self.k)
            if ev is None:
                sf._ev[self.k] = threading.Event()
                self.first = True
                return True
            sf.followers += 1
        ev.wait(sf.wait_s)
        return False

    def __exit__(self, *exc):
        if self.first:
            with self.sf._lock:
                ev = self.sf._ev.pop(self.k, None)
            if ev is not None:
                ev.set()
        return False


# --------------------------------------------------------------------------
class RateLimiter:
    """Token bucket per client key.  ``rate`` tokens/s, ``burst`` capacity."""

    def __init__(self, name: str, rate: float, burst: float, env: str | None = None, max_keys: int = 10_000):
        if env:
            rate = _env_f(env, rate)
            burst = _env_f(env + '_BURST', burst)
        self.name = name
        self.rate = rate
        self.burst = burst
        self.max_keys = max_keys
        self._b: dict[str, list] = {}       # key -> [tokens, last_ts]
        self._lock = threading.Lock()
        self.limited = 0

    def take(self, key: str, cost: float = 1.0) -> tuple[bool, float, float]:
        """→ (allowed, tokens_left, retry_after_s)."""
        if self.rate <= 0:
            return True, self.burst, 0.0
        now = time.monotonic()
        with self._lock:
            b = self._b.get(key)
            if b is None:
                if len(self._b) >= self.max_keys:
                    # drop the staleest third — cheap enough at 10k entries
                    for k in sorted(self._b, key=lambda k: self._b[k][1])[: self.max_keys // 3]:
                        del self._b[k]
                b = self._b[key] = [self.burst, now]
            tokens = min(self.burst, b[0] + (now - b[1]) * self.rate)
            if tokens >= cost:
                b[0], b[1] = tokens - cost, now
                return True, tokens - cost, 0.0
            b[0], b[1] = tokens, now
            self.limited += 1
            return False, tokens, max(0.5, (cost - tokens) / self.rate)

    def stats(self) -> dict:
        return {'rate_per_s': self.rate, 'burst': self.burst, 'clients': len(self._b), 'limited': self.limited}


def client_key(request) -> str:
    """Rate-limit key.  The exe.dev proxy reaches us on loopback and
    APPENDS the client address to whatever ``X-Forwarded-For`` the client
    sent, so only the **last** hop is trustworthy — keying on the first let
    anyone mint a fresh bucket per request with a forged header (2026-11-10
    security check).  Anything not arriving on loopback (a direct LAN
    connection to the 0.0.0.0 listener) is keyed on its socket address and
    its headers are ignored."""
    tk = request.headers.get('X-Friend-Token')
    if tk:
        k = _friend_token_key(tk)
        if k:
            return k
    xff = request.headers.get('X-Forwarded-For')
    ra = request.remote_addr or ''
    if xff and _from_proxy(ra):
        return xff.split(',')[-1].strip() or 'unknown'
    return ra or 'unknown'


# Sibling services whose egress address is not stable (exe.dev) identify themselves with a shared
# secret instead: header ``X-Friend-Token``, one token per line (>= 24 chars, ``#`` comments) in
# ``data/rate_friend_tokens`` (gitignored, 0600, re-read every 30 s).  A valid token makes the
# rate-limit key ``tok:<hash>`` — one stable client whatever address it comes from — and that key is
# a friend.  Server-to-server only: never ship the token to a browser.  It grants higher limits,
# no data and no route.
FRIEND_TOKENS_PATH = 'data/rate_friend_tokens'
_FT = {'t': 0.0, 'keys': {}}


def _friend_token_key(tok: str) -> str | None:
    import hashlib
    now = time.monotonic()
    if now - _FT['t'] > 30:
        _FT['t'] = now
        keys = {}
        try:
            for line in open(FRIEND_TOKENS_PATH):
                line = line.split('#')[0].strip()
                if len(line) >= 24:
                    h = hashlib.sha256(line.encode()).hexdigest()
                    keys[h] = 'tok:' + h[:10]
        except OSError:
            pass
        _FT['keys'] = keys
    if not _FT['keys'] or len(tok) > 200:
        return None
    return _FT['keys'].get(hashlib.sha256(tok.strip().encode()).hexdigest())


def token_tier(request) -> str | None:
    """Answer for a caller that PRESENTED ``X-Friend-Token``: ``'friend'`` when it is one of ours,
    ``'standard'`` when not (typo, stale file) — echoed as ``X-Client-Tier`` so a sibling can verify
    its own configuration; ``None`` without the header.  Counts accepted tokens for ``?guard=1``."""
    tk = request.headers.get('X-Friend-Token')
    if not tk:
        return None
    k = _friend_token_key(tk)
    if not k:
        _FT['bad'] = _FT.get('bad', 0) + 1
        return 'standard'
    s = _FT.setdefault('seen', {}).setdefault(k, [0, 0.0])
    s[0] += 1
    s[1] = time.time()
    return 'friend'


def token_stats() -> dict:
    now = time.time()
    return {'loaded': len(_FT['keys']), 'rejected': _FT.get('bad', 0),
            'seen': {k: {'n': v[0], 'age_s': round(now - v[1], 1)} for k, v in _FT.get('seen', {}).items()}}


def _from_proxy(addr: str) -> bool:
    try:
        import ipaddress
        return ipaddress.ip_address(addr).is_loopback
    except ValueError:
        return False


def is_local(request) -> bool:
    """On-box caller (watchdog probe, CLI): loopback socket, no proxy header."""
    return _from_proxy(request.remote_addr or '') and not request.headers.get('X-Forwarded-For')


class ClientGuard:
    """Whole-tier fairness: a generous per-client token bucket plus a cap on
    one client's requests *in flight* per worker, so no single address can
    hold every gunicorn thread or hammer the uncached endpoints forever.

    ``data/rate_friends`` (one IP or CIDR per line, ``#`` comments; re-read
    every 30 s) lists sibling services (trusted consumers) that get
    ``friend_x`` × the rate/burst and a higher in-flight cap.  Per worker —
    the effective budget is × the number of workers."""

    FRIENDS_PATH = 'data/rate_friends'

    def __init__(self):
        self.rate = _env_f('PUBLIC_RATE_PER_S', 30.0)
        self.burst = _env_f('PUBLIC_RATE_PER_S_BURST', 900.0)
        self.friend_x = _env_f('PUBLIC_FRIEND_X', 5.0)
        self.inflight_max = int(_env_f('PUBLIC_INFLIGHT_MAX', 14))
        self.inflight_friend = int(_env_f('PUBLIC_INFLIGHT_FRIEND', 20))
        self._rl = RateLimiter('public', self.rate, self.burst)
        self._rl_friend = RateLimiter('public_friend', self.rate * self.friend_x, self.burst * self.friend_x)
        self._in: dict[str, int] = {}
        self._lock = threading.Lock()
        self._friends: list = []
        self._friends_t = 0.0
        self.inflight_rejected = 0

    def _is_friend(self, key: str) -> bool:
        if key.startswith('tok:'):          # only client_key() mints these, from a valid X-Friend-Token
            return True
        now = time.monotonic()
        if now - self._friends_t > 30:
            self._friends_t = now
            nets = []
            try:
                import ipaddress
                for line in open(self.FRIENDS_PATH):
                    line = line.split('#')[0].strip()
                    if line:
                        try:
                            nets.append(ipaddress.ip_network(line, strict=False))
                        except ValueError:
                            pass
            except OSError:
                pass
            self._friends = nets
        if not self._friends:
            return False
        try:
            import ipaddress
            ip = ipaddress.ip_address(key)
        except ValueError:
            return False
        return any(ip.version == n.version and ip in n for n in self._friends)

    def is_friend(self, key: str) -> bool:
        return self._is_friend(key)

    def enter(self, key: str, count_inflight: bool = True) -> tuple[bool, float, str]:
        """→ (allowed, retry_after_s, reason).  On allowed + count_inflight
        the caller MUST call ``leave(key)`` when the request ends."""
        friend = self._is_friend(key)
        ok, _left, retry = (self._rl_friend if friend else self._rl).take(key)
        if not ok:
            return False, retry, 'rate_limited'
        if count_inflight:
            cap = self.inflight_friend if friend else self.inflight_max
            with self._lock:
                n = self._in.get(key, 0)
                if cap > 0 and n >= cap:
                    self.inflight_rejected += 1
                    return False, 1.0, 'too_many_in_flight'
                self._in[key] = n + 1
        return True, 0.0, ''

    def leave(self, key: str) -> None:
        with self._lock:
            n = self._in.get(key, 0) - 1
            if n <= 0:
                self._in.pop(key, None)
            else:
                self._in[key] = n

    def stats(self) -> dict:
        with self._lock:
            top = sorted(self._in.items(), key=lambda kv: -kv[1])[:5]
        return {'rate': self._rl.stats(), 'friend_rate': self._rl_friend.stats(),
                'friends': [str(n) for n in self._friends], 'friend_tokens': token_stats(),
                'inflight_max': self.inflight_max, 'inflight_friend': self.inflight_friend,
                'inflight_rejected': self.inflight_rejected, 'inflight_top': top}


CLIENTS = ClientGuard()


# --------------------------------------------------------------------------
class MemoryWatchdog:
    def __init__(self, soft_mb: float = 900, hard_mb: float = 1300, interval_s: float = 5.0):
        self.soft_mb = _env_f('PUBLIC_RSS_SOFT_MB', soft_mb)
        self.hard_mb = _env_f('PUBLIC_RSS_HARD_MB', hard_mb)
        self.interval_s = interval_s
        self._last = 0.0
        self._lock = threading.Lock()
        self.last_rss_mb = 0.0
        self.sheds = 0
        self.recycling = False
        self.hooks: list = []
        self._last_shed = 0.0
        self._shed_backoff = 30.0   # grows while shedding frees nothing
        self._above_soft = False    # last known state (for state-change logging)

    def check(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last < self.interval_s:
            return
        with self._lock:
            if not force and now - self._last < self.interval_s:
                return
            self._last = now
        rss = self.last_rss_mb = rss_mb()
        if rss >= self.hard_mb and not self.recycling and not self._recycle_turn(rss):
            # the sibling worker is recycling right now: two workers draining at once is
            # an outage (2026-12-07 16:34:47 + 16:34:57).  Shed instead and try again later.
            if now - self._last_shed > 10:
                self._last_shed = now
                try:
                    import mem_lru
                    mem_lru.clear_all()
                except Exception:  # noqa: BLE001
                    pass
                gc.collect(); _malloc_trim()
                log.warning('memory watchdog: rss %.0f MB ≥ hard %.0f MB — sibling is recycling, shed and wait (now %.0f MB)',
                            rss, self.hard_mb, rss_mb())
        elif rss >= self.hard_mb and not self.recycling:
            self.recycling = True
            log.error('memory watchdog: rss %.0f MB ≥ hard %.0f MB — recycling worker pid %d',
                      rss, self.hard_mb, os.getpid())
            self._notify('hard', rss)
            try:
                import mem_lru
                mem_lru.clear_all()
            except Exception:  # noqa: BLE001
                pass
            # gunicorn worker: SIGTERM → stop accepting, drain in-flight, exit; arbiter re-spawns
            threading.Timer(0.5, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
        elif rss >= self.soft_mb:
            if now - self._last_shed < self._shed_backoff:
                return
            self._last_shed = now
            try:
                import mem_lru
                dropped = mem_lru.clear_all()
            except Exception:  # noqa: BLE001
                dropped = {}
            dropped = {k: v for k, v in dropped.items() if v}
            if dropped:
                # actual shedding: log it and reset the back-off
                self.sheds += 1
                gc.collect()
                _malloc_trim()       # hand freed arenas back, else RSS never falls
                self._shed_backoff = 30.0
                log.warning('memory watchdog: rss %.0f MB ≥ soft %.0f MB — shed caches %s → rss %.0f MB',
                            rss, self.soft_mb, dropped, rss_mb())
            else:
                # nothing left to shed (all caches already empty): only log the
                # state change, then back off exponentially (30 s → 10 min)
                if not self._above_soft:
                    log.warning('memory watchdog: rss %.0f MB ≥ soft %.0f MB with empty caches — '
                                'nothing to shed; next check in %.0f s',
                                rss, self.soft_mb, self._shed_backoff)
                self._shed_backoff = min(self._shed_backoff * 2, 600.0)
            self._notify('soft', rss, rss_mb())
            self._above_soft = True
        elif self._above_soft:
            self._above_soft = False
            self._shed_backoff = 30.0
            log.info('memory watchdog: rss %.0f MB back below soft %.0f MB', rss, self.soft_mb)

    RECYCLE_STAMP = 'data/.public_recycle'      # mtime = last hard recycle of any worker of this service
    RECYCLE_GAP_S = 45.0

    def _recycle_turn(self, rss: float) -> bool:
        """True = this worker may recycle now.  Workers take turns: none within
        ``RECYCLE_GAP_S`` of a sibling's recycle unless far beyond the limit (×1.35 — the
        cgroup MemoryHigh is the worse evil).  O_EXCL-free: an utime race of a few ms
        between two workers is acceptable, a 10 s apart double drain is what it prevents."""
        if rss >= self.hard_mb * 1.35:
            return True
        try:
            age = time.time() - os.stat(self.RECYCLE_STAMP).st_mtime
        except OSError:
            age = 1e9
        if age < self.RECYCLE_GAP_S:
            return False
        try:
            with open(self.RECYCLE_STAMP, 'w') as fh:
                fh.write(str(os.getpid()))
        except OSError:
            pass
        return True

    def _notify(self, kind: str, rss: float, after: float | None = None) -> None:
        # req_log.on_watchdog: who was in flight when memory tripped
        for fn in list(self.hooks):
            try:
                fn(kind, rss, after)
            except Exception:  # noqa: BLE001
                pass

    def stats(self) -> dict:
        return {'rss_mb': round(self.last_rss_mb or rss_mb()), 'soft_mb': self.soft_mb, 'hard_mb': self.hard_mb,
                'sheds': self.sheds, 'recycling': self.recycling, 'pid': os.getpid()}


WATCHDOG = MemoryWatchdog()

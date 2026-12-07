"""body_cache — small on-disk cache of finished (gzipped) response bodies, shared by the
gunicorn workers of the public tier and surviving a worker recycle / service restart.

Why: a cold ``/trees/bbox`` tile costs ~1 s of GIL-bound CPU; the per-worker memory cache
(``_TREES_BODY``, 24 MB) is emptied by every memory shed / recycle and is not shared with
the sibling worker.  The key is the route's strong ETag (data state + canonical query +
code revision), so an entry can never be served for different data — it is exactly the body
a browser would keep for the same ETag.

Disk-frugal by design:
* budget ``max_mb`` (default 384 MB, env) — trimmed oldest first to 80 %;
* bodies above ``max_body`` are not stored; entries past ``ttl_s`` are deleted on read;
* reads never write (no atime/mtime touch): eviction is oldest-written first;
* the byte count is tracked per worker and re-scanned at most once per 10 min.

Files: ``<dir>/<2 hex>/<key>``, written atomically (tmp + rename).  0600, no request data
beyond the body itself (which is public).
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)


class DiskBodyCache:
    def __init__(self, name: str, max_mb: float = 384, ttl_s: float = 86400.0, max_body: int = 2 * 2 ** 20,
                 env: str | None = None, root: str | None = None):
        if env:
            try:
                max_mb = float(os.environ.get(env, max_mb))
            except ValueError:
                pass
            root = os.environ.get(env.replace('_MB', '') + '_DIR', root)
        self.name = name
        self.dir = Path(root or (Path(__file__).resolve().parent / 'data' / 'body_cache' / name))
        self.max_bytes = int(max_mb * 2 ** 20)
        self.ttl_s = ttl_s
        self.max_body = max_body
        self.ok = self.max_bytes > 0
        self._lock = threading.Lock()
        self.s = {'hits': 0, 'misses': 0, 'writes': 0, 'expired': 0, 'trimmed': 0, 'bytes': -1, 'files': 0,
                  'last_scan': 0.0}

    def _path(self, key: str) -> Path:
        h = hashlib.blake2b(key.encode(), digest_size=12).hexdigest()
        return self.dir / h[:2] / h[2:]

    def get(self, key: str) -> bytes | None:
        if not self.ok:
            return None
        p = self._path(key)
        try:
            st = os.stat(p)
        except OSError:
            self.s['misses'] += 1
            return None
        now = time.time()
        if now - st.st_mtime > self.ttl_s:
            self.s['expired'] += 1; self.s['misses'] += 1
            try:
                os.unlink(p)
            except OSError:
                pass
            return None
        try:
            with open(p, 'rb') as fh:
                body = fh.read()
        except OSError:
            self.s['misses'] += 1
            return None
        self.s['hits'] += 1
        return body

    def put(self, key: str, body: bytes) -> None:
        if not self.ok or not body or len(body) > self.max_body:
            return
        p = self._path(key)
        tmp = p.with_name(p.name + f'.{os.getpid()}.{threading.get_ident()}.tmp')
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'wb') as fh:
                fh.write(body)
            os.replace(tmp, p)
        except OSError as e:
            log.warning('body cache %s disabled: %s', self.name, e)
            self.ok = False
            return
        self.s['writes'] += 1
        if self.s['bytes'] >= 0:
            self.s['bytes'] += len(body) + 2048
            self.s['files'] += 1
        if (self.s['bytes'] < 0 or self.s['bytes'] > self.max_bytes
                or time.monotonic() - self.s['last_scan'] > 600):
            threading.Thread(target=self.trim, name=f'body-cache-{self.name}', daemon=True).start()

    def trim(self, target_frac: float = 0.8) -> int:
        """Scan + delete expired, then least-recently-written past the budget.  Single-flight."""
        if not self._lock.acquire(blocking=False):
            return 0
        removed = 0
        try:
            self.s['last_scan'] = time.monotonic()
            now = time.time()
            files = []; total = 0
            for root, _d, names in os.walk(self.dir):
                for n in names:
                    fp = os.path.join(root, n)
                    try:
                        st = os.stat(fp)
                    except OSError:
                        continue
                    if now - st.st_mtime > self.ttl_s or (n.endswith('.tmp') and now - st.st_mtime > 300):
                        try:
                            os.unlink(fp); removed += 1
                        except OSError:
                            pass
                        continue
                    sz = st.st_blocks * 512
                    files.append((st.st_mtime, sz, fp)); total += sz
            if total > self.max_bytes:
                files.sort()
                for _mt, sz, fp in files:
                    if total <= self.max_bytes * target_frac:
                        break
                    try:
                        os.unlink(fp); total -= sz; removed += 1
                    except OSError:
                        pass
            self.s['bytes'] = total
            self.s['files'] = len(files)
            self.s['trimmed'] += removed
        finally:
            self._lock.release()
        return removed

    def stats(self) -> dict:
        d = dict(self.s)
        d.pop('last_scan', None)
        d.update(max_mb=round(self.max_bytes / 2 ** 20), mb=round(max(0, d.pop('bytes')) / 2 ** 20, 1), ttl_s=self.ttl_s)
        return d

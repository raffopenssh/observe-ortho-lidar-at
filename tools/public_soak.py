#!/usr/bin/env python3
"""Soak test of the public tier — the 2026-12-07 pattern, reproducible.

    python3 tools/public_soak.py --base http://127.0.0.1:8100 --stages 20:6,20:24,20:48,20:6
    python3 tools/public_soak.py --polite          # honour Retry-After (what a good client does)

Mix per virtual client: ~55 % cold /trees/bbox tiles on the 0.025° grid (walking across
Austria, so nearly every tile is cold), ~35 % hillshade z16 tiles, ~10 % /flags; one
/api/v1/health probe per second on the side.  ``--xff`` makes the on-box run count as a
remote client (loopback callers are exempt from the fairness limits and the heavy gate).
Never point it at production with more than the default stages without telling the owner:
it is CPU-bound load on a 2-core box.
"""
import argparse, json, math, random, statistics, threading, time, urllib.request, urllib.error

Q = '&min_height=3&format=columns&fields=lon,lat,h_m,crown_m2,species,vitality,kg_code'


def tile_xy(lon, lat, z=16):
    n = 2 ** z
    return int((lon + 180) / 360 * n), int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--base', default='http://127.0.0.1:8100')
    ap.add_argument('--stages', default='20:6,20:12,20:24,20:48,20:6', help='seconds:concurrency,…')
    ap.add_argument('--deadline', type=float, default=20.0)
    ap.add_argument('--xff', default='198.51.100.7', help="client address to present ('' = on-box caller)")
    ap.add_argument('--polite', action='store_true', help='sleep Retry-After on 429/503 before the next request')
    ap.add_argument('--seed', type=int, default=None)
    a = ap.parse_args()
    rnd = random.Random(a.seed)
    hdr = {'User-Agent': 'srtm-lidar-at/soak', 'Accept-Encoding': 'gzip'}
    if a.xff:
        hdr['X-Forwarded-For'] = a.xff
    lock = threading.Lock()
    res = []            # (stage, kind, status, seconds, bytes, retry_after, xcache)
    health = []
    stop = threading.Event()
    stage = [0, 0]

    def get(path):
        t = time.time()
        try:
            with urllib.request.urlopen(urllib.request.Request(a.base + path, headers=hdr), timeout=a.deadline) as r:
                b = r.read()
                return r.status, time.time() - t, len(b), None, r.headers.get('X-Cache'), b
        except urllib.error.HTTPError as e:
            e.read()
            return e.code, time.time() - t, 0, e.headers.get('Retry-After'), None, b''
        except Exception:  # noqa: BLE001 — timeout / reset
            return 'timeout' if time.time() - t >= a.deadline - 0.5 else 'error', time.time() - t, 0, None, None, b''

    def worker(sid, until):
        lon = round(rnd.uniform(10.5, 16.3) / 0.025) * 0.025
        lat = round(rnd.uniform(46.9, 48.5) / 0.025) * 0.025
        while time.time() < until and not stop.is_set():
            r = rnd.random()
            if r < 0.55:
                lon += 0.025 * rnd.choice((-1, 0, 1)); lat += 0.025 * rnd.choice((-1, 0, 1))
                kind, path = 'trees', f'/api/v1/trees/bbox?bbox={lon:.3f},{lat:.3f},{lon + 0.025:.3f},{lat + 0.025:.3f}{Q}'
            elif r < 0.90:
                x, y = tile_xy(lon + rnd.uniform(0, .025), lat + rnd.uniform(0, .025))
                kind, path = 'relief', f'/tiles/hillshade/16/{x}/{y}.png'
            else:
                kind, path = 'flags', f'/api/v1/flags?bbox={lon:.3f},{lat:.3f},{lon + 0.025:.3f},{lat + 0.025:.3f}&layer=trees&notes=0&limit=500'
            st, dt, nb, ra, xc, _b = get(path)
            with lock:
                res.append((sid, kind, st, dt, nb, ra, xc))
            if a.polite and st in (429, 503):
                try:
                    time.sleep(min(30.0, float(ra or 1)) * rnd.uniform(1.0, 1.5))
                except ValueError:
                    time.sleep(1)

    def prober():
        while not stop.is_set():
            st, dt, _n, _ra, _xc, b = get('/api/v1/health')
            try:
                j = json.loads(b)
            except Exception:  # noqa: BLE001
                j = {}
            health.append((stage[0], st, dt, j.get('pid'), j.get('rss_mb')))
            time.sleep(1)

    threading.Thread(target=prober, daemon=True).start()
    stages = [tuple(int(x) for x in s.split(':')) for s in a.stages.split(',')]
    for sid, (secs, conc) in enumerate(stages, 1):
        stage[0] = sid
        until = time.time() + secs
        th = [threading.Thread(target=worker, args=(sid, until), daemon=True) for _ in range(conc)]
        [t.start() for t in th]; [t.join(secs + a.deadline + 5) for t in th]
        rows = [r for r in res if r[0] == sid]
        codes = {}
        for r in rows:
            codes[r[2]] = codes.get(r[2], 0) + 1
        line = f's{sid} c={conc:<3} {len(rows):5d} req | ' + ' '.join(f'{k}:{v}' for k, v in sorted(codes.items(), key=str))
        for kind in ('trees', 'relief', 'flags'):
            ok = sorted(r[3] for r in rows if r[1] == kind and r[2] in (200, 204))
            if ok:
                line += f' | {kind} ok={len(ok)} p50={statistics.median(ok):.2f} p95={ok[int(.95 * (len(ok) - 1))]:.2f} max={ok[-1]:.1f}'
        rej = sorted(r[3] for r in rows if r[2] in (429, 503))
        if rej:
            line += f' | reject p50={statistics.median(rej) * 1000:.0f}ms max={rej[-1]:.1f}s no-Retry-After={sum(1 for r in rows if r[2] in (429, 503) and not r[5])}'
        hs = [h for h in health if h[0] == sid]
        bad = [h for h in hs if h[1] != 200]
        line += (f' | health {len(hs) - len(bad)}/{len(hs)} ok max={max((h[2] for h in hs), default=0):.2f}s'
                 f' rss≤{max((h[4] or 0 for h in hs), default=0)} pids={len({h[3] for h in hs if h[3]})}')
        print(line, flush=True)
    stop.set()
    hard = sum(1 for r in res if r[2] in ('timeout', 'error') or (isinstance(r[2], int) and r[2] >= 500 and r[2] != 503))
    slow_rej = sum(1 for r in res if r[2] in (429, 503) and r[3] > 9.0)
    hbad = sum(1 for h in health if h[1] != 200)
    hits = sum(1 for r in res if r[6])
    print(f'VERDICT: {len(res)} requests, {hard} hard failures (timeout/5xx≠503), {slow_rej} slow rejections, '
          f'{hbad} failed health probes, {len({h[3] for h in health if h[3]})} worker pids, {hits} cache hits')
    return 1 if (hard or hbad) else 0


if __name__ == '__main__':
    raise SystemExit(main())

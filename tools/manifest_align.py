#!/usr/bin/env python3
"""Align every peer's ``zenodo_manifest.json`` with the primary's.

The peer<->primary manifest merge is "strictly newer ``uploaded_at`` wins"
(``app._manifest_entry_newer``), so two kinds of drift never heal on their
own: a record corrected under an unchanged stamp (checksum fix after a
``zenodo_verify``, ``cf`` / ``stripped`` / ``removed`` status), and a key
the primary tombstoned but a peer still carries.  This tool, run on the
primary, treats the primary as the authority:

* record differing in a material field (``FIELDS``) -> ``POST <peer>/api/v1/manifest/push`` with
  ``authoritative: true`` (peers only honour it; the director ignores it)
* key the primary tombstoned, still on the peer -> manifest ``DELETE``
* key only on the peer, no primary tombstone -> reported, never touched

    python3 tools/manifest_align.py              # dry run, all enabled peers
    python3 tools/manifest_align.py --apply [--peer at11]

One gzipped manifest GET per peer (~7 MB) -- mind the primary's metered link.
"""
from __future__ import annotations
import argparse, json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
AP = ROOT / 'data' / 'austria_processor'
#: what a record *says* about the Zenodo file.  Bookkeeping stamps
#: (``meta_rev``, ``prev_uploaded_at``, ``stripped_at``, ``removed_at``) drift
#: per host by design and are not aligned.
FIELDS = ('checksum', 'size', 'depo_id', 'bucket_url', 'filename',
          'uploaded_at', 'status', 'version')


def diff(loc: dict, peer: dict, tombs: dict):
    """-> (push, drop, unknown): keys to overwrite on the peer, keys to
    delete there (primary tombstone newer than the peer's record), keys only
    the peer knows."""
    push, drop, unknown = [], [], []
    for k, e in loc.items():
        p = peer.get(k)
        if not isinstance(p, dict) or any((e.get(f) or None) != (p.get(f) or None) for f in FIELDS):
            push.append(k)
    for k, p in peer.items():
        if k in loc:
            continue
        ts = (p.get('uploaded_at') or '') if isinstance(p, dict) else ''
        (drop if (tombs.get(k) or '') > ts[:26] else unknown).append(k)
    return push, drop, unknown


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--peer', action='append')
    a = ap.parse_args()
    import os, requests, http_pool, peer_tokens
    os.chdir(ROOT)
    http_pool.install()                   # cluster auth header on every call
    peer_tokens.install_outbound_hook()   # ...rewritten to the peer's own token
    hdr = {'Accept-Encoding': 'gzip'}
    loc = json.loads((AP / 'zenodo_manifest.json').read_text())['entries']
    try:
        tombs = json.loads((AP / 'manifest_tombstones.json').read_text())
    except Exception:
        tombs = {}
    peers = json.loads((AP / 'peers.json').read_text())
    peers = peers.get('peers', peers) if isinstance(peers, dict) else peers
    peers = list(peers.values()) if isinstance(peers, dict) else peers
    rc = 0
    for p in peers:
        pid, url = p.get('id'), p.get('url')
        if not url or p.get('enabled') is False or (a.peer and pid not in a.peer):
            continue
        try:
            r = requests.get(url + '/api/v1/processing/manifest', headers=hdr, timeout=180)
            r.raise_for_status()
            pm = r.json().get('entries') or {}
        except Exception as e:
            print(f'{pid}: unreachable {str(e)[:120]}'); rc = 1; continue
        push, drop, unknown = diff(loc, pm, tombs)
        print(f'{pid}: keys={len(pm)} (primary {len(loc)}) differ={len(push)} '
              f'tombstoned_here={len(drop)} peer_only={len(unknown)} {unknown[:8]}')
        if not a.apply:
            for k in (push + drop)[:40]:
                print('   ', 'push' if k in loc else 'drop', k)
            continue
        ok = bad = 0
        for k in push:
            x = requests.post(url + '/api/v1/manifest/push', headers=hdr, timeout=60,
                              json={'key': k, 'entry': loc[k], 'authoritative': True})
            j = x.json() if x.ok else {}
            if j.get('merged') or j.get('noop') == 'identical':
                ok += 1
            else:
                bad += 1; print('    push', k, x.status_code, x.text[:160])
        for k in drop:
            x = requests.delete(url + '/api/v1/processing/manifest/' + k, headers=hdr, timeout=60)
            if x.ok:
                ok += 1
            else:
                bad += 1; print('    drop', k, x.status_code, x.text[:160])
        print(f'   applied ok={ok} failed={bad}')
        rc = rc or (1 if bad else 0)
    return rc


if __name__ == '__main__':
    sys.exit(main())

"""public_text — the ONE gate for client-written text on the public tier.

Public lists must not carry object-level land detail (unit ids, register
numbers, owners).  Every free-text field a tokenless GET can return —
flag ``note`` / ``observed`` / ``expected`` / ``source``, tree-version notes,
free-form species names, client ids, reporter-key names, operator
resolution text, public share names — goes through :func:`hits` twice:

* **write path**: a hit is refused with 400 (:func:`refusal`), nothing stored;
* **read path** (belt and braces): a stored value that still hits is skipped /
  blanked and left out of every public count (:func:`clean`, SQL function
  ``pt_hit`` via :func:`install`).

Allowed on purpose: "Katastralgemeinde", KG codes, coordinates, H3 ids, tree
ids, ISO dates.  Known false positive: a KG *range* written "63330-63349"
matches the id pattern — write "63330 to 63349" / "63330..63349"; the refusal names that rewrite
(:func:`kg_ranges`).

Test: ``python3 tests/test_public_text.py``.  Store audit: ``python3 public_text.py --scan``.
"""
from __future__ import annotations

import json
import re

_WORDS = (r'cadastre|kataster(?!al)|parcel|parzelle|flurst|grundst(?:ü|ue)ck|grundbuch|gnr|einlage|'
          r'\bez\b|\bgst\b|\bgb\b|eigent(?:ü|ue)mer|ben(?:ü|ue)tzungsart|footprint')
_IDS = r'\b\d{5}-\.?\d+(?:/\d+)?\b'          # KG-number, KG-number/sub, KG-.number
_RE = re.compile(f'(?:{_WORDS})|(?:{_IDS})', re.IGNORECASE)

# cheap screen before the regex (the read path runs over every stored row): no screen token → clean
_SCREEN = ('cadastre', 'kataster', 'parcel', 'parzelle', 'flurst', 'grundst', 'grundbuch', 'gnr', 'einlage', 'ez',
           'gst', 'gb', 'eigent', 'tzungsart', 'footprint')


_ID_SCREEN = re.compile(r'\d{5}-').search


def _maybe(s: str) -> bool:
    sl = s.lower()
    if '-' in sl and _ID_SCREEN(sl):
        return True
    for w in _SCREEN:
        if w in sl:
            return True
    return False


MESSAGE = ('not stored — this list is public. Please resubmit without object identifiers or register detail: '
           'name places by KG code, coordinates or H3 cell (found: {words})')


def _text(v) -> str:
    if v is None or v == '':
        return ''
    if isinstance(v, bytes):
        return v.decode('utf-8', 'replace')
    if isinstance(v, str):
        return v
    try:        # objects are checked in the compact form they are stored in (keys included)
        return json.dumps(v, separators=(',', ':'), ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(v)


def hits(*values) -> list:
    """Matched ban tokens (lower-cased, de-duplicated, in order) over all values; [] = clean."""
    out: list = []
    for v in values:
        s = _text(v)
        if not s or not _maybe(s):
            continue
        for m in _RE.finditer(s):
            w = m.group(0).lower()
            if w not in out:
                out.append(w)
    return out


_KG_RANGE = re.compile(r'(\d{5})-(\d{5})').fullmatch

RANGE_HINT = (' — "{a}-{b}" reads as an object identifier (KG-number). If you mean a range of KG codes, '
              'write "{a} to {b}" or "{a}..{b}"')


def kg_ranges(found) -> list:
    """Hits shaped like two five-digit KG codes joined by a hyphen (``63330-63349``): most likely a
    KG *range*, not an object id.  Still refused (the two cannot be told apart), but the refusal says so."""
    return [m.groups() for m in map(_KG_RANGE, found) if m]


def refusal(found) -> str:
    msg = MESSAGE.format(words=', '.join(found))
    for a, b in kg_ranges(found)[:2]:
        msg += RANGE_HINT.format(a=a, b=b)
    return msg


def clean(v):
    """Read path: the value, or None when it hits."""
    return None if (v not in (None, '') and hits(v)) else v


def pt_hit(*values) -> int:
    """SQL scalar: 1 when any argument hits."""
    for v in values:
        if v is None or v == '' or isinstance(v, (int, float)):
            continue
        s = _text(v)
        if _maybe(s) and _RE.search(s):
            return 1
    return 0


def install(conn) -> None:
    """Register ``pt_hit(a[, b, …])`` on a sqlite3 connection."""
    conn.create_function('pt_hit', -1, pt_hit, deterministic=True)


# --------------------------------------------------------------------------
# store audit (reads the DBs directly, never the API)
# --------------------------------------------------------------------------
def scan(db: str = 'data/public_flags.sqlite') -> dict:
    import datetime as dt
    import sqlite3
    c = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
    c.row_factory = sqlite3.Row
    d = {r['id']: r['val'] for r in c.execute('SELECT id, val FROM dict')}
    day = lambda ts: dt.datetime.fromtimestamp(ts or 0, dt.timezone.utc).strftime('%Y-%m-%d')
    out: dict = {'human': [], 'auto': {}}
    for r in c.execute('SELECT id, ts, source, note, observed, expected, status_note FROM report'):
        src = d.get(r['source']) or ''
        for f in ('note', 'observed', 'expected', 'status_note'):
            h = hits(r[f])
            if not h:
                continue
            if src.startswith('auto-'):
                k = f'report.{f} {src}'
                out['auto'][k] = out['auto'].get(k, 0) + 1
            else:
                out['human'].append({'surface': f'report.{f}', 'id': r['id'], 'source': src, 'date': day(r['ts']), 'found': h})
    for r in c.execute("SELECT rev, ts, source, note, cid FROM tree_ver WHERE (note IS NOT NULL AND note != '') OR cid IS NOT NULL"):
        src = d.get(r['source']) or ''
        for f in ('note', 'cid'):
            h = hits(r[f])
            if not h:
                continue
            if src.startswith('auto-'):
                k = f'tree_ver.{f} {src}'
                out['auto'][k] = out['auto'].get(k, 0) + 1
            else:
                out['human'].append({'surface': f'tree_ver.{f}', 'id': r['rev'], 'source': src, 'date': day(r['ts']), 'found': h})
    for r in c.execute('SELECT id, kind, val FROM dict'):
        h = hits(r['val'])
        if h:
            out['human'].append({'surface': f'dict.{r["kind"]}', 'id': r['id'], 'source': r['val'][:40], 'date': '', 'found': h})
    for r in c.execute('SELECT hex(h) AS h, holder, ts FROM rkey'):
        h = hits(r['holder'])
        if h:
            out['human'].append({'surface': 'rkey.holder', 'id': r['h'][:8], 'source': r['holder'], 'date': day(r['ts']), 'found': h})
    return out


if __name__ == '__main__':
    import sys
    if '--scan' in sys.argv:
        res = scan()
        for x in res['human']:
            print(f"{x['surface']:22} id={x['id']} source={x['source'] or '-'} {x['date']} found={x['found']}")
        print('human hits:', len(res['human']))
        for k, v in sorted(res['auto'].items()):
            print('auto', k, v)
    else:
        print(hits(' '.join(sys.argv[1:])))

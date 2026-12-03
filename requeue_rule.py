"""When is a force-requeue tombstone *satisfied*?  One rule for every reader.

A ``<code>_requeue`` / ``<code>_fresh`` / product tombstone says "run this code again".
It stops meaning that the moment the code's own ``_json`` (the last upload of a run, the
fleet-wide completion marker) is committed with an ``uploaded_at`` newer than the tombstone.

Before 2026-12-03 only the queue prune and the peer-sync tombstone merge knew this.  The
processor's start-up scan and ``app._get_completed_kgs`` treated *any* tombstone key as
"not completed", so in the minutes between a run's last upload and the fleet-wide drop of
its tombstone

* the peer that had just finished stopped advertising the code as completed, and
* any other peer whose cells cover the code (and that still held the tombstone) started it
  again from its normal traversal — no queue push involved (84006-southeast-2, 2026-12-02:
  at300 done 21:24:24, at203 started 21:24:39).

16 of 288 products of the QC reprocess list were generated twice this way.

A ``status=stripped`` record is a legacy re-PUT of old content (its ``uploaded_at`` moved
without a run) and never satisfies anything.
"""
from __future__ import annotations

import re

_CODE = re.compile(r'^(\d+(?:-[a-z][-a-z0-9]*)?)_')
_NOT_A_RUN = ('removed', 'stripped')


def code_of(key: str) -> str | None:
    m = _CODE.match(str(key))
    return m.group(1) if m else None


def _field(entry, name):
    return entry.get(name) if isinstance(entry, dict) else getattr(entry, name, None)


def json_run_ts(entry) -> str:
    """``uploaded_at`` of a live ``_json`` record that a processing run wrote, else ''."""
    if entry is None:
        return ''
    st = str(_field(entry, 'status') or '')
    if st in _NOT_A_RUN or 'error' in st:
        return ''
    try:
        if int(_field(entry, 'size') or 0) <= 0:
            return ''
    except (TypeError, ValueError):
        return ''
    return str(_field(entry, 'uploaded_at') or '')


def satisfied(tomb_ts, json_entry) -> bool:
    ts = json_run_ts(json_entry)
    return bool(ts and tomb_ts and ts[:19] > str(tomb_ts)[:19])


def open_codes(tombstones: dict, json_entry_of) -> set:
    """Codes with at least one tombstone their own ``_json`` does not satisfy.
    *json_entry_of(code)* → manifest record (dict / Entry) or None."""
    newest: dict = {}
    for k, v in (tombstones or {}).items():
        c = code_of(k)
        if c and isinstance(v, str) and v > newest.get(c, ''):
            newest[c] = v
        elif c and not isinstance(v, str):
            newest.setdefault(c, '')
            newest[c] = '9'            # unreadable stamp: keep the code open
    out = set()
    for c, ts in newest.items():
        try:
            if not satisfied(ts, json_entry_of(c)):
                out.add(c)
        except Exception:  # noqa: BLE001
            out.add(c)
    return out

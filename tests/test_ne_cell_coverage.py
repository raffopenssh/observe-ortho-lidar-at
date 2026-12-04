#!/usr/bin/env python3
"""ne_ingest._cells_covered: a parent whose bbox has an uncovered strip is
complete for the cells corpus iff no declared cell lies in the strip."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import numpy as np
import h3
import ne_ingest
import app


def run(cells_ll, rects, pb=(10.0, 47.0, 10.1, 47.1)):
    ids = np.array([h3.str_to_int(h3.latlng_to_cell(la, lo, 12)) for lo, la in cells_ll], "<u8")
    obs = np.zeros((len(ids), 32), np.uint8); obs[:, :8] = ids.view(np.uint8).reshape(-1, 8)
    ent = {f"99999-b{i}_json": {"size": 5, "uploaded_at": "2026-01-01", "status": "cf"} for i in range(len(rects))}
    bbs = {f"99999-b{i}": r for i, r in enumerate(rects)}

    class P:
        def exists(self): return True
        def stat(self):
            class S: st_mtime_ns = id(obs)
            return S
    sv = (ne_ingest.path_for, ne_ingest._read_compact, app._read_bbox_cheap, app._parent_bbox_from_index)
    ne_ingest._CELL_COVER_CACHE.clear()
    try:
        ne_ingest.path_for = lambda c: P()
        ne_ingest._read_compact = lambda p, want_lu=False: {"obs": obs}
        app._read_bbox_cheap = lambda c, jd=None: bbs.get(c)
        app._parent_bbox_from_index = lambda c: pb
        return ne_ingest._cells_covered("99999", ent)
    finally:
        ne_ingest.path_for, ne_ingest._read_compact, app._read_bbox_cheap, app._parent_bbox_from_index = sv


west, east = (10.0, 47.0, 10.04, 47.1), (10.06, 47.0, 10.1, 47.1)   # strip 10.04..10.06 uncovered
assert run([(10.02, 47.05), (10.08, 47.05)], [west, east]) is True
assert run([(10.02, 47.05), (10.05, 47.05)], [west, east]) is False      # a cell in the strip
assert run([(10.02, 47.05), (10.2, 47.05)], [west, east]) is True        # beyond the processing bbox: sweep's business
assert run([(10.2, 47.05)], [west, east]) is False                       # nothing inside → no proof
assert run([(10.02, 47.05)], [west, None]) is False                      # unreadable block bbox
print("ok test_ne_cell_coverage")

#!/usr/bin/env python3
"""Build / check ``kg_split_layout_r1.json`` — the pinned split layout.

    python3 tools/build_split_pin.py            # report only (what a build would write)
    python3 tools/build_split_pin.py --write    # write the pin file (commit it)
    python3 tools/build_split_pin.py --check    # committed block bboxes vs the pin file

Source of truth = the committed products: every parent whose live ``_json``
family is blocks is pinned to those block rectangles (``split``); a parent
with an own live ``_json`` that the splitter would cut today is pinned
``unsplit`` (with the strike count it had, so only later strikes override).
Every pinned family must cover the parent's frozen revision-1 bbox; a hole
(91007 after the 2026-11-23 re-run) is closed by extending one block edge.
See kg_splitter.py → pinned split layout, docs/austria-processor.md.
"""
import collections
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
PIN = ROOT / "kg_split_layout_r1.json"


def _live(e) -> bool:
    s = str((e or {}).get("status") or "")
    return isinstance(e, dict) and "error" not in s and s != "removed" and int(e.get("size") or 0) > 0


def close_hole(pb, rects: dict, cover) -> tuple | None:
    """Smallest single edge extension that makes *rects* cover *pb*:
    ``(code, new_rect)`` or None."""
    xs = sorted({pb[0], pb[2]} | {r[0] for r in rects.values()} | {r[2] for r in rects.values()})
    ys = sorted({pb[1], pb[3]} | {r[1] for r in rects.values()} | {r[3] for r in rects.values()})
    best = None
    for c, r in rects.items():
        for i, vals in ((0, xs), (2, xs), (1, ys), (3, ys)):
            for v in vals:
                if (i in (0, 1) and v >= r[i]) or (i in (2, 3) and v <= r[i]):
                    continue
                nr = list(r); nr[i] = v
                trial = dict(rects); trial[c] = tuple(nr)
                if cover(pb, list(trial.values())):
                    grow = abs(v - r[i]) * ((r[3] - r[1]) if i in (0, 2) else (r[2] - r[0]))
                    if best is None or grow < best[0]:
                        best = (grow, c, tuple(nr))
    return None if best is None else best[1:]


def build() -> tuple[dict, dict]:
    os.environ["SRTM_SPLIT_PIN"] = "/nonexistent"      # computed layouts only
    import app
    import kg_splitter as ks
    from kg_splitter import is_sweep_code
    entries = json.load(open("data/austria_processor/zenodo_manifest.json"))["entries"]
    kgs = {k["kg_code"]: k for k in json.load(open("data/austria_processor/kg_list.json"))}
    fam = collections.defaultdict(list)
    for k, e in entries.items():
        if k.endswith("_json") and _live(e) and not is_sweep_code(k[:-5]):
            fam[k[:-5].split("-", 1)[0]].append(k[:-5])
    split, unsplit, rep = {}, {}, collections.Counter()
    notes = []
    get = ks._get_strike_count
    for p in sorted(fam):
        kg = kgs.get(p)
        if not kg or "min_lon" not in (kg.get("bbox") or {}):
            rep["no_kg"] += 1
            continue
        bb = kg["bbox"]
        pb = (bb["min_lon"], bb["min_lat"], bb["max_lon"], bb["max_lat"])
        blocks = sorted(c for c in fam[p] if c != p)
        if p in fam[p]:
            # own unsplit product is live (blocks next to it = "mixed"): pin unsplit where the rule would cut
            now = len(ks.maybe_split_kg(kg)) > 1
            ks._get_strike_count = lambda c: 0
            rule = len(ks.maybe_split_kg(kg)) > 1
            ks._get_strike_count = get
            if now or rule or blocks:
                unsplit[p] = {"bbox": list(pb), "strikes": int(get(p))}
                rep["unsplit_pinned"] += 1
                if blocks:
                    rep["mixed→unsplit"] += 1
            continue
        rects = {c: app._read_bbox_cheap(c) for c in blocks}
        if any(r is None for r in rects.values()):
            rep["no_bbox"] += 1
            notes.append(f"{p}: block bbox unreadable — NOT pinned")
            continue
        rects = {c: tuple(float(v) for v in r) for c, r in rects.items()}
        if not app._rects_cover_parent(pb, list(rects.values())):
            fix = close_hole(pb, rects, app._rects_cover_parent)
            if fix is None:
                rep["hole_unfixable"] += 1
                notes.append(f"{p}: blocks do not cover the bbox, no single-edge fix — NOT pinned")
                continue
            notes.append(f"{p}: hole closed by extending {fix[0]} {rects[fix[0]]} → {fix[1]}")
            rects[fix[0]] = fix[1]
            rep["hole_closed"] += 1
        split[p] = {"bbox": list(pb), "blocks": {c: list(rects[c]) for c in blocks}}
        rep["split_pinned"] += 1
    doc = {"_doc": "Pinned split layout, revision 1: block code → rectangle (min_lon, min_lat, max_lon, max_lat) "
                   "as committed in the v2.4 product set; 'unsplit' = completed unsplit although the splitter would "
                   "cut (strikes = count at pin time; only later strikes override). kg_splitter.pinned_layout reads "
                   "it; built by tools/build_split_pin.py --write. Applies only while the parent bbox equals 'bbox' "
                   "(kg_bbox_r1.json). Never edit a rectangle of a code that has a committed product.",
           "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "split": split, "unsplit": unsplit}
    return doc, {"counts": dict(rep), "notes": notes}


def check() -> int:
    """Committed block bbox ≠ pinned rectangle → the product predates the pin (re-run it)."""
    import app
    d = json.loads(PIN.read_text())
    entries = json.load(open("data/austria_processor/zenodo_manifest.json"))["entries"]
    bad = 0
    for p, e in d["split"].items():
        for c, r in e["blocks"].items():
            if not _live(entries.get(c + "_json")):
                print(f"{c}: pinned, no live _json"); bad += 1
                continue
            bb = app._read_bbox_cheap(c)
            if bb is None or max(abs(a - b) for a, b in zip(bb, r)) > 1e-7:
                print(f"{c}: committed {bb} ≠ pinned {tuple(r)}"); bad += 1
        if not app._rects_cover_parent(tuple(e["bbox"]), [tuple(r) for r in e["blocks"].values()]):
            print(f"{p}: pinned blocks do not cover the bbox"); bad += 1
    print(f"split_pin check: {len(d['split'])} split parents, {len(d['unsplit'])} unsplit, {bad} mismatch(es)")
    return 1 if bad else 0


if __name__ == "__main__":
    if "--check" in sys.argv:
        sys.exit(check())
    doc, rep = build()
    print(json.dumps(rep, indent=1, ensure_ascii=False))
    if "--write" in sys.argv:
        PIN.write_text(json.dumps(doc, separators=(",", ":")) + "\n")
        print("wrote", PIN, PIN.stat().st_size, "bytes")

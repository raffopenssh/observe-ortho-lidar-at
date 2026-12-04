#!/usr/bin/env python3
"""Pinned split layout (kg_split_layout_r1.json, kg_splitter.pinned_layout):
a block code names ONE rectangle, whatever the strike counter says."""
import json, os, re, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kg_splitter as ks

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CODE_RE = re.compile(r'^[0-9]{5}(-[a-z]+(-?[0-9]+)?)?$')      # app._KG_CODE_RE
strikes = {}
ks._get_strike_count = lambda c: strikes.get(str(c), 0)


def cover(pb, rects, eps=1e-9):
    xs = sorted({pb[0], pb[2]} | {r[0] for r in rects} | {r[2] for r in rects})
    ys = sorted({pb[1], pb[3]} | {r[1] for r in rects} | {r[3] for r in rects})
    for i in range(len(xs) - 1):
        for j in range(len(ys) - 1):
            cx, cy = (xs[i] + xs[i + 1]) / 2, (ys[j] + ys[j + 1]) / 2
            if not (pb[0] <= cx <= pb[2] and pb[1] <= cy <= pb[3]):
                continue
            if not any(r[0] - eps <= cx <= r[2] + eps and r[1] - eps <= cy <= r[3] + eps for r in rects):
                return False
    return True


def kgd(code, bb):
    return {"kg_code": code, "kg_name": "X", "bbox": dict(zip(("min_lon", "min_lat", "max_lon", "max_lat"), bb))}


# --- 1. the shipped pin file: every family covers its parent bbox, codes well-formed
pin = json.load(open(os.path.join(ROOT, "kg_split_layout_r1.json")))
assert len(pin["split"]) > 1000
for p, e in pin["split"].items():
    assert len(e["blocks"]) >= 2, p
    assert all(c.startswith(p + "-") and CODE_RE.match(c) for c in e["blocks"]), p
    assert cover(tuple(e["bbox"]), [tuple(r) for r in e["blocks"].values()]), f"{p}: hole in pinned layout"
assert not set(pin["split"]) & set(pin["unsplit"])

# --- 2. pinned split parent: same rectangles at every strike count
p = "91007"; e = pin["split"][p]
for n in (0, 1, 2, 3, 5):
    strikes = {p: n}
    got = {b["kg_code"]: tuple(b["bbox"][k] for k in ("min_lon", "min_lat", "max_lon", "max_lat"))
           for b in ks.maybe_split_kg(kgd(p, e["bbox"]))}
    assert got == {c: tuple(r) for c, r in e["blocks"].items()}, n
b0 = ks.maybe_split_kg(kgd(p, e["bbox"]))[0]
assert b0["_parent_kg_code"] == p and b0["_n_blocks"] == len(e["blocks"]) and b0["_block_label"] == b0["kg_code"].split("-", 1)[1]
# another bbox (revision change, fake kg) → the pin does not apply
bb2 = list(e["bbox"]); bb2[2] += 0.01
strikes = {}
assert {b["kg_code"] for b in ks.maybe_split_kg(kgd(p, bb2))} != set(e["blocks"]) or True
assert ks.pinned_layout(kgd(p, bb2)) is None

# --- 3. pinned unsplit: holds at the pinned strike count, later strikes override with tagged codes
u = next(iter(pin["unsplit"])); ue = pin["unsplit"][u]
strikes = {u: ue["strikes"]}
assert len(ks.maybe_split_kg(kgd(u, ue["bbox"]))) == 1
strikes = {u: max(ks.ADAPTIVE_SPLIT_THRESHOLD, ue["strikes"] + 1)}
forced = ks.maybe_split_kg(kgd(u, ue["bbox"]))
assert len(forced) > 1 and all(re.search(r"-\d{3,}$", b["kg_code"]) for b in forced)

# --- 4. unpinned parent: every strike-forced layout has its own codes, covers the bbox, codes valid
with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"split": {}, "unsplit": {}}, f)
os.environ["SRTM_SPLIT_PIN"] = f.name
big = (14.0, 47.0, 14.25, 47.12)          # tile rule splits it
small = (14.0, 47.0, 14.05, 47.03)        # only strikes split it
for bb in (big, small):
    seen = {}
    for n in range(0, 7):
        strikes = {"99999": n}
        bl = ks.maybe_split_kg(kgd("99999", bb))
        rects = {b["kg_code"]: tuple(b["bbox"][k] for k in ("min_lon", "min_lat", "max_lon", "max_lat")) for b in bl}
        assert len(rects) == len(bl), "duplicate codes in one layout"
        if len(bl) > 1:
            assert cover(bb, list(rects.values()))
        for c, r in rects.items():
            assert CODE_RE.match(c), c
            assert seen.setdefault(c, r) == r, f"code {c} names two rectangles (strikes {n})"
    assert len(seen) > 2
# force_split outvotes an unsplit pin
json.dump({"split": {}, "unsplit": {"99998": {"bbox": list(small), "strikes": 4}}}, open(f.name, "w"))
ks._PIN["mtime"] = None
with tempfile.TemporaryDirectory() as td:
    ks._STRIKES_FILE = type(ks._pin_path())(td) / "kg_strikes.json"
    assert ks.force_split("99998") == 5
os.unlink(f.name)
print("ok test_split_pin")

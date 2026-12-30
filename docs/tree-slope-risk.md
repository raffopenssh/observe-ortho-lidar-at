# Tree heights on cliffs (`tree_slope.py`)

`h = DSM - DTM` at the apex pixel. Where a crown overhangs a cliff or gully the DTM there is the foot of the rock, so h contains
rock. The tree can be real; only its height is unreliable. So: **classify, never delete, never replace h.**

## Rule (`ts-2`)

| stage | trees | input | class |
|---|---|---|---|
| 1 `cell_slope` | all | `slope_p90` of the res-12 cell (5 m DTM, already in every NEO1 row) | high >= 64, medium >= 58, else low; 255 = not rated |
| 2 `dtm_1m` (where measured) | >= 3 m with slope_p90 >= 46 (`WIDE`, national run); `--measure`: >= 45 m, 52-75 | 1 m BEV DTM at the apex | high: loss > 8 or range4 >= 14 or slope15 >= 65; medium: loss > 5 or slope15 >= 52 |

Stage 2 overrules stage 1. Metrics: `loss` = max DTM closer than 4 m (45 px) minus DTM at the apex, `range4` = max - min there,
`slope15` = plane within 15 m. `h_up` = h - loss (stage 1: median loss at that slope): conservative, not the true height.

Why the cell slope: against 658,105 apices measured at 1 m it separates high with AUC 0.967; the 25 m hillshade heightfield alone
0.930, both together 0.969. It is stored already, so stage 1 needs no download, no store and no job.

## Evidence

**Reported trees** (table value / ours). Stage 1, which is what is served: 10 of 11; tree 6 (expected medium) comes out high. Stage 2: 11 of 11.

| lon, lat | h | h_up | range4 | slope15 | slope_p90 | stage 1 | stage 2 | expected |
|---|---|---|---|---|---|---|---|---|
| 14.62525, 47.54519 | 59.5 | 31.9 / 30.9 | 36.3 / 37.7 | 70 / 70 | 77 | high | high | high |
| 14.68195, 47.59294 | 56.8 | 17.7 / 20.4 | 46.9 / 40.0 | 75 / 74 | 82 | high | high | high |
| 14.70231, 47.58589 | 56.2 | 23.7 / 22.5 | 49.0 / 38.1 | 69 / 69 | 80 | high | high | high |
| 14.67131, 47.59989 | 57.8 | 51.0 / 49.7 | 15.4 / 13.8 | 67 / 69 | 77 | high | high | high |
| 14.66852, 47.59919 | 56.2 | 54.6 / 47.5 | 8.1 / 12.0 | 68 / 68 | 80 | high | high | high |
| 14.54646, 47.58784 | 47.2 | 41.7 / 40.0 | 13.3 / 13.6 | 61 / 60 | 67 | high | medium | medium |
| 14.54823, 47.58749 | 46.0 | 40.8 / 39.6 | 9.5 / 9.3 | 51 / 50 | 58 | medium | medium | medium |
| 14.60286, 47.56964 | 52.0 | 48.9 / 48.6 | 6.9 / 6.2 | 37 / 36 | 39 | low | low | low |
| 14.60348, 47.52394 | 52.0 | 50.0 / 48.9 | 6.4 / 5.5 | 41 / 41 | 43 | low | low | low |
| 14.57727, 47.53882 | 45.8 | 42.0 / 41.3 | 10.0 / 9.0 | 51 / 51 | 57 | low | low | low |
| 14.61469, 47.70350 | 52.2 | 51.7 / 51.2 | 2.3 / 2.2 | 18 / 18 | 20 | low | low | low |

The table came from the 2010 provincial 1 m grid, ours from BEV 20240915. slope15 agrees within 2 deg. At cliff edges one pixel is
several metres: h_up is off by more than 1.5 m for trees 2 (2.7), 5 (7.1) and 6 (1.7), range4 for trees 2, 3, 4 and 5 (1.6-10.9).
No threshold was tuned to these trees.

**Gesaeuse** (14.52,47.50,14.78,47.72; `/trees/summary`, 4,209,945 trees):

| | before | served (stage 1) | with stage 2 (not run) |
|---|---|---|---|
| >= 45 m | 3,047 | 2,655 | 2,647 |
| >= 50 m | 254 | 144 | 140 |
| >= 55 m | 46 | 18 | 17 |
| tallest | 59.5 (cliff, Johnsbach) | 59.0 (2 deg slope, Landl) | 59.0 |

Served shares, all apices: low 90.2 %, medium 3.4 %, high 6.4 %. Those >= 45 m: 85.5 / 1.7 / 12.9 %.
Cost: stage 1 0.06 s for 4.2 M apices, no download; `--sync` 1.8 s per KG, 200 MB RAM. Stage 2 for the 24 KGs: 637 trees, about 145 MB.

**Stage 1 against the 1 m rule**, 5,923 trees >= 45 m in 24 KGs: high recall 0.90, precision 0.89; at >= 50 m 0.93 / 0.94 (13 high ones
missed). Lower trees fit less well (all heights, 5 KGs, threshold 66: recall 0.76, precision 0.65). In only 11 of 5,102 cells do such
trees differ in class, so one class per cell is enough for the bins.

**All heights, all slopes measured** (KG 67404, 754,420 trees; stage 1 against the 1 m rule): the class differs for 9.2 %. 24,794 are high
only by cell slope, 12,423 only at 1 m. Recall 0.84-0.89 and precision 0.60-0.80 below 45 m. Cells from 46 deg hold 32 % of the trees
and 99.8 % of the 1 m-high ones, hence `WIDE`. Agreement with the 1 m rule, not with trees measured on the ground.

**Better stem foot (tested, not adopted)**: a percentile of the DTM in the uphill half disc (radius 3-8 m). It reaches 11 of 11 only with
thresholds fitted to these trees, and its height moves with the radius (tree 2: 5 to 48 m). No gain over the rule.

## Where it acts

| product | effect |
|---|---|
| `/trees/bbox` | `h_risk`, `h_up`, `h_risk_source`, `als_year`; every tree listed; `include_high_risk=0` leaves high out |
| `/trees/stats`, `stands`, `summary`, `hexes`, `/stats/unit`, `/landscape` | high left out of tallest, bands, `at_least`; tree totals keep them; number left out reported; `include_high_risk=1` |
| `/cells/national` | `tree_hh` raw, new `tree_hh_high`, `canopy_h_top_ok` |
| bins, blocks, sample, containers, NEO1 | **unchanged bytes**; consumer derives the class from `slope_p90` + `/trees/slope-risk` |
| `/cells` JSON | `trees.h_risk` (stage 1) |
| flags | one `auto-slope` / `wrong_height` report per cell with a high tree >= 45 m; it never hides a tree; status `rejected` = class low |
| QC ledger | fault class `height_slope` |

`public_flags.TREE_QC_SOURCES` keeps `auto-slope` out of the hiding rules: `wrong_height` from a person does hide a tree.

## Run

Stage 1 needs nothing but local data. Stage 2 is run for all of Austria on a peer without the corpus: `tree_slope_build.py` pulls the
apices from the public per-KG containers (about 10 GB of egress on the primary, once) and measures them on the BEV rasters.

    TREE_SLOPE_DB=data/tree_slope_peer.sqlite python3 tree_slope_build.py --workers 3     # on the peer, resumable
    python3 tree_slope.py --install tree_slope_peer.sqlite                                # on the primary, resumable

Only trees >= 45 m are listed one by one in `/trees/slope-risk`; `/trees/bbox` has the final class of every tree.

    python3 tree_slope.py --topup                   # hourly in ne-linear.service: moved / new trees, at most 40 MB from BEV
    python3 tree_slope.py --sync                    # stage 1 records + flags, local data
    python3 tree_slope.py --plan                    # what stage 2 would read
    python3 tree_slope.py --measure --max-mb 150    # stage 2, tall trees only, resumable, reads BEV: on a peer (add --no-flags), then
    python3 tree_slope.py --install peer.sqlite     # take the peer's store over on the primary
    python3 tree_slope.py --tree 14.70231,47.58589  # everything known about one tree
    python3 tree_slope.py --status

Bump `RULE_ID` with any threshold change: ETags and the national generation follow. A missing or broken store means stage 1 for all.

### Hourly top-up

A KG is due when its file, position frame or the rule changed, or when a steep tree >= 3 m has no measurement. Measurements are keyed by
the position on the ground, so only the blocks under moved or new trees are read; the ground did not move. Until its turn a tree carries
the cell-slope class (`h_risk_source: cell_slope`), so the state of every tree is visible. The national run cannot see trees that QA hides;
the top-up measures those too, once. `--status` shows what is open.

## Limits

* The thresholds are a heuristic; no tree was measured on the ground. "Correct" above means "same class as the 1 m rule".
* high means the height cannot be trusted. Real tall trees on cliffs are rated high too.
* On ordinary slopes h_up reads too low.
* A better stem-foot estimate was not adopted, see Evidence.
* Data age is separate: `als_year` tells the flight year.

## Finding the apex pixel again (every tree is placed)

The store needs the 1 m pixel an apex was measured on. Positions are served in whole metres, and the product was
stitched from processing tiles whose grids lie 1-2 px apart. Where two tiles overlap (100 m), apices of both frames
alternate and heights are feather-blended from both tiles, so the exact height can exist on no pixel. Shown in KG 22031:
a blend of the two frames reproduces 97-100 % of the heights in the core of the overlap, chance is 10-15 %.

The first matcher (national run until 30 Dec 2026) expected one frame per neighbourhood and an unblended height. It gave up
on 384 of 2.36 M measured trees (0.02 %, 80 % of them in KGs 22022, 18113, 22031), which stayed on stage 1. `locate` now
takes the frame of the nearest sure apex there and `_settle` picks the crown top within 4 px: `how` 1 = height
reproduced, 3 = placed. Nothing over valid terrain stays unrated. Codes 0 / 2 are from the first matcher;
`tree_slope_build.py` measures KGs with any 0 or at least three 2 again after the national run. Test: `test_tile_overlap_every_tree_is_placed`.

## Result of the national run (30 Dec 2026)

7,850 of 7,850 KGs, 43,518,920 trees measured on the 1 m terrain model (every tree >= 3 m in cells with slope_p90 >= 46 deg),
none open. 7,520,477 trees are rated high. That total counts the trees per KG file (557.3 M, border trees twice), the public
national figure counts them once (8,729,513 of 548.7 M before the run), so the two must not be subtracted.

Same trees on both sides, 150 random KGs, 10,374,529 trees (95 % intervals from resampling the KGs):

| | |
|---|---|
| high before -> after | 106,953 -> 90,511 (-15 %, interval -11 to -22 %) |
| high before, no longer high | 35,850 (34 % of those before, 26-43 %) |
| newly high | 19,408 (21 % of those after, 16-29 %) |
| any change of class | 1.3 % of all trees |

No tree was checked on the ground: the run makes the class consistent with the 1 m terrain at the tree, it does not prove a height.

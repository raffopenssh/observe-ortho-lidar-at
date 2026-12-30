# Height mosaic (Höhenmosaik), `height_mosaic.py`

Height mosaic shows whether tall and short trees stand side by side or neighbours are equally tall. It describes the
structure of a forest, not its age. Never label it age, naturalness or old growth. Two measurements, no classes, no score:
classes, colours and "usual at that altitude" belong to the client.

## Definition
* Trees: the default `/trees/bbox` set, h >= 3 m, `h_risk` high left out but counted. Cell: H3 res 11, window `grid_disk(3)`.
* `mosaic` = (sum_sv / pairs) / max(variance, 0.5), sv = dh^2 / 2 over pairs < 8 m apart, half of a pair to each tree's cell.
* `stand_h` = P95 of 0.5 m bins (bin centre) - median height error at the mean `slope_p90` (5:0.5 15:1 25:1.5 35:2.2 45:3 55:4.5 m).
* Null (never 0) unless n >= 100, pairs >= 40, n_risk share < 0.30, mean slope < 55, stand_h >= 6 m, >= 60 % of the
  window wooded (crown >= 10 %), mean crown >= 30 %.
* Readings chosen here: the wooded share is over the 259 nominal res-12 cells of the window (cells beyond the national
  border count as not wooded); mean crown and slope are over cells that have a value. Positions are whole metres and
  "< 8 m" is exact on them: a pair at exactly 8 m does not count.

## Build
* Runs inside the national pass (`cells_national.compute_unit`, `Acc.mosaic`) on the same decoded chunks and `gen`. No second
  tree inventory. Integers throughout (quarter metres, squared differences), so any split into units gives identical bits.
* `data/ne/national/mosaic_parts/`: per unit and res-11 cell the additive sums and sorted heights, plus the rim trees whose
  partner may sit in another unit. Rim pairs are added once at the merge. Another window size needs no tree pass.
* `data/ne/mosaic/`: res-6 blocks (presence mask, `mosaic` u8 x100, `stand_h` u8 x4, `als_year` u8), `hex8|9|10.nex.gz`,
  `meta.json`. Blocks whose units (own + 6 neighbours) did not change are copied.
* A failure here logs a warning and leaves the national table alone.

## Operate
OFF by default: the daily `cells-national` timer would otherwise start the first national run by itself.

    python3 height_mosaic.py --pilot 47202,62231 --out /tmp/hm   # reads products, writes only to --out
    python3 height_mosaic.py --enable        # the next cells-national run builds it; also --disable, --status
    python3 tests/test_height_mosaic.py      # no corpus needed

Enabling does not rebuild the national parts, but the first run must read every chunk once.
Measured, first national run 2026-12-29 (2 cores, `batch.slice`, gen 6625f1fa; 10 288 units, 6 263 835 chunks, 548.7 M trees):
* Time: 1 h 10 min wall, 1 h 58 min CPU. Chunk pass 62 min; the whole build without the mosaic took
  66 min the day before, so the cost inside the pass is within run-to-run noise. Windows and
  store 392 s for 2 576 res-6 blocks (0.15 s per block).
* Disk: parts 608 MB (1.11 bytes per tree), store 59.1 MB for 15 602 057 res-11 rows (3.8 bytes per row, hex8|9|10 included).
* Memory: process RSS up to 1.2 GB (largest units, first 10 min), 0.7 to 1.0 GB at merge and windows. The cgroup sat at
  `MemoryHigh` (2000M) for much of the chunk pass, page cache included; `MemoryMax` (2500M) was not reached, no OOM.
* The national table came out identical (all 37 columns of r8 and r9, byte for byte). A second run is skipped in < 1 s.
* 207 rows serve `mosaic` 0.00: measured values below 0.005, not missing ones. Cells without a value have no row.

## Check 1: reference numbers
All 8 reference cells agree: mosaic within 0.013, stand_h within 0.04 m, n within 1 %. Pair counts are 1 to 5 % lower
because the reference trees went through rounded lon/lat, which lets about half of the pairs at exactly 8 m in.

## Check 2, national (2026-12-29, gen 6625f1fa): forest or survey
Replaces the pilot verdict below ("no general step" was too kind: 24 places could not see this). Res-10 table, share >= 0.25,
942 sections (5 km square x pair of flight years), same matching as the pilot. Control: the flight map shifted by 9 or 17 km in 10
directions, measured only inside forest of one real flight (9 135 sections). Log2 steps, symmetric over both sides:

| | real flight borders | shifted borders |
|---|---|---|
| mean, newer minus older | 0.00 | 0.00 |
| median abs / rms | 0.21 / 0.39 | 0.18 / 0.29 |
| sections with a factor 2 or more | 22 (2.3 %) | 0.46 % (4.3 expected) |
| whole borders of 4 to 7 sections, rms of the mean step | 0.32 (n 60) | 0.13 |
| whole borders of 3 or more sections with a mean step of 0.4 or more | 12 | 1.9 expected |

* Extra spread at a flight border: sqrt(0.39^2 - 0.29^2) = 0.26 log2, about 20 %, up or down. For scale: the spread of the whole
  layer around its usual value for altitude and stand height is about 0.8 log2 (sd).
* The year does not predict the direction: offsets per year have no cross-validated skill (R2 -0.01). Don't correct by year.
* Tree density: along shifted borders strong steps go with FEWER trees on the mosaic-rich side (r = -0.46, forest); at real borders
  this link is gone (r = 0.05). In the two Wienerwald borders both rise together: a sign of tree detection. Cause not established.
* The 12 whole borders and the 22 sections: `docs/height-mosaic-borders.json`. Six of the 12, with the largest steps, lie between 15.6 and 16.4 E,
  47.7 and 48.3 N. About 2 of the 12 and 4 of the 22 are expected by chance.
* Municipality (product) borders: only the pilot (119 lines); the national tables carry no municipality per cell.
* Rohrach: 1.5 log2 above the usual value for its altitude and stand height (98th percentile of cells). Within the same 2023 flight
  Bregenzerwald reads +1.05, Kleinwalsertal +0.40, Montafon +0.25, so the flight year alone does not explain it. The one testable border of
  that block (10.21E 47.26N) reads -0.12 for 2023. Mostly forest, not proven.

## QC notes for the next full Austria processing (no rerun for these alone)
* **Trees dropped at municipality borders.** `/trees/bbox` lists trees whose `kg_code` is not the municipality that owns their res-12 cell
  (0.02 to 0.3 % of the trees in 5 test areas); the merged cell tables leave them out, so `tree_n`, `/trees/hexes` and this layer miss
  them. They are mostly separate trees (median 4 to 6 m from the next one). Effect here: up to 0.05 in mosaic and one or two 0.5 m
  bins in stand_h near such borders. **Fixed in the national pass since `added: ba1`** (docs/tree-cell-assignment.md), no rerun needed. Shown by recomputing 5 areas: without these trees 4 of 5 agree with the served bytes to rounding
  (one cell excepted); the fifth had input tiles missing. Cause: a cell is read from one product file by design.
* **Ground roughness**, see the last section.

## Check 2, pilot: forest or survey
Pilot: 24 places, 12 pairs of flight years, 3 x 3 tiles of 0.025 deg each. Cells up to 500 m on either side, matched by
altitude +-100 m and stand_h +-2 m (partners within 1500 m). One log2 step per line:

| line | n | signed mean (95 % CI) | median abs | rms |
|---|---|---|---|---|
| flight-year border | 24 | -0.01 (-0.18..0.15) | 0.10 | 0.43 |
| municipality (product) border | 119 | -0.02 (-0.09..0.05) | 0.25 | 0.39 |
| random line | 349 | not above 0.07 | 0.19 | 0.33 |
| flight border, nearest 175 m left out (windows barely overlap) | 23 | -0.02 (-0.23..0.20) | 0.30 | 0.54 |
| random line, same gap | 292 | - | 0.29 | 0.46 |

* No general step, and no trend with the years between flights (r = -0.07). 24 borders cannot exclude a mean step of up to
  about 0.2 log2 (15 %).
* **Exception: both 2011 / 2015 borders near Vienna** (16.12E 48.00N and 16.28E 48.25N). Steps of +1.06 and -1.50 log2 (new minus
  old), sharp at the flight line within the window width, trees per ha ~125 on one side and ~190 to 225 on the other.
  Probably the survey; the cause is not established, and a change of ownership or forest type at the same line is not
  excluded. The dense, high side is 2015 at one and 2011 at the other: `als_year` marks the border but does not say which
  side reads high, so a correction per year would be wrong.
* Degrading the tree set: 25 % random loss changes nothing (median <= 0.02 log2); losing the lower tree of pairs < 6 m
  RAISES the value by 0.4 to 0.8 log2; 0.5 m of height noise adds up to 0.26 in very even stands.
* Places flown twice: not testable, only one tree set was ever processed.
* Rohrach: all flown 2023, no flight border within 15 km. Median mosaic 0.21 against 0.03 to 0.09 at 15 other places of the
  same altitude and stand height, at least 1.2 log2 higher; losing close neighbours moved the tested stands by 0.4 to 0.8.
  2023 does not read high in general, and at the 2019 / 2023 border at 10.20E 47.25N the 2023 side is the lower one.
  So mostly forest, as far as this can show; a survey share stays possible (79 trees per ha, fewer than at the 15 others).

## `roughness` in the cells is canopy, not ground
Source: `object_segmentation.py`, `dsm_roughness` = segment mean of `_local_std(dsm, 3)`, copied to cells by `ne_h3`. The field
is relabelled, values are unchanged; `tri` uses the terrain model. It is not used in this layer.
**Next full Austria processing:** `dtm_rough = _local_std(dtm, 3)` already exists there; write it per cell as a ground roughness.

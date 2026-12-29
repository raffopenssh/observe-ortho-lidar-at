# Public cells API (`cells_api.py`, public tier `:8100`)

The cells API serves **what we measured** per H3 res-12 cell (≈ 300 m²):
land-cover mix, structure cover and heights, trees, NDVI / phenology,
terrain, multi-epoch change and a consistency verdict. It is the public,
cell-keyed way to ask "what is here" — nothing in it is keyed by any
property or ownership unit. Design of the cell records: `docs/ne-v24-design.md`.

## 0. Hard rules

1. **Vocabulary.** Public code, docs, JSON keys, error strings and headers
   never use property-register terms (`cells_api.FORBIDDEN_WORDS`, enforced
   by `tests/test_cells_vocab.py` over the source, `public_docs.CELLS_TXT`,
   `/cells/dict`, one cell record and one public h3b header). Our
   vocabulary: *cell, cover, structures, trees, terrain, change, phenology,
   consistency*. Run the test before every edit.
2. **Request path reads only `data/ne/*.h3b` + `data/ne/cells.sqlite`**
   (+ the `kg` table of `search_index.db` for code → bbox). No Zenodo, BEV,
   GPKG or JSON blobs. Not on disk → 404 `ready:false`.
3. **The reference land-use slice never leaves the host.** An h3b chunk
   holds `shuffle(NEC1)|shuffle(NEO1)|shuffle(NET1)|shuffle(NEB1)`; every
   emitted format is rebuilt from the observed slices NEO1/NET1/NEB1 only
   (`format=h3b` re-deflates without NEC1).
4. **Standalone module.** `cells_api.py` = pure functions + one Flask
   `Blueprint` (`cells_bp`), importing only `ne_h3`, `h3`, `numpy`,
   `sqlite3`, `pyproj`. Mounted by `public_api.py`; never imports `app`,
   `peer_director` or `search_index`.

## 1. Data on disk

**Epoch pin.** Every `X-Cells-Epoch` / `epoch` / `ne_epoch` value the public
tier emits is `cells_api.NE_EPOCH` (`2026-10`), one value corpus-wide. The
`YYYY-MM` in a product's own header (`neo1.epoch`, stamped by `ne_h3.build`)
is only the **build month** — products built in 2026-10 and 2026-11 are the
same epoch (same algorithm, vocabulary, sources) and are exposed as
`ne_built` / `built` instead. Downstream consumers hash the epoch header
into their cache state, so it must only move when the observed product
semantics change (bump the constant together with `ne_h3.ALGO_OBS`), never
per build.


* `data/ne/<parent>.h3b` — written by the processor (unsplit KGs) or by
  `ne_ingest` (split parents merged from their blocks, header
  `merged_from`, `partial_cells` until complete). Header `chunks[]` = one
  entry per res-10 cell: `r10, off, len, raw_len, cells, trees, bld, first`.
  Readers: `ne_h3.read_h3b_header`, `read_h3b_chunk`.
* `data/ne/cells.sqlite` (WAL) — chunk index owned by `ne_ingest`
  (`cells_api.index_file()` after every write / merge;
  `python3 cells_api.py --rebuild` rescans all headers):

  ```sql
  CREATE TABLE chunk (r10 INTEGER NOT NULL, kg TEXT NOT NULL, off INTEGER, len INTEGER,
                      raw_len INTEGER, cells INTEGER, trees INTEGER, bld INTEGER,
                      PRIMARY KEY (r10, kg)) WITHOUT ROWID;
  CREATE TABLE file  (kg TEXT PRIMARY KEY, body_offset INTEGER, cells_n INTEGER, epoch TEXT,
                      product_version TEXT, neo1_digest TEXT, partial INTEGER, mtime REAL,
                      w REAL, s REAL, e REAL, n REAL);
  CREATE TABLE meta  (k TEXT PRIMARY KEY, v TEXT);
  -- plus summary(kg, mtime, js) and als_kg(…) caches
  ```
  ≈ 45 B/row × 5.6 M res-10 chunks ≈ 250 MB for all of Austria (vs ~10 GB
  corpus).
* Resolution in the request path: `bbox → h3.polygon_to_cells(res 10)`
  (+ `grid_ring` 1) → `SELECT … FROM chunk WHERE r10 IN (…)` → group by
  `kg` → one `open()` per file, `seek` + `read(len)` per chunk,
  `zlib.decompress`, `ne_h3._unshuffle` → numpy structured decode of
  `ne_h3.OBS_REC` (no per-row Python) → filter res-12 ids (`np.isin`).
* **Dedupe across KGs**: a border res-12 cell appears in every KG it
  touches. Priority: observed copy → larger chunk → lowest kg; `meta.kgs[]`
  records provenance.
* Caches (process-local, byte-bounded `mem_lru.ByteLRU`): inflated chunk
  LRU (`CELLS_CHUNK_MB`, default 64) and header LRU (`CELLS_HEADER_MB`,
  default 24). No corpus-wide structures in RAM; sqlite connection per
  thread.

## 2. Endpoints (GET unless noted)

```
/api/v1/cells?bbox=w,s,e,n            res-12 cells in a box (span ≤ 0.05°, ≤ 16 384 cells → 413)
/api/v1/cells?lon=&lat=[&k=0..3]      cell under a point + k rings
/api/v1/cells?ids=h3,h3,…             ≤ 512 ids (coarser ids expand to their res-12 children)
POST /api/v1/cells {"ids":[…]}        ≤ 16 384 ids
/api/v1/cells/<h3>                    one cell, all layers, always JSON (`?flags=1` adds public flags)
/api/v1/cells/chunk/<h3>              res 9 or 10 chunk(s) for bulk clients; format=h3b|bin|json
/api/v1/cells/dict                    field layout, units, code tables, group labels, limits, epoch
/api/v1/cells/national?res=9|8        Austria-wide aggregate (§7)
/api/v1/kg/<code>/cells               whole-KG container: format=h3b (default) | json summary
/api/v1/kgs/summary?codes=|gemeinde=|district=|state=   merged summary over a KG set (§6)
/api/v1/landscape?…&include=cells     per-bbox roll-up block
/api/v1/status                        cells{kgs_ready, cells_total, index_rebuilt_at, epoch, generation}
```

Common params: `layers=obs,trees,structures` (default `obs`; `/cells/<h3>`
always all), `res=12|11|10` (server-side roll-up), `fields=a,b,c`,
`format=json|columns|bin|h3b|csv|geojson`, `centres=1`, `pretty=1`.
Limits: `geojson` ≤ 4 096 cells, `trees`/`structures` only at res 12,
`h3b` only on `/chunk` and `/kg/<code>/cells`.

Not-ready answers: `404 {"ready": false, "status": "not_processed" |
"pending" | "partial", "retry_after_s": 3600, "kgs_missing": […]}` with
`Retry-After`. A partly covered bbox answers 200 with `meta.partial:true`
(= cells requested but not on disk) + `meta.kgs_missing` /
`kgs_pending` / `kgs_not_processed`.

Headers: `ETag` (sha256 of the touched files' digests + canonical query,
`If-None-Match` → 304), `Cache-Control: public, max-age=86400`,
`X-Cells-Source: disk`, `X-Cells-Partial: 1`, `X-Data-Attribution` +
`Link rel=license`, CORS `*`, gzip ≥ 1 KiB (not for `h3b`). Please stay
≤ 5 r/s sustained, burst 20.

## 3. Record → public JSON (one cell, res 12)

```json
{"cell": "8c1f2a8b6c4ddff", "res": 12, "kg": "63330",
 "cover": {"geb": 0.02, "bau": 0, "acker": 0, "gruen": 0.31, "wald": 0.61, "wasser": 0,
           "verkehr": 0.04, "alpen": 0, "sonst": 0.02},
 "structures_cover": 0.02, "structures_n": 1,
 "height": {"mean": 9.5, "p90": 21.0, "max": 27.5},
 "trees": {"n": 14, "h_max": 27.5, "canopy": 0.58},
 "ndvi": {"mean": 0.71, "amp": 0.22}, "phenology": "forest",
 "change": {"dh_m": -0.25, "dtm_m": 0.0, "forest_loss_year": null,
            "als_year_newest": 2024, "als_year_oldest": 2022},
 "terrain": {"elev_m": 612, "slope": 14, "slope_p90": 23, "aspect": "SE",
             "roughness": 1.3, "tri": 0.8, "tpi": -0.5},
 "consistency": "consistent"}
```

* `roughness` = local std of the SURFACE model (canopy under trees), not ground; `tri` is ground. See `docs/height-mosaic.md`.
* Decoded exactly from `ne_h3.OBS_FIELDS` with `OBS_UNITS` (255 / −128 /
  65535 → `null`). `cover` = `obs_lu[9]`/255 in `ne_h3.GROUPS` order
  (geb = buildings, bau = construction & parking, acker = cropland, gruen =
  grass/garden/orchard/vineyard/shrub/hedge, wald = trees, wasser = water,
  verkehr = roads & paths, alpen = rock/bare/glacier, sonst = other).
* `consistency` = `ne_h3.VERDICTS` mapped through `CONSISTENCY_PUBLIC`:
  `consistent, forest_loss, forest_gain, sealed_new, structure_new,
  green_new, unknown` — our observation versus the reference land-use
  layer that was available when the product was built; `unknown` when no
  reference layer was available (the default in a fresh single-VM setup).
* `trees[]` (res 12 only): `{dx, dy, lon, lat, h_m, crown_m2, species,
  vitality, ndsm_only}` from the 4 B NET1 word (`dx:5 dy:5 h:8 (0.25 m)
  crown:6 (log2·5) species:4 vitality:3 flag:1`; `ne_h3.SPECIES_CODES` /
  `VITALITY_CODES`). `n` saturates at 255; `meta.trees_truncated_cells`.
* `structures[]`: `{dx, dy, lon, lat, type, h_max_m, h_robust_m, area_m2,
  conf, dh_m}` from the 8 B NEB1 word (`ne_h3.BLD_TYPES`) — our segmented
  man-made objects with LiDAR heights (centroid + height, no outlines).
* `format=columns`: `{"cells":[…], "kg":[…], "cover":[[9 × u8]…],
  "h_mean":[…], …}` raw quantised integers + a `units` block — ~40 B/cell
  before gzip, the format for map clients.
* `format=bin`: `cells_n × 41 B` raw NEO1 rows, little-endian, sorted by
  cell id; `X-Cells-Record: neo1/41`, `X-Cells-Layout: neo1=N,net1=T,neb1=B`.
* `format=h3b` (chunk / whole-KG only): `H3B1`-style container **without
  the NEC1 slice**. Whole-KG answers are built once per `(kg, neo1_digest)`
  into `data/ne/pub/<kg>-<digest>.h3b` (≤ 1 MB, ~200 ms) and then served
  with Range support — the public download of the product.
* `res=11|10` roll-up (obs only): count-weighted means for `cover`,
  `structures_cover`, `ndvi.*`, `terrain.*` (aspect → mode); `height.max` /
  `trees.h_max` max; `trees.n` / `structures_n` sum; `phenology` /
  `consistency` → mode + `consistency_hist[7]`; `als_year_newest` max,
  `als_year_oldest` min; returns `n_children`. One `np.add.reduceat` pass.

### ALS acquisition year (`als_years.py`)

The frozen row's `flight_years` bitmask is 0 wherever the last flight was
≤ 2019, which conflates "old flight" with "no data". The BEV flight-block
overlay (`data/als_acquisition/flight_blocks_<mosaic>.geojson`, `Flugjahr`
per block; series `5ce253fc-b7c5-4362-97af-6556c18a45d9` on data.gv.at) is
therefore evaluated **at read time, at the cell centre**. v2.4 observed
values come from the `20240915` mosaic → `als_year_newest`; `dh_m` /
`dtm_m` are newest − oldest (`20220915`) → `als_year_oldest`. Equal years
⇒ not re-flown: both mosaics hold the same scan and `dh_m` is exactly 0
(`reflown_share` per KG). Flugjahr-range rule (`als-years-3`, `ar3`): a
20240915 range block (`2010-11`) over a 20220915 single year inside the range
is the same scan → `als_year_newest = als_year_oldest`
(`als_years.cell_years_3035`; only the bins in `range_fix_bins` get a new
generation). Write-up: `/api/v1/docs/method`. Heal state + measured figures for
clients: `GET /api/v1/cells/als` (≈ 2 KB, ETag, max-age 300).

| surface | field |
|---|---|
| `/cells` json / csv | `change.als_year_newest`, `change.als_year_oldest` (roll-up max / min) |
| `/cells?format=columns` | `als_year_newest`, `als_year_oldest` u16, **65535 = null** |
| `bin`, `/chunk`, `h3b` | frozen rows, unchanged |
| `/cells/dict` | `derived_fields`, `als{…}` |
| `/kg/<code>`, `/kg/<code>/cells?format=json` | `als{years, newest, oldest, dominant, dominant_share, coverage, reflown_share, …}` |
| `/status` | `als{kgs_with_als_year, year_hist, …, backfill}` |

Per-cell years are computed once per inflated chunk (`Chunk.als()`) from
the cached centres (two in-memory STRtrees, ~450 polygons); the per-KG
block lives in `cells.sqlite.als_kg`. CLI: `python3 als_years.py
--status|--backfill|--kg <code>`; test `tests/test_als_years.py`.

## 4. Performance (measured, 2 workers × 24 threads)

| request | p50 |
|---|---|
| point k=0 obs json | 2–3 ms |
| 0.01° × 0.01° box json (≈ 2 700 cells) | 24 ms |
| 7.2 k cells `columns` | 31 ms, 170 KB wire |
| 7.2 k cells + trees + structures json | 193 ms, 0.8 MB wire |
| res=11 roll-up json | 30 ms |
| `/cells/<h3>` all layers | 2 ms |
| whole-KG h3b after first build | 1 ms |

Per-cell cost ≈ 8 µs json / 3 µs columns / 2 µs bin. Per-cell JSON builds
pause the cyclic GC (`_NoGC`, ≥ 1 000 cells); `orjson` is used when
importable. Benchmark: `python3 tools/bench_cells_api.py` against
`localhost:8100`.

## 5. Publication invariant: `product_version == "v2.4"` ⇒ cells served

The KG list flips to v2.4 when `_json_v2` is committed, but the cells
file reaches `data/ne/` only through ingest (split parents stay `partial`
until every block is merged). To keep the two surfaces consistent:

* `cells_api.ne_state(code, pv)` → `ne_ready`, `ne_status`
  (`served | partial | pending | not_processed`), `ne_cells_published_at`,
  `retry_after_s`.
* `landscape_query.kg_public` emits `product_version` **`v2.4-pending`**
  instead of `v2.4` while `ne_ready` is false (raw value in
  `product_version_registry`) and bumps `updated_at` so ETags change when
  cells go live. `v2.4-partial` rows are never promoted.
* `cells_api.cells_generation()` → `/status.cells_generation`; `/cells`
  404 bodies carry `kgs_pending` / `kgs_not_processed` + `retry_after_s`.

### Green-ground override (`ne_green_fix.py`)

The segv2 classifier labels some dull-ortho meadows `parking` / `rock`
(groups `bau` / `alpen`) although the fused Sentinel-2 NDVI says
vegetation. Until the model is retrained the correction is applied **at
read time only** — no `.h3b`, Zenodo product or JSON is rewritten: cell
`ndvi_mean ≥ 0.5` and phenology ≠ `road_or_bare` → `obs_lu[bau] +
obs_lu[alpen]` moves to `obs_lu[gruen]`, verdict recomputed. Applied in
`cells_api._load_chunk` (chunk LRU / pub container / ETags keyed on
`FIX_ID`) and `ne_h3.neo1_section_from_h3b`. `summary.observed_ha` in
headers is pre-fix (documented). Test `tests/test_ne_green_fix.py`; audit
one file: `python3 ne_green_fix.py data/ne/63330.h3b`.

### LiDAR tree override (`ne_green_fix.py` tree rule, 2026-11-07)

Where the BEV ortho operate 2023160 is hazy / low-NIR (seam at lat 47.218,
lower Inn valley: 84011, 84015, 80007, 80001, 80003, 84002 …) segv2 labels
closed forest `rock` (→ `alpen`, sometimes `bau`); the green rule then
turned that into `gruen` — grassland over real forest (cell
`8c1f88472a0b3ff`, KG 80007: alpen=250 but h_max 13.5 m, h_p90 10.5 m,
crown_frac 33 %, 5 apices). Classifier error; the LiDAR columns of the same
NEO1 row are flight-independent and correct, so the fix lives in the same
read-time module, applied **before** the green rule, same call sites, same
`FIX_ID` (`green-2+tree-1`) — no file rewritten, deterministic, idempotent:

* rule (`ne_green_fix.tree_mask`): `crown_frac` (byte 24) ≥ 0.3 and `h_p90`
  (byte 20) ≥ 8 m and phenology ≠ `road_or_bare` → `obs_lu[alpen] +
  obs_lu[bau] + obs_lu[gruen]` → `obs_lu[wald]`, verdict recomputed
  (`forest_loss` → `consistent` where Wald is declared; `unknown` stays).
* thresholds (national sample, 7.4 M cells): real forest has crown p5 0.22 /
  p25 0.43 and h_p90 p5 9.5 m — `crown ≥ 0.5 & h_max ≥ 5 m` caught only 65 %
  of it; this rule catches 88 % of forest, 6.9 % of pure gruen / alpen
  (treed pasture, forest edges), 0.7 % acker, ~0 % bau. Corpus-wide: 19 %
  of all cells, 11 of 143 wald-free KGs get > 1 % touched.
* header: `tree_fix_rule`, `tree_fix_cells` next to `green_fix*`;
  `/api/v1/cells` meta `tree_fix_rule`; `/process.txt` `green_fix(...)`
  sub-line shows `tree_fix N` separately. The FIX_ID bump invalidates every
  cached fixed digest, so parents whose rows changed re-POST to the NE
  server on the normal paced ladder (`ne_post_max_per_tick`).
* audit: `python3 ne_green_fix.py data/ne/<kg>.h3b` → `tree_touched`,
  `wald_cells`; tests `python3 tests/test_ne_green_fix.py`.

## 6. Multi-KG summary `/api/v1/kgs/summary`

Scope (exactly one): `codes=63330,63331,…` (≤ 500), `gemeinde=61630`
(5-digit GKZ), `district=616` (3), `state=6` (1). Vienna's districts
(`district=901…923`) are unsupported (400); Vienna as a whole is
`district=900` / `gemeinde=90001`. Unknown filter value → 404; unknown KG
codes → `kgs_unknown`.

Response: `{scope, kgs, kgs_processed, incomplete, kgs_pending_n,
kgs_not_processed_n, kgs_partial_n, summary, meta}`; `summary` has the
keys of the per-KG `/kg/<code>/cells?format=json → summary` block merged
by `cells_api.merge_summaries` (sums for counts / hectares, min / max for
elevation, weighted slope mean, newest `epoch`). Header-only cost:
per-KG summaries persist in `cells.sqlite.summary`, with a 256-entry
response cache keyed on `(scope, codes, cells_generation())`. ETag +
`Cache-Control: public, max-age=600`.

## 6a. Per-bin NEX1 export, blocks and the builder (`cells_bins.py`)

`GET /api/v1/cells?bbox=<0.025° bin>&format=bin&fields=…` returns one
columnar `NEX1` frame per bin (container documented in `cells_bins.py` and
`/cells/dict → bins`). Measured by a downstream index before this change:
0.7–0.8 s cold per bin (the bin was **built on first request**: h3b join +
grid25 + roof hints + ALS overlay), 50 ms warm; a 0.1° view = 16 requests
≈ 12 s.

* **`block=1`** — a `0.1°`-aligned bbox (`w = bi·0.1, s = bj·0.1`) answers
  the 4 × 4 bins in one body, container **`NEXB`**:

  ```
  b'NEXB' | u32 header_len | header JSON | frame_0 | … | frame_15
  header = {gen, ij:[bi,bj], bbox, fields, ids, order,
            bins:[{i, j, off, len, gen, n, complete} × 16], cells_total}
  ```

  `frame_k` is **byte-identical** to the single-bin `NEX1` answer for
  `bins[k]` with the same `fields` / `ids`; `off` is relative to the end of
  the header (`8 + header_len`). Order is row-major: `k = (j − 4·bj)·4 +
  (i − 4·bi)` — latitude rows south → north, west → east within a row.
  ETag `"B-<sha256 of the 16 bin gens>-<fields hash>"`, `X-Cells-Gen` = that
  block gen, `X-Cells-Block: bi,bj`, `X-Cells-Layout: nexb=n0,…,n15`,
  `X-Cells-Partial: 1` when any bin is partial. Bins with no product
  underneath still get an (all-unknown) frame, so the client never has to
  special-case holes. `python3 cells_bins.py --block bi,bj` prints one.
* **Precompute** — `cells-bins.timer` (**hourly, 50 min budget**,
  `python3 cells_bins.py --prewarm --budget-s 3000 --jobs 2`; bins → blocks
  → sample, see §6b) builds every bin of the manifest that is missing on
  disk (first) or whose stored generation differs from the current one
  (after a KG re-ingest / grid25 re-ingest), and resumes until all of Austria (~16 k
  bins, ~3.5 GB) is current. `python3 cells_bins.py --status` /
  `GET /cells/bins?status=1` → `{bins, stored_current, missing, stale,
  complete, last_run}`. The on-disk generation is read from the blob header
  only (`stored_gen`, ≤ 16 KiB per file), so a no-op pass costs ~2 s. The
  request path still builds a bin on demand when it is missing or stale.
* **Serving** — disk → inflate → slice columns → gzip (`public_api`
  after-request, `Accept-Encoding: gzip`, `Vary`) ≈ 15–45 ms per bin cold
  (process LRU empty), `ETag` + `If-None-Match → 304`, `Cache-Control:
  public, max-age=86400`. Measured (localhost, 5 dense bins, 9 fields,
  fresh worker): **before 0.5–1.4 s (build) → after 13–25 ms** (first
  request on a fresh worker ~150 ms). Only `4xx`/`5xx` carry `no-store`.

## 6b. Id-free zstd blocks (NEXB v2), `/cells/blocks`, national sample `/cells/sample` (`cells_blocks.py`, 2026-11-03)

Downstream glyph filters now run nationally. Both additions are **derived from the stored 0.025° bins** — no new per-cell
computation; the only epoch/version signal is the existing `X-Cells-Epoch`
(the ne-observe product epoch, `2026-11` today) plus a content generation.

* **`block=1` default = NEXB v2** (`ids=1` / `ids=u64` keep the v1
  frames-with-ids form byte for byte). No ids: the cell set of a bin is the
  shared enumeration *all res-12 cells whose centre lies in the half-open bin
  [w,w+0.025)×[s,s+0.025), ascending H3* (= `h3.polygon_to_cells` centre
  rule = what `build_bin` stores). Header carries per bin `n`, `row0`,
  `ids_xor` (xor of the u64 ids, hex) and `gen`; the client enumerates
  itself, checks `n`/`ids_xor`, and falls back to `ids=1` on mismatch. Body
  = header | present bitmap (ceil(n/8) B, all ones today — reserved so the
  enumeration may shrink later) | planar columns (n rows each, the 16 bin
  enumerations concatenated in row-major bin order). Container documented in
  `cells_blocks.py` / `/cells/dict → blocks_v2`; decoder
  `cells_blocks.decode_block`.
* **Prebuilt + zstd**: `data/ne/nexb/<bi>_<bj>.<fields-hash>.nexb.zst` +
  `.json` meta `{gen, etag, bytes, n, epoch, fields, partial, bins_n,
  built_at}`; one zstd level (9) everywhere so the strong ETag
  `"B-<gen>-<hash(fields|bitmap)>"` is byte-exact. Served with
  `Content-Encoding: zstd` when accepted (else inflated → `public_api`
  gzips), `Vary`, `X-Cells-Gen`, `X-Cells-Epoch`, `X-Cells-Ids: bitmap`,
  `X-Cells-Layout: nexb2=n0,…`, `X-Cells-Zstd-Bytes`. Measured: 9 glyph
  fields ≈ 0.7–1.1 MB (was ≈ 1.1 MB gz with ids), 18 defaults ≈ 1.3–2.1 MB; warm serve < 100 ms
  (ETag check 2 ms, then a file read); a block requested before it is
  prebuilt is built on the spot (~0.15 s when its bins are stored, ~10 s
  when not) and stored.
* **`GET /api/v1/cells/blocks[?fields=…][&epoch=…][&format=json]`** —
  columns `{bi, bj, gen, etag, bytes, stored, current, n, bins_n, complete}`
  for every block touching a published product; `bytes`/`n` null until
  prebuilt for that field set (`stored`), `current` = stored gen == gen.
  ETag `"blocks-<generation>"`; `epoch=` ≠ current `X-Cells-Epoch` → 409
  `{epoch}`. `?status=1` → builder/sample status (also on `/cells/bins?status=1`).
* **`GET /api/v1/cells/sample?res=10&format=bin[&fields=glyph|default|*|a,b]`**
  — one row per res-10 cell of Austria = its res-12 **centre child**
  (`cellToCenterChild(parent,12)`; bit rule `_sample_mask`: digits res+1…12
  zero, verified against h3), ascending H3 (= parent order), every cell
  with DTM (`terrain_src != 0`), ≈ 5.6 M rows. NEX1 container (`sample_res`,
  `rule`, `ids: delta_u64`, planar columns, bin dtypes/units/nodata).
  `fields=glyph` = the nine glyph-filter fields (`GLYPH_FIELDS`, ≈ 26 MB);
  default adds the cheap extras not used by the glyph filter
  (`SAMPLE_EXTRA_FIELDS`: obs, terrain_src, bld_n, bld_area_sum,
  struct_h_max, canopy_h_p50, lc25, tree_n, dh_m, consistency,
  forest_loss_year, phenology, als_year_newest — ≈ +12 MB); `*` = every
  bin column except `cover` (≈ 100 MB). Stored superset
  `data/ne/sample/r10.nex.zst` (zstd 19) + `r10.json`; slices cached in
  `sample/cache` (LRU 16). ETag `"S-r<res>-<gen>-<hash(fields)>"`,
  `X-Cells-Gen` = `sha(sample-1 | bin-manifest generation)`,
  `X-Cells-Epoch`, `X-Cells-Built`, `X-Cells-Partial` when bins were
  missing on disk at build time (`header.bins_missing`). `format=json` /
  `meta=1` → build meta (+ `current`). 404 + `Retry-After` before the
  first build. res 9 / 11 are accepted too.
* **Prewarm = the existing builder, extended**: `cells-bins.timer` is now
  **hourly, 50 min budget** (`cells_bins.py --prewarm --budget-s 3000 --jobs
  2`, nice 15, idle IO): phase 1 bins (missing → stale, as before), phase 2
  blocks for `cells_blocks.prewarm_fieldsets()` = defaults + glyph + up to 8
  field sets seen in real block requests (`data/ne/nexb/fieldsets.json`,
  `remember_fieldset`), phase 3 the sample (skipped when its gen is
  current). A pass over an all-current corpus costs seconds, so new blocks
  are picked up within the hour of a product landing; never run in gunicorn.
  `python3 cells_blocks.py --status | --block bi,bj [--fields glyph] |
  --prewarm | --sample 10 [--force]`.
* **Test**: `python3 tests/test_cells_blocks.py` (centre-child rule vs h3,
  v2 codec + xor checksum vs v1 frames, routes incl. 304 / gzip fallback /
  ids=1 / manifest / sample).
  **Disk bound (2026-11-23):** a seen set is remembered / prebuilt nationally
  only when it has a column outside every base set (`cells_blocks._covered`) —
  subsets are sliced per requested block from the stored superset; at most
  `MAX_FIELDSETS = 4` remembered sets; `gc_blocks()` (end of every prewarm)
  drops blocks of non-registry sets untouched for 3 days.

## 7. National aggregate `/api/v1/cells/national` (`cells_national.py`)

One row per res-9 H3 parent (~1.05 M rows; `res=8` ≈ 150 k), Austria-wide,
for overview tiles: per field the mean over the res-12 children where the
field is non-null (`*_top` = max), `verdict` = u16 counts per consistency
class, `n_cells` / `n_obs`. Same container / dtypes / units / nodata as
the 0.025° bins (`cells_bins.py`, `format=bin&fields=`).

* **Build**: `python3 cells_national.py --build` → `data/ne/national/r9.nex.gz`,
  `r8.nex.gz`, `meta.json` + the stand store `data/ne/stands/` (`tree_stands.py`).
  `cells-national.timer` (daily) — skipped when `current_gen()` is
  unchanged, deferred on minor drift. **Never build inside gunicorn.**
  **Incremental since 2026-11-23** (one pass = 6.3 M chunk reads through green fix →
  pos fix → rebin → tree QA ≈ hours of one core; the monolithic pass outgrew its 2 h
  timeout and 2.5 G cap):
  * **units** on disk, `data/ne/national/parts/<xx>/<unit>.npz` (narrowed ints, deflate):
    `k<kg>` = a product's chunks no other product stores, `g<res-6 hex>` = the
    duplicated res-10 ids of one res-6 parent, deduplicated across products like
    `cells_api.gather`. Each holds its res-9 partial sums + res-10 stand partial and a
    **signature** (file digest, `ne_pos_fix.tag`, `tree_qa.kg_tok`, its duplicate set,
    `ALGO` / stands algo / green-fix / `THX_ID`).
  * a build recomputes only units whose signature moved (a few a day), in
    `CELLS_NATIONAL_JOBS` spawn workers (default 2), then **scatter-adds** all partials into
    preallocated national arrays (no concatenate / re-reduce copies; res-9 arrays freed
    before the stand arrays). Sums are integers / exact binary fractions → the result is
    independent of the cut (`tests/test_cells_national.py::test_units_match_single_pass`).
  * **resumable**: a kill / timeout keeps every finished unit; a corpus that moves under
    the build is re-planned (≤ 3 rounds), never published half-and-half.
  * **progress**: `python3 cells_national.py --status` (`progress.json`: units, chunks,
    rate, ETA, RSS), `--plan` (what would be rebuilt, index only), journal line every
    5 min, `national_build:` on `/process.txt`. From scratch: `rm -r data/ne/national/parts`.
  * rule bump (`ALGO`, `tree_stands.ALGO`, `THX_ID`, green fix) = every unit rebuilt.
* **Serve**: no `fields=` → the stored gz as is; `fields=` → decode + slice
  + gzip once, cached under `data/ne/national/cache/` (LRU 24,
  single-flight). ETag `"n-r<res>-<gen>-<fields>"`, `X-Cells-Gen`,
  `X-Cells-Epoch`, `X-Cells-Built`, `max-age=86400`; 404 + `Retry-After`
  before the first build.
* Test: `python3 tests/test_cells_national.py`.

## 8. Operations

```bash
python3 tests/test_cells_vocab.py                  # before every edit
python3 cells_api.py --rebuild                     # if /status.cells disagrees with ls data/ne/*.h3b
curl -s 'localhost:8100/api/v1/cells?lon=15.60&lat=48.41&k=1' | python3 -m json.tool
curl -s localhost:8100/api/v1/cells/dict | python3 -m json.tool | head
```

Split-parent ingest and merge mechanics: `ne_ingest.py` (thread in
`app.py`; `ne_ingest:` line in `/process.txt`; knob
`POST /api/v1/director/config {"ne_ingest_enabled": false}` stops pulls).

## 12b-2. Request path never builds; demand queue; block-wise builder (2026-11-22)

A downstream client measured 34 s → > 120 s on cold `block=1` requests during a national
bin rebuild (generation bump → 13 k stale bins; the request path rebuilt up to
16 bins at 1–3 s each inside a 2-worker gunicorn, and the hourly builder only
reached the block phase *after* all bins were current).

* **Request path** (`cells_blocks.serve_block(build=False)`, `cells_bins.load_bin(build=False)`
  for single bins / `ids=1`): current stored block → **column subset of a
  current stored superset** (`slice_block`; the base set comes out of the
  `tree_h` build, byte-identical to its own build, same ETag) → concatenation
  of 16 current stored bins (0.15 s) → **stale**: stored previous generation
  (own, or sliced from a stale superset), `200` + `X-Cells-Stale: 1`,
  `X-Cells-Gen-Current`, `Retry-After: 120`, `Cache-Control: max-age=120`,
  its own ETag (304 keeps the stale markers) → **`503` + `Retry-After: 120`**
  `{building: true}`. Bins with no product underneath are still built in
  place (cheap). `rebuild=1` is ignored (was a public CPU knob).
* **Demand queue**: the last two answers touch `data/ne/nexb/want/<bi>_<bj>`
  (`cb.want_block`). `cells-want.path` (`DirectoryNotEmpty`) starts
  `cells-bins.service` when it is not running; the builder runs wanted blocks
  **first** (phase W) and re-reads the queue before every unit, so a wanted
  block is current ≈ 1–2 min after the first request. A failing unit clears
  its marker (no loop).
* **Builder = block units in spawned processes** (`cb.build_block_unit`,
  `--jobs 2` → 2 processes, not threads — the build is GIL-bound python):
  one unit = the stale bins of a block + every `prewarm_fieldsets()` set
  (glyph + tree_h first, glyph, defaults, ≤ 4 seen sets). A rebuilt block is
  servable at once. tree-QA phase 0 gets 20 % of the budget (not 50 %) while
  > 1000 bins are stale. Phase 2 (blocks whose bins were already current)
  and phase 3 (sample) unchanged.
* **Reading it**: `python3 cells_bins.py --status`, `ls data/ne/nexb/want`,
  `journalctl -u cells-bins -n 3` (`block_units`, `wanted_built`,
  `wanted_open`). Tests: `tests/test_cells_blocks.py::test_request_never_builds`,
  `::test_slice_is_build`.
* **Manifest tells the truth while rebuilding** (`/cells/blocks`, same day): per block
  `served_gen` = what a request gets now (`cbl.served_state`; == `gen` when `current`,
  previous generation when stale, null → 503); `current` = own build *or* a stored
  superset at `gen`; the manifest `generation` / ETag hashes every `served_gen`, so
  it changes on every flip (was: bin generation only → 304 forever). **One stale
  generation per block**: in the stale case a subset is always cut from the first
  stored superset in prewarm order (base from base + tree_h), never from its own
  previous build. A 304 on a stale ETag queues the block like the 200 does.
* **Sample**: `fields=…,tree_h` is served from the stored superset
  (`tree_h_n` + `tree_h` columns); `fields=glyph` has no tree columns by
  definition.

## 12c. Stats envelope cell lists — `POST /api/v1/stats/unit?unit=cells` (`stats_unit.py`, 2026-11-03)

A sibling statistical NE service's `f=<expr>` filter knows the matching res-12
cells; this service does not (the grammar spans all sibling services' columns). So for a filtered unit
it POSTs the explicit cell set (spec: `stats-envelope.md §6`)
instead of a unit key. Before this we answered 405 and the caller showed our
columns as unavailable for every filtered row.

* Body: gzip'd `"NEI1" · u32 n · n × u64 LE` res-12 ids, sorted ascending,
  ≤ 1 M (`CELLS_MAX_N`; 413 above, 400 on bad magic / wrong res / truncated).
  `parse_cells_body` bounds the inflate at 8 MB + ε so a gzip bomb cannot
  grow past the limit.
* `unit_cells(ids, scale)`: `ca.select(ids)` → `_acc_from_table` exactly as
  bbox units; unknown ids simply have no row (`coverage.cells_known <
  cells_total`, note "N cells outside any product"); the KG-missing note is
  suppressed because the bbox-of-list spans KGs the list never touches.
  Every listed cell weighs 1 — the `kg=` border weighting does not apply.
* `scale` (default 1; 49 for the national 1-in-49 sample where one res-12
  cell stands for its res-10 cell): `cells_n = n × scale`, `area_ha = Σ cell
  areas × scale` (`_cells_area_m2`: exact per res-10 parent, res-8 ancestor
  / 2401 above 60 k parents), `_scale_figures` multiplies every `_ha` / `_n`
  figure (incl. `cover_ha.*`, `consistency_*`), leaves means / `_pct` /
  extremes / years alone; `coverage.cells_known` is scaled too so
  `complete` keeps its meaning.
* Cache key `cl:<sha256(ids)[:16]>:<n>` + bbox fingerprint, persisted only
  for n > 20 k; the usual 3.5 s budget → 202 + `Retry-After` for cold long
  lists (0.1°×0.1° = 273 k cells: 3.6 s cold; its 1-in-49 sample: 0.4 s).
* Invariant: the 49 res-12 children of a res-10 cell as a list ≡
  `?h3=<that res-10 cell>` figure for figure; the full 0.1° list and its
  1-in-49 sample × 49 agree within ~3 %.

## 12e. Tree QA: cell tree fields = the default `/trees/bbox` apex set (`tree_qa.py`, 2026-11-21)

`tree_h` / `tree_h_n`, `tree_n`, `tree_h_max`, `canopy_h_p50/p90` (bins, blocks, sample, `/cells`,
KG container, national `tree_n` / `tree_hh`, the NEO1 rows posted to the NE server) are computed from the
apices `/api/v1/trees/bbox` returns by default (`realistic=1`, `min_height=3`). `h_max`, `h_p90`,
`crown_frac` stay raw nDSM surface statistics.

* **One predicate**: `ne_trees._qa_mask` (height rule, linear-noise runs, reader flags, legacy QA
  flags). `/trees/bbox` applies it per request on the stored inventory (`_load_chunk(qa=False)`).
* **Materialised once**: `tree_qa.refresh()` evaluates it per KG on the candidate res-10 chunks only
  and stores the hidden NET1 row indices in `data/ne/tree_qa.sqlite` (`hid`, `kg`, `binkg`).
* **Applied at one choke point**: `cells_api._load_chunk` (default `qa=True`) looks the chunk up in an
  in-memory snapshot and calls `tree_qa.patch` — rows dropped, `tn` / `thx` rewritten for the cells
  that lost an apex. `ne_h3.neo1_rows_from_h3b` uses the same `patch` for posted rows. KG files are
  never modified (`realistic=0` = raw inventory).
* **Validity**: chunk LRU key + per-KG ETags + pub-container name carry the chunk / KG token; a bin's
  generation folds `tree_qa.bin_tok` **only when non-empty** — unaffected bins keep bytes, gen, ETag.
  Store entries are bound to the file's NEO1 digest; a re-ingested file is re-evaluated at index time
  (`ne_ingest._index_cells` → `refresh_kg`).
* **Refresh** = phase 0 of the hourly `cells-bins.service` (≤ 50 % of its budget, flock single-flight,
  one transaction per KG, resumable). A changed KG's bins are *patched* (`cells_bins.patch_tree_cols`:
  only the apex columns of the affected cells; same `tree_cols_for` as `build_bin`) and their blocks
  re-stored, so public workers never build on demand.
* **Height rule = `tree_rule.keep_mask`** (pure numpy; constants + `RULE_ID` in `tree_rule.py`, the one
  place to bump — `tree_qa.RULE_ID` is the same value). **Files are never filtered**: NET1 / NEO1 keep
  every apex, so `/trees/bbox?realistic=0` is the raw inventory for every file generation (compare
  with `realistic=1` at will). `ne_h3.write_h3b` — the one writer behind the peer builder, the 2.4 fast
  path and `ne_ingest.merge_blocks` — evaluates the rule per final res-10 chunk and records the verdict
  in the header: `net1.tree_rule = {id, mode: "mark", hidden: N, rows: {r10hex: [NET1 row idx in chunk]}}`
  (sparse, ~0.03 % of the file; `h_max` / `h_p90` / `crown_frac` are raw surface stats, untouched).
* **Reading it** (`tree_rule.chunk_keep(hdr, r10, h)`): marker with the current id → the listed rows
  are the rule's verdict (`ne_trees` does not re-evaluate, `tree_qa.evaluate_kg` takes
  `marked_chunks(hdr)` as its height candidates instead of the index scan); no marker (files written
  before 2026-11-21) or another rule id → `keep_mask` at read time, as before. Same result either way
  (`tests/test_tree_rule.py`; one-file `merge_blocks` of 92001: 246 rows, 0 mismatches). Linear-noise /
  flag / legacy hides are primary-only and go through `tree_qa` for both; all hides are row-index
  based, so position fixes / frames (`ne_pos_fix`, `tree_user` frames) do not interact. The public KG
  container (`_pub_header_base`) drops the marker — its rows are already QA'd. A marker without `rows`
  (drop-at-build format of commit fdff4ff, live for minutes) reads as "nothing left to hide".
* **Header marker for existing files** (`tree_qa.mark_files`, phase 0b of the hourly
  `cells-bins.service`, ≤ 5 min per run, resumable; by hand `python3 tree_qa.py --mark [--budget-s N]`):
  files written before the writer set the marker get it by a **header-only rewrite** — chunk bytes
  copied as they are, all digests and the file **mtime** kept (no `cells_generation` / bin gen / ETag /
  `published_at` change, no re-ingest, no upload; the Zenodo `_ne_h3b` copies stay unmarked and read
  the same through the fallback). Only chunks whose index `hmax` ≥ 45 m are inflated. Only
  `body_offset` moves, so: `cells_api.header` validates its cache by mtime **and size**,
  `cells_api.body_base(fh, kg, hdr)` re-reads the offset for a request that still holds the old header
  (`_load_chunk`, `stats_unit._rows_wanted`) — any new reader that seeks into a corpus file must use it.
  State `data/ne/tree_marker.json` (kg → [mtime_ns, size]), last run `tree_marker.last.json`,
  `header_marker` in `tree_qa.py --status` and the `tree_qa:` line. `tests/test_tree_marker.py`
  (marker == `write_h3b`'s, body sha equal, old-header reads). Trap: never run `ne_ingest.merge_blocks`
  on a corpus file "to look" — it calls `index_file` on its output and overwrites that KG's index row
  (repair: `cells_api.index_file(data/ne/<kg>.h3b)`).

**Index-lag guard (2026-11-22).** A file newer on disk than its `file` row used to be half-visible:
`_files()` kept the old digest (no bin / tree-QA / rebin token changed) and chunks the old chunk list
did not know were in no query (8 files, 8–10 Nov: `ne_ingest`'s dirty-merge swapped a dot-prefixed
temp into place and never indexed the final path — fixed). Now: (1) `_files()` compares one directory
scan with the index on its 30 s refresh, takes digest / flags of a lagging file from its live header
and `_chunk_rows` serves **all** its chunks from the header; (2) `cells_api.reindex_lagging()` runs at
the start of every `cells-bins` pass (`index_file` → digest, chunk rows, hmax, ALS years); (3) a
`cells_index:` line appears on `/process.txt` while any file lags. `python3 tests/test_index_lag.py`.
* **Snapshot race guard** (`tree_qa.sync()`): the per-process snapshot is ≤ 30 s old; before a reader
  builds or replaces a stored product on a generation mismatch (`cells_bins.load_bin`,
  `cells_blocks.serve_block`, and `store_block` always) it stats the store (`version()`), reloads when
  it changed and re-checks — a stale worker no longer rebuilds the refresher's patched bin with the
  old filter. Builds therefore run on a current snapshot (chunk LRU key included).
  `tests/test_tree_qa.py::test_snapshot_race`.
* **`tree_h_max` == max(`tree_h`)** (`tree_qa.THX_ID = "thx1"`, 2026-11-22): the stored NEO1 `thx` was
  rounded from the unclipped float and sat 0.5 m off the list maximum (0.25 m NET1 word → 0.5 m) in ~25 %
  of the cells with trees. `tree_qa.patch` — now called for **every** chunk in `_load_chunk(qa=True)` and
  for the posted rows (`ne_h3.neo1_rows_from_h3b`, primary corpus only) — rewrites `thx` of every cell
  with `tree_n` < 255 from the kept NET1 rows (`quant_h`; 255 = none), in the same pass that drops the
  hidden rows; no second rule evaluation, KG files untouched (`realistic=0` / `qa=False` = stored bytes).
  Validity: `THX_ID` is in the chunk LRU key, the per-KG ETags, the pub-container name, the stats
  fingerprints and **every bin generation** (`cells_bins._gen(gen_prev)`). Roll-out without a rebuild:
  a stored bin that is current for `gen_prev` is upgraded in place by `load_bin` (`_thx_upgrade`:
  `thx_from_lists` on its own `tree_h` lists, < 1 ms + re-compress; equal to a rebuild, checked on 23
  bins), so the hourly prewarm (which no longer forces `rebuild=True`) finishes bins in minutes and
  re-stores blocks + sample as usual. Posted rows: `ne_ingest._our_digest` token = `kg_tok|thx1`; a KG
  whose only difference is the thx fold is recomputed at `ne_thx_repost_per_tick` (default 12 ≈ 140
  KGs/h ≈ 135 MB/h, plus the existing 2 GiB/day post cap) — all 7 850 KGs drain in ~3 days.
  Check: `tools/tree_qa_check.py` reports `thx_ne_max` (must be 0).
* **National aggregate** (`cells_national.current_gen`): folds `tree_qa.corpus_sig()` (`id` = rule + thx
  id, `tok` over the `kg` table). `minor_drift` defers a rebuild while the id is unchanged and the
  hidden-apex total / filtered-KG count stay within `CELLS_NATIONAL_MINOR_TQ_FRAC` (2 %) of the last
  build (`meta.tree_qa`), so hourly linear-noise churn does not force daily rebuilds; ≤ 7 days stale.
* Ops: `python3 tree_qa.py --status`, `--refresh [--budget-s N]`, `--kg 92001`; `tree_qa:` line in
  `/process.txt`; `python3 tests/test_tree_qa.py`. `RULE_ID` bump = re-evaluate every KG.
* **KG-overlap dedupe** (2026-11-22, `ne_trees.OWN_ID = "own1"`): a cell stored in several KG files is
  served by `/trees/bbox` (trees and structures) from its **owner** file only — the copy the cell
  products keep. One rule, one implementation: `cells_api.lost_cells(kg, rows)` runs `gather`'s dedupe
  (observed copy first, then the larger chunk, then the lowest kg) over every copy of the res-10 chunk;
  `ne_trees._own_mask` caches the result per (kg, r10) under all copies' digests. Bodies change only
  where KG files overlap; the ETag state gets `own1` only when the bbox intersects > 1 KG
  (single-KG bboxes keep bytes + ETag). `tools/tree_qa_check.py` compares the raw bbox answer
  (`api_other_kg` must be 0, `sum(tree_n) == count`).

## 12f. Tree height risk in cell products (`tree_slope.py`)

`tree_h`, `tree_h_max`, `canopy_h_*` and the NEO1 rows keep every raw height; bin / block / sample / container bytes, gens and
ETags do not change. The class follows from `slope_p90`, which all of them carry; `/api/v1/trees/slope-risk` has thresholds and
the measured exceptions. `/cells` JSON adds `trees.h_risk`. National: `tree_hh` stays raw, `tree_hh_high` = the high-risk part,
`canopy_h_top_ok` = top without it. Details: `docs/tree-slope-risk.md`.

## 12d. Apex-height lists and national histogram (2026-11-03)

* Bins, NEXB v2 blocks and the centre-child sample accept `tree_h`:
  a ragged `u8` list per cell, ascending, in **0.5 m units** (1…254).
  `tree_h_n` (`u16`, exact apex count) is automatically inserted before
  it in the field list. Reconstruct offsets as `[0, cumsum(tree_h_n)]`;
  `sum(tree_h_n) == len(tree_h)`. The column spec carries
  `shape: "ragged", counts: "tree_h_n"`. These are apices from the
  trees layer (height ≥ 3 m), not canopy pixels.
* Bin storage algorithm is **`nex-2`**. Old-algorithm blobs count as
  missing during prewarm; an on-demand request for the new column also
  rebuilds an old blob. **No bin/block generation bump**: existing field
  selections stay byte-identical. Request the explicit glyph column list
  plus `tree_h` (the `glyph` alias alone does not include it).
* The stored sample superset includes both columns, with algorithm
  **`sample-2`** and a changed sample generation. The builder spills
  selected rows per field to disk, retains ids and their permutation,
  then streams one reordered column at a time into zstd. It does not
  hold the complete decoded national table and encoded body together.
* National aggregates use **`national-2`** and expose `tree_hh`:
  `u16[12]` apex counts for bands 3–5 m, 5–10 m, …, 50–55 m,
  55 m+ (`header.tree_hh_bands`). These are summed across child cells;
  their sum matches `tree_n`.
* The hourly job completes bins → blocks → sample; budget-limited
  passes resume the remaining bins next hour. Check
  `python3 cells_bins.py --status --quiet`, sample `?res=10&meta=1`,
  and national `?res=9&meta=1`. Small stale counts between successful
  hourly passes are expected while new products land; `current: false`
  alone does not imply a failed build.

## Tree figures on /stats/unit + national hexagon table (2026-11-23)

* `stats_unit` accumulators carry `th` — the exact apex-height histogram in 0.25 m steps (the NET1
  step) of the cells behind `trees_n`. `trees.height_mean_m`, `trees.tallest_m`, `trees_height_n.*`
  and the `min_height=` / `max_height=` window all derive from it (`tree_figures`), merge by addition.
  `ALGO su2`. The streaming cell-list reader takes its tree part from `ca._load_chunk`
  (`_trees_served`) — raw NEO1 rows carry the *stored* `tn` (pre rb1 / tree QA) and were off.
* kg units: `trees_owned_n` = trees in cells the product wins in the dedup; same value feeds
  `/kg/<code> vegetation.tree_apices` (`stats_unit.kg_trees_owned`), so it follows tree QA.
* `/api/v1/trees/hexes?res=9&format=bin` = `data/ne/stands/hex9.nex.gz`, written by
  `tree_stands.write_store` in the national build (exact `h_sum`); for a store on disk:
  `python3 tree_stands.py --hex-blobs` (batch tier; merges unit partials, refuses unless they
  reproduce the store). res 10 not offered (55 MB gzip).

"""public_docs — llm.txt + landing page + licence block for public_api.py.

All licence / attribution wording is pulled from ``attributions.py`` (single
source of truth) — never hand-edit credits here.
"""
from __future__ import annotations

from kg_universe import KG_TOTAL as _KG_TOTAL
import tree_slope as _ts
import datetime as _dt

import attributions as _attr
import config as _config

# Public base URL of this deployment (SRTM_PUBLIC_URL, else the local public tier).
BASE = _config.env('SRTM_PUBLIC_URL') or f'http://127.0.0.1:{_config.PUBLIC_PORT}'
# Optional sibling service that serves the *statistical* (declared) land-use
# layer per H3 cell — same cell ids (SRTM_NE_STATS_URL).  Empty => the
# paragraphs are omitted.
NE_STATS_URL = _config.env('SRTM_NE_STATS_URL')
NE_STATS_NOTE = (f" The statistical counterpart (same cell ids) is served at {NE_STATS_URL}/api/v1/ne."
                 if NE_STATS_URL else '')
NE_STATS_HTML = (f' The statistical counterpart (same cell ids): <code>GET {NE_STATS_URL}/api/v1/ne</code>.'
                 if NE_STATS_URL else '')
# One-line credit used in headers, meta.attribution, llm.txt and the landing footer.
ATTRIBUTION_SHORT = _attr.attribution_short()
ALPHA_NOTE = 'alpha — field names and limits may still move between epochs'


TREES_META = {
    'note': 'Every tree apex of the LiDAR nDSM (h ≥ 3 m, 0.25 m steps, ceiling 63.75 m) read from the '
            'NE cells corpus, tallest first. realistic=1 (default) drops what the data say are not '
            'trees: the saturated ≥ 60 m bin (~90 % masts / wind turbines / cranes), local spikes '
            '≥ 45 m (h/p90 of the ~1.5 ha chunk > 1.6 or > 15 m above the next apex), and apices in '
            'cells with an open/confirmed public flag (too_tall / spurious / artifact / misplaced / '
            'wrong_height) or a high/critical QA flag. realistic=0 returns the raw set. '
            'confidence is null (no RF score per apex in the corpus); crown_d_m from crown_m2.',
    'complete': True,
}
TREES_COLUMNS_NOTE = ('parallel arrays, order height_desc; lon/lat 1e-6 deg, h_m 0.25 m steps, crown_m2 0.1 m2, '
                      'x/y EPSG:3035 integer metres, ndsm_only 0/1, cell H3 r12 hex; fields= picks columns')

STRUCTURES_META = {
    'note': 'Non-tree objects (objects=structures): every segmented structure with LiDAR heights from '
            'the NE cells corpus — roof, greenhouse, solar_panel, mast, wind_turbine, substation, '
            'bridge, wall, fence — tallest first. types=mast,wind_turbine filters. realistic=1 drops '
            'per-type implausible heights, confidence < 0.2 and flagged cells. Centroids only, no outlines.',
    'complete': True,
}

CELLS_TXT = """## Cells (H3 res 12, ~300 m² hexagons) — what we measured, per cell       #cells

Every processed KG is also published as a grid of H3 res-12 cells (~307 m², ~52 000 per KG) with
one 41-byte observation record each, plus every tree apex (h ≥ 3 m) and every segmented structure
with LiDAR heights. Cell ids and query shapes follow the shared NE cells contract (ne-cells-2), so a
client can zip this observed layer with a statistical land-use layer by cell id.{{NE_STATS_NOTE}}
Served from pre-built chunk files on this host (1–80 ms). Not on
disk yet → 404 {ready:false, status:not_processed|pending|partial, retry_after_s, kgs_missing,
kgs_pending, kgs_not_processed} + Retry-After.
A bbox that is only partly covered answers 200 with meta.partial:true, meta.cells_missing,
meta.kgs_missing (= kgs_pending ∪ kgs_not_processed). kgs_pending = the KG list already
lists a v2.4 product but its cells file is not published on this host yet (ingest lag,
hours) → poll after meta.retry_after_s; kgs_not_processed = no cells product generated
(permanent until the KG is processed). Field layout, units, code tables, limits: GET /api/v1/cells/dict.

Publication invariant (since 2026-10-07): a KG-list row (/api/v1/kgs, /api/v1/kg/{{code}},
/llm/manifest.json) shows product_version "v2.4" ONLY once /api/v1/cells serves that KG
completely. Until then the row shows product_version "v2.4-pending" + retry_after_s
(product_version_registry carries the raw KG-list value). Every row also carries
ne_ready (bool), ne_status (served|partial|pending|not_processed) and
ne_cells_published_at (UTC, when the cells went live here). updated_at is bumped to
ne_cells_published_at when cells go live, so the /kgs ETag (and /status
cells_generation / manifest_generation) changes on cells publication, not only on KG
generation — revalidate on ETag and re-baseline from manifest_generation.

  GET  /api/v1/cells?bbox=w,s,e,n                 cells in a box (span ≤ 0.05°, ≤ 16 384 cells, else 413)
  GET  /api/v1/cells?lon=&lat=[&k=0..3]           the cell under a point + k rings
  GET  /api/v1/cells?ids=h3,h3,…                  ≤ 512 ids (res 12; res 8–11 ids expand to their res-12 children)
  POST /api/v1/cells {"ids":[…]}                  ≤ 16 384 ids
  GET  /api/v1/cells/<h3>                         one res-12 cell, all layers (obs + trees + structures), JSON
  GET  /api/v1/cells/chunk/<h3>                   one res-10 (or res-9 = 7 chunks) chunk for bulk clients; format=h3b|bin|json
  GET  /api/v1/cells/dict                         fields, units, code tables, group labels, limits, epoch, bins
  GET  /api/v1/cells/als                          dh_m gate on flight years: measured figures + heal state of the range rule (≈ 2 KB)
  GET  /api/v1/cells/bins                         every 0.025° bin with a published product + its generation (see format=bin)
  GET  /api/v1/cells/national?res=9[&fields=…]    Austria-wide NEX1 table, one row per res-9 (or res-8) H3 parent (see below)
  GET  /api/v1/cells/blocks[?fields=…&epoch=…]    manifest of the prebuilt id-free zstd 0.1° blocks (bi, bj, gen, etag, bytes)
  GET  /api/v1/cells/sample?res=10&format=bin     national sample: one row per res-10 cell = its res-12 centre child, every cell with DTM
  GET  /api/v1/kg/<code>/cells                    whole-KG container: format=h3b (default, downloadable) | json (summary)
  GET  /api/v1/kgs/summary?codes=a,b,…             merged observed summary over a KG SET (≤ 500 codes, else 400);
       …?gemeinde=61630 | district=616 | state=6    or by Statistik Austria GKZ prefix (5 / 3 / 1 digits).
                                                  Wien Gemeindebezirke (901–923 / 9xx01) → 400 {{error:"unsupported_filter"}},
                                                  fall back to codes= (Wien as a whole: district=900, gemeinde=90001).
                                                  → {{scope{{type,code|n}}, kgs, kgs_processed, incomplete,
                                                  kgs_pending[_n], kgs_not_processed[_n], kgs_partial[_n], kgs_unknown?,
                                                  summary{{…same keys as /kg/<code>/cells?format=json summary…}}, meta}}.
                                                  summary: cover_ha / consistency_n / consistency_ha / cells_observed /
                                                  trees_n / structures_n / terrain.cells_with_terrain / hansen_loss_cells
                                                  are SUMS over the processed KGs; terrain.elev_min_m / elev_max_m =
                                                  min / max; terrain.slope_mean_deg = cell-weighted mean; epoch = newest
                                                  (+ epochs[]). KGs without published cells are skipped and counted in
                                                  kgs − kgs_processed; incomplete:true when any KG is missing or partial.
                                                  Header-only read (no raster), ETag + max-age=600, CORS *.
  GET  /api/v1/landscape?…&include=cells          adds a per-bbox roll-up block (cover, heights, canopy, change, consistency)
  GET  /api/v1/status                             cells{kgs_ready, cells_total, index_rebuilt_at, epoch}
                                                  als{kgs_with_als_year, year_hist, newest_min/max, oldest_min}

  ALS acquisition year (real BEV Flugjahr, not the mosaic date): als_years in the row is a bitmask
    (bit i = 2020+i) and is 0 for everything last flown ≤ 2019. The read-time fields als_year_newest /
    als_year_oldest (u16, 65535 = null; json/columns/csv, bins / blocks / sample columns; not format=bin rows / h3b) carry the flight year of the
    20240915 mosaic block (= the year every observed value was flown) and of the 20220915 block
    (= the "oldest" side of dh_m / dtm_m; equal years ⇒ same scan, dh_m is 0 and says nothing — gate
    rule and measured figures: /api/v1/docs/method). Roll-up: max / min.
    Per KG: /api/v1/kg/<code> → als{{years, newest, oldest, dominant, coverage (share of cells under
    newest), reflown_share, source "data.gv.at 5ce253fc-…", mosaics}}. Source: BEV flight-block
    polygons ("Aktualität DGM - ALS", Flugjahr per block, DSM year), evaluated at the cell centre.

  params   layers=obs,trees,structures (default obs; trees/structures only at res 12; /cells/<h3> always all)
           res=12|11|10 (server-side roll-up: means for cover / ndvi / terrain / height, max for h_max, sums
           for counts, mode + consistency_hist for categories, union for als_years; returns n_children)
           fields=a,b,c (subset of the obs field names from /dict)   centres=1 (adds lon/lat of the cell centre)
           format=json|columns|bin|csv|geojson (geojson ≤ 4 096 cells; h3b only on /chunk and /kg/<code>/cells)
           pretty=1
  headers  ETag (changes when a product is re-built), If-None-Match → 304, Cache-Control max-age 86400,
           X-Cells-Source: disk, X-Cells-Partial: 1, X-Cells-Epoch, X-Cells-Kgs, CORS *, gzip ≥ 1 KiB.
  rate     ≤ 5 r/s sustained, burst 20.
  borders  a cell present in several KG products is served once (observed copy first, then the larger
           chunk, then the lowest kg); meta.kgs lists the products touched. trees.n saturates at 255
           per cell (meta.trees_truncated_cells counts those). /api/v1/kg/<code> carries links.cells.

  One cell (format=json, res 12):
  {{"cell": "8c1e108cc922dff", "res": 12, "kg": "63330",
    "cover": {{"geb": 0.02, "bau": 0, "acker": 0, "gruen": 0.31, "wald": 0.61, "wasser": 0, "verkehr": 0.04, "alpen": 0, "sonst": 0.02}},
    "structures_cover": 0.02, "structures_n": 1,
    "height": {{"mean": 9.5, "p90": 21.0, "max": 27.5}},
    "trees": {{"n": 14, "h_max": 27.5, "canopy": 0.58}},            (layer trees: trees = [{{dx, dy, lon, lat, h_m, crown_m2, species, vitality, ndsm_only}}, …])
    "structures": [{{dx, dy, lon, lat, type, h_max_m, h_robust_m, area_m2, conf, dh_m}}, …]   (layer structures)
    "ndvi": {{"mean": 0.71, "amp": 0.22}}, "phenology": "forest",
    "change": {{"dh_m": -0.25, "dtm_m": 0.0, "forest_loss_year": null, "als_years": [2022, 2024],
               "als_year_newest": 2022, "als_year_oldest": 2010}},
    "terrain": {{"elev_m": 612, "slope": 14, "slope_p90": 23, "aspect": "SE", "roughness": 1.3, "tri": 0.8, "tpi": -0.5}},
    "consistency": "consistent"}}
  cover groups (shared NE cells codes): geb=buildings, bau=construction & parking, acker=cropland,
    gruen=grass/garden/orchard/vineyard/shrub/hedge, wald=trees, wasser=water, verkehr=roads & paths,
    alpen=rock/bare/glacier, sonst=other.  consistency = our observation vs. the statistical land-use layer
    for the same cell (frozen epoch), computed when the product was built:
    consistent | forest_loss | forest_gain | sealed_new | structure_new | green_new | unknown.
  format=columns  {{cells:[hex], kg:[…], cover:[[9 × u8]], h_mean:[u8], …, units, codes}} — raw quantised
    integers at res 12 (~20 B/cell gzipped), the format for map heat layers; res 11/10 → aggregated floats.
  format=bin      cells_n × 41 B NEO1 rows (little-endian, sorted by cell id), X-Cells-Record: neo1/41,
    X-Cells-Layout: neo1=N[,net1=T][,neb1=B] with trees (u32) / structures (u64) rows appended.
  format=bin + fields= on a 0.025°-aligned bbox (w=i·0.025, s=j·0.025, e=w+0.025, n=s+0.025, half-open)
    → the columnar NEX1 BIN: every local product joined per cell — observation rows (all fields),
    tree apices → canopy_h_p90/p50, man-made objects → bld_n / bld_h_max / bld_h_p50 / bld_area_sum /
    stories_max / struct_h_max, product roof hints → roof_dom (0 unknown 1 flat 2 pitched), 25 m DTM /
    landcover grid → elev_mean / slope_mean / slope_p90 / aspect_deg (u8 ×2°, 255 flat, 254 unknown) for
    EVERY cell under a product raster (terrain_src 1 = row, 2 = 25 m grid), lc25 / canopy25 / woody25.
    Container: 'NEX1' | u32 header_len | header JSON {{n, gen, epoch, kgs[], fields[], columns[{{name,
    dtype, bytes, shape?, nodata?}}], ids: delta_u64|u64, complete, lc25_legend}} | column bytes in header
    order, rows sorted by cell id (ids delta-coded: first absolute, then differences; ids=u64 for raw).
    u8 half-metre columns: 0 = none in this observed cell, 1..254 ×0.5 m, 255 = cell never observed.
    tree_h (RAGGED, since 2026-11-03): the per-cell apex-height lists — tree_h_n (u16, exact apex count, the
    trees-layer population h ≥ 3 m) is auto-inserted before tree_h (u8 ×0.5 m, all cells' lists back to back
    in row order, each SORTED ASCENDING); off = [0, cumsum(tree_h_n)], cell k = tree_h[off[k]:off[k+1]], a
    height-range count = two searchsorted per cell. columns[] entry carries shape:"ragged", counts:"tree_h_n".
    Only materialised when tree_h is in fields= (≈ +1 B per apex, ≈ +40 % on a glyph block zstd).
    Tree fields and /trees/bbox agree (since 2026-11-21): tree_h / tree_h_n / tree_n / tree_h_max / canopy_h_p50 /
    canopy_h_p90 count exactly the apices /api/v1/trees/bbox returns by default (realistic=1, min_height=3) for
    the cell's kg; h_max / h_p90 / crown_frac stay raw surface statistics. A bin's gen changes only when its apex
    set does.
    Cell of an apex (one rule, since 2026-11-22): the res-12 cell containing the lon/lat /trees/bbox publishes for
    it — latLngToCell(lat, lon, 12) — position frames included; the /trees/bbox "cell" field is the same value.
    List values: step = round-half-even(2·h); apex heights are multiples of 0.25 m, so x.25 / x.75 go to the whole
    metre (41.25 → 41.0, 41.75 → 42.0). JS Math.round(2*h) rounds half up and differs on every x.25 value.
    fields=* for everything, ~17 k cells per bin, ≤ ~60 KB gz for the 9-field terrain+building set.
    Headers: ETag "b-<gen>-<fields>" (strong; If-None-Match → 304 without touching the blob),
    X-Cells-Gen = the bin generation — KEY YOUR COPY ON THIS (changes iff a contributing product changed;
    X-Cells-Epoch is the product epoch, informational only), X-Cells-Partial 1 when header.kgs_missing.
    Discovery: GET /api/v1/cells/bins → columns {{i, j, gen, epoch, complete, kgs_n, stored}} for every
    bin touching a published product (ETag "bins-<generation>"); diff gen against your copy, pull only
    changed bins, ≤ 4 in flight. Field table + semantics: /api/v1/cells/dict → bins.
  block=1 on a 0.1°-aligned bbox (w=bi·0.1, s=bj·0.1) → NEXB v2 (since 2026-11-03): the 16 bins in one body WITHOUT
    ids — the cell set of each bin is the shared enumeration "all res-12 cells whose centre lies in the half-open
    bin [w,w+0.025)×[s,s+0.025), ascending H3" (h3 polygonToCells centre rule); header.bins[k] = {{i, j, n, row0,
    ids_xor (xor of the u64 ids, hex), gen, complete}}, body = present bitmap (ceil(n/8) B, bit r = byte r>>3 bit
    r&7) | planar columns (n rows each, rows = the 16 bin enumerations concatenated in row-major bin order).
    Check n / ids_xor against your enumeration; on mismatch re-request with ids=1 (NEXB v1 frames with ids, unchanged).
    Prebuilt on disk and served zstd (send Accept-Encoding: zstd; else inflated + gzip): ≈ 0.7–1.1 MB per block
    for the 9 glyph fields, < 100 ms warm. ETag "B-<gen>-<hash>", X-Cells-Gen, X-Cells-Epoch, X-Cells-Ids: bitmap.
    Latency contract (2026-11-22): a bin/block request is never built inside the request. While a block is being
    rebuilt (new generation after a product / tree-QA change) you get the stored previous generation at once:
    200 + X-Cells-Stale: 1, its own ETag (304 works), X-Cells-Gen = the served gen, X-Cells-Gen-Current = the one
    being built, Retry-After: 120, Cache-Control max-age=120. Nothing stored for that block + field set →
    503 + Retry-After: 120 ({{"building": true}}), answered in milliseconds. Either answer queues the block; the
    builder takes queued blocks first (≈ 1–2 min). The glyph set and glyph + tree_h are prebuilt for every block;
    a subset of a prebuilt set is sliced from it (same bytes and ETag as its own build). rebuild=1 is ignored.
    Manifest state: served_gen = the generation a request gets right now (== gen when current=1, the previous one
    while rebuilding, null → 503); one stale generation per block for the glyph set and glyph + tree_h. The manifest
    ETag hashes every served_gen, so it changes whenever a block becomes current.
    gen is INPUT-keyed (hash of the contributing KG files, grid25 docs, tree-QA and position-fix state), not
    content-keyed: it moves whenever a contributing product is re-ingested, also when the bytes of a bin come out
    the same. chash (manifest column, header X-Cells-Content) = hash of the body after its header (present bitmap +
    columns) as served now for that field set — gen moved but chash equals your copy's → identical cell values,
    skip the pull. Debounce: a block whose target gen moved is rebuilt once the target has been unchanged for
    30 min (≤ 4 h after it went stale); until then requests get the previous generation with X-Cells-Stale: 1,
    X-Cells-Hold: 1, Retry-After = seconds until the builder takes it; manifest hold_until (epoch s, null = not held).
    complete=0: a contributing KG's cells file is flagged partial (a Sentinel/Hansen layer was missing at build);
    gen moves once more when that KG is repaired.
    Manifest: GET /api/v1/cells/blocks?fields=… → columns {{bi, bj, gen, etag, bytes, stored, current, n, bins_n,
    complete, served_gen, chash, hold_until}} (bytes null until prebuilt for that field set); epoch= must equal
    X-Cells-Epoch (else 409).
  /api/v1/cells/sample?res=10&format=bin[&fields=glyph|default|*|a,b,…]  → the NATIONAL SAMPLE for the glyph
    filter: one NEX1 row per res-10 cell of Austria = its res-12 centre child (cellToCenterChild(parent,12);
    parent = cellToParent(id,10)), ascending H3, every cell with DTM (terrain_src != 0), ≈ 5.6 M rows, ids
    delta-coded then planar columns with the bin dtypes / units / nodata (255 = unknown). fields=glyph =
    bld_h_max bld_h_p50 stories_max roof_dom canopy_h_p90 aspect_deg slope_mean slope_p90 elev_mean (≈ 26 MB zstd);
    default adds obs terrain_src bld_n bld_area_sum struct_h_max canopy_h_p50 lc25 tree_n dh_m consistency
    forest_loss_year phenology als_year_newest (≈ +12 MB); * = every bin column except cover; tree_h (+ tree_h_n)
    = the same ragged apex-height lists as the bins for the sampled cells (≈ +8 MB zstd). Rebuilt by the hourly
    builder only when the bin corpus changed. Headers: ETag "S-r10-<gen>-<fields>" (strong; If-None-Match → 304),
    X-Cells-Gen (key your copy on it), X-Cells-Epoch (the ne-observe product epoch), X-Cells-Built, Content-Encoding
    zstd when accepted. format=json / meta=1 → build meta. 404 + Retry-After before the first build. One pull per
    generation from one client — never per tile.
  /api/v1/cells/national?res=9|8[&fields=a,b,…]  → the NATIONAL aggregate for overview zooms: one NEX1
    row per res-9 parent (~1.05 M rows, ~20 MB gz; res 8 ≈ 150 k rows), Austria-wide, built daily from every
    published cells product. Same container / dtypes / units as the bins (header "res": 9, no ij / bbox); per
    field the MEAN over the res-12 children where the field is non-null (bld_* / canopy_h_* over object-holding
    children; bld_h_top / canopy_h_top = max), verdict = u16 counts per consistency class (header.verdicts),
    n_cells / n_obs = children with a row / observed. Border cells deduplicated across products. Fields:
    n_cells n_obs verdict elev_mean slope_mean slope_p90 roughness tri tpi h_mean h_p90 h_max tree_h_max canopy
    ndvi_mean ndvi_amp dh_m dtm_m structures_cover cover[9] tree_n structures_n forest_loss_n bld_n bld_cells
    bld_h_max bld_h_p50 bld_h_top bld_area_sum struct_h_max canopy_h_p90 canopy_h_p50 canopy_h_top canopy_h_top_ok tree_hh tree_hh_high
    (u16 × 12 = apices per 5 m height band summed over the children: band 0 = 3–5 m, k = 5k–5(k+1) m, 11 = 55 m+;
    header.tree_hh_bands; sums to the exact tree_n; tree_hh_high = the part of it with an unreliable height, canopy_h_top_ok =
    the top without it, see /docs/method; roughness = local std of the SURFACE model, so canopy roughness under trees, not ground:
    tri is the ground) (u32 = count/
    area sums). No fields= → the whole table (pre-gzipped); fields= → a cached slice. Headers: ETag
    "n-r<res>-<gen>-<fields>", X-Cells-Gen (key your copy on it; rebuilt only when the corpus changed),
    X-Cells-Epoch, X-Cells-Built, Cache-Control max-age 86400. format=json (or meta=1) → build meta {gen, epoch,
    built_at, rows, bytes_gz}. 404 + Retry-After until the first build. Fetch once per generation, never per tile.
    DAILY UPDATE LOGIC: the table is rebuilt once a day at 10:00 Europe/Vienna (~15 min), and only when the
    cells corpus changed since the last build (gen = hash of the product set); unchanged corpus ⇒ same gen,
    same ETag ⇒ 304. New observations keep arriving while the fleet processes KGs, so expect a new gen most
    days until the run completes, then rarely. Client schedule that is FINE: once a day after ~11:00 CET
    GET ?format=json (≈1 KB), compare gen with your copy, and only on change GET the table with your
    fields= list (~20 MB gz for 5 fields at res 9; always send If-None-Match + Accept-Encoding: gzip).
    NOT fine: polling the table itself (no fields= ⇒ all 33 fields ≈ 65 MB gz), fetching more than once per
    gen, many distinct fields= combinations (each one is a server-side slice cached per gen; pick one list
    and keep it), or deriving the overview from per-bin / per-bbox cells calls instead of this table.
  format=h3b      H3B1 container: magic | ver u8 | hdr_len u32 | header JSON | zlib chunks of
    shuffle(NEO1)|shuffle(NET1)|shuffle(NEB1) per res-10 cell (header.chunks[] has off/len/cells/trees/bld).
    The whole-KG file is the public product download (CC BY 4.0, attribution in the header).

  Recipe (map client): per viewport tile (~0.02°) one /api/v1/cells?bbox&format=columns call for a
  heat layer (canopy, structure heights, change, consistency); on click /api/v1/cells/<h3> for the full
  dossier incl. every tree and structure; lon/lat&k=1 for "around this point". Join to your own
  geometry client-side by cell id (h3.latlng_to_cell(lat, lon, 12)).

"""

STATS_TXT = """## Stats envelope — one flat JSON per spatial unit          #stats
  GET /api/v1/stats/unit?h3=<id> | kg=<code>[,<code>…≤50] | bbox=w,s,e,n   [&format=json|flat|csv] [&keys=a,b]
  Schema "stats-envelope/1": the same envelope a statistical NE service (land-use + diff) and
  farm-subsidies-austria emit, so a spreadsheet or an agent can zip the three by unit key without walking cells.
  unit:   h3   res 5–12; the unit = every res-12 cell that is a descendant of the id (exact set, not bbox)
          kg   5-digit code; several codes → one envelope per code in "units":[…] (unknown / unprocessed → 200,
               coverage.complete=false, empty figures — never 404, spreadsheet rows stay intact)
          bbox WGS84, span ≤ 0.1°; cells whose centre lies inside
  body:   {{schema, service:"srtm-lidar-at", unit{{kind, key, bbox, res:12, cells_n, area_ha, kgs[]}}, source
          ("srtm-lidar-at@2.4"), epoch ("2026-10"), coverage{{complete, cells_known, cells_total, note?}},
          figures{{…flat…}}, attribution, license:"CC-BY-4.0", computed_at, age_s}}
  figures (flat, dotted, scalar; unit in the suffix _ha _n _m _deg _pct _year):
          cells_n, area_ha, cells_observed_n, trees_n, trees_owned_n (kg units), trees.height_mean_m, trees.tallest_m,
          trees_height_n.<3_5|5_10|10_15|15_20|20_25|25_30|30_35|35_40|40_45|45_50|50_55|55_up>,
          structures_n, structures.cover_pct,
          cover_ha.<geb|bau|acker|gruen|wald|wasser|verkehr|alpen|sonst>
          consistency_ha.<consistent|forest_loss|forest_gain|sealed_new|structure_new|green_new|unknown>,
          consistency_n.<same>, terrain.elev_min_m / elev_max_m / elev_mean_m / slope_mean_deg,
          height.mean_m / p90_mean_m / max_m, canopy.cover_pct, ndvi.mean, change.dh_mean_m, hansen_loss_ha,
          als.newest_year / oldest_year / coverage_pct   (BEV flight year, chunk precision ≈ 300 m)
          kg units: area_ha / cover_ha / consistency_ha are the product-header figures (border cells weighted
          by the KG's share, identical to /kgs/summary); counts and means are over every cell of the product.
          h3 / bbox units: whole cells, de-duplicated across KG products, ha = cells × cell area.
  trees (every unit kind, same cells as trees_n — the apices /trees/bbox returns by default, each counted in
          the res-12 cell of its served position; exact stored heights, 0.25 m steps, all ≥ 3 m):
          trees.height_mean_m = Σ heights / trees_n, 1 decimal, half up · trees.tallest_m = tallest apex (0.25 m
          steps, null without trees) · trees_height_n.<lo>_<hi> = apices with lo ≤ h < hi m (55_up: h ≥ 55);
          trees_high_risk_n = apices whose height is unreliable on a cliff (h_risk high, /docs/method): they count in trees_n
          and in the mean, not in tallest and bands: Σ bands + trees_high_risk_n = trees_n. &include_high_risk=1 puts them back
          (Σ bands = trees_n). Bands = tree_hh − tree_hh_high on /cells/national = bands on /trees/hexes.
          &min_height= / &max_height= (m, both inclusive, exact heights): trees_n, mean, tallest and the bands then
          count only apices inside the window, high-risk ones left out unless include_high_risk=1 (echoed as unit.tree_height_m [min, max|null]); nothing else moves.
          With scale=: trees_n, trees_high_risk_n and the bands × scale (they still sum), mean and tallest unscaled.
  Which tree count is "the" count of a KG — one rule per endpoint (KG 63330 on 2026-11-23):
          /stats/unit?kg=            141,314  every res-12 cell stored in the KG's cell product (= every cell the KG
                                     has a share in), each cell WHOLE and unweighted — a border cell's trees count
                                     in full in every KG that touches it, so KG figures do not add up to Austria.
                                     Not owner-only, not share-weighted. Reproduce: sum tree_n over the cells of
                                     /kg/63330/cells (or your KG-share>0 list POSTed as unit=cells) at the same
                                     X-Cells-Gen; a difference of a few apices = tree-QA moved between two reads.
          /trees/summary?kg=         142,634  res-10 hexagons whose serving KG is this code (hexagon → ONE KG, the
                                     highest code among the products storing it): whole 1.5 ha hexagons, a
                                     partition of Austria — sums to /trees/stats, edges follow hexagons, not the KG.
          /kg/<code> vegetation.tree_apices  138,991  only the cells this KG's product WINS in the cross-product
                                     de-duplication (border cells owned by a neighbour excluded), tree QA applied.
                                     Same number as trees_owned_n on /stats/unit?kg= (kg units only, absent with
                                     a height window): owner-KG-only, sums to /trees/stats over all KGs.
          Canonical for "trees of a KG" in a unit table: /stats/unit?kg= (it is the only one on the KG's own
          cell set). Canonical for sums over many KGs / Austria: /trees/stats, /trees/hexes, /cells/national.
  format=flat → figures only (array of flat objects with "unit" for several codes);
  format=csv  → header row + one row per unit (text/csv UTF-8, no BOM; first columns unit, coverage_complete)
          → Google Sheets =IMPORTDATA("{BASE}/api/v1/stats/unit?kg=63330&format=csv"), Excel Power Query.
  keys=cover_ha,als → only those figure keys (prefix match).
  Cell lists (stats-envelope.md §6 — how a sibling statistical NE service asks for a FILTERED unit):
          POST /api/v1/stats/unit?format=json&unit=cells[&scale=49][&year=]
          Content-Type: application/octet-stream, Content-Encoding: gzip,
          body (gzip'd): "NEI1" · u32 n · n × u64 little-endian H3 res-12 ids, sorted ascending, ≤ 1 M.
          → the same envelope over exactly those cells: unit{{kind:"cells", key:<hash of the list>, n, scale}},
          cells_n = n × scale, area_ha = Σ cell areas × scale, every _ha / _n figure summed × scale, means and
          _pct unweighted; each listed cell counts 1 (no KG border weighting); ids without a row are skipped and
          reported in coverage (cells_known < cells_total). 400 bad magic / non-res-12 id, 413 above 1 M ids;
          year= is echoed only (no claim years here). A long list may answer 202 once, then it is cached.
  Ops: ETag + Cache-Control max-age=600, CORS *, gzip; warm answers < 10 ms, first touch of a KG / res-7 cell
  ~0.1–0.5 s; a cold res-5 cell (823 k cells) may answer 202 {{status:"computing", retry_after_s}} once —
  retry after Retry-After, the result is then cached. Consistency counts apply the read-time green-ground
  override (see cells), so consistency_n can differ by a few cells from the frozen product header.

"""

FLAGS_TXT = """## Flags — tell us when something we serve looks wrong                       #flags

Tokenless, for every public layer: an NE cell whose observed cover group looks off (a glyph under
v=obs), a giant tree that is a mast, a structure height that cannot be, a tile artefact, a stale KG. Flags are
QA evidence, not edits: nothing you send changes what we serve; they drive re-checks and re-processing
(`superseded` tells you the product was rebuilt since). Subjects are H3 res-12 cells or KG codes only —
nothing object-, lot- or identifier-keyed exists here. Please flag with a point or a cell, say what you saw and
what you expect, and send `looks_right` too: a confirmation is as useful as a complaint.

  POST /api/v1/flags                              one report, or {{"reports":[…]}} ≤ 50 → 201
    {{"cell": "8c1e108cc922dff"                      subject: res-12 id (res 8–11 snap to their centre cell)
     | "lon": 15.0857, "lat": 47.0665               … or a point (→ its res-12 cell)   | "kg": "63349" (whole KG)
     "layer": "cells.cover",                        cells.cover | cells.height | cells.trees | cells.structures |
                                                    cells.change | cells.consistency | cells.terrain | cells.ndvi |
                                                    trees | landmarks | buildings | landscape | heightfield | tiles |
                                                    kg | docs | other
     "claim": "wrong_type",                         wrong_type | wrong_height | too_tall | too_short | missing |
                                                    spurious | misplaced | stale | artifact | looks_right | other |
                                                    species = tree (per tree, see "Tree species" below)
     "observed": {{"group": "wald", "share": 0.61}},  what you saw from us (≤ 512 B). OMIT IT and we snapshot the
                                                    cell as served right now: {{group, share, h_max, trees_n,
                                                    structures_n, consistency[, nearest{{h_m|h_max_m, type, dist_m}}]}}
                                                    (nearest apex / structure for the *trees* / *structures* layers)
     "expected": {{"group": "gruen"}},                what it should be (≤ 256 B): {{group}}, {{type}}, {{h_m}}, {{absent:true}} …
                                                    trees that are really a line of noise (a chain of small
                                                    "trees" in a dead straight row): {{absent:true, hint:"linear"}}
                                                    a second top of ONE tree: {{absent:true, hint:"crown", of:{{…}}}}
                                                    (see "Same tree" under #tree-species)
     "note": "mown meadow, no trees",               ≤ 4 500 chars (limits.note_chars), shown publicly (no personal data please)
     "source": "my-client/glyph",                   your client label ≤ 40 (stats are grouped by it)
     "reporter": "opaque-id",                       optional; hashed with a server salt, never stored or returned
     "epoch": "…"}}                                  optional: meta.epoch / X-Cells-Epoch you read (else ours)
    Text you send is public: a report that names a single lot, a land-record number or who holds it is refused
    (400, nothing stored; per item in a batch) — name places by KG code, coordinates or H3 cell.
    A range of KG codes: write "63330 to 63349", not "63330-63349" (reads as an identifier; the 400 says so).
    → {{id, folded, n, status, layer, claim, subject{{cell, kg, lon, lat}}, epoch, served, snapshot?, tally{{n,
       reporters, open, claims{{…}}}}, warnings?}}. Same subject + layer + claim + reporter folds into ONE row
    (n += 1) — repeat freely, you never create duplicates. Unknown fields are ignored and named in warnings.
    Limits: body ≤ 32 KB; ≤ 1 r/s sustained (burst 10), ≤ 4 500 reports / client / day → 429 + Retry-After.
  Withdraw (undo) your own flag: same subject + layer + claim + reporter (+ reporter key) and "retract": true →
    your contribution leaves that row (n -= yours, reporters -= 1; gone at 0). Every claim except tree | species
    and trees + point + missing (those: "Tree species" below). Works in batches (per-item "http").
       201 {{retracted:true, id, n (what you had), tally}}     tally = AFTER the withdraw
       200 {{retracted:true, folded:true, tally}}              already withdrawn
       403 {{error, reason:"not_yours", tally}}                others flagged this, you never did — nothing written
       404 {{error, reason:"no_flag"}}                         nobody holds such a flag
    Reads follow within their max-age (ETag changes); flagging again afterwards starts a fresh row at n = 1.

  GET  /api/v1/flags?bbox=w,s,e,n                  span ≤ 0.05° (viewport tile) — grouped: one row per subject
  GET  /api/v1/flags?cell=<h3>                     res 12 exact; res 6–11 = everything inside that hexagon
  GET  /api/v1/flags?ids=a,b,…                     ≤ 512 res-12 ids       GET /api/v1/flags?lon=&lat=[&k=0..3]
  GET  /api/v1/flags?kg=63349                      everything flagged in a KG (cells and the KG itself)
  GET  /api/v1/flags?source=auto-shift|auto-linear|auto-slope   a machine source is a selector of its own: what we changed at
                                                   read time, nationwide (auto-shift: one KG-level row per KG)
       filters layer=a,b  claim=a,b  status=open (default) | confirmed | rejected | fixed | stale | all
               since=<unix s | ISO>  limit≤2000  group=subject (default) | report (raw rows, newest first)
               notes=0 (drop notes)  format=json | columns ({{cells[], kg[], layer[], n[], open[], last[], top_claim[]}})
       subject row: {{cell, kg, lon, lat, layer, n, reporters, open, claims{{claim: n}}, expected{{claim: …}}, last,
                     epoch, superseded?}}        superseded = the KG product was rebuilt after the report
  GET  /api/v1/flags/<id>                          one report + tally   (status changes are ours: admin token)
  GET  /api/v1/flags/heat?res=7[&status=all][&kg=][&layer=]   national overview rolled up to H3 res 6–12:
       {{res, cells[hex], n[], open[], reporters[]}} — a few KB, 5-min cache: paint it on a map glyph
  GET  /api/v1/flags/stats                         totals, by layer / claim / source / status, 24h / 7d, top KGs
  GET  /api/v1/flags/dict                          the enums + limits above, machine-readable
  GET  /api/v1/cells/<h3>?flags=1                  the cell dossier with its flag tally inline (max-age 60)
  All reads: ETag + If-None-Match → 304, Cache-Control max-age 30 (heat/stats 300), gzip, CORS *, ≤ 5 r/s.

  Recipe (map glyph / cell card): on the card, one tap = POST {{cell, layer:"cells.cover", claim:"wrong_type",
  expected:{{group}}, source, reporter}} (we snapshot what we served); paint /flags/heat?res=7 as a "disputed"
  tint; per viewport tile GET /flags?bbox=&format=columns to mark disputed cells; show tally.claims on the card
  from /cells/<h3>?flags=1. Giant trees / heights (game-client pattern): POST {{lon, lat, layer:"trees",
  claim:"too_tall", observed:{{h_m}}}} straight from the tree symbol.

### Tree reports — species, measures, trees we miss; per tree, versioned              #tree-species

People name a single tree, measure it (DBH, height) and add trees we have no apex for. Every report is an
appended version — nothing is overwritten; `v` = versions of that tree, `rev` = global revision to sync
against. Current answer = plurality of each reporter's latest version (tie → newest); `n` = reporters agreeing;
measures of several reporters → median.

IDENTITY — say which tree you mean, in this order of preference:
  "tree_id": "t_<E>_<N>"   the inventory id of /api/v3/trees (apex pixel centre, EPSG:3035 in 0.1 m). Binds exactly,
                 never to an added tree; lon/lat not needed. Binds to our apex of that pixel (matched:"apex"); an
                 id we serve no apex for (trees only detection_mode=fused finds) keeps a record of its own
                 (matched:"id" + warning) and is served as "reported" below. Ids are stable across calls and modes;
                 where two products overlap /api/v3/trees returns each tree once (the other product's id, if it
                 differs by a pixel, is on the row as tree_id_twin — both ids bind to the same tree).
                 The AOI-relative tree_id_v2 cannot be resolved — send tree_id.
  "client_id": "<uuid>"    your own id for a tree YOU add (claim "missing"): idempotency key + identity. Later
                 reports / retracts with the same client_id reach that tree wherever the point is.
  lon, lat only  the nearest apex if dist ≤ max(1.5 m, 0.5 × crown radius) AND unambiguous (the next tree in reach is
                 ≥ 2 × farther, or you are ≤ 0.75 m from the apex); a measured apex wins over an added tree (≤ 1.5 m).
                 Several in reach → 409 {{error, candidates:[{{tree_id?, client_id?, kind, lon, lat, height_m, dist_m}}]}}
                 → re-send with a candidate's tree_id (null until that tree was reported by id — then re-send the
                 candidate's own lon/lat: an exact hit always binds). None in reach → 404 + candidates within 12 m.

  POST /api/v1/flags {{"tree_id":"t_47092875_26831275", "dbh_cm":41.5, "h_m":27, "species":"Picea abies",
                      "measured_at":"2026-11-11T09:30:00Z", "dbh_method":"caliper", "h_method":"hypsometer",
                      "vitality":"alive", "status":"standing"[, "reporter", "source"]}}
       (short for layer:"trees", claim:"tree"; any subset of species / dbh_cm / h_m / metadata.) species = scientific
       name, a German / English name, a forestry / EPPO code or a Latin abbreviation (RESOLVER below, dictionary
       /api/v1/trees/taxa/dict); unknown → 400 + did_you_mean[]. dbh_cm 1–600,
       h_m 1–70 (your height; never replaces our LiDAR height — served next to it as h_user_m / height_user_m).
       Metadata is stored per version (English vocabulary; common synonyms and German terms are normalised):
         measured_at  ISO 8601, when it was measured (`ts` of a version stays our receive time)
         dbh_method   caliper | tape | estimate          h_method  hypsometer | laser | estimate
         vitality     alive | dead                       (status = older name of "state" below)
       An unknown value is dropped with tree.warning — never a 400.
       → 201 (version written) | 200 (identical repeat, folded:true)
         {{rev, folded, claim, subject, epoch, tree{{tree_id?, client_id?, lon, lat, taxon, class, n, v, rev, added,
           matched:"apex"|"id"|"added", matched_by?:"tree_id"|"client_id", dist_m, folded, written, op, height_m?
           (LiDAR), h_m? (reported), dbh_cm?, warning?}}}}                                class = our model class
  POST /api/v1/flags {{"lon":…, "lat":…, "layer":"trees", "claim":"missing"[, "client_id":"<uuid>", "species",
                      "h_m", "dbh_cm", metadata…, "force":true]}}
       adds a tree at your point. Same client_id again → same tree (new measures = a new version, folded:true).
       Without client_id it folds only onto a tree YOU added ≤ 0.5 m away whose dbh_cm / h_m do not contradict;
       anything else is a new tree (two stems 0.8 m apart stay two). ≤ 2 m from one of our apexes → 409 + tree{{…}}
       and NOTHING is written, unless "force": true (second stem, understorey) or that apex already carries a report.
       → 201 {{id, tally, tree{{…added:true, client_id?}}}}
  Withdraw: {{…identity…, "species": null}} or {{…identity…, "retract": true}} → op:"retract"; never writes a flag
       row, and withdrawing a tree you added also removes the trees / missing flag row its add wrote (answer then
       carries flag_removed:<id> + tally). identity = tree_id | client_id | lon+lat; layer / claim are optional (a body with retract:true and no
       layer is a tree withdraw, never a generic flag). It withdraws everything YOU said about that tree — for a
       tree you added, the tree itself. Only your own reports (same "reporter" + reporter key) are withdrawn:
         201 withdrawn | 200 folded:true + tree.warning "already withdrawn …" (yours, withdrawn before)
         403 {{error, reason:"not_yours", tree{{…}}}} you never reported on this tree — nothing written
         404 no such tree (unknown client_id / nothing in reach of the point)
  Undo one step: {{…identity…, "retract": "last"}} → hides only YOUR latest version of that tree (one new version,
       op:"undo"); your previous one is current again. Latest was a withdraw → it is taken back; latest was the
       add → the tree goes. Repeat to step further back.
         201 tree{{…, op:"undo", undone_rev, undone_op}} | 200 folded:true (nothing of yours left) | 403 | 404 as above
  State since our flight — a tree that was cut, burnt, blown down … after the LiDAR date (the apex stays in the
       data, it was true when flown; the state is what training / change detection needs):
       {{…identity…, "state": "logged", "date": "2025-03"[, "reporter", "source"]}}        (no layer / claim needed;
         "claim": "logged" is the same as "state": "logged"; may ride on any tree report or an add)
         state  standing | logged (cut, harvested) | windthrow (blown down, uprooted, avalanche) | burnt | dead
                (standing dead) | broken (top / stem snapped) | infested (bark beetle, disease, dying) | gone (not
                there, cause unknown). German / common synonyms are normalised; unknown → 400 + states[].
         date   "YYYY" | "YYYY-MM" | "YYYY-MM-DD", as precise as you know it, 1990 … today; optional.
       → 201 | 200 folded, tree{{…, state: "logged" | null, state_date?, op:"state"}}. Each reporter's latest state
         votes ("standing" is a vote too: use it to contradict); plurality, tie → newest. One state per reporter.
       Take it back: {{…identity…, "state": null}} (or the same claim + "retract": true) → op:"unstate", only your
         state goes, species / measures stay. 201 | 200 folded (already taken back) | 403 not_yours | 404. Or
         "retract": "last" right after the report. Stored in the tree versions (2 bytes), no flag row.
       Read: /trees/bbox "user" / "added" / "reported" gain state:[…], state_date:[…] only where one exists
         (fields=…,state,state_date dense; json rows: state, state_date); /trees/taxa columns state, state_date and
         filter &state=logged | any; /history versions carry state (null = taken back) + state_date.
  Same tree — several apices on one broad crown (beech, oak, old lime): flag the EXTRA top, name its tree   #same-tree
       POST /api/v1/flags {{"tree_id":"t_…" | "lon":…, "lat":…,          the extra top — the LOWER one
                           "layer":"trees", "claim":"spurious", "observed":{{"h_m":24.5}},
                           "expected":{{"absent":true, "hint":"crown", "of":{{"tree_id":"t_…" | "lon":…, "lat":…}}}},
                           "reporter":"…", "source":"…"}}
       An ordinary spurious flag (fold, tally, "retract": true — no expected needed to retract — status, reads), plus:
         of      must name one of our apices other than the subject, ≤ 25 m from it; tree_id wins over lon / lat.
                 Else 400 {{error, reason:"bad_of"}}. A subject that is no apex of ours → 404 {{reason:"no_apex"}}.
                 An "of" that is itself somebody's extra top is replaced by its root (answer crown.rebound:true); a
                 loop (A of B, B of A) is a bad_of. Roots are resolved again on every read — no chains, ever.
         answer  the flag answer + crown:{{of:{{tree_id?, lon, lat, x, y}}, dist_m, rebound?}}; warnings[] says so when
                 the subject is the taller one. tree_id is there when you sent it or the tree was reported by id;
                 x, y = EPSG:3035 integer metres = the x / y columns of /trees/bbox (join key).
         rows    one flag row and one /flags subject row PER EXTRA TOP (several tops in one res-12 cell stay apart;
                 same cell id, own lon / lat): expected.spurious = {{absent, hint:"crown", of:{{tree_id?, lon, lat, x, y}}}},
                 the same place "linear" is. We keep the top's h_m and crown_m2 in observed.
         serve   /trees/bbox realistic=1 drops the extra top under the rule of every reader-flagged apex (open or
                 confirmed, one reporter is enough, at once — see Caching there; `rejected` brings it back) and adds its crown_m2 to
                 the parent's row — while the flag was made against the epoch being served. realistic=0 = raw.
         shown   a merged top is not lost: realistic=1 answers carry a block next to user / added / reported, only
                 when the bbox + height window has one —
                   columns: merged:{{lon[], lat[], h_m[], crown_m2[], x[], y[], of_x[], of_y[], of_i[], n[], against[]}}
                   json / geojson: merged:[{{lon, lat, height_m, crown_m2, x, y, merged:true, of:{{x, y, i}}, n, against}}]
                 x, y = the top; of_x, of_y = its tree (root); of_i = that tree's row in THIS answer (null when it
                 is outside the bbox / window / limit); h_m, crown_m2 = the top's own (the tree's crown_m2 already
                 includes it); n = reporters who said "same tree", against = reporters who said it is not.
                 Draw it as a secondary top tied to its tree; never count it as a tree (count excludes it).
         correct your own flag: "retract": true (above). Somebody else's: say the top IS a tree of its own —
                   POST /api/v1/flags {{"lon":…, "lat":… (the merged top), "layer":"trees", "claim":"looks_right", "reporter":"…"}}
                 → 201 + crown:{{against:true, x, y}}. The top stays merged only while n > against (a tie gives the
                 tree back: when people disagree the product stands) or a moderator confirmed the merge. Take the
                 objection back with the same body + "retract": true. Both show on the next /trees/bbox request.
         use     the pairs are the label set for over-segmented crowns (apex finder tuning), as "linear" is for chains.
  Note — a comment on a tree: "note": "≤ 4 500 chars" (limits.note_chars) on any tree report (claim tree: species / dbh_cm / h_m /    #tree-note
       state; claim missing). Longer is cut (tree.warning). Stored per version, shown publicly, no personal data.
       Identity + note and nothing else is a report of its own: 201 tree{{…, note, op:"note"}}; the identical note
       again → 200 folded. One note per reporter per tree (a new one replaces yours); the tree shows the NEWEST.
       Take it back: {{…identity…, "note": null}} → op:"unnote" (species / measures / state stay): 201 | 200 folded
         (already taken back) | 403 not_yours (you left none) | 404. "retract": "last" right after undoes it as any
         version; "retract": true takes it with everything else of yours. Next to other fields, "note": null clears
         yours if there is one and is ignored otherwise (never a 403).
       Read: /trees/taxa/history versions carry note (null = taken back); /trees/bbox "user" / "added" / "reported"
         gain note:[…] only where one exists (fields=…,note dense; json rows: note); /trees/taxa has a last column
         note; tree{{}} answers carry note. notes=0 drops them on all four, as on /flags. A tree with only a note is
         listed (taxon null, n 0). Imports: send what a file carried beyond the known fields as plain text
         ("key: value · key: value") — we do not parse it.
  Batches {{"reports":[…]}} ≤ 50 → 201 {{results:[{{…, "http": 201|200|4xx}}…], count, errors}} — results[i] answers
       reports[i] (input order, always the same length); EVERY item carries "http"; tree reports carry tree{{…}},
       flags carry id + tally (an add, claim "missing", carries all three); a failed item is {{error, http, …}} and
       does not fail the others.
  Reporter keys (optional, recommended): POST /api/v1/flags/token {{"name":"<app, organisation or handle>"}}
       → 201 {{reporter_key:"trk_…", holder:"<name>~<4 hex>", daily_cap}} — anyone may ask (≤ 20 keys per client per
       day); shown once, we keep only its hash. One key per app (tell users apart with "reporter"), or one per user /
       device. Send it as header `X-Reporter-Key: trk_…` (or `Authorization: Bearer trk_…`, or body
       "reporter_key"; a batch item may carry its own). Keyed reports are attributed (`by` in /history = holder),
       `reporter` ids are namespaced to the key and no longer depend on the network you post from, daily cap
       4 500 per key, as without one. Holders without "~" are organisations we verified (cap 20 000 —
       ask us). Wrong key → 401. The key works for every POST /api/v1/flags, not only trees.
  Accounts (verified holders only — keys without "~"): link your users' reports to YOUR account id without
       telling us who they are. Send a pseudonym (a keyed hash of your account / subscription key id, constant per
       account, 16–80 chars [A-Za-z0-9_.:-], never an e-mail) as header `X-Reporter-Account` or top-level body
       "account" on POST /api/v1/flags, next to the usual "reporter". We keep only a salted hash of it, scoped to
       your key; the response carries account: "linked" (or "not_linked" + account_warning — the report is stored
       either way). One call links everything that reporter id sent before and sends later; repeat freely.
         GET    /api/v1/flags/account?account=<pseudonym>[&since=<unix>&until=<unix>]   (X-Reporter-Key)
              → {{linked, reporters, reports, tree_versions, species, measures, added, retracted, trees, flags,
                 first_ts, last_ts}} — counts only (reports = tree_versions + retracted + flags), no-store
         DELETE /api/v1/flags/account?account=<pseudonym>  → {{unlinked: n}} — erases the link; reports stay, anonymous
       Without a verified key: POST ignores the field (account_warning), GET / DELETE → 403.

  Position frames (KGs whose tree positions we corrected after you downloaded them)        #position-frames
       /trees/bbox carries top-level "frames": {{"<kg>": "p-5+5"}} ONLY for such KGs (absent = never moved). Keep it
       with your copy and echo it on every report as "frame": "<token>" — or send "as_of": <time of your download,
       ISO | epoch s>. Without either we decide from the coordinate / tree_id itself (it names an apex in one
       frame only) and from your recent reports. A report from an older copy is filed on the SAME tree at today's
       position: the answer carries frame{{frame, sent, by: frame|as_of|exact|history, moved_m:[dx,dy] (EPSG:3035),
       tree_id?}} (inside tree{{}} for tree reports, top-level for flags) + subject / tree at the position filed —
       re-fetch /trees/bbox for those KGs. frame.ambiguous = both frames fit, taken as today's (hint says how to
       correct). Added trees, claim "missing" and points on no apex are real-world positions and never move.
       Before a bulk import: POST /api/v1/trees/frame {{"points":[[lon,lat]…] (≤ 20000) | "tree_ids":[…]}} →
       {{kgs:{{"<kg>":{{frame: which frame your file is in, current, stale_hits, current_hits, confident}}}}}};
       GET /api/v1/trees/frame → every KG that moved {{frame, stale, moved_m, from, until}} + frames_rev.
       /trees/taxa carries frames_rev: when it changes, positions of old rows moved without a new rev → re-read
       from since=0 once. What we did per KG is public: GET /api/v1/flags?source=auto-shift&group=report
       (claim misplaced, expected{{applied, moved_m, frame, since}}); a rejected one is switched off again.
       A KG can be moved IN PART (frame entry / flag carry partial:true; expected.moved_tiles = EPSG:3035
       [x0,y0,x1,y1] of the processing tiles whose trees / structures moved): same token, same answers — a stale
       position outside those tiles is today's position and is filed unmoved.

  Read back — cheapest first:
  1. /api/v1/trees/bbox grows ONLY where something was reported (untouched KGs: byte-identical, 1-day cache;
     touched KGs: ETag carries the newest revision, max-age 300):
       top-level "rev" (format=columns | json; absent = nothing reported in these KGs = 0): the tree revision this
                        body reflects — start /api/v1/trees/taxa?since=<rev> from it, no since=0 round needed
       format=columns → "user": {{i:[row index…], taxon:[… | null], n:[…], v:[…][, h_user_m:[…], dbh_cm:[…], tree_id:[…]]}}
                        "added": {{lon, lat, h_m, taxon, n, v[, dbh_cm, client_id]}}       (trees people added)
                        "reported": {{tree_id, lon, lat, h_m, taxon, n, v[, dbh_cm]}}     (inventory trees reported by
                        id that this endpoint has no apex for)
                        fields=…,taxon,h_user_m,dbh_cm,tree_id give dense columns (null where unreported)
       format=json | geojson → reported rows carry taxon, taxon_n, taxon_v[, height_user_m, dbh_cm, tree_id]; top-level
                        "added": [{{lon, lat, height_m | null, taxon, taxon_n, taxon_v, added:true[, dbh_cm, client_id]}}],
                        "reported": [{{tree_id, lon, lat, height_user_m, taxon, taxon_n, taxon_v[, dbh_cm]}}]
                        (never mixed into trees[]).
     tree_id appears on a row once the tree was reported by id. Existing fields are unchanged (`species` stays our
     model class). Added / reported trees fall into the height window by h_m (3 m when none was given).
  2. GET /api/v1/trees/taxa?bbox=w,s,e,n | kg=63349 | (nothing = national) [&since=<rev>][&limit≤5000]
       → {{rev, since, fields, order:"rev_asc", columns:{{lon, lat, taxon, n, v, rev, added, h_m, dbh_cm, tree_id,
          client_id, state, state_date, note}}, count, truncated, next_since?}} — poll with since=<last rev>: only trees changed after it
       (a row with taxon, h_m, dbh_cm, state, note all null and added 0 = drop it). ETag → 304, max-age 30.
  3. GET /api/v1/trees/taxa/history?tree_id= | client_id= | lon=&lat= → {{tree, kg, dist_m, versions:[{{v, rev, ts,
       op: species | add | retract | moderated, taxon?, h_m?, dbh_cm?, measured_at?, dbh_method?, h_method?,
       vitality?, status?, note?, tree_id?, by?, source?, epoch?, hidden?, masked?}}]}} — every version of one tree, with its metadata
       (hidden / masked:"taxon" = kept, set aside by moderation: it does not count in the current answer).
  GET /api/v1/trees/taxa/dict → {{rev, fields:[taxon, de, en, class, rank, codes, alt], taxa:[[…]…], classes, accepts,
       limits, match, metadata}}   (~280 trees of Austria: forest, street / park, orchard; max-age 1 d, ETag, ~11 kB gzip)
       Columns are only ever appended — read by index 0–3 or by `fields`. `rev` changes with any dictionary change.
         taxon  accepted scientific name = the key every report is stored and served under (hybrids: "Tilia x europaea")
         de     the one name most used in Austria (Weißkiefer, Zirbe, Latsche, Zwetschke, Marille); genus rows read
                "Eiche (Gattung)"            en  the one common English name
         class  our model class (15: alder ash beech birch broadleaf conifer fir fruit larch maple oak pine poplar
                spruce willow)
         rank   1 = most frequent tree in Austria, dense, no ties (forest species by ÖWI share, street / park trees by
                Baumkataster counts, orchard trees between); a genus row follows its most frequent species; the two
                group rows Coniferae / Magnoliopsida come last. Rows are served in rank order.
         codes  short codes, most used first: forestry abbreviations (Fi, Ta, Lä, WKi, SKi, Zi, Dgl, Bu, HBu, SEi, TEi,
                Es, BAh, SAh, FAh, SEr, GEr, WLi, SLi, As, Rob, EKa, RKa, Kir, Nu, Elsb …; genus: Ei, Ah, Bi, Er, Pa,
                Wei, Li, Ul), then the EPPO code (PIEAB, FAUSY; genus 1QUEG). May be empty.
         alt    further names in any language: regional German (Föhre, Arve, Legföhre, Vogelbeere, Akazie, Espe,
                Holler, Maroni), other English names, scientific synonyms (Alnus viridis, Platanus x acerifolia,
                Torminalis glaberrima, Picea excelsa). May be empty.
       No value of taxon / de / en / codes / alt belongs to two rows (plain Kastanie = Rosskastanie, Ki = Kiefer,
       Kir = Kirsche, Eiche / Ei = the genus Quercus, Fichte / Tanne / Buche / Lärche / Esche = the one species).
  RESOLVER — how `species` of a report is read. Case, diacritics, ß/ss, ä/ae (and plain a), ×/x, hyphens, dots and
       spaces do not matter. First hit wins; the answer always carries the canonical `taxon`:
         1. exact taxon / de / en / codes / alt value          "Fi", "PIEAB", "Rottanne", "norway spruce", "Weisskiefer"
         2. Latin abbreviation matching exactly ONE listed species (not listed in the dictionary — compute them the
            same way client-side): genus prefix + epithet prefix ("P. abies", "Pic. abi.", "Quercus ro"), or n+n
            letters for n = 2, 3, 4 ("PiAb", "PicAbi", "PiceAbie"); a bare genus → its genus row. Several species
            match ("PrSe") → 400 {{reason:"ambiguous", did_you_mean:[… by rank]}}
         3. a well-formed scientific binomial we do not list → stored as written + tree.warning (one letter off a
            listed name is treated as a typo → 400 + did_you_mean)
         4. anything else → 400 {{error, did_you_mean:[≤ 5 taxa, best match first, ties by rank]}} — near-misses by edit
            distance ≤ 1 (≤ 2 from 7 characters), then names starting with / containing the input
  GET /api/v1/trees/taxa/top[?bbox=w,s,e,n][&limit=12 (≤ 50)]   what is used here — for "first proposed" (max-age 60)
       → {{rev (dictionary), tree_rev, named:[[taxon, n]…], classes:[[class, n]…], apexes, approximate,
          scope:{{named:"bbox"|"national", classes:"bbox"|"national"}}}}
       named = trees people named inside the bbox, by count (ties by rank); classes = our model class of the apexes
       ≥ 3 m in the bbox (tallest 20 000 counted — `approximate` when there are more; a bbox over 0.01 deg² gets the
       national tally, see scope). No bbox → national: every named tree, and a sampled class tally of the corpus.
       The model class is a coarse hint (mostly spruce / pine / larch) — rank a class's taxa up, do not show it as fact.
       Suggested order for a species box: named in view → the reader's own recent picks → rank.

"""

LLM_TXT = f"""# srtm-lidar-at — what the LiDAR + satellite segmentation learned about any place in Austria (public API)
base: {BASE}      docs: /api/v1/docs/llm.txt (this file)      method: /api/v1/docs/method      licence: /api/v1/license      stage: alpha
JSON, CORS *, gzip, ETag + Cache-Control. No key, no login. Please keep ≤ 5 req/s sustained per client.
alpha = field names and limits may still move between epochs; read meta.* and /api/v1/status rather than hard-coding.
@@COVERAGE@@

## What this is — and is not

We segment the whole of Austria (7 850 Katastralgemeinden, KGs — see §KG universe) from BEV airborne-laser
DTM/DSM 1 m, BEV orthophotos 0.2 m, Sentinel-2 NDVI/phenology, Sentinel-1 SAR, ESA WorldCover
and Hansen forest change into about 30 object types (tree, shrub, grass, hedge, water, roof, road,
parking, crop, orchard, vineyard, garden, bare_soil, rock, glacier, mast, wind_turbine, …).
This API answers "what is the landscape like HERE?" for a bbox, a point or a KG code:
  · terrain: elevation, slope, aspect, terrain class (25 m DTM grid)
  · land cover: class shares, dominant type, natural / impervious / woody shares, canopy cover
  · trees: QA-filtered apex positions + heights (realistic giants only), tall man-made landmarks
  · built-up: LiDAR-measured structure heights / storeys / roof form at centroid points
  · forest loss by year (Hansen GFC), KG coverage + product readiness
  · cells: H3 res-12 (~300 m²) grid of everything above + every tree apex and structure (#cells)
  · hillshade / slope XYZ tiles for a map background
  · flags: tell us when any of the above looks wrong, per cell / point / KG (#flags)

Everything is keyed by bbox, point or KG code only — no property-register identifiers
of any kind, no vector outlines of lots or buildings. Clients that hold their own vector
geometry ask us about the bbox / representative point of each feature.

Everything is served from a pre-built index + 25 m grids on this host (5–150 ms). There is no
on-demand raster access: a KG that the fleet has not processed yet answers ready:false /
HTTP 202 with retry_after_s — repeat later, don't poll in a loop. Coverage: /api/v1/status.

## How the data was made

For each of Austria's 7 850 cadastral municipalities we combine three kinds of public data: the national
airborne laser scan (LiDAR; terrain and surface models at 1 m, three editions), the 0.2 m aerial
orthophoto in colour and near-infrared, and satellite time series (Sentinel-2 greenness, Sentinel-1
radar, ESA WorldCover, Hansen forest change). Each municipality is processed in overlapping 1.5 km tiles:
a graph-based segmentation (Felzenszwalb, followed by region merging) groups neighbouring pixels of
similar height, colour and texture into objects, and a machine-learning classifier (gradient-boosted
decision trees) assigns each object one of about 30 landscape types, such as tree, grass, crop, roof,
road, water or rock.

Trees. Individual trees are detected as local maxima of the canopy height model (surface minus terrain,
lightly smoothed); the search window widens with tree height and the minimum height is 3 m. Each apex is
placed at the centre of the highest 1 m pixel of its crown, so within about half a metre of the true top,
and tops that the laser model blurs together inside closed canopy are added from bright spots in the
near-infrared photo. A watershed segmentation then gives every apex its crown, and a surface test removes
roofs, masts and other man-made peaks. The crown is reported as a surface, the area of its watershed
region in m²; a crown ring drawn from the crown diameter is therefore the circle of equal area, not the
real outline. The colour-infrared (CIR) orthophoto adds a greenness index (NDVI) per crown, from which we
derive a vitality class and a coarse conifer species hint.

Cells and change over time. Land-cover shares, heights and every tree apex are summarised on H3 hexagons
(cells) of about 300 m², and live BEV cadastre tiles are used only as context while the model runs. Laser
scans and photos were flown in different years, so every cell carries the real flight year of its newest
and its oldest scan. Their difference is reported twice: as change in object height above ground and as
change in the terrain itself. From it, objects are labelled tree loss (canopy gone, terrain unchanged),
construction (a new non-vegetated height gain) or excavation / fill (terrain lowered or raised). Where a
place was not re-flown between editions, both editions hold the same scan and the difference is zero: that
is no evidence of change, not evidence of no change.

Using the height change (dh_m, dtm_m). The row value is never zeroed, null-coded or flagged where a place
was not re-flown; the gate is the pair of flight years: a change can only show where
als_year_newest > als_year_oldest (both != 65535). Measured on the national res-10 sample (5.6 M observed
cells, 2026-11-24):
  not re-flown (75 % of cells): dh_m is exactly 0 in 99.3 %, p95 = p99 = 0 m, beyond ±2 m in 0.08 %
    (3 428 sampled cells: 32 % lie within 300 m and 67 % within 1 km of a flight-block edge, against 6 %
    and 20 % of all such cells, and 85 % sit in blocks flown 2016–2020 — consistent with generalised
    block outlines giving a re-flown cell the neighbour block's year; the rest is unexplained).
    dtm_m: p99 = 0 m; the same holds in the blocks BEV lists as "DTM 2019, DSM older". A ±2 m threshold is far above this; but 0 here means "not measured again".
  re-flown (25 %; years apart: median 12, 5th–95th percentile 6–15): p95 |dh_m| = 7.5 m; 25 % of cells
    rise >= 2 m and 8 % drop >= 2 m. Under canopy (crown cover >= 25 %) 55 % rise >= 2 m: that is tree
    growth, so a rise alone does not show a new structure; outside canopy 4.7 % rise, 6.4 % drop.
  Flight-year ranges (fixed 2026-11-24, rule ar3): BEV's newer block list merges some campaigns into one
    block with a year range ("2010-11", "2008-12", "2019-2020"), the older list names single years. We took
    the last year of the range, so 8.7 % of cells (7 400 km²) showed a 1–4 year gap although both editions
    hold the same scan (dh_m 0 in 99.4 %). Now als_year_newest = als_year_oldest when the old year lies
    inside the range. Only the 1 889 bins (0.025°) this touches get a new generation; reflown_share per KG
    is recomputed. Until your copy of a bin has the new generation, treat newest − oldest = 1 and the pair
    2008 / 2012 as not re-flown.
  Machine-readable (≈ 2 KB, ETag): GET /api/v1/cells/als → {{gate, measured{{not_reflown, reflown}}, range_rule{{id,
    healed, bins{{bins_touched, bins_current, bins_pending}}, pending{{i[], j[]}}, sample_r10{{gen, current}},
    until_healed{{treat_as_not_reflown_pairs_oldest_newest}}}}, bulk}}. Poll it at most every 10 min while
    healed is false; re-pull only blocks whose generation changed.
  Bulk pull of the three columns: /api/v1/cells/sample?res=10&format=bin&fields=dh_m,als_year_newest,
    als_year_oldest (Austria, 5.7 M rows, ≈ 1.2 MB zstd); the same fields= on the 0.1° blocks or the
    0.025° bins for every res-12 cell; /api/v1/cells?…&format=columns|csv for a bbox.

Quality control. Before upload every product passes checks of the document, the GeoPackage (integrity,
layer inventory, no cadastre layers), label consistency and registration against its neighbours. After the
national run, detectors compared products with each other and with the BEV source; every finding sits in
one ledger per product, tile and fault class (build 2026-11-24: 11 765 rows handled, 1 741 open, of which
1 369 are tiles of partly shifted municipalities not yet measured). Faults are corrected when the data is
read; the published files stay as they are:
  - position: rasters of some upgraded products sat 5 m off. Trees and structures of 289 municipalities
    are moved back as a whole and of 136 tile by tile (/api/v1/trees/frame); the 25 m grid of 411 products
    is re-registered, 161 products with mixed tiles are blended and still open;
  - terrain: 77 stale tiles were rebuilt from the BEV source or reprocessed, 586 tile edges with a
    terrain step were checked;
  - straight chains of small false "trees" are hidden apex by apex in 1 755 municipalities, each run
    with a public flag;
  - trees: the default /trees/bbox set drops roofs, masts and implausible apices; an apex in the overlap
    of two products is counted once; 0.35 M apices that fell outside the cells of their file were added
    back as system-added trees;
  - heights on cliffs: a tree height is surface minus terrain at the crown top. Where a crown overhangs a cliff or
    a gully, the terrain there is the foot of the rock and the height contains rock. Nothing is deleted or
    corrected; every tree carries a class instead (next paragraph);
  - one product with mixed-up labels was reprocessed; 5 products with a missing layer were repaired
    (such a product carries the version suffix -partial until then).
Tree height risk (rule {_ts.RULE_ID}). Three fields per tree on /api/v1/trees/bbox:
  h_risk          low | medium | high; null = terrain unknown, not rated
  h_up            conservative height in m, NOT the true height: it reads too low on ordinary slopes (typically 1-3 m)
                  and must not replace height_m; null = not rated
  h_risk_source   cell_slope | dtm_1m, how the class was found:
  cell_slope (every tree): 90th percentile of the 5 m terrain slope in the tree's res-12 cell (cells field
    slope_p90). high from {_ts.T_HIGH} deg, medium from {_ts.T_MED} deg, else low. h_up = height minus the median height error at that slope.
  dtm_1m (where the 1 m terrain model was read at the apex: trees >= 3 m in cells with slope_p90 >= {_ts.WIDE[0]} deg; it overrules cell_slope): 1 m terrain model
    around the apex pixel. loss = highest terrain closer than 4 m minus terrain at the apex; range4 = highest minus lowest
    terrain closer than 4 m; slope15 = slope of the plane fitted within 15 m; h_up = height minus loss.
    high: loss > 8 m or range4 >= 14 m or slope15 >= 65 deg. medium: else loss > 5 m or slope15 >= 52 deg. low: else.
  height_m stays the measured value and trees are never removed for this. Trees rated high count as trees, but by default they are
  left out of tallest, height bands, at_least and of counts inside a height window (/trees/stats, /trees/stands, /trees/summary,
  /trees/hexes, /stats/unit, /landscape); each answer says how many (left_out_high_risk; trees_high_risk_n on
  /stats/unit) and include_high_risk=1 puts them back. /trees/bbox lists every tree; include_high_risk=0 leaves them out there.
  Limits: the thresholds are a heuristic, not calibrated on trees measured on the ground. high means "do not trust
  this height", not "no tall tree": a real tall tree on a cliff is rated high too. low is no accuracy statement.
  Cells, bins and blocks: tree_h, tree_h_max and canopy_h_* keep every raw height. The class of all trees in a cell follows from the
  slope_p90 the row already carries; /api/v1/trees/slope-risk gives the thresholds and the measured trees >= 45 m that differ (lower ones: h_risk of /trees/bbox)
  (/api/v1/cells JSON has it as trees.h_risk, from cell_slope alone). Set a report (source auto-slope) right with POST /api/v1/flags.
  Live check: these measurements cover all of Austria once /api/v1/trees/slope-risk has exceptions.min_height_m; border trees are in the
  national figures once /api/v1/trees/stats has border_trees = true. h_risk is part of the /trees/bbox ETag, but a browser keeps an
  answer up to a day: fetch with cache: 'no-cache' (304 when unchanged) or a new query parameter where the class must be current.
  Age is a different matter: a tree can be right for its flight year (als_year on each tree) and be gone today.
Height mosaic (/api/v1/trees/mosaic): Height mosaic shows whether tall and short trees stand side by side or neighbours are
  equally tall. It describes the structure of a forest, not its age. It is computed from the detected trees, so it depends on
  how well the laser flight resolved them. Checked nationally on 942 border sections (5 km) between flight years, comparing
  forest of the same altitude (within 100 m) and stand height (within 2 m) up to 500 m on either side, against the same
  borders shifted into forest of a single flight: no average step (0.00 on the log2 scale), but a larger spread (rms 0.39
  against 0.29). So a flight border typically adds a difference of about 20 %, up or down. Jumps by a factor of 2 or more: 22
  sections, about 4 expected by chance, most of them in and south-west of the Wienerwald and near Wiener Neustadt. The flight year does not tell
  which side reads high.
  Nothing is corrected; als_year is published beside the value. Compare across a flight border with care.
What we do not have: field-measured ground truth. The classifier was trained on labels from the cadastre
land-use map, OpenStreetMap and INVEKOS field parcels, and no accuracy figure per class is published.
Stage: alpha. Report errors per cell, point or municipality with POST /api/v1/flags; reports are public.

Stable links: this section = /api/v1/docs/method (text), /#how-made (HTML).

## Keys and conventions

  bbox            west,south,east,north in WGS84 degrees (lon first). Also accepted:
                  west=&south=&east=&north= (aliases minlon/minlat/maxlon/maxlat) or
                  lon=&lat=[&radius_m=15] for a point. Max 0.03 deg² (~25 × 10 km) — tile bigger
                  viewports. Austria only (lon 9–17.6, lat 46–49.2).
  kg_code         5-digit Katastralgemeinde (KG) code ("63349") — the unit we process by.
  heights         metres above ground (nDSM) unless *_elev_* (metres a.s.l., DTM).
  fractions       0..1 shares of the bbox area; *_pixel_share are 1 m-pixel shares inside the
                  25 m cells (finer than the dominant-class shares).
  ready           false → nothing processed here yet (fleet is working through all KGs);
                  resolution: "25m" (product ≥ 2.1 grid) | "kg" (older product: KG averages).
  Every response: meta{{service, license, attribution, docs, duration_ms}} + headers
                  X-Data-Attribution and Link: <…>; rel="license". Keep them with the data.
  ?pretty=1       indents JSON. Errors: {{"error": "…"}} with 4xx/5xx.

## The one call: GET /api/v1/landscape   (alias /api/v1/context)

  GET /api/v1/landscape?bbox=15.084,47.064,15.088,47.068
  GET /api/v1/landscape?lon=15.0857&lat=47.0665&radius_m=20
  GET /api/v1/landscape?bbox=…&include=trees,landmarks&tree_limit=50

  → {{bbox, ready, resolution, fine_grid_complete, product_versions,
      kgs[{{kg_code, kg_name, gemeinde_code, gemeinde_name, processed, product_version,
            generated_at, updated_at, quality_grade, grid25}}],
      coverage{{kgs_total, kgs_processed, kgs_grid25, cells_25m, cells_valid, point_sampled}},
      terrain{{elevation_min_m, elevation_max_m, elevation_mean_m, elevation_range_m,
               slope_mean_deg, slope_max_deg, aspect_deg, aspect (N…NW),
               terrain_class flat|gentle|moderate|steep|very_steep, resolution_m, source}},
      landcover{{fractions{{type: share}}, dominant_type, dom_terrain, natural_fraction,
                 impervious_fraction, woody_fraction, woody_pixel_share, tree_pixel_share,
                 canopy_pixel_share, source}},
      trees{{count_sampled, height_max_m, height_mean_m, tallest[{{lon, lat, height_m,
             crown_d_m, confidence}}], dropped_qa, note}},
      buildings{{count, height_max_m, stories_max, roof_pitched_share, note}},
      landmarks[…]            (only with include=landmarks)
      forest_loss{{by_year{{"2015": px, …}}, since_2020_px, resolution:"kg", unit}},
      missing{{block: reason}}, retry_after_s (when not ready), meta}}

  dom_terrain = the dominant NATURAL cover (skips roof/road/parking/…) — use it as the ground
  colour of a lot; dominant_type may be "roof" for a built lot. Cells are area-weighted, so a
  30 m lot straddling four cells gets a proper mix. Blocks fail independently (missing{{}}).
  include= defaults to trees,buildings; landmarks must be asked for.

## Trees, landmarks, buildings (points in a bbox)

GET /api/v1/trees/stats[?include_high_risk=1]  how many trees: the national summary (≈2 KB gz, max-age 3600)
    {{border_trees (true = trees near municipality borders that only a neighbour's file holds are counted), apices, left_out_high_risk, high_risk_at_least[12], height_bands[{{band, min_m, max_m, apices, share}}], at_least[{{min_height_m, apices}}],
     area_km2, apices_per_ha, forest_cover_km2, by_elevation[{{elev_min_m, elev_max_m, area_km2, apices,
     apices_per_ha, share_ge_30m, height_mean_m_approx}}], by_state[{{state_code, state_name, kgs, apices}}],
     accounting{{stored_raw, border_duplicates, hidden_by_realistic_filter, added_trees}}, tree_segments,
     gen, built_at, definitions}}
    height_bands / at_least / the height columns of by_elevation leave out the left_out_high_risk trees whose height is
    unreliable on cliffs (h_risk high, /docs/method); apices counts them.
    apices = realistic apices h ≥ 3 m = exactly what /trees/bbox returns by default, every apex counted
    once (border cells deduplicated). A summary of /api/v1/cells/national (tree_n / tree_hh), same gen —
    nothing stored twice. For any other area use the same columns: res-8/9 rows of /cells/national, or
    tree_h lists of the cells bins; per KG: vegetation.tree_apices on /api/v1/kg/{{code}}.
@@TREES@@
    (generated from the endpoint, refreshed ~10 min). tree_segments (163 M) is NOT a tree count: segmentation polygons,
    summed over overlapping KG product bboxes.

GET|POST /api/v1/trees/stands                ranked tree stands: "where are the densest stands of trees ≥ 40 m"
GET|POST /api/v1/trees/summary               height-band tree summary of any area — or 500 areas in one POST
GET|POST /api/v1/trees/hexes                 tree columns per H3 hexagon (res 5..10) of an area, for maps / joins
    One national index: every H3 **res-10** hexagon (~1.5 ha, a forestry stand; 4.75 M of them) holding ≥ 1
    realistic apex, with its apex count per 5 m height band, tallest / mean height, mean elevation, KG.
    Built in the same pass as /api/v1/cells/national from the same apices (the default /trees/bbox set,
    each apex once, exact heights) — band totals equal /api/v1/trees/stats apex for apex, same `gen`;
    rebuilt with it (daily when the corpus moved); ETag changes with `gen`. Answers in 5–150 ms, max-age 3600.
    Heights: band edges 3, 5, 10, 15 … 55 m (the tree_hh bands); min_height / max_height snap down to an edge.
    Heights that are unreliable on cliffs (h_risk high, /docs/method) are left out of min_height / max_height windows, bands, at_least
    and tallest_m (null when nothing else is there); left_out_high_risk says how many, include_high_risk=1 puts them back. trees_all, density
    and mean height keep every tree.
    AREA (all three endpoints, AND-combined; none = Austria). Query args or the same keys in a POST JSON body:
      h3=<cell>,<cell>…   H3 cells of ANY resolution, mixed / compacted sets welcome (≤ 20,000). Res ≤ 10:
                          exact hierarchy roll-up (two binary searches per cell — the fast path; use it when
                          your own layer is H3). Res 11–15: the res-10 parent.
      geometry={{GeoJSON Polygon|MultiPolygon}}   POST only; hexagon centre inside (≤ 50,000 vertices) —
                          Natura 2000 sites, municipalities, catchments.
      bbox=w,s,e,n · kg=<5-digit code> · state=<1..9>   (kg/state = the KG whose product serves the hexagon)
    /trees/stands?[min_height=40][&max_height=…][&sort=density|count|tallest|mean_height|share][&limit=20 ≤500]
                 [&separation_m=262][&elev_min=…][&elev_max=…][&min_trees=…][&bands=1][&boundary=1] + AREA
      {{min_height_m, max_height_m, sort, separation_m, matched{{hexes, trees, area_ha, left_out_high_risk}}, count, gen, built_at,
       stands[{{rank, h3, lat, lon, trees, per_ha, trees_all, tallest_m, mean_height_m, elev_m, area_ha, kg,
               kg_name, gemeinde, state, ring{{trees, per_ha, tallest_m}}, bands?[12], boundary?}}]}}
      trees = apices in the height window, trees_all = all apices ≥ 3 m; share = trees / trees_all
      (share / mean_height default to min_trees=30). ring = the hexagon + its 6 neighbours (≈ 10 ha):
      high ring.per_ha = a stand, low = an isolated clump. separation_m: a hexagon closer than this to a
      better-ranked one is skipped, so the list is N distinct places (0 = raw ranking).
      Drill down: /api/v1/trees/bbox or /api/v1/cells with the stand's h3 / lat, lon.
    /trees/summary?[top=0 ≤50][&min_height=3][&sort=…] + AREA      one area
    POST /trees/summary {{"areas":[{{"id":…, "h3":[…] | "geometry":{{…}} | "bbox":[…] | "kg":… | "state":…}}, … ≤500], "top":3, "min_height":30}}
      {{edges_m, areas[{{id, hexes, stocked_ha, trees, per_stocked_ha, at_least[12], bands[12], left_out_high_risk, high_risk_at_least[12], mean_height_m,
        tallest{{h3, lat, lon, tallest_m, kg, kg_name}}, elev_m{{min, mean, max}}, top_stands?[…]}}]}}
      stocked_ha = area of the hexagons holding trees (not the area of your polygon). at_least[b] = apices
      ≥ edges_m[b]. An empty area answers {{hexes: 0, trees: 0}}. ~1 ms per H3 cell set, ~10 ms per polygon.
    /trees/hexes?[res=10][&min_height=3][&max_height=…][&bands=1] + AREA   (≤ 20,000 hexagons per call)
      {{hex_res, count, trees, columns{{h3[], trees[], trees_all[], tallest_m[], mean_height_m[], elev_m[],
        stocked_ha[] (res < 10), high_risk[], bands[][12]?}}}}   sorted by H3 id; res 5..9 = exact roll-up of the res-10 rows.
    /trees/hexes?res=9&format=bin      ALL of Austria in one body (no area, no cap; ~770 k rows, 12 MB gzip):
      NEX1 exactly like /cells/national — "NEX1" · u32 header length · JSON header · columns back to back:
        id       u64  delta-coded (header.ids = "delta_u64": cumulative sum → ascending res-9 ids)
        trees    u32  apices h ≥ 3 m
        tallest  u8   × 0.25 m (the stored apex step — equals trees.tallest_m of /stats/unit?h3=<id>, border trees aside)
        h_sum    u32  × 0.25 m, Σ of the exact apex heights → mean_m = h_sum × 0.25 / trees (exact; round to
                      1 decimal half up = trees.height_mean_m)
        bands    u16 × 12  apices per band, header.bands = ["3_5", … "55_up"], sum + high_risk = trees
        high_risk    u16  apices whose height is unreliable on a cliff: in trees and h_sum, not in bands / tallest
        tallest_all  u8   × 0.25 m, tallest with them (tallest = 0: the hexagon holds only such trees)
      header: {{kind:"tree_hexes", res, n, gen, built_at, columns[{{name, dtype, bytes, scale?, shape?}}], edges_m,
      bands, trees_total, h_sum_total, high_risk_total, bands_saturated}}. ETag + X-Stands-Gen (= X-Cells-Gen of /cells/national
      of the same build: bands == tree_hh − tree_hh_high there, row for row); If-None-Match → 304; rebuilt once a day.
      res=10 is not offered as one body (55 MB) — use the JSON form per area.

GET|POST /api/v1/trees/mosaic                height mosaic (Höhenmosaik) + stand height, per ~8 ha of forest
    Height mosaic shows whether tall and short trees stand side by side or neighbours are equally tall.
    It describes the structure of a forest, not its age.
      mosaic    = semivariance of tree heights between trees < 8 m apart / variance of all heights in the stand.
                  Near 0: neighbours are alike (even stand, or separate blocks of equal height). Near 1: a neighbour
                  differs as much as any other tree of the stand. No unit, no training data, no classes, no score.
      stand_h_m = 95th percentile of the tree heights (0.5 m bins) minus the median height error at that slope, m
      als_year  = laser flight year at the cell. Detected trees depend on the flight, so compare places with their year in view
                  (what was measured across flight borders: /api/v1/docs/method).
    Trees = the default /trees/bbox set, h ≥ 3 m, each apex once, without h_risk high. One value per H3 res-11 cell
    (~50 m apart) from the cell + 3 rings (37 cells, ~8 ha), so neighbouring values share most of their trees.
    No value (null / no row, never 0) with fewer than 100 trees or 40 pairs, 30 % or more h_risk-high trees, mean slope_p90 ≥ 55°,
    stand_h < 6 m, less than 60 % of the window wooded (cells with canopy ≥ 10 %) or mean canopy < 30 %.
    /trees/mosaic?[res=11|10|9|8][&format=json|bin] + AREA (h3 | bbox | kg | state | POSTed geometry, as for /trees/hexes;
      ≤ 20,000 hexagons as json, ≤ 250,000 as bin). bbox / geometry = hexagon centre inside.
      res 11: {{hex_res, count, columns{{h3[], mosaic[], stand_h_m[], als_year[]}}, gen, built_at}}
      res 8–10: columns{{h3[], share[], mosaic_log2[], stand_h_m[], als_year[]}}: share of the res-11 children with a value,
        mean of log2(max(mosaic, 0.02)) over them (typical ratio = 2^mosaic_log2), mean stand_h, newest flight year.
    /trees/mosaic?res=8|9|10&format=bin      ALL of Austria in one body, NEX1 like /trees/hexes (ids delta_u64):
        share u8 /254 · mosaic_log2 i8 × 0.05 · stand_h u8 × 0.25 m · als_year u8 + 2000 (0 = unknown)
      format=bin with an area at res 11: mosaic u8 × 0.01 (cap 2.50) · stand_h u8 × 0.25 m (cap 63.5) · als_year u8 + 2000 (255 = unknown)
    ETag + X-Mosaic-Gen (= gen of /cells/national and /trees/hexes from the same build); If-None-Match → 304.
    /api/v1/cells/<res-12 id> carries the value of the res-11 cell around it: height_mosaic{{mosaic, stand_h_m, als_year, cell}}.

GET /api/v1/trees/bbox?bbox=…[&min_height=3][&max_height=…][&limit=2000][&realistic=1][&include_high_risk=1][&objects=trees|structures][&types=…][&format=json|geojson|columns][&fields=…]
    Tree apices, tallest first, from the NE cells corpus (EVERY apex h ≥ 3 m — a full inventory,
    meta.complete=true; ≤ limit, truncated:true when more exist). min_height / max_height form a
    half-open window min_height <= h < max_height, so adjacent bands (3–8, 8–14 …) partition the
    apices without overlap; meta echoes min_height, max_height, limit, max_limit.
    format=json (default): rows {{lon, lat, height_m, crown_d_m, crown_m2, species, vitality,
      ndsm_only, confidence, cell, kg_code, h_up, h_risk, h_risk_source, als_year}}; h_risk low|medium|high = can height_m be
      trusted on this terrain, h_up = conservative height (not the true one), als_year = flight year behind the height, null =
      unknown (all three: /api/v1/docs/method). include_high_risk=0 leaves the high ones out (left_out_high_risk). limit default 2000, max 20000 (400 above that).
    format=columns (bulk, ~6 B/apex gzipped): parallel arrays under "columns", same order
      (height_desc) → {{bbox, objects, format:"columns", fields:[…], order:"height_desc",
      columns:{{lon:[…], lat:[…], h_m:[…], crown_m2:[…]}}, count, truncated, dropped_qa, kgs, ready, meta}}.
      Default fields lon,lat,h_m,crown_m2 (structures: lon,lat,h_m,type). fields= picks from
      lon,lat,h_m,crown_m2,species,vitality,ndsm_only,cell,kg_code,x,y,h_up,h_risk,h_risk_source,als_year,taxon,h_user_m,dbh_cm (structures: lon,lat,h_m,type,
      h_robust_m,area_m2,confidence,dh_m,cell,kg_code,x,y). lon/lat rounded to 1e-6° (≈ 0.1 m —
      the source is metre-snapped), h_m 0.25 m steps, crown_m2 0.1 m², x/y = EPSG:3035 integer
      metres, ndsm_only 0/1, cell = H3 r12 hex. limit default = max = 100000 (a whole 0.025° tile
      ≥ 3 m is ~31k apices → one call; truncated:true still set when limit is hit or the chunk
      budget ran out).
    Caching: strong ETag + Last-Modified derived from the NE file state of the KGs in the bbox
      (changes only when a KG is reprocessed / re-ingested) + the query string + (realistic=1) the state of
      the reader flags and tree reports of these KGs — a flag, a retract or a moderation changes the ETag
      on the next request; If-None-Match → 304 before any scan; Cache-Control public, max-age=86400 when
      ready (300 once a KG of the bbox has a reader flag or a tree report). AFTER YOUR OWN POST /flags on
      a tree, re-read the tile with a forced revalidation (fetch(url, {{cache: 'no-cache'}}) or request
      header Cache-Control: no-cache) — your browser may hold the old body for up to a day otherwise;
      it costs a 304 when nothing changed. public, no-cache while
      a KG of the bbox is still pending (keep the body, revalidate with If-None-Match — the ETag
      covers the pending list, so it flips when the KG lands; no-store only on a transient index
      error). A bbox outside Austria is ready:true, kgs:[] + note. ETag / Last-Modified are CORS-exposed. Chunks of a tile are decoded once and
      shared by all bands / concurrent calls (server ms ≈ 10 for a warm 0.025° tile band).
      Cache key = the PARSED request (bbox to 1e-6°, defaults filled in, fixed parameter order): '14.1250',
      '14.125' and '14.125000', any parameter order and unknown parameters share one ETag and one entry.
      X-Cache: HIT | HIT-DISK | HIT-SLICE on cache answers. HIT-SLICE: a format=columns box (fields incl.
      lon,lat; h_m too when it crosses a tile line) covered by <= 4 tiles of the 0.025° grid is cut from
      those tiles when all of them are cached with the same parameters — milliseconds, never queued or
      limited. Such a body has dropped_qa: null, meta.sliced_from = [tile bboxes], and tests the box edge on
      the served 1e-6° coordinates (an apex within 4 cm of the edge may differ from a scan). So: load the
      0.025° tile first where you can, then any smaller box inside it is free. A cold 0.01° box is itself
      ~4x cheaper than a cold tile (it decodes ~1/4 of the chunks).
    User-reported species + user-added trees ride along sparsely ("user" / "added" blocks, row keys
    taxon / taxon_n / taxon_v / height_user_m / dbh_cm) only where someone reported one — see #tree-species.
    Measured apices that fall just outside their file's cell set and are no twin of a served tree are
    ordinary rows here (kg_code = the file that measured them; in no per-cell figure — off_file=0 leaves them out,
    = exactly the apex set behind the cells' tree_n / tree_h; the national sums /cells/national, /trees/stats, /trees/hexes,
    /trees/stands and /trees/mosaic do count them, except where no file has a row for the cell) — nothing is dropped at
    a file edge, and they are not reports: never in "added", not in /trees/taxa (machine=1 lists them,
    client_id "auto-rebin:…"). "added" holds only trees people added.
    realistic=1 (default) removes what the height distribution says are not trees: the saturated
    ≥ 60 m bin, local spikes ≥ 45 m (masts, wind turbines, cranes), flagged cells (dropped_qa) and
    the apices of machine-detected linear noise (straight chains of small "trees", and "trees" on overhead wires seen in the 1 m surface; each run carries a
    flag: layer trees, claim spurious, source auto-linear, expected.hint "linear") and the extra tops readers
    flagged as part of another tree (expected.hint "crown", their crown_m2 goes to that tree — #same-tree); realistic=0 gives the raw apices. objects=structures returns the non-tree objects
    instead ({{type, lon, lat, height_m, height_robust_m, area_m2, confidence, dh_m, cell, kg_code}};
    types=mast,wind_turbine,roof,… to filter). ready:false (+ pending_kgs / retry_after_s or
    error) when a KG of the bbox is not on disk yet or the index is unusable — never a silent 0.
GET /api/v1/landmarks/bbox?bbox=…
    Tall man-made verticals worth a map symbol: roof 18–60 m (church towers, silos, high-rises),
    mast 15–120 m, wind_turbine 40–200 m, bridge 20–120 m. {{type, lon, lat, height_m, area_sqm,
    confidence, kg_code}}. QA-filtered like trees.
GET /api/v1/buildings/bbox?bbox=…[&limit=3000]
    LiDAR-measured heights of built-up objects: {{lon, lat, height_max_m, height_mean_m,
    stories_est, roof pitched|flat, ground_elev_m, kg_code}}, tallest first. These are
    centroids of OUR segmented roofs — no outline ids / geometry / areas. Join to your own
    building outlines by point-in-polygon.

## Terrain grids and tiles

GET /api/v1/heightfield?bbox=…[&cell=25][&landcover=1]
    Regular lon/lat grid for 2.5D relief: {{cols, rows, cell_m, origin:"nw",
    rows_major_north_to_south:true, z:[[m a.s.l. | null]], elev_min, elev_max,
    landcover:[[class code]] + landcover_legend when asked}}. cell ≥ 25 (the native grid),
    ≤ 250 000 cells per call. 404 + ready:false where no product ≥ 2.1 grid exists yet.
    Where a value lies (row r, column c, both from 0, bbox = w,s,e,n): lat_mid = (s + n) / 2;
    lon = w + c * cell_m / (111320 * cos(lat_mid)); lat = n - r * cell_m / 110540. Do not spread the cells evenly over the
    bbox: the last row and column lie up to one cell beyond it, which puts heights several metres off their place.
Small terrain forms per res-12 cell, from the 1 m terrain model (signs, not proof of man-made features):
    bench_pct, ditch_pct, hollow_pct (u8, % of the cell, 255 = no terrain), micro_cm (u16, cm, 65535 = no terrain).
    Columns of the bins, blocks and the sample, e.g. /api/v1/cells/sample?res=10&format=bin&fields=bench_pct,micro_cm; there once
    /api/v1/cells/dict -> bins.fields lists them. Not in format=json / columns / h3b and not in the res-9 national table.
    bench_pct: level strips 2.5-12 m wide, own slope under 10 deg, surroundings (31 m window) over 15 deg: tracks, terraces.
    ditch_pct: narrow hollows at least 0.3 m deep, at most 8 m wide, at least 25 m long: ditches, sunken tracks, also small gullies.
    hollow_pct: the part of closed hollows (no outflow) that is itself at least 0.3 m deep: pits, sinkholes, also deep spots behind road banks.
    micro_cm: RMS of the height above or below the mean of a 9 m radius. Measured across cell borders, then shared out to cells.

GET /tiles/hillshade-1m/{{z}}/{{x}}/{{y}}.avif
    1 m hillshade of Austria: 512 px AVIF tiles, z 12–16 (Leaflet: tileSize 512, zoomOffset -1), flat ground = 180, light from
    four directions so that cliffs stay readable. Transparent outside Austria (alpha), 204 = no tile there at all.
    Same tiles as .webp (QGIS and other programs without AVIF): JSON fields tiles_webp and qgis_uri (ready-made QGIS XYZ source;
    512 px tiles = tilePixelRatio=2, z 12-16).
    Metadata: GET /tiles/hillshade-1m.json; use it when status.ready and status.complete are true. Take the URL from its `tiles`:
    it ends in ?v=<status.version>, which changes with every rebuild (tiles stay a year in a browser).
GET /tiles/hillshade/{{z}}/{{x}}/{{y}}.png  ·  GET /tiles/slope/{{z}}/{{x}}/{{y}}.png
    256 px XYZ tiles, hillshade z 7–17, slope z 10–17, rendered from the 25 m DTM grid (X-Resolution-M: 25).
    204 = no data in this tile. Cache-Control 1 year, immutable, strong ETag (send
    If-None-Match → 304) — cache them. X-Tile-Source: hit|render.
    Metadata: GET /tiles/hillshade.json (TileJSON: version, maxzoom, native_maxzoom,
    encoding, seam_check). X-Tileset-Version on every tile = that version; it changes
    when already-served tiles may differ — key your cache on it (the URL does not
    change; any query string, e.g. ?v=<version>, is ignored and safe as a cache-buster).
    Contract: grey PNG, flat ground = 180, lit > 180, shaded < 180 (light 315°/45°).
    Alpha is binary: 255 = data, 0 = no data (never partial). The DTM is one seamless
    25 m mosaic interpolated (Catmull-Rom) to the tile pixels, then shaded; z > 13
    (native_maxzoom) is oversampled — smooth, no extra detail.
    Fair use: rendering is budgeted. Cache hits are free and unlimited; cache MISSES
    are limited to 25 renders/s per client (burst 150) → 429 + Retry-After, and the
    renderer itself answers 503 + Retry-After when saturated. Clients MUST honour
    Retry-After (exponential back-off from it), keep ≤ 8 tile requests in flight,
    and never pre-fetch whole pyramids — fetch what a viewport needs, when it needs it.
    Hillshade z 7–9 are prebuilt (X-Tile-Source: prebuilt, no render budget): area mean
    of the z 10 tiles with the contrast around flat restored; same contract. For a
    few minutes after a version change they may still be the previous version (see
    X-Tileset-Version) and then carry max-age=300; 503 + Retry-After = not built yet.
    Low render zooms (z10–11) span many KGs and are the most expensive renders.
Fair use (all routes): per client address ≈ 60 r/s sustained (burst ≈ 1800) and
    ≈ 28 requests in flight → 429 + Retry-After ({{error: rate_limited|too_many_in_flight}}).
    Far above what a tiling client needs; honour Retry-After and you will never notice.
    Heavy routes (/trees/bbox on a tile not yet cached): the service computes a bounded
    number at once and queues a few for ≤ 8 s; beyond that it answers within milliseconds
    with 503 + Retry-After ({{error: overloaded, reason, retry_after_s}}), and one client
    holding more than ≈ 12 uncached tiles in flight gets 429 + Retry-After
    ({{error: too_many_heavy_in_flight}}). Neither is a failure: wait Retry-After (+ jitter)
    and repeat the same URL. Keep ≤ 6 /trees/bbox requests in flight, request tiles on the
    0.025° grid with identical parameters (shared cache; X-Cache: HIT | HIT-DISK), and
    revalidate with If-None-Match — a 304 is never limited by the heavy gate.
GET /api/v1/health
    Liveness probe ({{ok, rss_mb, pid}}; never rate-limited; 503 only while that worker is
    recycling — the two workers have different pids and take turns, a changing pid is not a restart). /api/v1/status?guard=1
    adds per-worker cache / gate / rate-limit telemetry.

## KG coverage (register keys only)

GET /api/v1/kgs?bbox=…                      KGs intersecting a bbox (processed_only=1 default)
GET /api/v1/kgs?limit=1000&offset=0         all processed KGs, paginated ({{kgs, total, …}})
GET /api/v1/kgs?codes=63349,63332           specific codes
GET /api/v1/kgs?fields=codes&processed_only=0 all 7 850 codes + universe_hash (see §KG universe)
GET /api/v1/kgs?fields=codes,als&processed_only=0 bulk ALS flight years, one row per KG:
    {{kg_code, als:{{newest, oldest, dominant, dominant_share, precision, reflown_share}}}} (als=null
    where no cells product yet); no histograms — those stay on /api/v1/kg/<code>. ~400 KB gz, max-age 1800.
    Strong ETag + Last-Modified (moves only when a block is (re)computed or the universe changes):
    send If-None-Match → 304 and skip the body. dominant = flight year covering the largest cell
    share of the KG (dominant_share); newest = max year present and may be a sliver (its share =
    coverage on /api/v1/kg/<code>). Label by dominant, treat dominant_share<0.9 as mixed.
    rows: {{kg_code, kg_name, gemeinde_code, gemeinde_name, processed, product_version,
           product_version_registry, ne_ready, ne_status, ne_cells_published_at,
           generated_at, updated_at, quality_grade, bbox, centroid, url}}
    product_version "v2.4" ⇒ cells served (see #cells publication invariant); "v2.4-pending"
    ⇒ generated, cells not yet published here (retry_after_s). Response carries
    manifest_generation + cells_generation (change whenever cells go live) and kgs_ne_served.
GET /api/v1/kg/{{kg_code}}                  one KG's landscape dossier:
    {{terrain, landcover{{fractions, by_type[{{type, fraction, n_objects, height_mean_m,
    height_p90_m}}], …}}, vegetation{{ndvi_mean, phenology_dominant, tree_apices,
    tree_segments, tree_canopy_sqm, tree_mean_height_m, tree_stem_volume_m3}}, built{{building_count,
    …heights/storeys/pitched…}}, change{{net_volume_change_m3, …}}, forest_loss, quality,
    grid25, links}}. 202 + retry_after_s while the KG is unprocessed.
    tree_apices = LiDAR crown tops h ≥ 3 m in the cells this KG product serves (cells owned by a
    neighbour product excluded), tree QA applied = trees_owned_n of /stats/unit?kg= — the number of trees. tree_segments = segmentation objects of type
    tree (crown clumps / stands, several apices each; canopy_sqm / mean_height / stem_volume describe
    these). tree_count = deprecated alias of tree_segments (it never counted trees); will be removed.
    Aliases for sibling services: /llm/kg/{{code}}, /llm/kgs, /llm/manifest.json, /llm.txt.
GET /api/v1/status                           kgs_processed / kgs_total, universe_hash, product versions, grid25 count, cells{{…}}

## KG universe — the contract: kgs_total = 7850
The set of Katastralgemeinden (BEV, 7 850 codes) is pinned per epoch:
  universe_hash = sha256(join(sorted(kg_code), "\n")) hex — fingerprint of the SET of codes,
    currently 057334c3faa38fc0443df14a34444f2b273f42cf27065fb1845c1c49b1fe6f05. Exposed in
    /api/v1/status and every /api/v1/kgs response (field universe_hash + header
    X-KG-Universe-Hash). Equal hash on both services ⇒ identical universe — compare the hash,
    don't download both lists.
  GET /api/v1/kgs?fields=codes&processed_only=0   {{codes:[7850], count, universe_hash}} (~60 KB)
    — enough to recompute the hash yourself. Cache-Control max-age 3600, revalidate with ETag.
  kgs_total ≠ 7850 or a changed universe_hash means the universe changed → treat as a new
  epoch; we bump this contract. Status also carries
  universe_agrees_contract (live index vs the pinned hash) so a drift is visible at once.

{CELLS_TXT.replace("{{", "{").replace("}}", "}").replace("{NE_STATS_NOTE}", NE_STATS_NOTE)}{STATS_TXT.replace("{{", "{").replace("}}", "}")}{FLAGS_TXT.replace("{{", "{").replace("}}", "}")}
## Tree service for forestry clients — keyed                                             #tree-service
  Same host as this document — header X-Reporter-Key: <the key we assigned to your
  organisation> (also Authorization: Bearer …; self-issued trk_ keys from /flags/token do NOT
  open it → 401). Area ≤ 25 km², GeoJSON geometry body, ?async=true recommended:
    POST /api/v3/trees | /api/v3/trees/by-polygons | /api/v3/changes/trees     product-backed
    POST /api/v2/trees | /api/v2/trees/by-polygons | /api/v2/changes/trees     live apex inventory
      → 202 {{task_id, poll, result}}; poll GET /api/v1/segment/progress?task_id=…, then
        GET /api/v1/segment/result?task_id=…   (both tokenless; a task id is only visible here
        when it was created through this host)
  Parameters as before (detection_mode=fused, crown_geometry=polygon, legacy_ids, dataset=YYYYMMDD,
  date_a / date_b, …). 30 POSTs/min per key, 2 concurrent; 429 / 503 carry Retry-After.

## Segmentation UI — the interactive map at /segmentation                                #segmentation
  {BASE}/segmentation — draw or upload an area (≤ {_config.PUBLIC_MAX_AREA_KM2:g} km²), run
  Segment / Elevation / Terrain, toggle the LiDAR / ortho / CIR / forest-change overlays, export
  GeoPackage / KML / MBTiles, save & share a result (?share=<id>; shares made here are kept in
  their own namespace). The same endpoints are callable directly, no token:
    POST /api/v1/segment?async=true&source=auto[&min_object_size=30&types=…]   body: GeoJSON geometry
      → {{task_id}}; poll GET /api/v1/segment/progress?task_id=…, fetch GET /api/v1/segment/result
    POST /api/v1/elevation | /api/v1/terrain                 synchronous, same geometry body
    POST /api/v1/segment/overlay | /dtm|lidar|ortho|cir|hansen/overlay   PNG + X-Bounds header
    POST /api/v1/export/geopackage|kml|mbtiles, GET /api/v1/export/<kind>/download/<task_id>
    POST /api/v1/parse-geometry (KML/GPX/SHP/… → GeoJSON), GET /api/v1/layers?bbox=, /api/v1/attribution
    GET /api/v1/shares, POST /api/v1/share, GET /api/v1/share/<id>, POST /api/v1/share/<id>/rename
  source= chooses where the segmentation comes from:
    auto (default)  cheapest path. Every KG under the area has a finished v2.x product AND
                    those products are already cached here (or cost ≤ max(128 MB, 2 MB/ha)
                    to fetch) → the frozen product segments are served (seconds;
                    meta.source="product", meta.product_codes, meta.product_version).
                    Otherwise the live pipeline runs on the BEV rasters + Zenodo tile caches
                    (meta.source="bev"; meta.auto_reason explains a skipped product download)
    product         products only; 400 when nothing is finished there yet
    bev             always live (BEV DTM/DSM/ortho + Copernicus context; minutes for 1 km²)
  model=v2 (default, LightGBM — the same classifier the fleet products use) | v1 (legacy RF).
  Limits: 5 km² per request, 30 heavy requests/min per client (429 + Retry-After), 2 concurrent
  analyses per worker (503 + Retry-After when the gate is full). Results carry the same object
  vocabulary as the rest of this API; no property-boundary geometry is served or stored.

## Recipe: a map client with its own vector geometry

  1. Draw your lot / building outlines from your own source.
  2. Per feature (on click or when it enters the viewport), send ITS bbox:
     GET /api/v1/landscape?bbox=w,s,e,n   → dom_terrain for the ground colour, fractions for
     the composition chips, terrain for elevation/slope/aspect, trees.tallest for giants,
     buildings for storeys. Cache per feature for days (data changes only on KG reprocessing).
  3. Per viewport: /api/v1/trees/bbox (tree symbols), /api/v1/landmarks/bbox (towers,
     turbines), /api/v1/buildings/bbox (height → extrusion, matched to your outlines by
     point-in-polygon), /tiles/hillshade for the background.
  4. Registry / "which KGs are playable": /api/v1/kgs?limit=1000&offset=… and
     /api/v1/kg/{{code}} for per-KG stats; compare updated_at to detect reprocessing.
  If this API is down only these overlays degrade — your map keeps working.

## Attribution (short form; full per-source text + obligations in /api/v1/license)
  {ATTRIBUTION_SHORT}
  Derived segmentation and all statistics here: srtm-lidar-at, {_attr.OUTPUT_LICENSE} — credit
  "srtm-lidar-at landscape segmentation" when you redistribute. Counts derived from OSM /
  austria-power (infrastructure_count, landmark cross-checks) remain ODbL. Keep meta.attribution,
  the X-Data-Attribution and Link rel="license" headers with every stored copy. Not operated by or
  affiliated with BEV, ESA or the Copernicus programme.
"""

# Sources that reach the public tier (subset of attributions.KG_PRODUCT_SOURCES;
# basemap_at is display-only in the private UI and never served here).
PUBLIC_SOURCES = ('bev_als', 'bev_dop', 'bev_cadastre', 'copernicus_s2', 'copernicus_s1',
                  'esa_worldcover', 'hansen_gfc', 'osm', 'austria_power')
_USED_FOR = {
    'bev_als': 'terrain, heights (trees, structures, landmarks), hillshade / slope tiles, heightfield, cells h_*',
    'bev_dop': 'segmentation features (RGBI), tree / structure delineation',
    'bev_cadastre': 'per-cell statistical land-use comparison only (cells.consistency); no geometry, no identifiers',
    'copernicus_s2': 'NDVI mean / amplitude, phenology class, vegetation shares',
    'copernicus_s1': 'SAR backscatter features of the segmentation',
    'esa_worldcover': 'land-cover prior',
    'hansen_gfc': 'forest_loss by year, cells.hansen_loss_year',
    'osm': 'aggregate counts only (infrastructure_count); no OSM geometry is served',
    'austria_power': 'landmark cross-check (masts, wind turbines); aggregate counts only',
}


def license_block() -> dict:
    """/api/v1/license — per-source obligations, headers, not_served,
    personal_data, caching; wording from attributions.py."""
    d = _attr.attribution_dict(PUBLIC_SOURCES)
    sources = []
    obligations = []
    for k in PUBLIC_SOURCES:
        src = dict(d['sources'][k])
        src['id'] = k
        src['used_for'] = _USED_FOR.get(k, '')
        sources.append(src)
        ob = f"{src['provider']}: {src['license']} — '{src['attribution']}'"
        if src.get('share_alike'):
            ob += ' — share-alike: a redistributed DATABASE that merges these fields becomes ODbL'
        obligations.append(ob)
    return {
        'service': 'srtm-lidar-at',
        'stage': 'alpha',
        'license': _attr.OUTPUT_LICENSE,
        'license_id': _attr.OUTPUT_LICENSE_ZENODO_ID,
        'license_url': _attr.OUTPUT_LICENSE_URL,
        'attribution': ATTRIBUTION_SHORT,
        'modification_note': d['modification_note'],
        'osm_derived': {'fields': ['infrastructure_count'], 'license': d['osm_derived_license'],
                        'note': 'aggregate counts; no OSM geometry or OSM-keyed record is served'},
        'sources': sources,
        'per_source_obligations': obligations,
        'derived_work': 'Segmentation classes, statistics, QA filters and the H3 cell layer are our own work, '
                        f'{_attr.OUTPUT_LICENSE}: credit "srtm-lidar-at landscape segmentation".',
        'not_served': 'No property-register data (lot or building outlines, lot identifiers, land-use '
                      'register codes) and nothing derived from it beyond per-cell statistics is served by '
                      'this public API.',
        'personal_data': 'None. No owner data, no lot identifiers are stored or returned.',
        'response_headers': ['X-Data-Attribution', 'Link: <' + _attr.OUTPUT_LICENSE_URL + '>; rel="license"'],
        'caching': 'Allowed. Keep meta.attribution with every stored copy. Never cache ready:false / '
                   '202 / error bodies (they mean UNKNOWN, not empty).',
        'generated_at': _dt.datetime.now(_dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
    }


# Shared look of every HTML page this cluster serves (public landing page,
# peer note in api_tiers.peer_note_html). Plain str, embedded by the
# INDEX_HTML f-string below.
PAGE_STYLE = """<style>
:root{--bg:#fbfbf8;--fg:#1f2328;--mut:#6b7280;--rule:#d9d9d2;--acc:#0b5fa5;--code:#f1f1ec}
@media(prefers-color-scheme:dark){:root{--bg:#111312;--fg:#d7d9d4;--mut:#8a918c;--rule:#2c302d;--acc:#7ab4ea;--code:#1b1e1c}}
*{box-sizing:border-box}
body{font:14px/1.6 ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;background:var(--bg);color:var(--fg);
  max-width:84ch;margin:3rem auto;padding:0 1.25rem;-webkit-font-smoothing:antialiased}
h1{font-size:1.1rem;font-weight:700;letter-spacing:.02em;margin:0 0 1rem;padding-bottom:.6rem;border-bottom:1px solid var(--rule)}
h1::before{content:"# ";color:var(--mut)}
h2{font-size:.95rem;font-weight:700;margin:2.4rem 0 .8rem;text-transform:uppercase;letter-spacing:.08em;color:var(--fg)}
h2::before{content:"## ";color:var(--mut)}
p{margin:.7rem 0}
a{color:var(--acc);text-decoration:none;border-bottom:1px solid transparent}a:hover{border-bottom-color:var(--acc)}
code{background:var(--code);padding:1px 5px;border-radius:3px;font-size:.95em}
pre{background:var(--code);border-left:3px solid var(--rule);padding:.8rem 1rem;margin:1rem 0;overflow:auto;line-height:1.5;font-size:.95em}
table{border-collapse:collapse;width:100%;margin:.8rem 0}
th{text-align:left;font-weight:700;color:var(--mut);text-transform:uppercase;font-size:.78em;letter-spacing:.08em;padding:4px 10px 6px 0;border-bottom:1px solid var(--rule)}
td{padding:6px 10px 6px 0;border-bottom:1px dashed var(--rule);vertical-align:top}
td:first-child{color:var(--mut);white-space:nowrap;width:36%}
td code{background:none;padding:0}
strong{font-weight:700}
.muted{color:var(--mut);font-size:.9em;margin-top:2.5rem;padding-top:.8rem;border-top:1px solid var(--rule)}
.stage{font-size:.65rem;font-weight:400;letter-spacing:.12em;text-transform:uppercase;color:var(--mut);border:1px solid var(--rule);border-radius:3px;padding:0 .4em;margin-left:.6em;vertical-align:middle}
.cov{color:var(--mut)}
</style>"""


INDEX_HTML = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>srtm-lidar-at — landscape from LiDAR + satellites, for any place in Austria</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
{PAGE_STYLE}</head><body>
<h1>srtm-lidar-at — landscape from LiDAR + satellites <span class="stage" title="{ALPHA_NOTE}">alpha</span></h1>
<p>A bbox or a point in, what the segmentation learned out: terrain (25 m DTM), land-cover shares,
realistic tree apices, structure heights, landmarks, forest loss. Austria-wide, 7 850 Katastralgemeinden,
served from a pre-built index. JSON, CORS, no key.</p>
@@COVERAGE@@
<section id="how-made">
<p><strong>How the data was made.</strong> For each of Austria's 7 850 cadastral municipalities we combine
three kinds of public data: the national airborne laser scan (LiDAR; terrain and surface models at 1 m, three
editions), the 0.2 m aerial orthophoto in colour and near-infrared, and satellite time series (Sentinel-2
greenness, Sentinel-1 radar, ESA WorldCover, Hansen forest change). Each municipality is processed in
overlapping 1.5 km tiles: a graph-based segmentation (Felzenszwalb, followed by region merging) groups
neighbouring pixels of similar height, colour and texture into objects, and a machine-learning classifier
(gradient-boosted decision trees) assigns each object one of about 30 landscape types, such as tree, grass,
crop, roof, road, water or rock.</p>
<p><strong>Trees.</strong> Individual trees are detected as local maxima of the canopy height model (surface
minus terrain, lightly smoothed); the search window widens with tree height and the minimum height is 3 m.
Each apex is placed at the centre of the highest 1 m pixel of its crown, so within about half a metre of the
true top, and tops that the laser model blurs together inside closed canopy are added from bright spots in
the near-infrared photo. A watershed segmentation then gives every apex its crown, and a surface test removes
roofs, masts and other man-made peaks. The crown is reported as a surface, the area of its watershed region in
m²; a crown ring drawn from the crown diameter is therefore the circle of equal area, not the real outline.
The colour-infrared (CIR) orthophoto adds a greenness index (NDVI) per crown, from which we derive a vitality
class and a coarse conifer species hint.</p>
<p><strong>Cells and change over time.</strong> Land-cover shares, heights and every tree apex are summarised
on H3 hexagons (cells) of about 300 m², and live BEV cadastre tiles are used only as context while the model
runs. Laser scans and photos were flown in different years, so every cell carries the real flight year of its
newest and its oldest scan. Their difference is reported twice: as change in object height above ground and
as change in the terrain itself. From it, objects are labelled tree loss (canopy gone, terrain unchanged),
construction (a new non-vegetated height gain) or excavation / fill (terrain lowered or raised). Where a
place was not re-flown between editions, both editions hold the same scan and the difference is zero: that
is no evidence of change, not evidence of no change (three quarters of all cells; the flight years per cell
tell which).</p>
<p><strong>Quality control.</strong> Every product is checked before upload (file integrity, layers, label
consistency, registration against neighbours). After the national run we compared neighbouring products with each other and with the BEV
source; every finding is kept in one ledger per product, tile and fault class. Known faults are corrected
when the data is read: positions that sat 5 m off in some upgraded products are moved back, stale terrain
tiles are rebuilt from the source, straight chains of false "trees" along power lines and fences are hidden,
and a tree in the overlap of two products is counted once. On cliffs and very steep slopes a tree height can contain rock: such trees are marked
(<code>h_risk: high</code>), not deleted, and left out of maximum heights and height bands. There is no field-measured ground truth (training labels came
from the cadastre land-use map, OpenStreetMap and INVEKOS field parcels) and no published accuracy per class
yet; this is an alpha. Errors can be reported per cell or point
(<code>POST /api/v1/flags</code>), and the reports are public. Figures and the rules for using the height
change: <a href="/api/v1/docs/method"><code>/api/v1/docs/method</code></a>.</p>
</section>
<p><strong>Landscape only.</strong> Everything is keyed by bbox, point or KG code; no property-register
identifiers or vector outlines are served. Clients hold their own geometry and ask us about the bbox
of each feature.</p>
<h2>Start here</h2>
<pre>GET /api/v1/landscape?bbox=15.084,47.064,15.088,47.068
GET /api/v1/landscape?lon=15.0857&amp;lat=47.0665&amp;radius_m=20
GET /api/v1/trees/bbox?bbox=15.08,47.06,15.09,47.07&amp;min_height=25
GET /api/v1/cells?lon=15.0857&amp;lat=47.0665&amp;k=1</pre>
<table><tr><th>Need</th><th>Call</th></tr>
<tr><td>Everything about a bbox / point</td><td><code>/api/v1/landscape?bbox=</code> (alias <code>/context</code>)</td></tr>
<tr><td>Realistic tall trees</td><td><code>/api/v1/trees/bbox?bbox=</code></td></tr>
<tr><td>Densest / tallest tree stands; tree summary of any H3 cell set or polygon</td><td><code>/api/v1/trees/stands</code>, <code>/trees/summary</code>, <code>/trees/hexes</code></td></tr>
<tr><td>Height mosaic: do tall and short trees stand side by side? (forest structure, not age)</td><td><code>/api/v1/trees/mosaic</code></td></tr>
<tr><td>How many trees (Austria: @@TREES@@ apices ≥ 3 m, by height band / elevation / state)</td><td><code>/api/v1/trees/stats</code></td></tr>
<tr><td>Towers, masts, wind turbines</td><td><code>/api/v1/landmarks/bbox?bbox=</code></td></tr>
<tr><td>Measured building heights</td><td><code>/api/v1/buildings/bbox?bbox=</code></td></tr>
<tr><td>Per-cell observations (H3 res 12, ~300 m²)</td><td><code>/api/v1/cells?bbox=</code> · <code>/api/v1/cells?lon=&amp;lat=&amp;k=1</code> · <code>/api/v1/cells/{{h3}}</code></td></tr>
<tr><td>Whole-KG cell file (download)</td><td><code>/api/v1/kg/{{code}}/cells</code> (<code>format=h3b</code> | <code>json</code> summary)</td></tr>
<tr><td>Relief grid for 2.5D</td><td><code>/api/v1/heightfield?bbox=&amp;cell=50</code></td></tr>
<tr><td>Hillshade 1 m map tiles</td><td><code>/tiles/hillshade-1m/{{z}}/{{x}}/{{y}}.avif</code></td></tr>
<tr><td>Hillshade / slope map tiles</td><td><code>/tiles/hillshade/{{z}}/{{x}}/{{y}}.png</code> · <code>/tiles/slope/…</code></td></tr>
<tr><td>Which KGs are processed</td><td><code>/api/v1/kgs?bbox=</code> · <code>/api/v1/kgs?limit=1000&amp;offset=0</code> · <code>/api/v1/kg/{{code}}</code></td></tr>
<tr><td>Coverage</td><td><code>/api/v1/status</code></td></tr></table>
<h2>Cells — what we measured, hexagon by hexagon</h2>
<p>Every processed KG is also published as a grid of <a href="https://h3geo.org">H3</a> res-12 cells
(~307 m², ~52 000 per KG). Each cell carries one 41-byte observation record — land-cover shares in nine
groups (<code>geb bau acker gruen wald wasser verkehr alpen sonst</code>), structure cover and count, LiDAR
heights (mean / p90 / max), tree count, tallest tree and canopy share, NDVI mean + seasonal amplitude and a
phenology class, height and ground change between ALS years, Hansen forest-loss year, terrain (elevation,
slope, aspect, surface roughness, TRI, TPI) and a consistency verdict against the statistical
land-use layer for the same cell. On top of that: every tree apex
≥ 3 m and every segmented structure with its LiDAR height, positioned inside the cell.
Cell ids follow the shared NE cells contract (ne-cells-2), so an observed and a statistical layer
zip together client-side by cell id.{NE_STATS_HTML}</p>
<pre>GET /api/v1/cells?bbox=16.354,48.187,16.357,48.189
    # cells in a box (span &le; 0.05&deg;, &le; 16 384 cells)
GET /api/v1/cells?lon=16.355&amp;lat=48.188&amp;k=1
    # the cell under a point + 1 ring
GET /api/v1/cells?bbox=&hellip;&amp;format=columns&amp;fields=cover,h_max
    # raw quantised columns for a map heat layer
GET /api/v1/cells?bbox=&hellip;&amp;res=10
    # server-side roll-up to res 11 / 10
GET /api/v1/cells/8c1e108cc922dff
    # one cell, all layers (obs + trees + structures)
GET /api/v1/cells/dict
    # fields, units, code tables, limits
GET /api/v1/kg/01008/cells
    # whole-KG H3B container (CC BY 4.0 product download)
GET /api/v1/landscape?bbox=&hellip;&amp;include=cells
    # per-bbox roll-up block inside /landscape</pre>
<p>Formats <code>json | columns | bin | csv | geojson</code> (+ <code>h3b</code> for chunk and whole-KG
downloads); layers <code>obs,trees,structures</code>. Not processed yet → <code>404 {{ready:false, retry_after_s}}</code>;
a bbox that is only partly covered answers 200 with <code>meta.partial:true</code>. Readiness:
<code>/api/v1/status</code> → <code>cells{{kgs_ready, cells_total, epoch}}</code>. Full field layout and the binary record
specs are in the <a href="/api/v1/docs/llm.txt#cells">reference</a>.</p>
<h2>Flags — when something looks wrong</h2>
<p>Every public layer can be flagged, tokenless: a cell whose observed cover group looks off, a giant tree that is a
mast, a structure height that cannot be, a tile artefact. Subjects are H3 res-12 cells (or a point → its cell) and
KG codes only. Repeats fold into one row; when you omit <code>observed</code> we snapshot what we serve for that
cell at that moment, so the flag can be judged after a rebuild. Send <code>looks_right</code> too.</p>
<p id="privacy"><b>Privacy:</b> reports are public; we keep no name, IP or account with them (a salted hash only).
Text that names a single lot, a land-record number or who holds it is refused (400, nothing stored) &mdash;
name places by KG code, coordinates or H3 cell.</p>
<pre>POST /api/v1/flags  {{"lon": 15.0857, "lat": 47.0665, "layer": "cells.cover", "claim": "wrong_type",
                     "expected": {{"group": "gruen"}}, "note": "mown meadow", "source": "my-map"}}
GET  /api/v1/flags?bbox=&hellip;&amp;format=columns      # disputed cells in a viewport tile
GET  /api/v1/flags/heat?res=7                      # national overview for a map glyph
GET  /api/v1/cells/8c1e108cc922dff?flags=1         # cell dossier with its flag tally
GET  /api/v1/flags/dict                            # layers, claims, limits</pre>
<h2>Segmentation map</h2>
<p><a href="/segmentation">/segmentation</a> — draw an area, see the object segmentation
(precomputed products first, live LiDAR where none exists yet), overlay DTM / ortho / CIR / forest
change, export GeoPackage / KML / MBTiles, share a result. Details: <a href="/api/v1/docs/llm.txt#segmentation">llm.txt → Segmentation UI</a>.</p>

<h2>Documentation</h2>
<p><a href="/api/v1/docs/llm.txt">Full reference (plain text, for humans and LLM agents)</a> ·
<a href="/api/v1/license">Licences &amp; attribution</a></p>
<p class="muted">{ATTRIBUTION_SHORT}. Derived segmentation, statistics and the cell layer © srtm-lidar-at,
{_attr.OUTPUT_LICENSE} (<a href="{_attr.OUTPUT_LICENSE_URL}">licence</a>). Per-source obligations: <a href="/api/v1/license">/api/v1/license</a>.
Not operated by or affiliated with BEV, ESA or the Copernicus programme. Stage: {ALPHA_NOTE}.</p>
</body></html>"""


# --------------------------------------------------------------------------
# Live coverage block.  Both LLM_TXT and INDEX_HTML carry a literal
# ``@@COVERAGE@@`` marker that public_api.render_docs() substitutes with the
# current /api/v1/status numbers (cached, so the docs stay a static-cost
# response).  Kept here so the wording lives next to the rest of the prose.
# --------------------------------------------------------------------------
COVERAGE_MARK = '@@COVERAGE@@'
TREES_MARK = '@@TREES@@'
METHOD_HEAD = '## How the data was made'


def method_txt(txt: str | None = None) -> str:
    """The "How the data was made" section of the llm.txt, alone — the stable
    /api/v1/docs/method body (HTML twin: ``/#how-made``)."""
    t = (LLM_TXT if txt is None else txt)
    a = t.index(METHOD_HEAD)
    b = t.find('\n## ', a + 1)
    return t[a:b if b > 0 else len(t)].rstrip() + '\n'


def _m(n, digits: int | None = None) -> str:
    """Millions, rounded DOWN (a headline must never exceed the endpoint)."""
    v = n / 1e6
    d = digits if digits is not None else (0 if v >= 100 else 1 if v >= 10 else 2 if v >= 1 else 3)
    q = 10 ** d
    return f'{int(v * q) / q:.{d}f}'


def trees_headline(ts: dict | None) -> str:
    """"548 M" for the landing table, from /api/v1/trees/stats."""
    return f'{_m(ts["apices"], 0)} M' if ts and ts.get('apices') else 'see endpoint:'


def trees_txt(ts: dict | None) -> str:
    """The AUSTRIA figures block of the llm.txt, from /api/v1/trees/stats."""
    if not ts or not ts.get('apices'):
        return '    AUSTRIA: figures not built yet — ask the endpoint.'
    bands = ts.get('height_bands') or []
    names = [str(b['band']).replace('-', '–') for b in bands]
    vals = [_m(b['apices']) for b in bands]
    w = [max(len(a), len(b)) + 2 for a, b in zip(names, vals)]
    al = [f'≥ {x["min_height_m"]:g} m {_m(x["apices"])} M' for x in (ts.get('at_least') or [])
          if x['min_height_m'] in (5, 10, 20, 30, 40)]
    return (f'    AUSTRIA, generation {str(ts.get("built_at") or "?")[:10]} (gen {str(ts.get("gen") or "?")[:8]}): '
            f'{ts["apices"]:,} apices on {ts.get("area_km2", 0):,.0f} km² observed\n'
            f'    ({ts.get("apices_per_ha", "?")} / ha; one apex per dominant or co-dominant crown — a canopy-tree count,\n'
            f'    understorey stems are not seen by ALS).\n'
            '      height m ' + ''.join(n.rjust(x) for n, x in zip(names, w)) + '\n'
            '      million  ' + ''.join(v.rjust(x) for v, x in zip(vals, w)) + '\n'
            '      ' + ' · '.join(al)
            + (f'\n      without {ts["left_out_high_risk"]:,} apices whose height is unreliable on cliffs (h_risk high, /docs/method)'
               if ts.get('left_out_high_risk') else ''))


def _fmt_n(n) -> str:
    try:
        return f'{int(n):,}'.replace(',', '\u202f')
    except (TypeError, ValueError):
        return '?'


def _current_version() -> str:
    try:
        from v21_products import MANIFEST_VERSION
        return str(MANIFEST_VERSION)
    except Exception:  # noqa: BLE001
        return 'v2.4'


def _current_count(st: dict) -> tuple[int, int]:
    """``(complete, pending)`` for the current product version.

    *complete* = KGs whose product is the FULL current version (``vX.Y``
    exactly) AND whose cells file is served completely here — the same
    number reported as "observed layer live".
    *pending* = register says ``vX.Y`` but cells not yet published
    (``vX.Y-pending`` in ``/api/v1/kgs``).  ``-partial`` variants, split
    blocks and older versions are deliberately NOT counted: clients only
    care about complete KGs."""
    if st.get('kgs_current_complete') is not None:
        return int(st['kgs_current_complete']), int(st.get('kgs_current_pending') or 0)
    cur = _current_version()
    pv = st.get('product_versions') or {}
    return int((pv.get(cur) or 0)), int((pv.get(cur + '-pending') or 0))


def coverage_txt(st: dict) -> str:
    tot = st.get('kgs_total') or _KG_TOTAL
    cur = _current_version()
    n, pend = _current_count(st)
    pct = 100.0 * n / tot if tot else 0
    return (f'coverage (live, refreshed ~10 min): {_fmt_n(n)} / {_fmt_n(tot)} complete KGs at product {cur} ({pct:.1f} %)'
            f' — complete = whole KG (no split blocks), all layers, cells served'
            + (f'; {_fmt_n(pend)} more at {cur} awaiting cells publication ({cur}-pending — poll, not a gap)' if pend else '') + '\n'
            f'  {_fmt_n(tot)} = all Austrian Katastralgemeinden. '
            f'Index updated {st.get("index_updated_at") or "?"} — exact numbers: GET /api/v1/status')


def coverage_html(st: dict) -> str:
    tot = st.get('kgs_total') or _KG_TOTAL
    cur = _current_version()
    n, pend = _current_count(st)
    pct = 100.0 * n / tot if tot else 0
    return (f'<p class="cov"><strong>Coverage right now:</strong> {_fmt_n(n)} / {_fmt_n(tot)} complete KGs at product {cur} '
            f'({pct:.1f}&nbsp;%) — complete = whole KG (no split blocks), all layers, cells served'
            + (f'; {_fmt_n(pend)} more at {cur} awaiting cells publication (<code>{cur}-pending</code> — poll, not a gap)' if pend else '')
            + f'. {_fmt_n(tot)} = all Austrian Katastralgemeinden. '
            f'Index updated {st.get("index_updated_at") or "?"}; '
            f'live numbers at <a href="/api/v1/status">/api/v1/status</a>. Unprocessed areas answer '
            f'<code>202</code> / <code>404 ready:false</code> — processing runs around the clock.</p>')

# height, slope-1m, traces-1m (`terrain_tiles.py`)

Three national tilesets from the BEV ALS DTM for the NE server's relief modes. Contract as `hillshade-1m` (docs/hillshade-1m.md): TileJSON
`/tiles/<name>.json` with `status.ready / complete / version`, `tiles`, `tiles_webp`, `qgis_uri`; 512 px XYZ; `?v=`; 204 = empty.
Alpha is exactly 0 or 255 (AVIF: lossless alpha), cut on the same outline and the same missing-data rule.

| | height | slope-1m | traces-1m |
|---|---|---|---|
| Zoom | 7-13 (z 13 = 6.45 m) | 12-16 | 12-16 |
| Pixels | terrain-RGB, 0.1 m | 6 classes, exact colours | 150 + 40 d / (s + 0.10 m), 0..254 |
| Stored and served | lossless WebP | stored as class code (`class_codec.c`, half the bytes of lossless WebP), served as lossless WebP | AVIF q38, z 14 q40, z 12-13 q43 (on average no further from the exact greys than WebP q30 at any zoom, a third smaller at z 16); WebP q95 made from it on request and kept in the tile disk cache (data/tile_cache) for QGIS |

One WebP per tile; `tiles` and `tiles_webp` hold the same address.  Year-long caching only with the current `?v=`.

* **Filters run on the 1 m grid (EPSG:3035)**, 48 m margin, then bilinear to z 16. A value does not depend on the window: no seams
  (test_no_seams). Lossy WebP makes steps at tile edges 1.5-2 times those inside; not visible at normal contrast.
* **d** = DTM minus its mean in a disc of 9 m radius, **s** = RMS of d in a disc of 36 m radius. Pixels without data do not count.
* **Floor 0.10 m**: with 0.05 plough lines fill the plains, with 0.20 fine tracks fade (30 Dec 2026, three sample areas).
* **slope**: Horn 3x3 on the 1 m DTM; degrees are averaged for lower zooms, then classified.
* **height** reads the 4 m overviews, 1/15 of the bytes. Against the 1 m source at z 13: rms 0.1 m in hills, 0.5 m in cliffs.
  The 2 m overviews (`SRC_HEIGHT = 'DTM/1'`): 0.04 and 0.12 m, 3.5 times the download.
* Transparent height pixels carry the colour of 0 m. Test alpha first.

## Flat tiles of hillshade-1m

AVIF q45 leaves 1-3 greys of error, which shows on plains when a map raises the contrast. `terrain_tiles` shades flat tiles again in the
same read and stores them in `data/hillshade_flat.sqlite` with 99 % of the pixels within 1 grey (99.8 % on smooth ground).
Flat = at least 40 % of the tile is level (within 8 greys of 180) and smooth (range of 3 greys in 5 x 5 pixels).
`hillshade_1m_fix.py --border` makes the alpha of the border tiles exactly 0 or 255; `--flat` swaps the flat tiles in. Both are one
transaction and give a new `status.version`.

## Cell columns (`terrain_cells.py`)

bench_pct, ditch_pct, hollow_pct, micro_cm per H3 res-12 cell, in `data/terrain_cells.sqlite`, one blob per z 12 unit. Rules: head of the file.
Signs, not proof. Null = less than half of the cell has terrain data. Hollows wider than about 130 m at a block edge may be missed.
When they fail, the tiles of that unit are still stored (`unit.error`).
hollow_pct is version B: only the part that is itself 0.3 m deep. The unit blobs also hold A, the whole hollow: keep
`terrain_cells.sqlite`; `--merge` without `--deep` gives A.

Delivery: `python3 terrain_cells.py --merge 2125 --deep` writes `data/terrain_cells_h3.sqlite` (one row per res-7 cell). `cells_bins.load_bin` looks
the columns up when a bin, block or sample asks for them; stored bins, their generation and all other ETags stay as they are. Without the
file the columns do not exist. A new file needs a restart of the web server; the sample is then rebuilt by the next prewarm.

## New /tiles/hillshade (`hillshade_low.py`)

256 px PNG, z 7-13 from averaged heights, z 14-17 enlarged on request. Served when a complete `data/hillshade_low.sqlite` is there;
moving the file away brings the old 25 m set back. Exaggeration per zoom: JSON `encoding.exaggeration`.

## Run

    python3 terrain_tiles.py --build height --workers 2
    python3 terrain_tiles.py --recode           # slope tiles from before 31 Dec 2026 (WebP) -> class code, also beside a build
    python3 terrain_tiles.py --build slope-1m traces-1m --workers 2     # one read: also flat tiles and cells
    python3 terrain_tiles.py --check height                             # before going live: "ok": true
    python3 tests/test_terrain_tiles.py

Under 8 GB of free disk a build stops and goes on at the next start.
Resumable. A killed worker ends the run with an error (no lost units); run it under systemd with `Restart=on-failure`.
Install like hillshade_1m: copy, `--check` with `TERRAIN_TILES_DIR`, then `mv` into `data/`.

## C parts (`terrain_fast.py`, needs gcc)

`terrain_fast.c` holds the filters (points, classes, smoothness, closing, benches, folding, cubic spline), `class_codec.c` the lossless coder of the
slope classes; both are compiled once into `~/.cache/srtm_c`. Checked on 31 Dec 2026 against two stored units: all slope and traces tiles and all cell
columns identical; the flat hillshade greys differ by 1 in 0.01-0.15 % of the pixels before AVIF. CPU per unit about 53 -> 26 s (rock) and 89 -> 51 s (flat land), measured on different units of the same kind.
Test: `python3 tests/test_terrain_fast.py`.

Encoders since 31 Dec 2026, 07:00 UTC: traces AVIF q38-43, flat hillshade tiles AVIF in finer quality steps, both speed 6 with `tune=psnr`, `aq-mode=0`, `deltaq-mode=0`.
Same accuracy rule for the flat tiles (99 % within 1 grey), 28 % fewer bytes at z 16 and half at z 12-15. `TERRAIN_AVIF_SPEED=8` halves the encoding time for 15-20 % more bytes.
Units built before hold traces as WebP q30; `/tiles/traces-1m/...avif` then answers with `image/webp`.

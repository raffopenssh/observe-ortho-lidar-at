# 1 m hillshade (`hillshade_1m.py`)

National hillshade from the BEV ALS DTM (1 m), prebuilt on a VM with free bandwidth, copied to the primary as one SQLite file.
The primary never renders: a request is one primary-key read. Without the file, tiles answer 204 and the TileJSON says `ready: false`.

| | |
|---|---|
| Tiles | `/tiles/hillshade-1m/{z}/{x}/{y}.avif`, 512 px, z 12-16 (z 16 = 0.81 m per pixel); Leaflet `tileSize: 512, zoomOffset: -1` |
| WebP | same path with `.webp`, converted from the stored tile on request (about 10 ms, similar size); for QGIS and browsers without AVIF. PNG would be about 15 times larger |
| Metadata | `/tiles/hillshade-1m.json` (TileJSON with build status, `tiles_webp`, `qgis_uri`); tile URLs carry `?v=<version>`, new after every rebuild |
| Light | azimuths 225, 270, 315, 360 at 45 deg, weighted by sin^2(aspect - azimuth); flat = 180 |
| Alpha | tiles cut by the border or by missing DTM; elsewhere opaque grey. Lossy by a few levels at the edge |
| Store | `data/hillshade_1m.sqlite` (`HILLSHADE_1M_DB`), tables `meta`, `unit`, `tile`; one transaction per z 12 unit |

## Choices, measured

* **Four lamps, not one**: on Gesaeuse cliffs one lamp at 315 leaves 8.8 % of pixels pure black, four leave 0.12 %, in 30 % fewer bytes.
* **AVIF q45**: estimate for the base zoom of Austria 3.0 GB, WebP q50 3.6 GB. Storing heights instead: 8-14 GB (JPEG 2000).
* **Encoder speed 6**: 0.07 s per tile at 6.3 KB; speed 5 takes 0.29 s for 6.0 KB, same error (rmse 2.3 grey levels, 20 tiles).
* **512 px**: 15 % smaller than 256 px. A store in EPSG:3035 would be a quarter smaller but needs warping on every request.

It is a picture for people. Tree classes come from the DTM itself (`tree_slope.py`), not from these tiles.
Straight faint edges that do not lie on a tile border are in the BEV source.

## Seams

The corrections of the 25 m layer (docs/hillshade-seams.md: 5 m shift, stale tiles, 0 m fill, product hand-over) repair *our stitched
products*. This layer reads the BEV DTM directly and resamples once with an 8 m halo, so there is nothing to repair. Measured on 331 finished
units: before compression the step across tile and unit edges equals the step inside (0.45 / 0.46, 1.66 / 1.32, 0.97 / 1.02 grey levels).
AVIF leaves about 1 grey level at tile edges with random sign; no line is visible at the worst of 900 tile corners. The joins of the BEV
50 km sheets are clean at 200 places. Not checked: fill values or flight steps inside the BEV model itself.

## Run

    python3 hillshade_1m.py --build --workers 2     # resumable; exit 1 while units are open
    python3 hillshade_1m.py --status
    python3 hillshade_1m.py --check                 # before going live: must say "ok": true
    python3 tests/test_hillshade_1m.py

Copy to a temporary name on the primary, run `--check` with `HILLSHADE_1M_DB` pointing at it, then `mv` it into place. Bump `ALGO`
with any change of the pixels; a store of another algorithm is refused.

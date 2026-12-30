# height, slope-1m, traces-1m (`terrain_tiles.py`)

Three national tilesets from the BEV ALS DTM for the NE server's relief modes. Contract as `hillshade-1m` (docs/hillshade-1m.md): TileJSON
`/tiles/<name>.json` with `status.ready / complete / version`, `tiles`, `tiles_webp`, `qgis_uri`; 512 px XYZ; `?v=`; 204 = empty.
Alpha is exactly 0 or 255 (AVIF: lossless alpha), cut on the same outline and the same missing-data rule.

| | height | slope-1m | traces-1m |
|---|---|---|---|
| Zoom | 7-13 (z 13 = 6.45 m) | 12-16 | 12-16 |
| Pixels | terrain-RGB, 0.1 m | 6 classes, exact colours | 150 + 40 d / (s + 0.10 m), 0..254 |
| Stored | lossless WebP | lossless WebP | AVIF q45 |
| Also served | PNG, from the stored tile | - | WebP, from the stored tile |

* **Filters run on the 1 m grid (EPSG:3035)**, 48 m margin, then bilinear to z 16. A value does not depend on the window: no seams
  (test_no_seams). AVIF adds about 3.5 grey levels at tile edges, as in every lossy tileset; not visible.
* **d** = DTM minus its mean in a disc of 9 m radius, **s** = RMS of d in a disc of 36 m radius. Pixels without data do not count.
* **Floor 0.10 m**: with 0.05 plough lines fill the plains, with 0.20 fine tracks fade (30 Dec 2026, three sample areas).
* **slope**: Horn 3x3 on the 1 m DTM; degrees are averaged for lower zooms, then classified.
* **height** reads the 4 m overviews, 1/15 of the bytes. Against the 1 m source at z 13: rms 0.1 m in hills, 0.5 m in cliffs.
  The 2 m overviews (`SRC_HEIGHT = 'DTM/1'`): 0.04 and 0.12 m, 3.5 times the download.
* Transparent height pixels carry the colour of 0 m. Test alpha first.

## Run

    python3 terrain_tiles.py --build height --workers 2
    python3 terrain_tiles.py --build slope-1m traces-1m --workers 3     # together: one read of the DTM
    python3 terrain_tiles.py --check height                             # before going live: "ok": true
    python3 tests/test_terrain_tiles.py

Resumable. A killed worker ends the run with an error (no lost units); run it under systemd with `Restart=on-failure`.
Install like hillshade_1m: copy, `--check` with `TERRAIN_TILES_DIR`, then `mv` into `data/`.

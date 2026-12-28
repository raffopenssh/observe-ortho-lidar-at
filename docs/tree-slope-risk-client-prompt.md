# Prompt for the NE server: tree height risk

Send only after the primary serves `/api/v1/trees/slope-risk`.

```
TASK: stop showing rock as tree height. S = https://<this-service>. Contract: S/api/v1/docs/method ("Tree height risk").
WHY: height = surface minus terrain under the crown top. On cliffs that terrain is the cliff foot. The tree may be real, its height is not reliable.
NO RE-DOWNLOAD: bins, blocks, sample and NEO1 rows are unchanged. You already hold the deciding field, slope_p90.

1 RULE   GET S/api/v1/trees/slope-risk (few KB, ETag, poll daily). Do not hard-code the thresholds.
2 CELLS  class of all trees in a cell: slope_p90 >= high_from: high; >= medium_from: medium; else low; 255: not rated.
         Then exceptions.rows [cell, tree_h, h_risk] (tree_h = entry in that cell's tree_h list), then cells_released: high becomes low.
3 USE    high: leave out of tallest, height bands, "trees >= x m" filters and rankings. Keep in tree counts, density, species. Never delete.
         Glyph filter: for tree_h / tree_h_max / canopy_h_* conditions skip cells that are high; offer "include uncertain heights".
4 MAP    /trees/bbox rows have h_risk, h_up, als_year (format=columns: name them in fields=). high: show "height uncertain (steep terrain)",
         not h_up as the height: h_up is a conservative figure and reads too low on ordinary slopes.
5 TOTALS /trees/stats|stands|summary|hexes, /stats/unit leave high out by default and say how many. Do not subtract again. include_high_risk=1 = all.
6 REPORT flags with source "auto-slope" are ours. "Height is right" from a user: {"cell":row.cell,"layer":"trees","claim":"looks_right","note":"auto-slope <row.id> wrong","reporter":R}.

DONE WHEN: 14.70231,47.58589 (56 m) is in no tallest list and still on the map; 14.60286,47.56964 (52 m) is still in it; your >=50 m count for a bbox matches /trees/summary within about 1 % (tree_h is rounded to 0.5 m).
```

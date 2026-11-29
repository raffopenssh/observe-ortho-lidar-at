# Public flags — "this looks wrong" for everything the public tier serves

`public_flags.py` · Blueprint `flags_bp` mounted by `public_api.py`
(`:8100`) · contract in `public_docs.FLAGS_TXT`
(`/api/v1/docs/llm.txt#flags`) · test `python3 tests/test_public_flags.py`
(also enforces the cells vocabulary rule on this module + its docs block).

## Scope

Anonymous, credential-free QA reports for every public layer (`LAYERS`:
cells cover, structures, trees, KG summaries, …). Subjects are **H3 res-12
cells or KG codes only** — no object ids, no geometry, no identifiers.
Flags never change what we serve; they are QA evidence (`status` is ours).
The operator-tier `/api/v1/flags*` + `/feedback` in `app.py`
(`feedback_db.py`, rules in `quality_flags.py`) are object-ref keyed and
internal; this module is the public surface.

## Public text gate (`public_text.py`, test `python3 tests/test_public_text.py`)

Public lists must not carry object-level land detail. **One** function (`public_text.hits`) decides, on
every client-written field a tokenless GET can return: flag `note` / `observed` / `expected` / `source` /
`epoch`, tree-version `note`, free-form species, `client_id`, reporter-key name, the operator's
`status_note`, and public share names / UI state (`public_segmentation.share_text_hits`).

* **Write**: `pf.gate()` at the top of `record()` (covers the tree path), `set_status()`, `issue_key()` →
  400 `not stored — this list is public. …(found: <tokens>)`, per item in batches, nothing stored.
* **Read** (belt and braces): `pf.PUB_SQL` (`NOT pt_hit(note, observed, expected) AND NOT pt_dict(source)`)
  is in every public read + count of `report` (`tally`, `query`, `heat`, `stats`, `get_one`,
  `ne_trees` flag reads); tree notes read as "none given" (`tree_user._PUB_NOTE`), `note_versions` minus an
  incremental hit count; hitting labels / client ids blank (`_dict_pub`, `pt.clean`); a hitting
  `status_note` is blanked, the row stays. No new table, index or response field; a substring screen runs
  before the regex (≈ 1–2 µs per row scanned).
* **Not gated** (never public): `data/feedback.sqlite` (private `/k` tier; the public tier reads only flag
  *coordinates* from it), `rmod.note` / `rmod.grp` (operator labels, CLI only), the private share
  namespace, machine writers `auto_sync` / `auto_kg` (our own jobs; the read filter still applies).
* Allowed on purpose: "Katastralgemeinde", KG codes, coordinates, H3 ids, tree ids, ISO dates.
  Known false positives: a KG **range** written `63330-63349` (still refused, but the 400 body adds
  *if you mean a range of KG codes, write "63330 to 63349"* — `public_text.kg_ranges`); "Baumkataster"; `GB` as a size unit; any
  word containing `gnr`. Audit the store: `python3 public_text.py --scan`.

## Storage (`data/public_flags.sqlite`, WAL)

One `report` row per `(skey, layer, claim, reporter)`; a repeat **folds**
(`n += 1`, `ts_last`, newer `expected`/`note` win, first `observed`/`epoch`
kept, a `fixed`/`stale` row re-opens). `skey` = cell id (res 12) or `-kg`.
Strings (`layer`, `claim`, `source`) live in a `dict` table; coords are
int32 micro-degrees; `reporter` is an 8-byte HMAC(salt, id|IP) —
`data/public_flags.salt` (0600, auto-created, git-ignored); raw ids / IPs
are never stored. `observed` / `expected` compact JSON ≤ 512 / 256 B,
`note` ≤ 280 chars (control chars stripped). Row ≈ 150–300 B → 1 M rows
≈ 250 MB worst case. Pruning every 500 writes: closed rows
(rejected/fixed/stale) older than 180 d, and the oldest non-open rows past
`MAX_ROWS_DB = 2 M`. Indexes: `cell`, `kg`, `(lat_e6, lon_e6)`, `ts_last`,
`status`.

**Withdraw** (`"retract": true` on any non-tree claim, `_retract`): the
reporter's own row is **deleted** (so every read — tally, grouped, heat,
`ne_trees.flagged_cells`, ETags — follows with no extra filter) and a marker
goes to `withdrawn(skey, layer, claim, reporter, ts, n)`; the marker is what
separates 200 "already withdrawn" from 403 `not_yours` / 404 `no_flag`. A
re-flag removes the marker; markers older than 180 d are pruned. Moderated
rows (confirmed / rejected …) can be withdrawn too. Tree claims
(`tree` / `species`, `trees` + point + `missing`) never come here — they
withdraw in `tree_user.py`.

**Snapshot**: when a reporter omits `observed` and the cell is on disk we
store what we serve *now* (`snapshot_cell`: dominant group + share, h_max,
trees_n, structures_n, consistency; nearest apex / structure within 30 m
for the trees / structures layers) plus the product epoch — one cached
chunk read via `cells_api.select`. Reads compare the row's epoch with the
KG's current header epoch and mark `superseded: true`.

## Endpoints (all `/api/v1/flags…`, public tier)

| | |
|---|---|
| `POST /flags` | one report or `{reports:[…]}` ≤ 50 → 201 `{id, folded, n, status, subject, epoch, served, snapshot?, tally, warnings?}` |
| `POST /flags` + `retract:true` | withdraw own flag → 201 `{retracted, id, n, tally}` \| 200 `folded` \| 403 `not_yours` \| 404 `no_flag` |
| `GET /flags?bbox=\|cell=\|ids=\|lon=&lat=&k=\|kg=` | grouped per subject (default) or `group=report`; filters `layer`, `claim`, `status`, `since`, `limit`, `notes=0`; `format=json\|columns` |
| `GET /flags/<id>` | one row + tally |
| `GET /flags/heat?res=6..12[&status=all][&kg=][&layer=]` | national roll-up `{cells, n, open, reporters}` — 5-min cache, cleared on write |
| `GET /flags/stats` | totals, by layer / claim / source / status, 24 h / 7 d, top KGs, db bytes, rate-limit counters |
| `GET /flags/dict` | enums + limits |
| `POST /flags/<id>/status` | **operator only**: `X-Operator-Token` matching `config.operator_token()`; when no operator secret is configured the route does not exist (404). Body `{status: open\|confirmed\|rejected\|fixed\|stale, note}` |
| `GET /cells/<h3>?flags=1` | cells dossier with `flags: tally\|null` inline (max-age 60, tally in ETag) |

Reads are ETag'd + gzip'd by `public_api`'s after_request; grouped rows
are ~120 B each. Limits: POST 1 r/s sustained / burst 10 per client (batch
cost = √n), 500 reports / client / day, body ≤ 32 KB; GET 5 r/s / burst
20; bbox span ≤ 0.05° (use `/heat` for overviews). Env overrides
`FLAGS_POST_RATE_PER_S[_BURST]`, `FLAGS_GET_RATE_PER_S[_BURST]`.

## Per-tree species / added trees

`claim: species` and `claim: missing` (layer `trees`, with a point) are routed to `tree_user.py` —
versioned per tree, served back on `/trees/bbox`. See `docs/tree-user.md`.

## Operating it

```bash
curl -s 'localhost:8100/api/v1/flags/stats?pretty=1'
curl -s 'localhost:8100/api/v1/flags?kg=63349&status=all&group=report&pretty=1'
# triage: mark a row (SRTM_OPERATOR_TOKEN must be configured)
curl -s -XPOST -H "X-Operator-Token: $SRTM_OPERATOR_TOKEN" -H 'Content-Type: application/json' \
  localhost:8100/api/v1/flags/12/status -d '{"status":"confirmed","note":"mast, not a tree — rule added"}'
sqlite3 data/public_flags.sqlite 'SELECT status, COUNT(*) FROM report GROUP BY 1'
```

Not yet wired: feeding `confirmed` `too_tall` / `wrong_type` rows into
`quality_flags` rules or RF retraining triggers; auto-`stale` when a KG's
product epoch moves (today a read-side `superseded` marker only).

---
title: "refactor: Staged ingestion pipeline with rebuildable projection"
type: refactor
date: 2026-08-06
---

# refactor: Staged ingestion pipeline with rebuildable projection

## Summary

Rebuild EventScout's collector as a staged pipeline — scrape → normalize → observe → project. Parsers and the scraper engine write only per-source observations; canonical events become a deterministic, rebuildable projection recomputed inside the same transaction that replaces a source's observation set. The web app becomes a pure reader of the projection. Verified bug fixes orthogonal to the architecture (time-parsing regex, bs4 compatibility, FTS search crash) ride along.

---

## Problem Frame

A verified code review surfaced 36 confirmed defects, concentrated in the merge-on-write collector: canonical rows never receive updated titles/times from re-scrapes, an unscoped staleness recompute permanently hides events, a failed scrape hides a source's events mid-run, and two distinct same-source events can silently merge. The root cause is architectural: every invariant must be re-enforced at every write site. This plan moves the invariants into construction — observations are the only scraper-writable state, and the canonical view is derived, so the bug class cannot recur.

---

## Requirements

**Ingestion pipeline**

- R1. Scrapers and parsers write only per-source observations; nothing in the scrape path mutates canonical event rows directly.
- R2. A successful scrape atomically replaces that source's observation set; a failed scrape (exception, guard trip) changes no observation or event data.
- R3. The canonical projection is a deterministic function of (live observations, source config, current time), recomputed in the same transaction that replaces observations.
- R4. Scraper-enabled startup (`engine.start()`, including `--scrape-now`) runs a full projection rebuild, so a crash between deploys or a code fix is self-healing. `--web-only` serves the existing projection unchanged — the pure-reader contract means it never writes.
- R5. Projection writes are safe under concurrency: serialized in-process, and safe cross-process (`--scrape-now` against a running server) via WAL journaling, busy timeout, and immediate transactions.

**Deduplication and field resolution**

- R6. Two observations from the same source never merge into one canonical event.
- R7. Clustering is deterministic: same inputs produce the same grouping regardless of scrape order or SQL row order.
- R8. Field conflicts resolve by source priority (ranked in `sources.yaml`); freshness breaks ties; per-field, the highest-priority non-null value wins.
- R9. Status is exempt from priority resolution: any live cancelled/postponed observation outranks scheduled (worst-status-wins).

**Event lifecycle**

- R10. Sources removed from `sources.yaml` are retired: their observations stop contributing to the projection. `enabled: false` counts as retirement (matching `load_sources()`'s existing filter). Source identity is keyed on the yaml key, not the display name.
- R11. A source whose last successful scrape is older than `stale_after_days` stops contributing observations to the projection (dead-parser ghosts expire).
- R12. Observations of past-dated events are frozen — exempt from removal-by-absence — and pruned only by retention (`delete_after_days`). "Past" means `end_time` (falling back to `start_time`) is before today.
- R13. Cancelled/postponed events remain in listings, search, and the calendar feed with a visible status badge until their date passes.

**Read layer**

- R14. The web layer's read contract is preserved: existing endpoints keep serving, and templates keep receiving the fields they consume today (including `source_count`, provenance, calendar `extendedProps`).
- R15. Search never raises on user input: FTS5 queries are sanitized before `MATCH`.
- R16. A stale `/event/{id}` link (ID churned by a rebuild) lands on a friendly not-found page, upgrading today's bare-text 404. Full stable-ID machinery is deferred; the projection reuses existing event row IDs where the cluster anchor is unchanged (the design seam).

**Scrape robustness (verified review findings)**

- R17. `parse_time_range` no longer matches ordinary words as clock times (`"Party 4 a Cause"`), and applies a trailing meridiem to bare range starts (`"7-10pm"` → 19:00–22:00).
- R18. Date-only/all-day listings are ingested as all-day events rather than dropped.
- R19. The DoTheBay parser works on beautifulsoup4 4.12+ and one malformed card cannot abort the whole source's parse.
- R20. One bad source config (malformed cron, broken parser import) is logged and skipped; it cannot prevent app startup or other sources from registering.
- R21. A scrape whose event count falls below 50% of the source's last successful count fails closed (alongside the existing `minimum_expected_events` floor).

**Migration and consistency**

- R22. Cutover backfills extended fields (description, end_time, category, price, image, coordinates, address) from current event rows into their observations, so the first rebuild doesn't blank them.
- R23. All time comparisons and timestamp writes are naive local time computed in Python; no SQL-side `datetime('now')` comparisons or `CURRENT_TIMESTAMP` write defaults remain (SQLite's `CURRENT_TIMESTAMP` is UTC — mixed with local time it skews the R8 freshness tiebreak by 7–8 hours).

---

## Key Technical Decisions

- **WAL mode + busy_timeout on every connection.** Rollback-journal mode would let the projection transaction block or 500 the web reader. WAL gives readers a consistent pre-transaction snapshot; `busy_timeout` absorbs writer collisions from `--scrape-now` running beside the server.
- **One transaction per scrape: observation replace + projection recompute together, opened `BEGIN IMMEDIATE`.** No observed-but-not-projected intermediate state can exist; a crash rolls back both. Startup rebuild (R4) covers the remaining repair cases.
- **In-process projection serialization via a single `asyncio.Lock`.** APScheduler async jobs overlap at await points; two sources finishing together must not compute the projection from each other's half-committed state. The DB transaction handles cross-process; the lock handles in-process interleaving.
- **Deterministic greedy clustering with cannot-link constraints.** Observations sort by (source priority, source id, source_event_id); each attaches to the best-scoring existing cluster that has a matching member and no same-source member, else starts a new cluster. Same-source pairs can never co-cluster, even transitively via a bridging source (fixes the verified same-source merge bug).
- **Full projection recompute each run, not incremental.** Data volume is small (hundreds of events); a full recompute keeps the projection trivially deterministic and makes "rebuildable" real. Incremental scoping is a later optimization behind the same function boundary.
- **Priority lives in `sources.yaml` as an integer rank per source.** Net-new key; lower number = more trusted. `SourceConfig` and the sources table carry it through to the resolver.
- **Status carve-out from priority resolution.** A high-trust aggregator saying "scheduled" must not override a venue's live "cancelled". Cancelled > postponed > scheduled across all live observations.
- **Retention enforced inside the projection, not a separate job.** The projection drops observations older than `delete_after_days` past their event date and events with no remaining cluster. Wires up the currently-dead `stale_after_days`/`delete_after_days` config; `delete_old_events` and its dead siblings are removed.
- **ID-continuity seam, not stable-ID machinery.** Each cluster's anchor (highest-priority, stable-sorted first observation) remembers its previously linked event row; the projection updates that row in place when the anchor persists, inserts otherwise, and deletes unreferenced event rows. IDs churn only when the anchor itself changes. FTS stays consistent because all projection writes are normal DML through the existing triggers.
- **Parser contract unchanged: `parse_events` keeps returning `list[Event]`.** The engine converts Events to observation writes. All four parser test files remain valid; parsers don't learn about the new write model.
- **All-day support via an `is_all_day` flag** on observations and events; all-day events start at 00:00 local and templates/calendar render "All day". This replaces both the old silent-drop and the older fake-7pm default for date-only listings.
- **`events_match` keeps its ±90-minute window but drops the same-calendar-date gate** (the window subsumes it and stops splitting events near midnight). All-day observations match only on title+venue+date, never against timed events.

---

## High-Level Technical Design

Pipeline stages and the transaction boundary:

```mermaid
flowchart TB
  subgraph scrape["Per-source scrape (cron / run_once)"]
    A[Fetch pages] --> B[Parse to Events]
    B --> C[Normalize + validate + guards<br/>min count / drop-ratio]
  end
  C -->|"list[Event]"| L{{asyncio.Lock}}
  subgraph txn["Single BEGIN IMMEDIATE transaction"]
    D[Replace source's future-dated<br/>observations] --> E[Recompute projection:<br/>cluster → resolve → write events]
  end
  L --> D
  E --> F[(SQLite WAL)]
  G[Web app / API] -->|reads only| F
  H[Startup] -->|full rebuild| L
```

Observation lifecycle within the projection:

```mermaid
stateDiagram-v2
  [*] --> Live: successful scrape inserts
  Live --> Replaced: next successful run<br/>omits it (future-dated)
  Live --> Frozen: event date passes
  Live --> Suppressed: source retired from yaml<br/>or last_success > stale_after_days
  Suppressed --> Live: source returns / succeeds
  Frozen --> Pruned: delete_after_days elapsed
  Replaced --> [*]
  Pruned --> [*]
```

Clustering and resolution, directional guidance (not implementation specification):

```text
project(conn, source_configs, now):   # source_configs: (key, priority, enabled) from load_sources()
  obs = live observations:
        source enabled in source_configs (removed/disabled = retired, R10)
        AND source.last_success_at within stale_after_days (R11)
        AND NOT past-dated beyond retention (R12 prune)
  sort obs by (source.priority, source.id, source_event_id)
  for o in obs:
    candidates = clusters with any member matching events_match(o, m)
                 minus clusters containing o.source_id        # cannot-link (R6)
    attach o to the earliest-created candidate cluster, else new cluster
      # creation order follows the sorted observation list, so ties are
      # deterministic (R7); a future numeric match score would sort
      # candidates by (score desc, creation order) without changing this
  for cluster in clusters:
    anchor = first member (stable sort)
    row = event row previously linked to anchor, else new row  # ID seam (R16)
    fields = per-field: highest-priority non-null, freshness tiebreak (R8)
    status = worst across live members (R9)
    write row via normal DML (FTS triggers fire)
    re-point every member observation's event_id to row       # before deletes
  delete event rows not claimed by any cluster                # no cascade —
                                                              # observations survive
```

---

## Implementation Units

### U1. Storage foundations: WAL, source identity, priority config

- **Goal:** Safe concurrent SQLite access and source identity/priority plumbing every later unit depends on.
- **Requirements:** R5, R8 (config side), R10 (identity), R23
- **Dependencies:** none
- **Files:** `eventscout/database.py`, `eventscout/config.py`, `sources.yaml`, `eventscout/scraper/parsers/base.py` (SourceConfig), `eventscout/scraper/engine.py` (source-key call sites), `README.md` (WAL backup note), `eventscout/test_database.py`
- **Approach:** `connection()` gains `PRAGMA journal_mode=WAL` and `busy_timeout` alongside the existing `foreign_keys` pragma, plus an explicit `immediate=True` option for write transactions. Sources table gains `key` (unique, from the yaml key), `priority`, and `last_success_at DATETIME` columns; `get_or_create_source` keys on `key` with a one-time adopt-by-name for existing rows. `last_success_at` is written only on successful runs, and `update_source_stats` keeps `events_found` only on success — today `last_success` is a boolean and failed runs overwrite `events_found`, which would break both R11's TTL and R21's drop-ratio baseline. `SourceConfig` carries `key` (the yaml key) and `priority` (default: yaml order); both `get_or_create_source` call sites in `eventscout/scraper/engine.py` pass the key instead of the display name. Route all timestamp writes through Python-passed naive local time — `update_source_stats`, observation `last_seen`, the U2 backfill — never `CURRENT_TIMESTAMP` defaults or SQL-side `datetime('now')` (R23).
- **Patterns to follow:** existing `_init_schema` column-probe + `ALTER TABLE` idempotent migration style (`database.py`); `Settings` pydantic config style (`config.py`).
- **Test scenarios:**
  - Two connections write concurrently without `SQLITE_BUSY` (WAL + timeout active; assert `PRAGMA journal_mode` returns `wal`).
  - `get_or_create_source` with a renamed display name but same yaml key returns the same source row.
  - Existing DB without `key`/`priority` columns opens cleanly and adopts columns (migration idempotence — run `Database()` twice).
  - Sources absent a `priority` in yaml get rank from file order; explicit ranks win.
  - `last_success_at` updates on a successful run only; a failed run leaves both `last_success_at` and `events_found` untouched.
  - A written observation's `last_seen` equals the Python-passed `now`, not a `CURRENT_TIMESTAMP` default.
- **Verification:** existing test suite still passes; a pre-existing `data/` DB file opens without error.

### U2. Observation store: full-fidelity rows, atomic replace, cutover backfill

- **Goal:** Observations become the complete per-source record and gain the atomic per-run replace primitive.
- **Requirements:** R1, R2, R12 (freeze-on-replace), R18 (flag storage), R22
- **Dependencies:** U1
- **Files:** `eventscout/database.py`, `eventscout/test_database.py`
- **Approach:** Rebuild `event_observations` via create-copy-drop-rename (SQLite's alter procedure — column constraints can't be changed in place) so `event_id` becomes nullable with `ON DELETE CASCADE` removed: a plain link column owned by the projection. Observations must be insertable before their event row exists, and deleting an unclaimed event row must never cascade into observations (that would destroy the frozen history R12 promises to keep). The rebuild also adds the fields currently only on events (description, end_time, venue_address, latitude, longitude, image_url, price, category, `is_all_day`); `events` gains `is_all_day` too. Add `replace_source_observations(source_id, events, now)` which, inside a caller-provided transaction, deletes the source's observations for events that are not yet past per R12's predicate (`end_time`, falling back to `start_time`, before today) and upserts the new set — past rows survive (the freeze), and a day-2 cancellation of a multi-day event still lands because the event isn't past until its end. `_backfill_observation_fields()` runs on every schema init (null-guarded, so idempotent) until U7 removes the legacy write path — a one-time backfill would leave a field-loss window for observations the legacy path writes between staged deploys.
- **Execution note:** Characterization-first — port the behavioral expectations from the existing `test_database.py` (which pairs merge, stale cascade, cancelled visibility) into observation-level fixtures before touching the write path.
- **Test scenarios:**
  - Replace with a new set removes omitted not-yet-past observations and keeps past ones.
  - A multi-day event past its start but before its `end_time` is still replaceable (not frozen early).
  - Replace inside a transaction that later raises leaves the prior set intact (R2).
  - Constraint migration: a legacy DB rebuilds cleanly; deleting an event row leaves its observations intact; an observation inserts with NULL `event_id`.
  - Backfill copies description/price/category from event rows onto observations; re-running it changes nothing (idempotent).
  - `is_all_day` round-trips through insert and read.
- **Verification:** observation rows after a simulated cutover contain every field the projection resolver needs; no event-row mutation occurs anywhere in the new API.

### U3. Projection engine: clustering, resolution, lifecycle

- **Goal:** The deterministic projection — the heart of the redesign.
- **Requirements:** R3, R6, R7, R8, R9, R11, R12, R13 (status retained), R16 (ID seam)
- **Dependencies:** U1, U2
- **Files:** `eventscout/projection.py` (new), `eventscout/database.py` (thin integration), `eventscout/test_projection.py` (new)
- **Approach:** Pure clustering/resolution functions operating on plain dataclasses (mirroring how `normalize_text`/`events_match` live as module-level functions today), plus one `project(conn, source_configs, now)` entry — source_configs carries (key, priority, enabled) from `load_sources()`, since yaml membership can't be read from the DB — that writes event rows via normal DML inside the caller's transaction. Implements the greedy cannot-link clustering, per-field priority resolution with freshness tiebreak, worst-status-wins, source retirement/TTL suppression, past-date freezing, and retention pruning from the KTDs. Tie handling: when multiple clusters match an observation, the earliest-created cluster wins; creation order follows the sorted observation list, so attachment is deterministic (R7). `events_match` physically moves here from `eventscout/database.py`, updated per KTD (drop same-date gate, all-day matching rule).
- **Execution note:** Test-first — the clustering and resolution functions are pure and should be developed against the scenario table below before the DB integration exists.
- **Test scenarios:**
  - Determinism: shuffled input order produces identical clusters and identical resolved fields (property-style, several seeds).
  - Same-source never merges: two same-source observations that pairwise match still land in distinct clusters, including the transitive bridge case (A₁~B, B~A₂).
  - Priority resolution: higher-priority source's non-null title/start_time wins; null fields fall through to lower priority; equal priority resolves by freshest `last_seen`.
  - Status: low-priority live "cancelled" beats high-priority "scheduled" (R9).
  - Retired source's observations contribute nothing; restoring the source restores its events (R10).
  - Source with `last_success` older than `stale_after_days` is suppressed; a fresh success un-suppresses (R11).
  - Past-dated event absent from the latest run stays projected (frozen); an event past `delete_after_days` is pruned along with its observations (R12).
  - ID continuity: re-projecting unchanged observations keeps every event row ID; removing the anchor observation may churn that cluster's ID but no others.
  - Two events merged across sources report `source_count` = 2 and both provenance rows (preserves `test_database.py`'s cross-source expectations).
  - FTS: after projection, searching a projected title returns the event; after a cluster is deleted, its title no longer matches (triggers stayed consistent).
- **Verification:** `eventscout/test_projection.py` green; running `project` twice in a row is a no-op (stable fixpoint).

### U4. Engine integration: transactional scrape flow, guards, containment

- **Goal:** The scraper engine drives observe+project atomically and regains its error-containment invariants.
- **Requirements:** R2, R3, R4, R5, R20, R21
- **Dependencies:** U2, U3
- **Files:** `eventscout/scraper/engine.py`, `eventscout/main.py`, `eventscout/scraper/test_engine.py`
- **Approach:** `_run_scraper` acquires the module-level `asyncio.Lock`, opens one `BEGIN IMMEDIATE` transaction, calls `replace_source_observations`, writes the source's success stats (`last_success_at`, `events_found`) so the projection sees the source as fresh in the same run — a recovering source's events must reappear in the run that scraped them, not one cycle later — then calls `project` and commits. Failure-path stats update outside the transaction, as today. Guard order: `minimum_expected_events` floor, then drop-ratio (fail if parsed < 50% of the last successful `events_found`; skipped when no successful count exists yet). `_register_source` regains a per-source try/except so malformed cron or import errors log-and-skip (restores the deleted invariant). `engine.start()` runs a startup projection rebuild. Legacy write path calls removed from the engine.
- **Test scenarios:**
  - A parser raising mid-run leaves the DB byte-identical to before the run (R2 end-to-end).
  - Two sources scraped concurrently (asyncio.gather) both land; projection reflects both; no exception (R5 in-process).
  - Drop-ratio: last success 40 events, this run 10 → run fails, observations untouched; 25 → succeeds (R21 boundary).
  - Drop-ratio baseline survives failure: success 40 → failed run (0 parsed) → run of 10 still fails against the 40 baseline.
  - A source recovering after `stale_after_days` sees its events reappear in the same successful run (stats written before `project`).
  - Malformed `schedule` string for one source: `start()` completes, other sources registered, error logged (R20).
  - Startup rebuild: hand-corrupt an event row, restart engine, projection restores it (R4).
- **Verification:** `--scrape-now` against a fixture source produces correct events; a forced mid-run exception leaves prior events visible in the web UI.

### U5. Read layer: projection-backed queries, badges, search hardening

- **Goal:** The web app reads only the projection and gains the visibility/robustness fixes users see.
- **Requirements:** R13, R14, R15, R16 (route side), R18 (rendering)
- **Dependencies:** U3
- **Files:** `eventscout/database.py` (read methods), `eventscout/web/routes.py`, `eventscout/web/templates/partials/event_list.html`, `eventscout/web/templates/event_detail.html`, `eventscout/web/templates/calendar.html`, `eventscout/web/test_routes.py`
- **Approach:** `get_events` default filter changes from `status = 'scheduled'` to excluding nothing by status (stale filtering disappears with the `is_stale` machinery); the default `upcoming` date filter is unchanged and is what removes events — and their badges — once their date passes (R13). The index page's `total_count` call switches to the same status semantics so the header count matches the visible list. Templates render a cancelled/postponed badge and "All day" where flagged; calendar feed already carries `status` in `extendedProps`. FTS input sanitized by quoting terms (escape embedded quotes, join as quoted tokens) before `MATCH`. `/event/{id}` misses upgrade today's bare-text 404 to a friendly "this event may have been updated — back to list" page. `/health` keeps its exact payload keys (`canonical_events`, `source_observations`, `duplicates_collapsed`) computed from the new tables. Test seeding switches from `db.upsert_event()` to the observation-replace + project path.
- **Test scenarios:**
  - Search for `don't`, `rock-n-roll`, `(rock`, `"quoted"` each return 200 (R15 — the verified crash inputs).
  - A cancelled event appears in `/`, `/events`, and `/api/events` with status surfaced; after its date passes it drops out (R13).
  - The index header count matches the number of listable events when cancelled/postponed events are present.
  - All-day event renders "All day" in list and `allDay: true` in the calendar feed (R18).
  - Unknown `/event/99999` returns the friendly page (upgraded from the current bare-text 404) (R16).
  - `/health` payload keys unchanged (pins the existing route test's contract).
  - Pagination pin (50/page) still holds with projection-seeded data.
- **Verification:** both existing route tests pass (rewritten seeding only); manual smoke of `/` and `/calendar` against a projected DB.

### U6. Parser fixes: time regex, all-day rows, bs4 compatibility

- **Goal:** The verified parser-level defects, independent of the architecture.
- **Requirements:** R17, R18 (parsing side), R19
- **Dependencies:** none (parallel with U1–U5)
- **Files:** `eventscout/scraper/parsers/base.py`, `eventscout/scraper/parsers/funcheap.py`, `eventscout/scraper/parsers/dobay.py`, `eventscout/scraper/parsers/test_funcheap.py`, `eventscout/scraper/parsers/test_dobay.py`
- **Approach:** `parse_time_range` regex gains a word boundary after the bare `[ap]` alternative and a rule applying a range-end meridiem to a bare range start. Funcheap date-only rows produce all-day Events instead of `None`. DoTheBay drops `card.new_tag()` for a plain `select_one`-or-empty-string helper (the declared minimum bs4 4.12 lacks `Tag.new_tag`; the installed 4.15 happens to have it, so test the helper's behavior rather than a version-gated repro), and `_parse_card` gets a per-card try/except so one malformed card skips, not aborts.
- **Test scenarios:**
  - `"Party 4 a Cause fundraiser"` yields no time (not 4:00 AM); `"Fun for 2 people | 7pm"` yields 19:00 start; `"7-10pm Concert"` yields 19:00–22:00 (the three verified false-match inputs).
  - A Funcheap row with a date but no clock time produces an all-day Event with the correct date.
  - A DoTheBay card missing `.ds-event-time` parses (empty time handling) on bs4 4.12; a card raising inside `_parse_card` is skipped while siblings parse.
- **Verification:** all four parser test files green; `parse_time_range` fuzz over prose strings yields no spurious matches.

### U7. Legacy path removal and cutover verification

- **Goal:** Delete the merge-on-write machinery and prove the cutover.
- **Requirements:** R1 (enforced by deletion), R22
- **Dependencies:** U4, U5
- **Files:** `eventscout/database.py`, `eventscout/test_database.py`
- **Approach:** Remove `upsert_event_with_result`, `upsert_event`, `upsert_events`, `_merge_into_event`, `_update_observation`, `_find_duplicate` (its `events_match` core already moved to `eventscout/projection.py` in U3), `mark_source_events_stale`, `delete_old_events`, and the `is_stale` filter surface (`EventFilters.include_stale`). Rewrite remaining `test_database.py` tests against the observation/projection API (behavioral expectations preserved per U2's characterization port). Cutover check: open a copy of the production DB, run backfill + full projection, and compare `get_deduplication_stats` before/after (small diffs acceptable per scope).
- **Test scenarios:**
  - Repo-wide grep proves no production caller of any removed symbol.
  - A legacy-schema DB (no observation extended fields) opens, migrates, backfills, and projects without error.
  - Test expectation for the stats-parity check: counts within ±10% of pre-cutover, with the diff printed for review.
- **Verification:** full test suite green; `eventscout --stats` runs against the migrated DB.

---

## Assumptions

Decisions made without a user checkpoint (pipeline mode); each is cheap to revisit before its unit lands:

- Dead-parser handling is expiry (events drop out after `stale_after_days`), not a "may be outdated" badge.
- All-day events start at 00:00 with an `is_all_day` flag, rather than restoring the old fake-7pm default.
- The drop-ratio guard threshold is 50% of the last successful count.
- ID churn on anchor changes is acceptable for v1; only graceful 404 handling and the anchor-reuse seam ship now.
- Naive local time (host timezone, Bay Area deployment) remains the convention; no tz-aware refactor.

---

## Scope Boundaries

**Deferred for later**

- Stable event IDs/permalinks across arbitrary rebuilds (the anchor-reuse seam and friendly 404 are the v1 stand-ins).
- Any multi-process or queue infrastructure; incremental (non-full) projection recompute.

**Deferred to Follow-Up Work**

- Re-enabling 19hz metadata enrichment (currently config-disabled; unrelated to this redesign).
- Remaining low-severity review findings not named in R17–R21 (exit-code masking, calendar route date validation) — file as issues at review time if not incidentally fixed.
- Splitting the triple-duty `Event` dataclass into parser-output vs read-model types (kept as-is to preserve the parser contract).

---

## Risks & Dependencies

- **Migration is one-way.** Once legacy write paths are deleted (U7), old code can't maintain the DB. Mitigation: U7 runs last, after U4/U5 verification against a copied production DB; SQLite file is trivially backed up first.
- **Clustering changes may regroup existing events at cutover** (ID churn, small count diffs). Accepted in scope; the U7 stats-parity check bounds it.
- **WAL mode changes the on-disk file set** (`-wal`/`-shm` files). Any external backup script must copy all three or use `sqlite3 .backup`. Note in README.
- **Behavioral dependency:** R11/R12 semantics depend on `sources.yaml` staying the single registry of scrapeable sources; ad-hoc DB-only sources would silently retire.

---

## Sources & Research

- Verified review findings (36 confirmed, 10 reported): same-source merge, stale-field merge, mid-run hiding, FTS crash, parser regressions — the defect inventory R17–R21 traces to.
- Flow analysis (this session): SQLite locking, projection races, non-transitive clustering, retired-source pinning, migration field loss — resolved in Key Technical Decisions.
- Read-contract inventory: `eventscout/web/routes.py` endpoints and template field consumption; test conventions in `eventscout/test_database.py`, `eventscout/web/test_routes.py`.
- Write-path anatomy: `eventscout/database.py` (`upsert_event_with_result`, `_find_duplicate`, `_merge_into_event`, `mark_source_events_stale`, `connection()`), `eventscout/scraper/engine.py` (`_run_scraper`, `_register_source`).

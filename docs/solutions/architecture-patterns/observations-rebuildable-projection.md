---
title: Per-source observations with a deterministic rebuildable projection
date: 2026-08-06
category: architecture-patterns
module: ingestion
problem_type: architecture_pattern
component: database
severity: high
applies_when:
  - "Aggregating the same entities from multiple external sources with deduplication"
  - "Canonical state is currently mutated in place at write time (merge-on-write)"
  - "Output depends on the order sources happen to be scraped or ingested"
  - "Fixing a merge bug would require hand-repairing already-written canonical rows"
tags: [projection, deduplication, scraper-pipeline, sqlite, event-sourcing, migration, wal]
---

# Per-source observations with a deterministic rebuildable projection

## Context

EventScout aggregates Bay Area events from four scraper sources. The original collector had
each scraper write directly into the canonical `events` table, merging on write
(`_find_duplicate` → `_merge_into_event`). A high-effort code review surfaced 36 verified
findings, and nearly all of the serious ones traced to that one design decision:

- A failed scrape could hide a source's events mid-run (stale-marking and upserting ran in
  separate transactions with no rollback).
- Merges never updated `title`, `start_time`, or `venue_name`, so canonical rows drifted
  from what sources actually said, permanently — there was no way to recompute them.
- Which source "won" a merge depended on scrape order, so the same inputs produced
  different databases.
- Two listings from the *same* source could merge into one event (~200 events were lost
  this way; the rearchitecture recovered them, +0.9% on cutover).

The root problem: canonical state was **accumulated mutation**. Every bug fix faced the
question "and how do we repair the rows already written wrong?" — usually unanswerable.

## Guidance

Split ingestion into stages where raw data and derived data never share a writer:

```
scrape → normalize → observe (per-source raw records) → project (derived canonical events)
```

- **Scrapers write only observations.** One row per (source, source_event_id), holding
  exactly what that source said. Observations are the durable raw record; nothing else
  writes them, and they are never "merged."
- **Canonical events are a projection** — a pure function of (live observations, source
  registry). The projection clusters observations (greedy matching over a deterministically
  sorted list, with a hard cannot-link constraint between observations from the same
  source), then resolves each field independently: highest-priority source with a non-null
  value wins, freshness breaks rank ties. Status is the one exception — worst wins
  (cancelled > postponed > scheduled), because a cancellation from any source matters.
- **The projection is rebuildable.** It recomputes from scratch inside one transaction on
  every scrape. This dissolves the entire "repair bad rows" bug class: fix the projection
  logic, and the next run heals the data. It also makes the pipeline property-testable —
  shuffled observation order must produce byte-identical events.
- **Staleness is per-run replacement, not flags.** A successful scrape upserts the incoming
  set and prunes the source's absent not-yet-past observations in the same transaction.
  A failed scrape changes nothing, so users keep seeing the last good state. A source whose
  recorded success is older than the TTL is suppressed from the projection entirely; a
  source that never recorded a success counts as fresh (the cutover rule — otherwise
  migration day suppresses everything).
- **Give ids a continuity seam.** Each cluster reuses the event row its anchor observation
  already links to (upsert-then-prune, never delete-then-reinsert), and the events table
  uses an AUTOINCREMENT primary key so an id retired by churn is never reassigned to a
  different event — stale bookmarks 404 instead of silently showing the wrong event.

### Supporting SQLite idioms

The pattern runs a whole-table rewrite per scrape in a single-file database. These idioms
made it safe (all in `eventscout/database.py`):

- **WAL mode + `busy_timeout` + `BEGIN IMMEDIATE`** for every writer: readers never block,
  contending writers queue instead of failing.
- **Reads that issue multiple queries need an explicit `BEGIN`** to pin one WAL snapshot —
  bare SELECTs run in autocommit and can straddle a projection commit
  (`Database.snapshot()`).
- **Schema changes go through create-copy-drop-rename**: build `<table>_rebuilt`, copy the
  shared columns, drop the original, rename. Crash-safe (the original stays authoritative
  until the copy lands; a leftover `*_rebuilt` table is discarded on retry), and it sheds
  dead columns without needing `DROP COLUMN` support.
- **Order rebuilds parent-last.** Dropping a table performs an implicit `DELETE FROM`, so a
  legacy child table with `ON DELETE CASCADE` must be rebuilt (FK removed) before its
  parent table is dropped — otherwise the cascade eats the child rows.
- **Serialize the first-open migration across processes** with an `fcntl.flock` advisory
  lock on a sentinel file: `executescript` commits implicitly between statements, so a
  multi-step migration is not one atomic transaction and two processes constructing the
  database object can interleave it.

## Why This Matters

The rearchitecture fixed the root cause of 36 review findings at once instead of patching
them individually. Concretely:

- Cutover on a production copy went 1608 → 1622 events: the +0.9% was real events the old
  merge-on-write path had wrongly collapsed. Recomputation surfaced data loss that
  in-place mutation had made invisible.
- The projection reaches a stable fixpoint (running it twice changes nothing), which turned
  "is the migration correct?" into a checkable property rather than a judgment call.
- Determinism made the dedup logic testable with shuffled-input property tests; the old
  order-dependent merges could not be tested that way even in principle.

The cost: every scrape recomputes the world. At this scale (thousands of rows) that is
milliseconds inside one transaction. The pattern's economics change if the observation set
grows to where recomputation cannot fit in a write transaction — then incremental
projection or partitioned rebuilds become necessary.

## When to Apply

- Ingesting overlapping entities from several sources of differing trustworthiness
- Any time canonical rows are being mutated in place by more than one writer
- When "fix the bug" keeps implying "and also backfill the damaged rows"
- When output must be reproducible regardless of ingestion order

Not needed when a single source owns each record outright (no dedup, no conflict
resolution) — plain upserts are simpler and sufficient.

## Examples

Before — merge on write (order-dependent, unrepairable):

```python
def upsert_event(self, event):
    duplicate = self._find_duplicate(event)
    if duplicate:
        self._merge_into_event(duplicate, event)   # never updated title/start_time
    else:
        self._insert_event(event)                  # first writer wins forever
```

After — observe, then project (order-independent, self-healing):

```python
with db.connection(immediate=True) as conn:
    db.replace_source_observations(conn, source_id, scraped_events, now)  # raw record
    db.record_source_run(conn, source_id, success=True, ...)
    project(conn, source_configs, now)  # recompute all canonical events, same txn
```

Per-field resolution during projection (`eventscout/projection.py`):

```python
ordered = sorted(members, key=lambda m: (m.priority, -last_seen_ts(m), ...))
values = {name: first_non_null(ordered, name) for name in RESOLVED_FIELDS}
status = max(members, key=lambda m: STATUS_RANK[m.status]).status  # worst wins
```

## Related

- Plan: `docs/plans/2026-08-06-001-refactor-staged-ingestion-pipeline-plan.md`
- Implementation: PR #10 (rearchitecture), PR #11 and PR #12 (review follow-ups,
  closing issues #1–#9)
- Key modules: `eventscout/projection.py` (pure projection logic),
  `eventscout/database.py` (storage, migration idioms), `eventscout/scraper/engine.py`
  (transactional observe→project flow)

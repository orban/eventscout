# Concepts

Shared domain vocabulary for this project — entities, named processes, and status concepts with project-specific meaning. Seeded with core domain vocabulary, then accretes as ce-compound and ce-compound-refresh process learnings; direct edits are fine. Glossary only, not a spec or catch-all.

## Ingestion

### Source
An external event-listing site the collector scrapes, registered with a stable key and a trust priority. A Source's registration in the source registry — not its presence in the database — is what entitles its Observations to contribute to the Projection.

### Observation
One Source's raw record of a single event occurrence, keyed by the Source and that Source's own identifier for the listing. Observations are the durable raw layer: only a scrape run writes them, they are never merged with each other, and everything canonical is derived from them.

### Canonical Event
The deduplicated event the site actually serves, produced by resolving a Cluster of Observations. Canonical Events are derived state — no scraper writes them, and any of their fields can be recomputed from Observations at any time.

### Projection
The deterministic recomputation that turns the live Observations into the full set of Canonical Events, run inside one transaction on every scrape. Identical Observations always produce identical Canonical Events regardless of scrape order; fixing a Projection bug heals the data on the next run rather than requiring a repair of previously written rows.

### Cluster
A group of Observations the Projection judges to describe the same real-world occurrence. Two Observations from the same Source can never share a Cluster — a Source listing something twice means two events, and this constraint holds even when a third Source's Observation would otherwise bridge them.

### Anchor
The member Observation whose already-linked Canonical Event row a Cluster reuses, preserving the event's public id across recomputations. An id retired by churn is never reassigned to a different event; a stale link to it fails visibly instead of showing the wrong event.

### Source Priority
A Source's trust rank used during field resolution: for each field of a Canonical Event, the highest-priority Source with a value wins, with fresher observation breaking rank ties. Event status is the deliberate exception — the worst status reported by any Source wins, so a cancellation is never outranked.

### Per-Run Replace
The staleness model: a successful scrape replaces the Source's Observation set in one transaction, pruning listings that vanished before their date while leaving past ones as history. A failed scrape changes nothing, so readers keep seeing the Source's last good state.

### Stale Source
A Source whose most recent recorded success is older than the freshness window; its Observations are suppressed from the Projection until it succeeds again. A Source with no recorded success at all counts as fresh — absence of the record means it predates tracking, not that it went quiet.

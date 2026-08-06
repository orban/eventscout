# EventScout

EventScout collects public San Francisco event listings into one searchable SQLite database. It preserves every source observation, collapses likely cross-source duplicates into canonical event occurrences, and exposes the result through a CLI, JSON API, list view, and calendar.

It improves practical coverage; it cannot guarantee every event in San Francisco because private venue calendars, social posts, invitation-only events, and unindexed listings remain outside these sources.

## Sources

| Source | Coverage | Collection window |
|---|---|---|
| SF Funcheap | Free, inexpensive, civic, and neighborhood events | Calendar page horizon |
| DoTheBay | Music, nightlife, arts, comedy, and curated events | 30 days |
| SF Station | Broad local calendar including music, theater, comedy, film, and exhibitions | 30 days |
| 19Hz | Electronic music, DJ nights, and nightlife | Full published listing |

Only listings whose source location resolves to San Francisco are retained. Source runs fail closed when the parsed count falls below the configured minimum, preserving the last known-good snapshot instead of marking everything stale after a markup change.

## Deduplication model

`events` stores one canonical occurrence. `event_observations` stores each source's title, time, venue, URL, status, and freshness.

Matching is conservative and uses:

1. the same source event ID for refreshes;
2. normalized URLs on the same date;
3. an exact canonical key built from normalized title, local time, and venue;
4. fuzzy title and venue matching within a 90-minute window.

Separate showtimes remain separate. Conflicting venue claims remain separate rather than being force-merged. Every canonical event exposes its backing source links. Explicit cancellation and postponement markers are preserved; inactive events are excluded from default list and calendar queries.

## Quick start

Requires Python 3.11 or newer.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --editable '.[dev]'
.venv/bin/python -m playwright install chromium

# Collect all enabled sources once.
.venv/bin/eventscout --scrape-now

# Inspect canonical, observation, and deduplication counts.
.venv/bin/eventscout --stats

# Start only the web/API process.
.venv/bin/eventscout --web-only --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000>. The SQLite database is written to `data/eventscout.db` and is intentionally ignored by Git.

The database runs in WAL mode so a scrape and the web process can work on it at once. That means the on-disk database is three files: copying `eventscout.db` alone can produce a stale or torn backup. Back it up with `sqlite3 data/eventscout.db ".backup backup.db"`, or copy `eventscout.db`, `eventscout.db-wal`, and `eventscout.db-shm` together while nothing is writing.

Run one source during development:

```bash
.venv/bin/eventscout --scrape-now --source funcheap
.venv/bin/eventscout --scrape-now --source dothebay
.venv/bin/eventscout --scrape-now --source sfstation
.venv/bin/eventscout --scrape-now --source 19hz
```

## CLI

```text
eventscout --scrape-now [--source SOURCE]
eventscout --stats
eventscout --web-only [--host HOST] [--port PORT]
eventscout --debug
```

`--scrape-now` returns structured JSON with fetched page, parsed, created, merged, updated, rejected, and error counts for each source. It exits nonzero if any source fails.

## API

| Endpoint | Result |
|---|---|
| `GET /health` | Application readiness plus canonical/deduplication counts |
| `GET /api/events?start=...&end=...` | Active canonical events in FullCalendar format |
| `GET /api/events/{id}/sources` | Every source observation backing one event |
| `GET /api/sources` | Per-source scrape status and count |
| `GET /api/stats` | Canonical, observation, duplicate, category, and source counts |
| `GET /` | Searchable list view |
| `GET /events` | HTMX event-list partial |
| `GET /event/{id}` | Event details and provenance links |
| `GET /calendar` | Calendar view |

## Configuration

Source definitions live in `sources.yaml`. A source can use one URL or a date-template URL:

```yaml
sources:
  sfstation:
    name: "SF Station"
    url: "https://www.sfstation.com/calendar/{date}"
    parser: "sfstation"
    schedule: "45 */4 * * *"
    requires_js: false
    enabled: true
    extra:
      city: "San Francisco"
      days_ahead: 30
      date_format: "%m-%d-%Y"
      minimum_expected_events: 1
```

Application settings use `EVENTSCOUT_` environment variables or `.env`:

```env
EVENTSCOUT_HOST=127.0.0.1
EVENTSCOUT_PORT=8000
EVENTSCOUT_DEBUG=false
EVENTSCOUT_BROWSER_HEADLESS=true
EVENTSCOUT_BROWSER_TIMEOUT_MS=30000
EVENTSCOUT_LOG_LEVEL=INFO
```

## Adding a source

1. Add a `BaseParser` implementation under `eventscout/scraper/parsers/`.
2. Give every occurrence a stable `source_event_id`; include its occurrence time for recurring listings.
3. Filter location before returning `Event` objects.
4. Add representative parser behavior tests next to the parser.
5. Register the parser in `eventscout/scraper/parsers/__init__.py` and `sources.yaml`.
6. Run the parser against the live source twice and verify the second run only updates observations.

## Development and verification

```bash
.venv/bin/pytest --quiet
.venv/bin/pytest --cov=eventscout --cov-report=term-missing
.venv/bin/ruff format --check .
.venv/bin/ruff check .
.venv/bin/python -m compileall -q eventscout
```

The test suite covers parser contracts, SF-only filtering, recurring occurrence dates, cross-source deduplication, false-positive prevention, separate showtimes, source provenance, refresh idempotency, stale handling, cancellation propagation, and all HTML/API routes.

## License

[MIT](LICENSE)

# EventScout

Bay Area event aggregator: four scrapers collect listings into SQLite, cross-source
duplicates collapse into canonical events, served via FastAPI (list, calendar, JSON API).

## Commands

```bash
.venv/bin/pytest --quiet            # test suite (real SQLite via tmp_path, no mocks)
.venv/bin/ruff check .              # lint — the repo gates on ruff + pytest
.venv/bin/ruff format --check .
.venv/bin/eventscout --scrape-now   # one scrape cycle, JSON stats, nonzero on failure
.venv/bin/eventscout --web-only --host 127.0.0.1 --port 8000
```

## Architecture

Staged ingestion: scrape → observe → project. Scrapers write only per-source
observations (`event_observations`); canonical `events` rows are a deterministic,
rebuildable projection recomputed inside one transaction per scrape
(`eventscout/projection.py`). The web app is a pure reader. Never write `events`
directly — fix the projection and let the next run heal the data.

- `CONCEPTS.md` — shared domain vocabulary (Source, Observation, Projection, Cluster…),
  relevant when orienting to the codebase or discussing domain concepts
- `docs/solutions/` — documented solutions to past problems (bugs, patterns, practices),
  organized by category with YAML frontmatter (`module`, `tags`, `problem_type`),
  relevant when implementing or debugging in documented areas
- `docs/plans/` — implementation plans; decision artifacts, not execution state

## Gotchas

- Constructing `Database()` runs a one-way schema migration on the file it opens. Never
  point new code at `data/eventscout.db` for experiments — copy it first.
- Tests import shared helpers from `eventscout/conftest.py` (`make_event`, `observe`,
  `project_all`, `NOW`) — extend those instead of adding per-file builders.

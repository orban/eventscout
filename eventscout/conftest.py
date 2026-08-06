"""Shared test helpers: the one Event builder, seed helper, and reference clock.

pytest discovers this file for every test module under the package; test files import
the helpers from here instead of carrying their own drifted copies.
"""

import sqlite3
from datetime import datetime

from eventscout.database import Database, Event, EventFilters, Source
from eventscout.projection import ProjectionSource

NOW = datetime(2026, 8, 6, 9, 0)


def make_event(
    source: Source | None = None,
    source_event_id: str = "",
    *,
    title: str,
    start_time: datetime,
    venue_name: str | None = "The Chapel",
    url: str | None = None,
    source_id: int | None = None,
    **overrides,
) -> Event:
    """Build one source listing; a `source` fills in its id and a derived url."""
    if source is not None:
        source_id = source.id
        url = url or f"https://{source.key}.example/{source_event_id or 'event'}"
    return Event(
        title=title,
        start_time=start_time,
        venue_name=venue_name,
        url=url or f"https://example.com/{source_event_id or 'event'}",
        source_id=source_id,
        source_event_id=source_event_id,
        **overrides,
    )


def add_source(db: Database, key: str, priority: int = 1, succeeded_at: datetime = NOW) -> Source:
    """A registered source whose last success is pinned at `succeeded_at`."""
    source = db.get_or_create_source(key, key.title(), priority=priority)
    db.update_source_stats(source.id, success=True, events_found=1, now=succeeded_at)
    return db.get_or_create_source(key, key.title(), priority=priority)


def observe(
    db: Database,
    source: Source,
    events: list[Event],
    now: datetime = NOW,
    *,
    record_stats: bool = False,
) -> None:
    """Seed the way the scraper does: replace the source's set inside one transaction.

    `record_stats=True` also records a successful run at `now`; the default leaves the
    source's success timestamp alone so tests pinning `last_success_at` (TTL
    suppression) keep their setup.
    """
    with db.connection(immediate=True) as conn:
        if record_stats:
            db.record_source_run(conn, source.id, success=True, events_found=len(events), now=now)
        db.replace_source_observations(conn, source.id, events, now=now)


def configs(*sources: Source, enabled: bool = True) -> list[ProjectionSource]:
    return [
        ProjectionSource(key=source.key, priority=source.priority or 1, enabled=enabled)
        for source in sources
    ]


def project_all(db: Database, *sources: Source, now: datetime = NOW) -> int:
    return db.rebuild_projection(configs(*sources), now=now)


def projected(db: Database, limit: int = 500) -> list[Event]:
    return db.get_events(EventFilters(limit=limit))


def observations(db: Database, source_id: int) -> dict[str, sqlite3.Row]:
    with db.connection() as conn:
        rows = conn.execute(
            "SELECT * FROM event_observations WHERE source_id = ?", (source_id,)
        ).fetchall()
    return {row["source_event_id"]: row for row in rows}

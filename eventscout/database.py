"""SQLite database layer with FTS5 full-text search."""

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterator

from eventscout.config import settings


def _parse_datetime(value) -> datetime | None:
    """Parse a datetime value from SQLite (may be string or datetime)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        # Try ISO format first
        for fmt in [
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M:%S.%f",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%dT%H:%M:%S.%f",
        ]:
            try:
                return datetime.strptime(value, fmt)
            except ValueError:
                continue
    return None


def _row_to_event(row: sqlite3.Row) -> "Event":
    """Convert a database row to an Event, parsing datetime fields."""
    data = dict(row)
    # Parse datetime fields
    for field in ["start_time", "end_time", "created_at", "updated_at"]:
        if field in data:
            data[field] = _parse_datetime(data[field])
    return Event(**data)


def _row_to_source(row: sqlite3.Row) -> "Source":
    """Convert a database row to a Source, parsing datetime fields."""
    data = dict(row)
    if "last_scraped" in data:
        data["last_scraped"] = _parse_datetime(data["last_scraped"])
    return Source(**data)


@dataclass
class Event:
    """Event data model."""

    id: int | None = None
    title: str = ""
    description: str | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None
    venue_name: str | None = None
    venue_address: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    url: str = ""
    image_url: str | None = None
    price: str | None = None
    category: str | None = None
    source_id: int | None = None
    source_event_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    is_stale: bool = False


@dataclass
class Source:
    """Event source data model."""

    id: int | None = None
    name: str = ""
    last_scraped: datetime | None = None
    last_success: bool | None = None
    events_found: int = 0


@dataclass
class EventFilters:
    """Filters for querying events."""

    search: str | None = None
    category: str | None = None
    start_date: datetime | None = None
    end_date: datetime | None = None
    source_id: int | None = None
    include_stale: bool = False
    limit: int = 100
    offset: int = 0


SCHEMA = """
-- Sources table
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    last_scraped DATETIME,
    last_success BOOLEAN,
    events_found INTEGER DEFAULT 0
);

-- Events table
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT,
    start_time DATETIME NOT NULL,
    end_time DATETIME,
    venue_name TEXT,
    venue_address TEXT,
    latitude REAL,
    longitude REAL,
    url TEXT NOT NULL,
    image_url TEXT,
    price TEXT,
    category TEXT,
    source_id INTEGER REFERENCES sources(id),
    source_event_id TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    is_stale BOOLEAN DEFAULT FALSE,
    UNIQUE(source_id, source_event_id)
);

-- Indexes for common queries
CREATE INDEX IF NOT EXISTS idx_events_start_time ON events(start_time);
CREATE INDEX IF NOT EXISTS idx_events_category ON events(category);
CREATE INDEX IF NOT EXISTS idx_events_source_id ON events(source_id);
CREATE INDEX IF NOT EXISTS idx_events_is_stale ON events(is_stale);

-- FTS5 virtual table for full-text search
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
    title,
    description,
    venue_name,
    content=events,
    content_rowid=id
);

-- Triggers to keep FTS in sync
CREATE TRIGGER IF NOT EXISTS events_ai AFTER INSERT ON events BEGIN
    INSERT INTO events_fts(rowid, title, description, venue_name)
    VALUES (new.id, new.title, new.description, new.venue_name);
END;

CREATE TRIGGER IF NOT EXISTS events_ad AFTER DELETE ON events BEGIN
    INSERT INTO events_fts(events_fts, rowid, title, description, venue_name)
    VALUES ('delete', old.id, old.title, old.description, old.venue_name);
END;

CREATE TRIGGER IF NOT EXISTS events_au AFTER UPDATE ON events BEGIN
    INSERT INTO events_fts(events_fts, rowid, title, description, venue_name)
    VALUES ('delete', old.id, old.title, old.description, old.venue_name);
    INSERT INTO events_fts(rowid, title, description, venue_name)
    VALUES (new.id, new.title, new.description, new.venue_name);
END;
"""


class Database:
    """SQLite database manager with FTS5 support."""

    def __init__(self, db_path: Path | None = None):
        """Initialize database connection.

        Args:
            db_path: Path to SQLite database file. Defaults to settings.db_path.
        """
        self.db_path = db_path or settings.db_path
        self._ensure_data_dir()
        self._init_schema()

    def _ensure_data_dir(self) -> None:
        """Create data directory if it doesn't exist."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def _init_schema(self) -> None:
        """Initialize database schema."""
        with self.connection() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Context manager for database connections."""
        conn = sqlite3.connect(
            self.db_path,
            detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # Source operations

    def get_or_create_source(self, name: str) -> Source:
        """Get existing source or create new one."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM sources WHERE name = ?", (name,)
            ).fetchone()
            if row:
                return _row_to_source(row)

            cursor = conn.execute(
                "INSERT INTO sources (name) VALUES (?) RETURNING *", (name,)
            )
            row = cursor.fetchone()
            return _row_to_source(row)

    def update_source_stats(
        self, source_id: int, success: bool, events_found: int
    ) -> None:
        """Update source scrape statistics."""
        with self.connection() as conn:
            conn.execute(
                """
                UPDATE sources
                SET last_scraped = CURRENT_TIMESTAMP,
                    last_success = ?,
                    events_found = ?
                WHERE id = ?
                """,
                (success, events_found, source_id),
            )

    def get_all_sources(self) -> list[Source]:
        """Get all sources."""
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM sources ORDER BY name").fetchall()
            return [_row_to_source(row) for row in rows]

    # Event operations

    def upsert_event(self, event: Event) -> Event:
        """Insert or update an event (by source_id + source_event_id)."""
        with self.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO events (
                    title, description, start_time, end_time,
                    venue_name, venue_address, latitude, longitude,
                    url, image_url, price, category, source_id, source_event_id, is_stale
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_id, source_event_id) DO UPDATE SET
                    title = excluded.title,
                    description = excluded.description,
                    start_time = excluded.start_time,
                    end_time = excluded.end_time,
                    venue_name = excluded.venue_name,
                    venue_address = excluded.venue_address,
                    latitude = excluded.latitude,
                    longitude = excluded.longitude,
                    url = excluded.url,
                    image_url = excluded.image_url,
                    price = excluded.price,
                    category = excluded.category,
                    updated_at = CURRENT_TIMESTAMP,
                    is_stale = FALSE
                RETURNING *
                """,
                (
                    event.title,
                    event.description,
                    event.start_time,
                    event.end_time,
                    event.venue_name,
                    event.venue_address,
                    event.latitude,
                    event.longitude,
                    event.url,
                    event.image_url,
                    event.price,
                    event.category,
                    event.source_id,
                    event.source_event_id,
                    event.is_stale,
                ),
            )
            row = cursor.fetchone()
            return _row_to_event(row)

    def upsert_events(self, events: list[Event]) -> int:
        """Bulk upsert events. Returns count of inserted/updated."""
        count = 0
        for event in events:
            self.upsert_event(event)
            count += 1
        return count

    def get_events(self, filters: EventFilters | None = None) -> list[Event]:
        """Query events with optional filters."""
        filters = filters or EventFilters()
        conditions = []
        params = []

        # Full-text search
        if filters.search:
            conditions.append(
                "events.id IN (SELECT rowid FROM events_fts WHERE events_fts MATCH ?)"
            )
            params.append(filters.search)

        # Category filter
        if filters.category:
            conditions.append("events.category = ?")
            params.append(filters.category)

        # Date range
        if filters.start_date:
            conditions.append("events.start_time >= ?")
            params.append(filters.start_date)
        if filters.end_date:
            conditions.append("events.start_time <= ?")
            params.append(filters.end_date)

        # Source filter
        if filters.source_id:
            conditions.append("events.source_id = ?")
            params.append(filters.source_id)

        # Stale filter
        if not filters.include_stale:
            conditions.append("events.is_stale = FALSE")

        # Build query
        where_clause = " AND ".join(conditions) if conditions else "1=1"
        query = f"""
            SELECT events.* FROM events
            WHERE {where_clause}
            ORDER BY events.start_time ASC
            LIMIT ? OFFSET ?
        """
        params.extend([filters.limit, filters.offset])

        with self.connection() as conn:
            rows = conn.execute(query, params).fetchall()
            return [_row_to_event(row) for row in rows]

    def get_event_by_id(self, event_id: int) -> Event | None:
        """Get single event by ID."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM events WHERE id = ?", (event_id,)
            ).fetchone()
            return _row_to_event(row) if row else None

    def get_categories(self) -> list[str]:
        """Get list of distinct categories."""
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT category FROM events
                WHERE category IS NOT NULL AND is_stale = FALSE
                ORDER BY category
                """
            ).fetchall()
            return [row["category"] for row in rows]

    def mark_source_events_stale(self, source_id: int) -> int:
        """Mark all events from a source as stale. Returns count."""
        with self.connection() as conn:
            cursor = conn.execute(
                "UPDATE events SET is_stale = TRUE WHERE source_id = ?",
                (source_id,),
            )
            return cursor.rowcount

    def delete_old_events(self, days: int) -> int:
        """Delete events older than specified days. Returns count."""
        with self.connection() as conn:
            cursor = conn.execute(
                """
                DELETE FROM events
                WHERE start_time < datetime('now', ? || ' days')
                """,
                (-days,),
            )
            return cursor.rowcount

    def get_event_count(self) -> int:
        """Get total count of non-stale events."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as count FROM events WHERE is_stale = FALSE"
            ).fetchone()
            return row["count"]

    def get_events_for_calendar(
        self, start: datetime, end: datetime
    ) -> list[dict]:
        """Get events formatted for FullCalendar."""
        filters = EventFilters(start_date=start, end_date=end, limit=1000)
        events = self.get_events(filters)
        return [
            {
                "id": e.id,
                "title": e.title,
                "start": e.start_time.isoformat() if e.start_time else None,
                "end": e.end_time.isoformat() if e.end_time else None,
                "url": f"/event/{e.id}",
                "extendedProps": {
                    "venue": e.venue_name,
                    "category": e.category,
                    "price": e.price,
                },
            }
            for e in events
            if e.start_time
        ]

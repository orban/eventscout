"""SQLite storage for canonical events and source-level observations."""

import html
import re
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from eventscout.config import settings

sqlite3.register_adapter(datetime, lambda value: value.isoformat(" "))
sqlite3.register_converter("DATETIME", lambda raw: datetime.fromisoformat(raw.decode()))

BUSY_TIMEOUT_MS = 5000

TRACKING_QUERY_KEYS = {
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "ref",
    "source",
}


def _parse_datetime(value) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


@dataclass
class Event:
    """A canonical event assembled from one or more source observations."""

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
    canonical_key: str | None = None
    status: str = "scheduled"
    is_all_day: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None
    is_stale: bool = False
    source_count: int = 1
    source_names: str | None = None


@dataclass
class Source:
    """Collector source and its latest run status."""

    id: int | None = None
    name: str = ""
    key: str | None = None
    priority: int | None = None
    last_scraped: datetime | None = None
    last_success: bool | None = None
    last_success_at: datetime | None = None
    events_found: int = 0


@dataclass
class EventSource:
    """One source observation attached to a canonical event."""

    id: int
    event_id: int
    source_id: int
    source_name: str
    source_event_id: str
    url: str
    title: str
    start_time: datetime
    venue_name: str | None
    status: str
    last_seen: datetime | None
    is_stale: bool


@dataclass
class UpsertResult:
    event: Event
    status: Literal["created", "merged", "updated"]


@dataclass
class EventFilters:
    search: str | None = None
    category: str | None = None
    start_date: datetime | None = None
    end_date: datetime | None = None
    source_id: int | None = None
    include_stale: bool = False
    include_inactive: bool = False
    limit: int = 100
    offset: int = 0


SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    key TEXT UNIQUE,
    priority INTEGER,
    last_scraped DATETIME,
    last_success BOOLEAN,
    last_success_at DATETIME,
    events_found INTEGER DEFAULT 0
);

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
    canonical_key TEXT,
    status TEXT NOT NULL DEFAULT 'scheduled',
    is_all_day BOOLEAN DEFAULT FALSE,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    is_stale BOOLEAN DEFAULT FALSE,
    UNIQUE(source_id, source_event_id)
);

CREATE INDEX IF NOT EXISTS idx_events_start_time ON events(start_time);
CREATE INDEX IF NOT EXISTS idx_events_category ON events(category);
CREATE INDEX IF NOT EXISTS idx_events_source_id ON events(source_id);
CREATE INDEX IF NOT EXISTS idx_events_is_stale ON events(is_stale);

CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
    title,
    description,
    venue_name,
    content=events,
    content_rowid=id
);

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

OBSERVATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS {table} (
    id INTEGER PRIMARY KEY,
    event_id INTEGER,
    source_id INTEGER NOT NULL REFERENCES sources(id),
    source_event_id TEXT NOT NULL,
    url TEXT NOT NULL,
    normalized_url TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT,
    start_time DATETIME NOT NULL,
    end_time DATETIME,
    venue_name TEXT,
    venue_address TEXT,
    latitude REAL,
    longitude REAL,
    image_url TEXT,
    price TEXT,
    category TEXT,
    is_all_day BOOLEAN DEFAULT FALSE,
    status TEXT NOT NULL DEFAULT 'scheduled',
    last_seen DATETIME,
    is_stale BOOLEAN DEFAULT FALSE,
    UNIQUE(source_id, source_event_id)
)
"""

OBSERVATION_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_observations_event_id ON event_observations(event_id);
CREATE INDEX IF NOT EXISTS idx_observations_source_id ON event_observations(source_id);
CREATE INDEX IF NOT EXISTS idx_observations_normalized_url ON event_observations(normalized_url);
"""

OBSERVATION_BACKFILL_COLUMNS = (
    "description",
    "end_time",
    "venue_address",
    "latitude",
    "longitude",
    "image_url",
    "price",
    "category",
)

OBSERVATION_EXTENDED_COLUMNS = (*OBSERVATION_BACKFILL_COLUMNS, "is_all_day")


def normalize_text(value: str | None) -> str:
    """Normalize human text for deterministic matching."""
    if not value:
        return ""
    value = html.unescape(value)
    value = unicodedata.normalize("NFKD", value)
    value = "".join(char for char in value if not unicodedata.combining(char))
    value = value.casefold().replace("&", " and ")
    return " ".join(re.findall(r"[a-z0-9]+", value))


def normalize_venue(value: str | None) -> str:
    normalized = normalize_text(value)
    normalized = re.sub(r"\b(?:san francisco|sf|california|ca)\b", " ", normalized)
    normalized = re.sub(r"^the\s+", "", normalized)
    return " ".join(normalized.split())


def normalize_url(value: str) -> str:
    """Remove tracking noise without conflating distinct ticket URLs."""
    if not value:
        return ""
    parts = urlsplit(value)
    query = [
        (key, item)
        for key, item in parse_qsl(parts.query, keep_blank_values=True)
        if not key.casefold().startswith("utm_") and key.casefold() not in TRACKING_QUERY_KEYS
    ]
    host = parts.netloc.casefold()
    if host.startswith("www."):
        host = host[4:]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.casefold(), host, path, urlencode(query), ""))


def canonical_key(event: Event) -> str:
    if not event.start_time:
        raise ValueError("event.start_time is required")
    return "|".join(
        [
            normalize_text(event.title),
            event.start_time.strftime("%Y-%m-%dT%H:%M"),
            normalize_venue(event.venue_name),
        ]
    )


def _tokens(value: str) -> set[str]:
    return {token for token in value.split() if token}


def _similarity(left: str, right: str) -> tuple[float, float]:
    if not left or not right:
        return 0.0, 0.0
    sequence = SequenceMatcher(None, left, right).ratio()
    left_tokens = _tokens(left)
    right_tokens = _tokens(right)
    containment = len(left_tokens & right_tokens) / min(len(left_tokens), len(right_tokens))
    return sequence, containment


def events_match(left: Event, right: Event) -> bool:
    """Conservatively decide whether two observations describe one occurrence."""
    if not left.start_time or not right.start_time:
        return False
    if left.start_time.date() != right.start_time.date():
        return False
    if abs((left.start_time - right.start_time).total_seconds()) > 90 * 60:
        return False

    title_sequence, title_containment = _similarity(
        normalize_text(left.title), normalize_text(right.title)
    )
    left_venue = normalize_venue(left.venue_name)
    right_venue = normalize_venue(right.venue_name)
    venue_sequence, venue_containment = _similarity(left_venue, right_venue)

    if left_venue and right_venue:
        venue_matches = venue_sequence >= 0.72 or venue_containment >= 0.8
    else:
        venue_matches = title_sequence >= 0.97

    title_matches = title_sequence >= 0.88 or title_containment >= 0.8
    return title_matches and venue_matches


def _row_to_event(row: sqlite3.Row) -> Event:
    data = dict(row)
    for column in ["start_time", "end_time", "created_at", "updated_at"]:
        if column in data:
            data[column] = _parse_datetime(data[column])
    return Event(**data)


def _row_to_source(row: sqlite3.Row) -> Source:
    data = dict(row)
    data["last_scraped"] = _parse_datetime(data.get("last_scraped"))
    data["last_success_at"] = _parse_datetime(data.get("last_success_at"))
    return Source(**data)


class Database:
    """SQLite manager with cross-source deduplication and FTS5 search."""

    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path or settings.db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connection(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        """Open a connection; `immediate` takes the write lock up front via BEGIN IMMEDIATE."""
        conn = sqlite3.connect(
            self.db_path,
            detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES,
            timeout=BUSY_TIMEOUT_MS / 1000,
            isolation_level=None if immediate else "DEFERRED",
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connection() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(events)").fetchall()}
            if columns and "canonical_key" not in columns:
                conn.execute("ALTER TABLE events ADD COLUMN canonical_key TEXT")
            if columns and "status" not in columns:
                conn.execute(
                    "ALTER TABLE events ADD COLUMN status TEXT NOT NULL DEFAULT 'scheduled'"
                )
            if columns and "is_all_day" not in columns:
                conn.execute("ALTER TABLE events ADD COLUMN is_all_day BOOLEAN DEFAULT FALSE")
            conn.executescript(SCHEMA)
            conn.execute(OBSERVATIONS_TABLE.format(table="event_observations"))
            source_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(sources)").fetchall()
            }
            if "key" not in source_columns:
                conn.execute("ALTER TABLE sources ADD COLUMN key TEXT")
                conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_sources_key ON sources(key)")
            if "priority" not in source_columns:
                conn.execute("ALTER TABLE sources ADD COLUMN priority INTEGER")
            if "last_success_at" not in source_columns:
                conn.execute("ALTER TABLE sources ADD COLUMN last_success_at DATETIME")
            observation_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(event_observations)").fetchall()
            }
            if "status" not in observation_columns:
                conn.execute(
                    "ALTER TABLE event_observations "
                    "ADD COLUMN status TEXT NOT NULL DEFAULT 'scheduled'"
                )
            if self._observations_need_rebuild(conn):
                self._rebuild_observations(conn)
            conn.executescript(OBSERVATION_INDEXES)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_canonical_key ON events(canonical_key)"
            )
            now = datetime.now()
            self._backfill_observations(conn, now)
            self._backfill_observation_fields(conn, now)

    def _observations_need_rebuild(self, conn: sqlite3.Connection) -> bool:
        """Detect the pre-projection table shape: NOT NULL/cascading event_id or missing fields."""
        info = conn.execute("PRAGMA table_info(event_observations)").fetchall()
        if not info:
            return False
        columns = {row["name"]: row for row in info}
        if any(column not in columns for column in OBSERVATION_EXTENDED_COLUMNS):
            return True
        if columns["event_id"]["notnull"]:
            return True
        return any(
            row["table"] == "events"
            for row in conn.execute("PRAGMA foreign_key_list(event_observations)").fetchall()
        )

    def _rebuild_observations(self, conn: sqlite3.Connection) -> None:
        """SQLite cannot drop a column constraint in place, so copy through a fresh table.

        The old table is dropped only once the copy lands, so an interrupted rebuild
        leaves the original rows authoritative and the next open retries.
        """
        legacy_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(event_observations)").fetchall()
        }
        conn.execute("DROP TABLE IF EXISTS event_observations_rebuilt")
        conn.execute(OBSERVATIONS_TABLE.format(table="event_observations_rebuilt"))
        shared = ", ".join(
            row["name"]
            for row in conn.execute("PRAGMA table_info(event_observations_rebuilt)").fetchall()
            if row["name"] in legacy_columns
        )
        conn.execute(
            f"INSERT INTO event_observations_rebuilt ({shared}) "
            f"SELECT {shared} FROM event_observations"
        )
        conn.execute("DROP TABLE event_observations")
        conn.execute("ALTER TABLE event_observations_rebuilt RENAME TO event_observations")

    def _backfill_observations(self, conn: sqlite3.Connection, now: datetime) -> None:
        rows = conn.execute(
            """
            SELECT * FROM events
            WHERE source_id IS NOT NULL AND source_event_id IS NOT NULL
              AND NOT EXISTS (
                SELECT 1 FROM event_observations observation
                WHERE observation.source_id = events.source_id
                  AND observation.source_event_id = events.source_event_id
              )
            """
        ).fetchall()
        for row in rows:
            event = _row_to_event(row)
            key = canonical_key(event)
            conn.execute("UPDATE events SET canonical_key = ? WHERE id = ?", (key, event.id))
            conn.execute(
                """
                INSERT INTO event_observations (
                    event_id, source_id, source_event_id, url, normalized_url,
                    title, start_time, venue_name, status, last_seen, is_stale
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.source_id,
                    event.source_event_id,
                    event.url,
                    normalize_url(event.url),
                    event.title,
                    event.start_time,
                    event.venue_name,
                    event.status,
                    now,
                    event.is_stale,
                ),
            )

    def _backfill_observation_fields(self, conn: sqlite3.Connection, now: datetime) -> None:
        """Copy extended fields from linked events onto observations that still lack them."""
        copied = ", ".join(
            f"{column} = COALESCE({column}, "
            f"(SELECT {column} FROM events WHERE events.id = event_observations.event_id))"
            for column in OBSERVATION_BACKFILL_COLUMNS
        )
        missing = " OR ".join(f"{column} IS NULL" for column in OBSERVATION_BACKFILL_COLUMNS)
        conn.execute(
            f"""
            UPDATE event_observations
            SET {copied}, last_seen = COALESCE(last_seen, ?)
            WHERE event_id IS NOT NULL AND ({missing} OR last_seen IS NULL)
            """,
            (now,),
        )

    def get_or_create_source(
        self, key: str, name: str | None = None, priority: int | None = None
    ) -> Source:
        """Resolve a source by its yaml key, adopting a legacy row that predates keys."""
        display_name = name or key
        with self.connection() as conn:
            row = conn.execute("SELECT id FROM sources WHERE key = ?", (key,)).fetchone()
            if not row:
                legacy = conn.execute(
                    "SELECT id FROM sources WHERE key IS NULL AND name = ?", (display_name,)
                ).fetchone()
                if legacy:
                    conn.execute("UPDATE sources SET key = ? WHERE id = ?", (key, legacy["id"]))
                else:
                    conn.execute(
                        "INSERT INTO sources (key, name) VALUES (?, ?)", (key, display_name)
                    )
            conn.execute(
                "UPDATE sources SET name = ?, priority = COALESCE(?, priority) WHERE key = ?",
                (display_name, priority, key),
            )
            return _row_to_source(
                conn.execute("SELECT * FROM sources WHERE key = ?", (key,)).fetchone()
            )

    def update_source_stats(
        self,
        source_id: int,
        success: bool,
        events_found: int,
        now: datetime | None = None,
    ) -> None:
        """Record a run; a failure leaves the last successful count and time intact."""
        now = now or datetime.now()
        with self.connection() as conn:
            if not success:
                conn.execute(
                    "UPDATE sources SET last_scraped = ?, last_success = FALSE WHERE id = ?",
                    (now, source_id),
                )
                return
            conn.execute(
                """
                UPDATE sources
                SET last_scraped = ?, last_success = TRUE, last_success_at = ?, events_found = ?
                WHERE id = ?
                """,
                (now, now, events_found, source_id),
            )

    def get_all_sources(self) -> list[Source]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM sources ORDER BY name").fetchall()
            return [_row_to_source(row) for row in rows]

    def replace_source_observations(
        self,
        conn: sqlite3.Connection,
        source_id: int,
        events: list[Event],
        now: datetime | None = None,
    ) -> int:
        """Swap a source's observation set inside the caller's transaction.

        Observations of events already past keep their rows so absence from a later run
        cannot erase history; the caller's transaction is what makes the swap atomic.
        """
        now = now or datetime.now()
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        conn.execute(
            """
            DELETE FROM event_observations
            WHERE source_id = ? AND COALESCE(end_time, start_time) >= ?
            """,
            (source_id, today),
        )
        for event in events:
            if not event.title or not event.start_time or not event.url:
                raise ValueError("event title, start_time, and url are required")
            if not event.source_event_id:
                raise ValueError("event source_event_id is required")
            conn.execute(
                """
                INSERT INTO event_observations (
                    source_id, source_event_id, url, normalized_url, title, description,
                    start_time, end_time, venue_name, venue_address, latitude, longitude,
                    image_url, price, category, is_all_day, status, last_seen, is_stale
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, FALSE)
                ON CONFLICT(source_id, source_event_id) DO UPDATE SET
                    url = excluded.url,
                    normalized_url = excluded.normalized_url,
                    title = excluded.title,
                    description = excluded.description,
                    start_time = excluded.start_time,
                    end_time = excluded.end_time,
                    venue_name = excluded.venue_name,
                    venue_address = excluded.venue_address,
                    latitude = excluded.latitude,
                    longitude = excluded.longitude,
                    image_url = excluded.image_url,
                    price = excluded.price,
                    category = excluded.category,
                    is_all_day = excluded.is_all_day,
                    status = excluded.status,
                    last_seen = excluded.last_seen,
                    is_stale = FALSE
                """,
                (
                    source_id,
                    event.source_event_id,
                    event.url,
                    normalize_url(event.url),
                    event.title,
                    event.description,
                    event.start_time,
                    event.end_time,
                    event.venue_name,
                    event.venue_address,
                    event.latitude,
                    event.longitude,
                    event.image_url,
                    event.price,
                    event.category,
                    event.is_all_day,
                    event.status,
                    now,
                ),
            )
        return len(events)

    def upsert_event(self, event: Event, now: datetime | None = None) -> Event:
        return self.upsert_event_with_result(event, now=now).event

    def upsert_event_with_result(self, event: Event, now: datetime | None = None) -> UpsertResult:
        if not event.title or not event.start_time or not event.url:
            raise ValueError("event title, start_time, and url are required")
        if event.source_id is None or not event.source_event_id:
            raise ValueError("event source_id and source_event_id are required")

        now = now or datetime.now()
        event.canonical_key = canonical_key(event)
        with self.connection() as conn:
            observation = conn.execute(
                """
                SELECT event_id FROM event_observations
                WHERE source_id = ? AND source_event_id = ? AND event_id IS NOT NULL
                """,
                (event.source_id, event.source_event_id),
            ).fetchone()
            if observation:
                event_id = observation["event_id"]
                self._update_observation(conn, event_id, event, now)
                self._merge_into_event(conn, event_id, event, now)
                return UpsertResult(self._get_event_with_sources(conn, event_id), "updated")

            match = self._find_duplicate(conn, event)
            if match:
                event_id = match.id
                self._insert_observation(conn, event_id, event, now)
                self._merge_into_event(conn, event_id, event, now)
                return UpsertResult(self._get_event_with_sources(conn, event_id), "merged")

            row = conn.execute(
                """
                INSERT INTO events (
                    title, description, start_time, end_time, venue_name, venue_address,
                    latitude, longitude, url, image_url, price, category, source_id,
                    source_event_id, canonical_key, status, is_all_day,
                    created_at, updated_at, is_stale
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, FALSE)
                RETURNING id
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
                    event.canonical_key,
                    event.status,
                    event.is_all_day,
                    now,
                    now,
                ),
            ).fetchone()
            event_id = row["id"]
            self._insert_observation(conn, event_id, event, now)
            return UpsertResult(self._get_event_with_sources(conn, event_id), "created")

    def _find_duplicate(self, conn: sqlite3.Connection, event: Event) -> Event | None:
        normalized = normalize_url(event.url)
        url_rows = conn.execute(
            """
            SELECT events.* FROM events
            JOIN event_observations ON event_observations.event_id = events.id
            WHERE event_observations.normalized_url = ?
              AND date(events.start_time) = date(?)
            """,
            (normalized, event.start_time),
        ).fetchall()
        for row in url_rows:
            candidate = _row_to_event(row)
            if events_match(candidate, event):
                return candidate

        exact = conn.execute(
            "SELECT * FROM events WHERE canonical_key = ? LIMIT 1", (event.canonical_key,)
        ).fetchone()
        if exact:
            return _row_to_event(exact)

        rows = conn.execute(
            "SELECT * FROM events WHERE date(start_time) = date(?) AND is_stale = FALSE",
            (event.start_time,),
        ).fetchall()
        for row in rows:
            candidate = _row_to_event(row)
            if events_match(candidate, event):
                return candidate
        return None

    def _insert_observation(
        self, conn: sqlite3.Connection, event_id: int, event: Event, now: datetime
    ) -> None:
        conn.execute(
            """
            INSERT INTO event_observations (
                event_id, source_id, source_event_id, url, normalized_url, title, description,
                start_time, end_time, venue_name, venue_address, latitude, longitude,
                image_url, price, category, is_all_day, status, last_seen, is_stale
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, FALSE)
            ON CONFLICT(source_id, source_event_id) DO UPDATE SET
                event_id = excluded.event_id,
                url = excluded.url,
                normalized_url = excluded.normalized_url,
                title = excluded.title,
                description = excluded.description,
                start_time = excluded.start_time,
                end_time = excluded.end_time,
                venue_name = excluded.venue_name,
                venue_address = excluded.venue_address,
                latitude = excluded.latitude,
                longitude = excluded.longitude,
                image_url = excluded.image_url,
                price = excluded.price,
                category = excluded.category,
                is_all_day = excluded.is_all_day,
                status = excluded.status,
                last_seen = excluded.last_seen,
                is_stale = FALSE
            """,
            (
                event_id,
                event.source_id,
                event.source_event_id,
                event.url,
                normalize_url(event.url),
                event.title,
                event.description,
                event.start_time,
                event.end_time,
                event.venue_name,
                event.venue_address,
                event.latitude,
                event.longitude,
                event.image_url,
                event.price,
                event.category,
                event.is_all_day,
                event.status,
                now,
            ),
        )

    def _update_observation(
        self, conn: sqlite3.Connection, event_id: int, event: Event, now: datetime
    ) -> None:
        conn.execute(
            """
            UPDATE event_observations
            SET event_id = ?, url = ?, normalized_url = ?, title = ?, description = ?,
                start_time = ?, end_time = ?, venue_name = ?, venue_address = ?,
                latitude = ?, longitude = ?, image_url = ?, price = ?, category = ?,
                is_all_day = ?, status = ?, last_seen = ?, is_stale = FALSE
            WHERE source_id = ? AND source_event_id = ?
            """,
            (
                event_id,
                event.url,
                normalize_url(event.url),
                event.title,
                event.description,
                event.start_time,
                event.end_time,
                event.venue_name,
                event.venue_address,
                event.latitude,
                event.longitude,
                event.image_url,
                event.price,
                event.category,
                event.is_all_day,
                event.status,
                now,
                event.source_id,
                event.source_event_id,
            ),
        )

    def _merge_into_event(
        self, conn: sqlite3.Connection, event_id: int, incoming: Event, now: datetime
    ) -> None:
        existing = _row_to_event(
            conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        )

        def longer(current: str | None, new: str | None) -> str | None:
            if not current:
                return new
            if new and len(new) > len(current):
                return new
            return current

        description = longer(existing.description, incoming.description)
        address = longer(existing.venue_address, incoming.venue_address)
        image = existing.image_url or incoming.image_url
        end_time = existing.end_time or incoming.end_time
        latitude = existing.latitude if existing.latitude is not None else incoming.latitude
        longitude = existing.longitude if existing.longitude is not None else incoming.longitude
        price = existing.price or incoming.price
        category = existing.category or incoming.category
        if existing.category == "Community" and incoming.category:
            category = incoming.category
        status_priority = {"scheduled": 0, "postponed": 1, "cancelled": 2}
        status = max(
            (existing.status, incoming.status),
            key=lambda value: status_priority.get(value, 0),
        )

        conn.execute(
            """
            UPDATE events
            SET description = ?, end_time = ?, venue_address = ?, latitude = ?, longitude = ?,
                image_url = ?, price = ?, category = ?, status = ?,
                updated_at = ?, is_stale = FALSE
            WHERE id = ?
            """,
            (
                description,
                end_time,
                address,
                latitude,
                longitude,
                image,
                price,
                category,
                status,
                now,
                event_id,
            ),
        )

    def _get_event_with_sources(self, conn: sqlite3.Connection, event_id: int) -> Event:
        row = conn.execute(
            """
            SELECT events.*,
                   COUNT(DISTINCT event_observations.source_id) AS source_count,
                   GROUP_CONCAT(DISTINCT sources.name) AS source_names
            FROM events
            LEFT JOIN event_observations ON event_observations.event_id = events.id
            LEFT JOIN sources ON sources.id = event_observations.source_id
            WHERE events.id = ?
            GROUP BY events.id
            """,
            (event_id,),
        ).fetchone()
        return _row_to_event(row)

    def get_event_sources(self, event_id: int) -> list[EventSource]:
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT observation.*, sources.name AS source_name
                FROM event_observations observation
                JOIN sources ON sources.id = observation.source_id
                WHERE observation.event_id = ?
                ORDER BY sources.name
                """,
                (event_id,),
            ).fetchall()
        return [
            EventSource(
                id=row["id"],
                event_id=row["event_id"],
                source_id=row["source_id"],
                source_name=row["source_name"],
                source_event_id=row["source_event_id"],
                url=row["url"],
                title=row["title"],
                start_time=_parse_datetime(row["start_time"]),
                venue_name=row["venue_name"],
                status=row["status"],
                last_seen=_parse_datetime(row["last_seen"]),
                is_stale=bool(row["is_stale"]),
            )
            for row in rows
        ]

    def upsert_events(self, events: list[Event]) -> int:
        for event in events:
            self.upsert_event(event)
        return len(events)

    def get_events(self, filters: EventFilters | None = None) -> list[Event]:
        filters = filters or EventFilters()
        conditions: list[str] = []
        params: list = []
        if filters.search:
            conditions.append(
                "events.id IN (SELECT rowid FROM events_fts WHERE events_fts MATCH ?)"
            )
            params.append(filters.search)
        if filters.category:
            conditions.append("events.category = ?")
            params.append(filters.category)
        if filters.start_date:
            conditions.append("events.start_time >= ?")
            params.append(filters.start_date)
        if filters.end_date:
            conditions.append("events.start_time <= ?")
            params.append(filters.end_date)
        if filters.source_id:
            conditions.append(
                "EXISTS (SELECT 1 FROM event_observations source_observation "
                "WHERE source_observation.event_id = events.id "
                "AND source_observation.source_id = ?)"
            )
            params.append(filters.source_id)
        if not filters.include_stale:
            conditions.append("events.is_stale = FALSE")
        if not filters.include_inactive:
            conditions.append("events.status = 'scheduled'")

        where = " AND ".join(conditions) if conditions else "1=1"
        params.extend([filters.limit, filters.offset])
        with self.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT events.*,
                       COUNT(DISTINCT event_observations.source_id) AS source_count,
                       GROUP_CONCAT(DISTINCT sources.name) AS source_names
                FROM events
                LEFT JOIN event_observations ON event_observations.event_id = events.id
                LEFT JOIN sources ON sources.id = event_observations.source_id
                WHERE {where}
                GROUP BY events.id
                ORDER BY events.start_time ASC
                LIMIT ? OFFSET ?
                """,
                params,
            ).fetchall()
        return [_row_to_event(row) for row in rows]

    def get_event_by_id(self, event_id: int) -> Event | None:
        with self.connection() as conn:
            row = conn.execute("SELECT id FROM events WHERE id = ?", (event_id,)).fetchone()
            return self._get_event_with_sources(conn, event_id) if row else None

    def get_categories(self) -> list[str]:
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
        with self.connection() as conn:
            cursor = conn.execute(
                "UPDATE event_observations SET is_stale = TRUE WHERE source_id = ?",
                (source_id,),
            )
            conn.execute(
                """
                UPDATE events
                SET is_stale = NOT EXISTS (
                    SELECT 1 FROM event_observations observation
                    WHERE observation.event_id = events.id AND observation.is_stale = FALSE
                )
                """
            )
            return cursor.rowcount

    def delete_old_events(self, days: int) -> int:
        with self.connection() as conn:
            cursor = conn.execute(
                "DELETE FROM events WHERE start_time < datetime('now', ? || ' days')",
                (-days,),
            )
            return cursor.rowcount

    def get_event_count(self, *, include_inactive: bool = True) -> int:
        condition = "is_stale = FALSE"
        if not include_inactive:
            condition += " AND status = 'scheduled'"
        with self.connection() as conn:
            row = conn.execute(f"SELECT COUNT(*) AS count FROM events WHERE {condition}").fetchone()
            return row["count"]

    def get_observation_count(self) -> int:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS count FROM event_observations WHERE is_stale = FALSE"
            ).fetchone()
            return row["count"]

    def get_deduplication_stats(self) -> dict[str, int]:
        events = self.get_event_count()
        observations = self.get_observation_count()
        return {
            "canonical_events": events,
            "source_observations": observations,
            "duplicates_collapsed": max(0, observations - events),
        }

    def get_events_for_calendar(self, start: datetime, end: datetime) -> list[dict]:
        events = self.get_events(EventFilters(start_date=start, end_date=end, limit=5000))
        return [
            {
                "id": event.id,
                "title": event.title,
                "start": event.start_time.isoformat() if event.start_time else None,
                "end": event.end_time.isoformat() if event.end_time else None,
                "url": f"/event/{event.id}",
                "extendedProps": {
                    "venue": event.venue_name,
                    "category": event.category,
                    "price": event.price,
                    "status": event.status,
                    "sourceCount": event.source_count,
                },
            }
            for event in events
            if event.start_time
        ]

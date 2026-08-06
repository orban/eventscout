"""SQLite storage for canonical events and source-level observations."""

import fcntl
import logging
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from eventscout.config import settings
from eventscout.projection import (
    STATUS_SCHEDULED,
    SourceRank,
    canonical_key,
    normalize_url,
    parse_datetime,
    project,
    safe_url,
)

logger = logging.getLogger(__name__)

sqlite3.register_adapter(datetime, lambda value: value.isoformat(" "))
sqlite3.register_converter("DATETIME", lambda raw: datetime.fromisoformat(raw.decode()))

BUSY_TIMEOUT_MS = 5000

# Shared by the listing and its header count so the two can never drift. An all-day row is
# stored at midnight, so comparing it at date granularity keeps it listed for the whole day
# rather than dropping it the moment an "upcoming" filter passes 00:00.
START_DATE_CONDITION = (
    "(events.start_time >= ? OR (events.is_all_day AND date(events.start_time) >= date(?)))"
)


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
    status: str = STATUS_SCHEDULED
    is_all_day: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None
    source_count: int = 1
    source_names: str | None = None


@dataclass
class Source:
    """Collector source and its latest run status."""

    id: int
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
    # True when this listing's source is TTL-suppressed: it recorded a success once but
    # none within stale_after_days, so the projection no longer takes its word.
    is_stale: bool


@dataclass
class EventFilters:
    search: str | None = None
    category: str | None = None
    start_date: datetime | None = None
    end_date: datetime | None = None
    source_id: int | None = None
    limit: int = 100
    offset: int = 0


# AUTOINCREMENT keeps freed ids from being reassigned, so a stale bookmarked
# /event/{id} link 404s instead of rendering whichever event inherited the rowid.
EVENTS_TABLE = f"""
CREATE TABLE IF NOT EXISTS {{table}} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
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
    status TEXT NOT NULL DEFAULT '{STATUS_SCHEDULED}',
    is_all_day BOOLEAN DEFAULT FALSE,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(source_id, source_event_id)
)
"""

SCHEMA = f"""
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

{EVENTS_TABLE.format(table="events")};

CREATE INDEX IF NOT EXISTS idx_events_start_time ON events(start_time);
CREATE INDEX IF NOT EXISTS idx_events_category ON events(category);
CREATE INDEX IF NOT EXISTS idx_events_source_id ON events(source_id);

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

OBSERVATIONS_TABLE = f"""
CREATE TABLE IF NOT EXISTS {{table}} (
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
    status TEXT NOT NULL DEFAULT '{STATUS_SCHEDULED}',
    last_seen DATETIME,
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

# Every column a source run writes, apart from the (source_id, source_event_id) conflict key
# and the run-stamped last_seen. Each name is an `Event` attribute except
# normalized_url, which `_observation_values` derives.
OBSERVATION_WRITE_COLUMNS = (
    "url",
    "normalized_url",
    "title",
    "description",
    "start_time",
    "end_time",
    "venue_name",
    "venue_address",
    "latitude",
    "longitude",
    "image_url",
    "price",
    "category",
    "is_all_day",
    "status",
)

OBSERVATION_UPSERT = f"""
INSERT INTO event_observations (
    source_id, source_event_id, {", ".join(OBSERVATION_WRITE_COLUMNS)}, last_seen
) VALUES (?, ?, {", ".join("?" * len(OBSERVATION_WRITE_COLUMNS))}, ?)
ON CONFLICT(source_id, source_event_id) DO UPDATE SET
    {", ".join(f"{column} = excluded.{column}" for column in OBSERVATION_WRITE_COLUMNS)},
    last_seen = excluded.last_seen
"""


def build_fts_query(search: str) -> str:
    """Turn free-text search into an FTS5 expression that cannot be query syntax.

    Every whitespace token is wrapped in double quotes, so parentheses, hyphens,
    apostrophes and operator words reach FTS5 as literal terms. Embedded quotes and NUL
    bytes become spaces rather than being escaped: a quote only ever ends a phrase early,
    and SQLite truncates a bound string at the first NUL, which would silently search for
    a prefix of what was typed and can leave an unbalanced quote behind. The final token
    takes a `*` so search matches as the user is still typing it. Returns "" when
    nothing quotable remains; an empty MATCH is a syntax error, so callers skip it.
    """
    cleaned = (raw.replace('"', " ").replace("\x00", " ").strip() for raw in search.split())
    tokens = [token for token in cleaned if token]
    if not tokens:
        return ""
    *leading, last = tokens
    return " ".join([*(f'"{token}"' for token in leading), f'"{last}"*'])


def _observation_values(event: Event) -> tuple:
    return tuple(
        normalize_url(event.url) if column == "normalized_url" else getattr(event, column)
        for column in OBSERVATION_WRITE_COLUMNS
    )


def _row_to_event(row: sqlite3.Row) -> Event:
    data = dict(row)
    for column in ["start_time", "end_time", "created_at", "updated_at"]:
        if column in data:
            data[column] = parse_datetime(data[column])
    return Event(**data)


def _row_to_source(row: sqlite3.Row) -> Source:
    data = dict(row)
    data["last_scraped"] = parse_datetime(data.get("last_scraped"))
    data["last_success_at"] = parse_datetime(data.get("last_success_at"))
    return Source(**data)


class Database:
    """SQLite manager with cross-source deduplication and FTS5 search."""

    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path or settings.db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # The first-open migration runs many statements across implicit commits, so two
        # processes constructing Database() against the same legacy file can interleave
        # its steps or crash past the busy timeout. An exclusive advisory lock on a
        # sibling sentinel file serializes construction; flock contends across distinct
        # file descriptors, so this covers threads in one process too (POSIX-only).
        lock_path = self.db_path.with_name(self.db_path.name + ".init-lock")
        with open(lock_path, "w") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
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
        try:
            # Setup runs inside the try: a busy database can fail the pragmas or the
            # BEGIN, and those connections have to reach finally: conn.close() too.
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def snapshot(self) -> Iterator[sqlite3.Connection]:
        """A read connection pinned to one WAL snapshot.

        Bare SELECTs run in autocommit, so consecutive queries on one connection can
        still straddle a projection commit; the explicit BEGIN makes the first read
        take a snapshot that holds until the context closes. Pass the connection to
        the read accessors so a logical read reports one consistent state.
        """
        with self.connection() as conn:
            conn.execute("BEGIN")
            yield conn

    @contextmanager
    def _read_conn(self, conn: sqlite3.Connection | None) -> Iterator[sqlite3.Connection]:
        """Reuse the caller's connection when given one; open a fresh one otherwise."""
        if conn is not None:
            yield conn
            return
        with self.connection() as fresh:
            yield fresh

    def _init_schema(self) -> None:
        with self.connection() as conn:
            migrated = False
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(events)").fetchall()}
            if columns and "canonical_key" not in columns:
                conn.execute("ALTER TABLE events ADD COLUMN canonical_key TEXT")
                migrated = True
            if columns and "status" not in columns:
                conn.execute(
                    "ALTER TABLE events "
                    f"ADD COLUMN status TEXT NOT NULL DEFAULT '{STATUS_SCHEDULED}'"
                )
                migrated = True
            if columns and "is_all_day" not in columns:
                conn.execute("ALTER TABLE events ADD COLUMN is_all_day BOOLEAN DEFAULT FALSE")
                migrated = True
            # A leftover events.is_stale column needs no DROP COLUMN of its own: any
            # table still carrying it predates AUTOINCREMENT, so the events rebuild
            # below copies through a fresh table that simply omits it (index included).
            conn.executescript(SCHEMA)
            conn.execute(OBSERVATIONS_TABLE.format(table="event_observations"))
            source_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(sources)").fetchall()
            }
            if "key" not in source_columns:
                conn.execute("ALTER TABLE sources ADD COLUMN key TEXT")
                conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_sources_key ON sources(key)")
                migrated = True
            if "priority" not in source_columns:
                conn.execute("ALTER TABLE sources ADD COLUMN priority INTEGER")
                migrated = True
            if "last_success_at" not in source_columns:
                conn.execute("ALTER TABLE sources ADD COLUMN last_success_at DATETIME")
                migrated = True
            observation_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(event_observations)").fetchall()
            }
            if "status" not in observation_columns:
                conn.execute(
                    "ALTER TABLE event_observations "
                    f"ADD COLUMN status TEXT NOT NULL DEFAULT '{STATUS_SCHEDULED}'"
                )
                migrated = True
            if self._observations_need_rebuild(conn):
                self._rebuild_observations(conn)
                migrated = True
            # After the observations rebuild: a legacy observations table still carries
            # an ON DELETE CASCADE reference to events, and dropping events under it
            # would cascade the implicit DELETE straight through the observations.
            if self._events_need_autoincrement(conn):
                self._rebuild_events(conn)
                migrated = True
            conn.executescript(OBSERVATION_INDEXES)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_canonical_key ON events(canonical_key)"
            )
            if migrated:
                # A search index that drifted from events under the old write path makes the
                # delete trigger fail on the next write, backfill or projection alike.
                conn.execute("INSERT INTO events_fts(events_fts) VALUES('rebuild')")
            now = datetime.now()
            adopted = self._backfill_observations(conn, now)
            if migrated or adopted:
                # Only observations this pass migrated or adopted can be missing fields the
                # events row still holds. Running it on every open instead would keep
                # copying a canonical row's resolved values back down onto every source
                # observation linked to it, smearing one source's text across the others.
                self._backfill_observation_fields(conn, now)

    def _observations_need_rebuild(self, conn: sqlite3.Connection) -> bool:
        """Detect the pre-projection table shape: NOT NULL/cascading event_id or missing fields."""
        info = conn.execute("PRAGMA table_info(event_observations)").fetchall()
        if not info:
            return False
        columns = {row["name"]: row for row in info}
        if any(column not in columns for column in OBSERVATION_EXTENDED_COLUMNS):
            return True
        if "is_stale" in columns:
            # Dead column no run ever set TRUE; the copy through the fresh table sheds it.
            return True
        if columns["event_id"]["notnull"]:
            return True
        return any(
            row["table"] == "events"
            for row in conn.execute("PRAGMA foreign_key_list(event_observations)").fetchall()
        )

    def _events_need_autoincrement(self, conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'events'"
        ).fetchone()
        return bool(row) and "AUTOINCREMENT" not in row["sql"].upper()

    def _rebuild_events(self, conn: sqlite3.Connection) -> None:
        """Copy events through a fresh AUTOINCREMENT table, keeping every existing id.

        Inserting the old rows with explicit ids seeds sqlite_sequence at the current
        maximum, so ids freed after this migration are never handed out again. The old
        table is dropped only once the copy lands; its FTS triggers and indexes go down
        with it, so the schema script re-runs to restore them before the FTS rebuild.
        """
        legacy_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(events)").fetchall()
        }
        conn.execute("DROP TABLE IF EXISTS events_rebuilt")
        conn.execute(EVENTS_TABLE.format(table="events_rebuilt"))
        shared = ", ".join(
            row["name"]
            for row in conn.execute("PRAGMA table_info(events_rebuilt)").fetchall()
            if row["name"] in legacy_columns
        )
        conn.execute(f"INSERT INTO events_rebuilt ({shared}) SELECT {shared} FROM events")
        conn.execute("DROP TABLE events")
        conn.execute("ALTER TABLE events_rebuilt RENAME TO events")
        conn.executescript(SCHEMA)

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

    def _backfill_observations(self, conn: sqlite3.Connection, now: datetime) -> int:
        """Adopt legacy event rows that never got an observation; returns how many."""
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
                    title, start_time, venue_name, status, last_seen
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                ),
            )
        return len(rows)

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
                named = conn.execute(
                    "SELECT id, key FROM sources WHERE name = ?", (display_name,)
                ).fetchone()
                if named:
                    # Adopt the same-name row instead of tripping UNIQUE(name): a NULL
                    # key predates keys, a different key means the yaml key changed;
                    # either way the row keeps its id, observations, and history.
                    if named["key"] is not None:
                        logger.warning(
                            "source %r rekeyed from %r to %r; keeping the existing row",
                            display_name,
                            named["key"],
                            key,
                        )
                    conn.execute("UPDATE sources SET key = ? WHERE id = ?", (key, named["id"]))
                else:
                    conn.execute(
                        "INSERT INTO sources (key, name) VALUES (?, ?)", (key, display_name)
                    )
            conn.execute(
                "UPDATE sources SET name = ?, priority = COALESCE(?, priority) WHERE key = ?",
                (display_name, priority, key),
            )
            row = conn.execute("SELECT * FROM sources WHERE key = ?", (key,)).fetchone()
            if row is None:
                raise RuntimeError(f"source {key!r} vanished between write and read")
            return _row_to_source(row)

    def record_source_run(
        self,
        conn: sqlite3.Connection,
        source_id: int,
        success: bool,
        events_found: int,
        now: datetime | None = None,
    ) -> None:
        """Record a run inside the caller's transaction, so the projection sees it."""
        now = now or datetime.now()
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

    def update_source_stats(
        self,
        source_id: int,
        success: bool,
        events_found: int,
        now: datetime | None = None,
    ) -> None:
        """Record a run; a failure leaves the last successful count and time intact."""
        with self.connection() as conn:
            self.record_source_run(conn, source_id, success, events_found, now)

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
        Surviving observations are updated rather than replaced, so the projection's link
        to their canonical event outlives the run and event ids stay put.
        """
        now = now or datetime.now()
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        for event in events:
            if not event.title or not event.start_time or not event.url:
                raise ValueError("event title, start_time, and url are required")
            if not event.source_event_id:
                raise ValueError("event source_event_id is required")
            conn.execute(
                OBSERVATION_UPSERT,
                (source_id, event.source_event_id, *_observation_values(event), now),
            )
        identifiers = [event.source_event_id for event in events]
        kept = ""
        params: list = [source_id, today]
        if identifiers:
            kept = f" AND source_event_id NOT IN ({', '.join('?' * len(identifiers))})"
            params.extend(identifiers)
        conn.execute(
            "DELETE FROM event_observations "
            f"WHERE source_id = ? AND COALESCE(end_time, start_time) >= ?{kept}",
            params,
        )
        return len(events)

    def rebuild_projection(
        self, source_configs: Iterable[SourceRank], now: datetime | None = None
    ) -> int:
        """Recompute every canonical event from the live observations, in one transaction."""
        now = now or datetime.now()
        with self.connection(immediate=True) as conn:
            return project(conn, source_configs, now)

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

    def get_event_sources(
        self, event_id: int, conn: sqlite3.Connection | None = None
    ) -> list[EventSource]:
        with self._read_conn(conn) as conn:
            rows = conn.execute(
                """
                SELECT observation.*, sources.name AS source_name,
                       sources.last_success_at AS source_last_success_at
                FROM event_observations observation
                JOIN sources ON sources.id = observation.source_id
                WHERE observation.event_id = ?
                ORDER BY sources.name
                """,
                (event_id,),
            ).fetchall()
        # Mirrors the projection's TTL suppression: a recorded-but-old success marks the
        # source stale; a source that never recorded one predates the timestamp.
        stale_cutoff = datetime.now() - timedelta(days=settings.stale_after_days)
        return [
            EventSource(
                id=row["id"],
                event_id=row["event_id"],
                source_id=row["source_id"],
                source_name=row["source_name"],
                source_event_id=row["source_event_id"],
                # Observations keep the scraped URL verbatim; this read boundary is
                # where non-http(s) values are withheld from hrefs and payloads.
                url=safe_url(row["url"]) or "",
                title=row["title"],
                start_time=parse_datetime(row["start_time"]),
                venue_name=row["venue_name"],
                status=row["status"],
                last_seen=parse_datetime(row["last_seen"]),
                is_stale=(
                    (last_success := parse_datetime(row["source_last_success_at"])) is not None
                    and last_success < stale_cutoff
                ),
            )
            for row in rows
        ]

    def get_events(
        self, filters: EventFilters | None = None, conn: sqlite3.Connection | None = None
    ) -> list[Event]:
        filters = filters or EventFilters()
        conditions: list[str] = []
        params: list = []
        match = build_fts_query(filters.search) if filters.search else ""
        if match:
            conditions.append(
                "events.id IN (SELECT rowid FROM events_fts WHERE events_fts MATCH ?)"
            )
            params.append(match)
        if filters.category:
            conditions.append("events.category = ?")
            params.append(filters.category)
        if filters.start_date:
            conditions.append(START_DATE_CONDITION)
            params.extend([filters.start_date, filters.start_date])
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
        # Status is not a visibility filter: a cancelled event stays listed with its badge
        # until the date filter drops it (R13).

        where = " AND ".join(conditions) if conditions else "1=1"
        params.extend([filters.limit, filters.offset])
        with self._read_conn(conn) as conn:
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

    def get_event_by_id(
        self, event_id: int, conn: sqlite3.Connection | None = None
    ) -> Event | None:
        with self._read_conn(conn) as conn:
            row = conn.execute("SELECT id FROM events WHERE id = ?", (event_id,)).fetchone()
            return self._get_event_with_sources(conn, event_id) if row else None

    def get_categories(self, conn: sqlite3.Connection | None = None) -> list[str]:
        with self._read_conn(conn) as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT category FROM events
                WHERE category IS NOT NULL
                ORDER BY category
                """
            ).fetchall()
        return [row["category"] for row in rows]

    def get_event_count(
        self, start_date: datetime | None = None, conn: sqlite3.Connection | None = None
    ) -> int:
        """Count listable events on `get_events`' own semantics, sharing its date bound.

        Callers that pass the same `start_date` they listed with get a header count that
        cannot claim more events than the page shows.
        """
        where = f"WHERE {START_DATE_CONDITION}" if start_date else ""
        params = [start_date, start_date] if start_date else []
        with self._read_conn(conn) as conn:
            row = conn.execute(f"SELECT COUNT(*) AS count FROM events {where}", params).fetchone()
            return row["count"]

    def get_observation_count(self, conn: sqlite3.Connection | None = None) -> int:
        """Count observations backing a canonical event; unprojected rows collapse nothing."""
        with self._read_conn(conn) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS count FROM event_observations WHERE event_id IS NOT NULL"
            ).fetchone()
            return row["count"]

    def get_deduplication_stats(self) -> dict[str, int]:
        with self.snapshot() as conn:
            events = self.get_event_count(conn=conn)
            observations = self.get_observation_count(conn=conn)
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
                "allDay": bool(event.is_all_day),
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

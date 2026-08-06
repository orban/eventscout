import logging
import sqlite3
import threading
from datetime import datetime, timedelta

import pytest

from eventscout import database
from eventscout.database import Database, Event
from eventscout.projection import ProjectionSource

NOW = datetime(2026, 8, 6, 9, 0)


def make_event(
    *,
    title: str,
    start_time: datetime,
    venue_name: str,
    source_id: int,
    source_event_id: str,
    url: str,
    description: str | None = None,
    status: str = "scheduled",
    end_time: datetime | None = None,
    is_all_day: bool = False,
) -> Event:
    return Event(
        title=title,
        start_time=start_time,
        venue_name=venue_name,
        source_id=source_id,
        source_event_id=source_event_id,
        url=url,
        description=description,
        category="Music",
        status=status,
        end_time=end_time,
        is_all_day=is_all_day,
    )


def observations(db: Database, source_id: int) -> dict[str, sqlite3.Row]:
    with db.connection() as conn:
        rows = conn.execute(
            "SELECT * FROM event_observations WHERE source_id = ?", (source_id,)
        ).fetchall()
    return {row["source_event_id"]: row for row in rows}


def observe(db: Database, source, events: list[Event], now: datetime = NOW) -> None:
    """Seed the way the scraper does: replace the source's set inside one transaction."""
    with db.connection(immediate=True) as conn:
        db.record_source_run(conn, source.id, success=True, events_found=len(events), now=now)
        db.replace_source_observations(conn, source.id, events, now=now)


def project_all(db: Database, *sources, now: datetime = NOW) -> int:
    configs = [
        ProjectionSource(key=source.key, priority=source.priority or 1) for source in sources
    ]
    return db.rebuild_projection(configs, now=now)


def write_legacy_database(path) -> None:
    """Build the pre-projection schema: NOT NULL, cascading event_id and no extended fields."""
    legacy = sqlite3.connect(path)
    legacy.executescript(
        """
        CREATE TABLE sources (
            id INTEGER PRIMARY KEY,
            name TEXT UNIQUE NOT NULL,
            last_scraped DATETIME,
            last_success BOOLEAN,
            events_found INTEGER DEFAULT 0
        );
        CREATE TABLE events (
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
            status TEXT NOT NULL DEFAULT 'scheduled',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            is_stale BOOLEAN DEFAULT FALSE,
            UNIQUE(source_id, source_event_id)
        );
        CREATE TABLE event_observations (
            id INTEGER PRIMARY KEY,
            event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            source_id INTEGER NOT NULL REFERENCES sources(id),
            source_event_id TEXT NOT NULL,
            url TEXT NOT NULL,
            normalized_url TEXT NOT NULL,
            title TEXT NOT NULL,
            start_time DATETIME NOT NULL,
            venue_name TEXT,
            status TEXT NOT NULL DEFAULT 'scheduled',
            last_seen DATETIME DEFAULT CURRENT_TIMESTAMP,
            is_stale BOOLEAN DEFAULT FALSE,
            UNIQUE(source_id, source_event_id)
        );
        CREATE INDEX idx_observations_event_id ON event_observations(event_id);
        CREATE INDEX idx_observations_source_id ON event_observations(source_id);
        CREATE INDEX idx_observations_normalized_url ON event_observations(normalized_url);

        INSERT INTO sources (id, name) VALUES (1, 'SF Funcheap');
        INSERT INTO events (
            id, title, description, start_time, venue_name, venue_address, url,
            price, category, source_id, source_event_id
        ) VALUES (
            1, 'Warehouse Party', 'The long description from the source page',
            '2026-08-10 21:00:00', 'The Warehouse', '123 Mission St',
            'https://funcheap.com/warehouse-party', 'Free', 'Music', 1, 'funcheap-1'
        );
        INSERT INTO event_observations (
            event_id, source_id, source_event_id, url, normalized_url,
            title, start_time, venue_name
        ) VALUES (
            1, 1, 'funcheap-1', 'https://funcheap.com/warehouse-party',
            'https://funcheap.com/warehouse-party', 'Warehouse Party',
            '2026-08-10 21:00:00', 'The Warehouse'
        );

        CREATE VIRTUAL TABLE events_fts USING fts5(
            title, description, venue_name, content=events, content_rowid=id
        );
        INSERT INTO events_fts(events_fts) VALUES('rebuild');
        """
    )
    legacy.commit()
    legacy.close()


def add_legacy_events(path, count: int) -> None:
    """Populate the legacy fixture with more paired event/observation rows.

    Deliberately distinct per row — own day, title and venue — so the projection has no
    reason to cluster any of them together and the counts stay comparable.
    """
    legacy = sqlite3.connect(path)
    for index in range(count):
        identifier = f"funcheap-extra-{index}"
        title = f"Legacy Show {index:02d}"
        venue = f"Venue {index}"
        url = f"https://funcheap.com/{identifier}"
        start = datetime(2026, 8, 11 + index, 19, 0).isoformat(" ")
        row = legacy.execute(
            """
            INSERT INTO events (
                title, description, start_time, venue_name, venue_address, url,
                price, category, source_id, source_event_id
            ) VALUES (?, ?, ?, ?, ?, ?, 'Free', 'Music', 1, ?)
            """,
            (title, f"Description {index}", start, venue, f"{index} Market St", url, identifier),
        )
        legacy.execute(
            """
            INSERT INTO event_observations (
                event_id, source_id, source_event_id, url, normalized_url,
                title, start_time, venue_name
            ) VALUES (?, 1, ?, ?, ?, ?, ?, ?)
            """,
            (row.lastrowid, identifier, url, url, title, start, venue),
        )
    legacy.commit()
    legacy.close()


def legacy_stats(path) -> dict[str, int]:
    """`get_deduplication_stats` for a database `Database` has not migrated yet.

    Opening one through `Database` would migrate it, so the pre-migration baseline has to
    be read directly — on the same predicates the real accessors use.
    """
    legacy = sqlite3.connect(path)
    legacy.row_factory = sqlite3.Row
    events = legacy.execute("SELECT COUNT(*) AS count FROM events").fetchone()["count"]
    observed = legacy.execute(
        "SELECT COUNT(*) AS count FROM event_observations WHERE event_id IS NOT NULL"
    ).fetchone()["count"]
    legacy.close()
    return {
        "canonical_events": events,
        "source_observations": observed,
        "duplicates_collapsed": max(0, observed - events),
    }


def test_connections_run_in_wal_mode(tmp_path):
    db = Database(tmp_path / "events.db")

    with db.connection() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_two_connections_write_while_a_reader_holds_a_snapshot(tmp_path):
    db = Database(tmp_path / "events.db")

    with db.connection() as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM sources").fetchone()

        with db.connection(immediate=True) as first:
            first.execute("INSERT INTO sources (key, name) VALUES ('one', 'One')")
        with db.connection(immediate=True) as second:
            second.execute("INSERT INTO sources (key, name) VALUES ('two', 'Two')")

        assert reader.execute("SELECT COUNT(*) AS count FROM sources").fetchone()["count"] == 0

    assert {source.key for source in db.get_all_sources()} == {"one", "two"}


def test_a_connection_blocked_out_of_its_write_lock_closes_instead_of_leaking(
    tmp_path, monkeypatch
):
    db = Database(tmp_path / "events.db")
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def recording_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(database.sqlite3, "connect", recording_connect)

    with db.connection(immediate=True) as holder:
        holder.execute("INSERT INTO sources (key, name) VALUES ('holder', 'Holder')")
        # Long enough to open, too short to outwait the holder's lock.
        monkeypatch.setattr(database, "BUSY_TIMEOUT_MS", 20)
        with pytest.raises(sqlite3.OperationalError):
            with db.connection(immediate=True) as blocked:
                blocked.execute("INSERT INTO sources (key, name) VALUES ('blocked', 'Blocked')")

    with pytest.raises(sqlite3.ProgrammingError):
        opened[-1].execute("SELECT 1")

    monkeypatch.setattr(database, "BUSY_TIMEOUT_MS", 5000)
    with db.connection(immediate=True) as conn:
        conn.execute("INSERT INTO sources (key, name) VALUES ('after', 'After')")
    assert {source.key for source in db.get_all_sources()} == {"holder", "after"}


def test_a_renamed_source_keeps_its_row_when_the_key_is_unchanged(tmp_path):
    db = Database(tmp_path / "events.db")

    original = db.get_or_create_source("dothebay", "DoTheBay")
    renamed = db.get_or_create_source("dothebay", "Do The Bay")

    assert renamed.id == original.id
    assert renamed.name == "Do The Bay"
    assert len(db.get_all_sources()) == 1


def test_a_rekeyed_source_with_the_same_display_name_adopts_the_row(tmp_path, caplog):
    db = Database(tmp_path / "events.db")
    original = db.get_or_create_source("funcheap", "SF Funcheap", priority=3)

    with caplog.at_level(logging.WARNING, logger="eventscout.database"):
        rekeyed = db.get_or_create_source("sf-funcheap", "SF Funcheap", priority=3)

    assert rekeyed.id == original.id
    assert rekeyed.key == "sf-funcheap"
    assert len(db.get_all_sources()) == 1
    assert "rekeyed" in caplog.text


def test_a_database_predating_source_keys_migrates_and_adopts_by_display_name(tmp_path):
    path = tmp_path / "events.db"
    legacy = sqlite3.connect(path)
    legacy.execute(
        """
        CREATE TABLE sources (
            id INTEGER PRIMARY KEY,
            name TEXT UNIQUE NOT NULL,
            last_scraped DATETIME,
            last_success BOOLEAN,
            events_found INTEGER DEFAULT 0
        )
        """
    )
    legacy.execute("INSERT INTO sources (name, events_found) VALUES ('SF Funcheap', 12)")
    legacy.commit()
    legacy.close()

    db = Database(path)
    adopted = db.get_or_create_source("funcheap", "SF Funcheap", priority=3)

    assert adopted.key == "funcheap"
    assert adopted.priority == 3
    assert adopted.events_found == 12
    assert len(db.get_all_sources()) == 1


def test_reopening_a_database_reruns_the_migration_cleanly(tmp_path):
    path = tmp_path / "events.db"
    first = Database(path)
    first.get_or_create_source("funcheap", "SF Funcheap", priority=3)

    second = Database(path)

    sources = second.get_all_sources()
    assert [(source.key, source.priority) for source in sources] == [("funcheap", 3)]


def test_a_failed_run_leaves_the_last_success_and_count_untouched(tmp_path):
    db = Database(tmp_path / "events.db")
    source = db.get_or_create_source("funcheap", "SF Funcheap")
    succeeded_at = datetime(2026, 8, 5, 9, 0)
    failed_at = datetime(2026, 8, 5, 10, 0)

    db.update_source_stats(source.id, success=True, events_found=42, now=succeeded_at)
    db.update_source_stats(source.id, success=False, events_found=0, now=failed_at)

    stored = db.get_all_sources()[0]
    assert stored.last_success_at == succeeded_at
    assert stored.events_found == 42
    assert stored.last_scraped == failed_at
    assert not stored.last_success


def test_observation_last_seen_uses_the_passed_time(tmp_path):
    db = Database(tmp_path / "events.db")
    source = db.get_or_create_source("funcheap", "SF Funcheap")
    show = make_event(
        title="A Show",
        start_time=datetime(2026, 8, 12, 20, 0),
        venue_name="The Venue",
        source_id=source.id,
        source_event_id="stable-id",
        url="https://source.example/show",
    )
    inserted_at = datetime(2026, 8, 1, 8, 15)
    refreshed_at = datetime(2026, 8, 2, 8, 15)

    observe(db, source, [show], now=inserted_at)
    assert observations(db, source.id)["stable-id"]["last_seen"] == inserted_at

    observe(db, source, [show], now=refreshed_at)
    assert observations(db, source.id)["stable-id"]["last_seen"] == refreshed_at


def test_replacing_a_source_set_drops_omitted_upcoming_observations_and_keeps_past_ones(tmp_path):
    db = Database(tmp_path / "events.db")
    source = db.get_or_create_source("funcheap", "SF Funcheap")
    first_run = [
        make_event(
            title="Last Week's Show",
            start_time=datetime(2026, 8, 1, 20, 0),
            venue_name="The Venue",
            source_id=source.id,
            source_event_id="past",
            url="https://funcheap.com/past",
        ),
        make_event(
            title="Next Week's Show",
            start_time=datetime(2026, 8, 12, 20, 0),
            venue_name="The Venue",
            source_id=source.id,
            source_event_id="upcoming",
            url="https://funcheap.com/upcoming",
        ),
    ]

    observe(db, source, first_run)
    observe(db, source, [])

    assert set(observations(db, source.id)) == {"past"}


def test_a_multi_day_event_stays_replaceable_until_its_end_time_passes(tmp_path):
    db = Database(tmp_path / "events.db")
    source = db.get_or_create_source("funcheap", "SF Funcheap")
    festival = make_event(
        title="Outside Lands",
        start_time=datetime(2026, 8, 4, 12, 0),
        end_time=datetime(2026, 8, 9, 22, 0),
        venue_name="Golden Gate Park",
        source_id=source.id,
        source_event_id="festival",
        url="https://funcheap.com/festival",
    )

    observe(db, source, [festival])
    observe(db, source, [])

    assert observations(db, source.id) == {}


def test_a_replace_inside_a_failed_transaction_leaves_the_previous_set_intact(tmp_path):
    db = Database(tmp_path / "events.db")
    source = db.get_or_create_source("funcheap", "SF Funcheap")
    original = make_event(
        title="Original Show",
        start_time=datetime(2026, 8, 12, 20, 0),
        venue_name="The Venue",
        source_id=source.id,
        source_event_id="original",
        url="https://funcheap.com/original",
    )
    replacement = make_event(
        title="Replacement Show",
        start_time=datetime(2026, 8, 13, 20, 0),
        venue_name="The Venue",
        source_id=source.id,
        source_event_id="replacement",
        url="https://funcheap.com/replacement",
    )

    observe(db, source, [original])

    with pytest.raises(RuntimeError):
        with db.connection(immediate=True) as conn:
            db.replace_source_observations(conn, source.id, [replacement], now=NOW)
            raise RuntimeError("the projection blew up")

    assert set(observations(db, source.id)) == {"original"}


def test_two_writers_contending_for_the_write_lock_both_commit(tmp_path):
    """BEGIN IMMEDIATE under busy_timeout must queue, not fail, behind a held write lock."""
    db = Database(tmp_path / "events.db")
    source = db.get_or_create_source("solo", "Solo Source", priority=1)
    held = make_event(
        title="Held Show",
        start_time=datetime(2026, 8, 12, 20, 0),
        venue_name="Venue One",
        source_id=source.id,
        source_event_id="held",
        url="https://solo.example/held",
    )
    second = make_event(
        title="Second Show",
        start_time=datetime(2026, 8, 13, 20, 0),
        venue_name="Venue Two",
        source_id=source.id,
        source_event_id="second",
        url="https://solo.example/second",
    )
    lock_held = threading.Event()
    release = threading.Event()
    errors: list[Exception] = []

    def hold_the_write_lock() -> None:
        try:
            with db.connection(immediate=True) as conn:
                db.replace_source_observations(conn, source.id, [held], now=NOW)
                lock_held.set()
                release.wait(timeout=10)
        except Exception as error:  # noqa: BLE001 - any failure is the finding
            errors.append(error)
            lock_held.set()

    holder = threading.Thread(target=hold_the_write_lock)
    holder.start()
    assert lock_held.wait(timeout=10)
    # Let go of the lock shortly after the second writer starts blocking on it.
    threading.Timer(0.3, release.set).start()
    with db.connection(immediate=True) as conn:
        db.replace_source_observations(conn, source.id, [held, second], now=NOW)
    holder.join(timeout=10)

    assert errors == []
    assert set(observations(db, source.id)) == {"held", "second"}


def test_an_interrupted_observation_rebuild_recovers_on_the_next_open(tmp_path):
    """A crash between create-copy and drop-rename leaves the original authoritative."""
    path = tmp_path / "events.db"
    write_legacy_database(path)
    torn = sqlite3.connect(path)
    torn.execute("CREATE TABLE event_observations_rebuilt (id INTEGER PRIMARY KEY)")
    torn.commit()
    torn.close()

    db = Database(path)

    stored = observations(db, 1)
    assert set(stored) == {"funcheap-1"}
    assert stored["funcheap-1"]["title"] == "Warehouse Party"


def test_an_interrupted_events_rebuild_recovers_on_the_next_open(tmp_path):
    path = tmp_path / "events.db"
    write_legacy_database(path)
    torn = sqlite3.connect(path)
    torn.execute("CREATE TABLE events_rebuilt (id INTEGER PRIMARY KEY)")
    torn.commit()
    torn.close()

    db = Database(path)

    with db.connection() as conn:
        titles = [row["title"] for row in conn.execute("SELECT title FROM events").fetchall()]
    assert titles == ["Warehouse Party"]


def test_a_snapshot_read_does_not_see_a_projection_that_commits_midway(tmp_path):
    db = Database(tmp_path / "events.db")
    source = db.get_or_create_source("solo", "Solo Source", priority=1)
    first = make_event(
        title="First Show",
        start_time=datetime(2026, 8, 12, 20, 0),
        venue_name="Venue One",
        source_id=source.id,
        source_event_id="one",
        url="https://solo.example/one",
    )
    second = make_event(
        title="Second Show",
        start_time=datetime(2026, 8, 13, 20, 0),
        venue_name="Venue Two",
        source_id=source.id,
        source_event_id="two",
        url="https://solo.example/two",
    )
    observe(db, source, [first])
    project_all(db, source)

    with db.snapshot() as conn:
        before = db.get_event_count(conn=conn)
        observe(db, source, [first, second])
        project_all(db, source)
        inside = db.get_event_count(conn=conn)

    assert before == inside == 1
    assert db.get_event_count() == 2


def test_a_listing_reports_itself_stale_only_when_its_source_went_quiet(tmp_path):
    """The payload's is_stale mirrors the projection's TTL suppression of the source."""
    db = Database(tmp_path / "events.db")
    now = datetime.now()
    fresh = db.get_or_create_source("fresh", "Fresh Source", priority=1)
    quiet = db.get_or_create_source("quiet", "Quiet Source", priority=2)
    never = db.get_or_create_source("never", "Never Source", priority=3)
    db.update_source_stats(fresh.id, success=True, events_found=1, now=now)
    db.update_source_stats(quiet.id, success=True, events_found=1, now=now - timedelta(days=30))

    start = now + timedelta(days=5)
    with db.connection(immediate=True) as conn:
        for source in (fresh, quiet, never):
            db.replace_source_observations(
                conn,
                source.id,
                [
                    make_event(
                        title="Recurring Show",
                        start_time=start,
                        venue_name="The Venue",
                        source_id=source.id,
                        source_event_id="show-1",
                        url=f"https://{source.key}.example/show-1",
                    )
                ],
                now=now,
            )
        conn.execute("UPDATE event_observations SET event_id = 1")

    listings = {item.source_name: item.is_stale for item in db.get_event_sources(1)}
    assert listings == {
        "Fresh Source": False,
        "Quiet Source": True,
        "Never Source": False,
    }


def test_a_migrated_events_table_stops_reusing_freed_ids(tmp_path):
    path = tmp_path / "events.db"
    write_legacy_database(path)

    db = Database(path)

    with db.connection() as conn:
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'events'"
        ).fetchone()["sql"]
        assert "AUTOINCREMENT" in sql.upper()
        highest = conn.execute("SELECT MAX(id) AS top FROM events").fetchone()["top"]
        conn.execute("DELETE FROM events WHERE id = ?", (highest,))
        conn.execute(
            "INSERT INTO events (title, start_time, url) VALUES ('New Event', ?, 'https://x.example')",
            (NOW,),
        )
        reused = conn.execute(
            "SELECT id FROM events WHERE title = 'New Event'"
        ).fetchone()["id"]
    assert reused > highest


def test_concurrent_first_opens_of_a_legacy_database_all_succeed(tmp_path):
    """The advisory init lock serializes the multi-step first-open migration."""
    path = tmp_path / "events.db"
    write_legacy_database(path)
    workers = 4
    ready = threading.Barrier(workers)
    errors: list[Exception] = []

    def open_database() -> None:
        ready.wait()
        try:
            Database(path)
        except Exception as error:  # noqa: BLE001 - any failure is the finding
            errors.append(error)

    threads = [threading.Thread(target=open_database) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    db = Database(path)
    stored = observations(db, 1)
    assert set(stored) == {"funcheap-1"}


def test_a_legacy_observation_table_rebuilds_and_keeps_its_rows(tmp_path):
    path = tmp_path / "events.db"
    write_legacy_database(path)

    db = Database(path)

    stored = observations(db, 1)
    assert set(stored) == {"funcheap-1"}
    assert stored["funcheap-1"]["title"] == "Warehouse Party"
    assert stored["funcheap-1"]["event_id"] == 1


def test_deleting_an_event_row_no_longer_cascades_into_its_observations(tmp_path):
    path = tmp_path / "events.db"
    write_legacy_database(path)
    db = Database(path)

    with db.connection() as conn:
        conn.execute("DELETE FROM events WHERE id = 1")

    assert set(observations(db, 1)) == {"funcheap-1"}


def test_an_observation_inserts_without_an_event_row(tmp_path):
    db = Database(tmp_path / "events.db")
    source = db.get_or_create_source("funcheap", "SF Funcheap")

    observe(
        db,
        source,
        [
            make_event(
                title="Unprojected Show",
                start_time=datetime(2026, 8, 12, 20, 0),
                venue_name="The Venue",
                source_id=source.id,
                source_event_id="unprojected",
                url="https://funcheap.com/unprojected",
            )
        ],
    )

    assert observations(db, source.id)["unprojected"]["event_id"] is None
    assert db.get_event_count() == 0


def test_the_backfill_copies_event_fields_onto_observations_that_lack_them(tmp_path):
    path = tmp_path / "events.db"
    write_legacy_database(path)

    db = Database(path)

    backfilled = observations(db, 1)["funcheap-1"]
    assert backfilled["description"] == "The long description from the source page"
    assert backfilled["price"] == "Free"
    assert backfilled["category"] == "Music"
    assert backfilled["venue_address"] == "123 Mission St"


def test_a_legacy_database_sheds_is_stale_even_on_a_sqlite_too_old_to_drop_a_column(
    tmp_path, monkeypatch
):
    """The AUTOINCREMENT table rebuild removes the dead column without DROP COLUMN."""
    path = tmp_path / "events.db"
    write_legacy_database(path)
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 34, 0))

    db = Database(path)
    reopened = Database(path)

    with reopened.connection() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(events)").fetchall()}
    assert "is_stale" not in columns
    assert "canonical_key" in columns
    assert set(observations(db, 1)) == {"funcheap-1"}


def test_reopening_a_database_leaves_a_sources_own_missing_fields_missing(tmp_path):
    path = tmp_path / "events.db"
    db = Database(path)
    funcheap = db.get_or_create_source("funcheap", "SF Funcheap", priority=1)
    dothebay = db.get_or_create_source("dothebay", "DoTheBay", priority=2)
    start = datetime(2026, 8, 12, 20, 0)
    detailed = make_event(
        title="Warehouse Party",
        start_time=start,
        venue_name="The Warehouse",
        source_id=funcheap.id,
        source_event_id="funcheap-1",
        url="https://funcheap.com/warehouse-party",
        description="The long description from the source page",
    )
    bare = make_event(
        title="Warehouse Party",
        start_time=start,
        venue_name="The Warehouse",
        source_id=dothebay.id,
        source_event_id="dothebay-1",
        url="https://dothebay.com/warehouse-party",
    )

    observe(db, funcheap, [detailed])
    observe(db, dothebay, [bare])
    project_all(db, funcheap, dothebay)

    canonical = db.get_events()
    assert len(canonical) == 1
    assert canonical[0].description == "The long description from the source page"
    assert observations(db, dothebay.id)["dothebay-1"]["event_id"] == canonical[0].id

    reopened = Database(path)

    assert observations(reopened, dothebay.id)["dothebay-1"]["description"] is None


def test_rerunning_the_backfill_leaves_observations_unchanged(tmp_path):
    path = tmp_path / "events.db"
    write_legacy_database(path)
    first = dict(observations(Database(path), 1)["funcheap-1"])

    second = dict(observations(Database(path), 1)["funcheap-1"])

    assert second == first


def test_a_backfilled_legacy_database_projects_without_losing_its_fields(tmp_path):
    path = tmp_path / "events.db"
    write_legacy_database(path)
    db = Database(path)
    source = db.get_or_create_source("funcheap", "SF Funcheap", priority=1)
    db.update_source_stats(source.id, success=True, events_found=1, now=NOW)

    project_all(db, source)

    projected = db.get_events()
    assert [event.title for event in projected] == ["Warehouse Party"]
    assert projected[0].description == "The long description from the source page"
    assert projected[0].price == "Free"


def test_all_day_flags_round_trip_through_observations_and_events(tmp_path):
    db = Database(tmp_path / "events.db")
    source = db.get_or_create_source("funcheap", "SF Funcheap", priority=1)
    all_day = make_event(
        title="Street Fair",
        start_time=datetime(2026, 8, 12, 0, 0),
        venue_name="Valencia Street",
        source_id=source.id,
        source_event_id="street-fair",
        url="https://funcheap.com/street-fair",
        is_all_day=True,
    )

    observe(db, source, [all_day])
    project_all(db, source)

    assert observations(db, source.id)["street-fair"]["is_all_day"]
    stored = db.get_events()[0]
    assert stored.is_all_day
    assert db.get_event_by_id(stored.id).is_all_day


def test_migrating_and_projecting_a_legacy_database_keeps_its_event_counts(tmp_path):
    path = tmp_path / "events.db"
    write_legacy_database(path)
    add_legacy_events(path, count=8)
    before = legacy_stats(path)

    db = Database(path)
    source = db.get_or_create_source("funcheap", "SF Funcheap", priority=1)
    db.update_source_stats(
        source.id, success=True, events_found=before["canonical_events"], now=NOW
    )
    project_all(db, source)
    after = db.get_deduplication_stats()

    print(f"legacy {before} -> migrated and projected {after}")
    for metric in ("canonical_events", "source_observations"):
        drift = abs(after[metric] - before[metric])
        assert drift <= before[metric] * 0.1, (
            f"{metric} drifted {before[metric]} -> {after[metric]}"
        )


def test_all_day_events_stay_listed_for_the_rest_of_their_day(tmp_path):
    db = Database(tmp_path / "events.db")
    source = db.get_or_create_source("funcheap", "SF Funcheap", priority=1)
    midnight = NOW.replace(hour=0, minute=0)
    all_day = make_event(
        title="Street Fair",
        start_time=midnight,
        venue_name="Valencia Street",
        source_id=source.id,
        source_event_id="street-fair",
        url="https://funcheap.com/street-fair",
        is_all_day=True,
    )
    timed = make_event(
        title="Morning Set",
        start_time=NOW.replace(hour=8),
        venue_name="The Venue",
        source_id=source.id,
        source_event_id="morning-set",
        url="https://funcheap.com/morning-set",
    )

    observe(db, source, [all_day, timed])
    project_all(db, source)

    this_afternoon = NOW.replace(hour=14)
    listed = db.get_events(database.EventFilters(start_date=this_afternoon))
    assert [event.title for event in listed] == ["Street Fair"]
    assert db.get_event_count(this_afternoon) == 1

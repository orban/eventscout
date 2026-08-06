import sqlite3
from datetime import datetime

from eventscout.database import Database, Event, EventFilters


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
    )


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


def test_a_renamed_source_keeps_its_row_when_the_key_is_unchanged(tmp_path):
    db = Database(tmp_path / "events.db")

    original = db.get_or_create_source("dothebay", "DoTheBay")
    renamed = db.get_or_create_source("dothebay", "Do The Bay")

    assert renamed.id == original.id
    assert renamed.name == "Do The Bay"
    assert len(db.get_all_sources()) == 1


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
    event = make_event(
        title="A Show",
        start_time=datetime(2026, 8, 4, 20, 0),
        venue_name="The Venue",
        source_id=source.id,
        source_event_id="stable-id",
        url="https://source.example/show",
    )
    inserted_at = datetime(2026, 8, 1, 8, 15)
    refreshed_at = datetime(2026, 8, 2, 8, 15)

    result = db.upsert_event_with_result(event, now=inserted_at)
    assert db.get_event_sources(result.event.id)[0].last_seen == inserted_at

    db.upsert_event_with_result(event, now=refreshed_at)
    assert db.get_event_sources(result.event.id)[0].last_seen == refreshed_at


def test_cross_source_duplicates_merge_and_keep_provenance(tmp_path):
    db = Database(tmp_path / "events.db")
    first_source = db.get_or_create_source("SF Station")
    second_source = db.get_or_create_source("DoTheBay")

    first = make_event(
        title="Charles Wesley Godwin",
        start_time=datetime(2026, 8, 4, 20, 0),
        venue_name="The Regency Ballroom",
        source_id=first_source.id,
        source_event_id="sfstation-1",
        url="https://www.sfstation.com/charles-wesley-godwin-e1",
    )
    second = make_event(
        title="Charles Wesley Godwin!",
        start_time=datetime(2026, 8, 4, 20, 0),
        venue_name="Regency Ballroom",
        source_id=second_source.id,
        source_event_id="dothebay-1",
        url="https://dothebay.com/events/2026/8/4/charles-wesley-godwin-tickets",
        description="A complete event description from the second source.",
    )

    first_result = db.upsert_event_with_result(first)
    second_result = db.upsert_event_with_result(second)

    assert first_result.status == "created"
    assert second_result.status == "merged"
    assert second_result.event.id == first_result.event.id
    assert db.get_event_count() == 1
    assert second_result.event.description == second.description
    assert {item.source_name for item in db.get_event_sources(first_result.event.id)} == {
        "SF Station",
        "DoTheBay",
    }


def test_same_title_at_different_venues_is_not_merged(tmp_path):
    db = Database(tmp_path / "events.db")
    source = db.get_or_create_source("Test")
    other = db.get_or_create_source("Other")

    db.upsert_event_with_result(
        make_event(
            title="Open Mic Night",
            start_time=datetime(2026, 8, 4, 19, 0),
            venue_name="The Knockout",
            source_id=source.id,
            source_event_id="one",
            url="https://example.com/one",
        )
    )
    result = db.upsert_event_with_result(
        make_event(
            title="Open Mic Night",
            start_time=datetime(2026, 8, 4, 19, 0),
            venue_name="Madrone Art Bar",
            source_id=other.id,
            source_event_id="two",
            url="https://example.com/two",
        )
    )

    assert result.status == "created"
    assert db.get_event_count() == 2


def test_separate_showtimes_are_not_merged(tmp_path):
    db = Database(tmp_path / "events.db")
    source = db.get_or_create_source("Source A")
    other = db.get_or_create_source("Source B")

    for source_row, event_id, hour in [(source, "early", 19), (other, "late", 21)]:
        db.upsert_event_with_result(
            make_event(
                title="Kiasmos - II Reworked",
                start_time=datetime(2026, 8, 4, hour, 30),
                venue_name="Envelop at The Midway",
                source_id=source_row.id,
                source_event_id=event_id,
                url=f"https://example.com/{event_id}",
            )
        )

    assert db.get_event_count() == 2


def test_source_filter_uses_all_provenance_not_only_primary_source(tmp_path):
    db = Database(tmp_path / "events.db")
    first_source = db.get_or_create_source("First")
    second_source = db.get_or_create_source("Second")
    event = make_event(
        title="Shared Event",
        start_time=datetime(2026, 8, 4, 20, 0),
        venue_name="The Venue",
        source_id=first_source.id,
        source_event_id="first",
        url="https://first.example/event",
    )
    db.upsert_event_with_result(event)
    event.source_id = second_source.id
    event.source_event_id = "second"
    event.url = "https://second.example/event"
    db.upsert_event_with_result(event)

    events = db.get_events(EventFilters(source_id=second_source.id))

    assert len(events) == 1
    assert events[0].source_count == 2


def test_event_only_becomes_stale_after_all_observations_are_stale(tmp_path):
    db = Database(tmp_path / "events.db")
    first_source = db.get_or_create_source("First")
    second_source = db.get_or_create_source("Second")
    event = make_event(
        title="Shared Event",
        start_time=datetime(2026, 8, 4, 20, 0),
        venue_name="The Venue",
        source_id=first_source.id,
        source_event_id="first",
        url="https://first.example/event",
    )
    db.upsert_event_with_result(event)
    event.source_id = second_source.id
    event.source_event_id = "second"
    event.url = "https://second.example/event"
    db.upsert_event_with_result(event)

    db.mark_source_events_stale(first_source.id)
    assert db.get_event_count() == 1

    db.mark_source_events_stale(second_source.id)
    assert db.get_event_count() == 0


def test_refresh_is_idempotent_and_updates_the_observation(tmp_path):
    db = Database(tmp_path / "events.db")
    source = db.get_or_create_source("Source")
    event = make_event(
        title="A Show",
        start_time=datetime(2026, 8, 4, 20, 0),
        venue_name="The Venue",
        source_id=source.id,
        source_event_id="stable-id",
        url="https://source.example/show",
    )

    first = db.upsert_event_with_result(event)
    event.description = "Now with details"
    second = db.upsert_event_with_result(event)

    assert first.status == "created"
    assert second.status == "updated"
    assert db.get_event_count() == 1
    assert db.get_observation_count() == 1
    assert second.event.description == "Now with details"


def test_cancelled_observation_hides_canonical_event_by_default(tmp_path):
    db = Database(tmp_path / "events.db")
    first_source = db.get_or_create_source("First")
    second_source = db.get_or_create_source("Second")
    event = make_event(
        title="ZAYN",
        start_time=datetime(2026, 8, 28, 20, 0),
        venue_name="Chase Center",
        source_id=first_source.id,
        source_event_id="scheduled",
        url="https://first.example/zayn",
    )
    db.upsert_event_with_result(event)
    cancellation = make_event(
        title="ZAYN - cancelled",
        start_time=event.start_time,
        venue_name=event.venue_name,
        source_id=second_source.id,
        source_event_id="cancelled",
        url="https://second.example/zayn",
        status="cancelled",
    )

    result = db.upsert_event_with_result(cancellation)

    assert result.status == "merged"
    assert result.event.status == "cancelled"
    assert db.get_events() == []
    assert db.get_event_count() == 1
    assert db.get_event_count(include_inactive=False) == 0
    assert len(db.get_events(EventFilters(include_inactive=True))) == 1
    assert {item.status for item in db.get_event_sources(result.event.id)} == {
        "scheduled",
        "cancelled",
    }

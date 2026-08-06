import logging
import sqlite3
from datetime import datetime, timedelta
from random import Random

import pytest

from eventscout.database import Database, Event, EventFilters
from eventscout.projection import ProjectionSource, events_match, project, safe_url

NOW = datetime(2026, 8, 6, 9, 0)


def add_source(db: Database, key: str, priority: int, succeeded_at: datetime = NOW):
    source = db.get_or_create_source(key, key.title(), priority=priority)
    db.update_source_stats(source.id, success=True, events_found=1, now=succeeded_at)
    return db.get_or_create_source(key, key.title(), priority=priority)


def observation(
    source,
    source_event_id: str,
    *,
    title: str,
    start_time: datetime,
    venue_name: str | None = "The Chapel",
    **overrides,
) -> Event:
    overrides.setdefault("url", f"https://{source.key}.example/{source_event_id}")
    return Event(
        title=title,
        start_time=start_time,
        venue_name=venue_name,
        source_id=source.id,
        source_event_id=source_event_id,
        **overrides,
    )


def observe(db: Database, source, events: list[Event], now: datetime = NOW) -> None:
    with db.connection(immediate=True) as conn:
        db.replace_source_observations(conn, source.id, events, now=now)


def configs(*sources, enabled: bool = True) -> list[ProjectionSource]:
    return [
        ProjectionSource(key=source.key, priority=source.priority, enabled=enabled)
        for source in sources
    ]


def projected(db: Database) -> list[Event]:
    return db.get_events(EventFilters(limit=500))


def event_rows(db: Database) -> list[dict]:
    with db.connection() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM events ORDER BY id").fetchall()]


def stored_observations(db: Database) -> dict[tuple[int, str], sqlite3.Row]:
    with db.connection() as conn:
        rows = conn.execute("SELECT * FROM event_observations").fetchall()
    return {(row["source_id"], row["source_event_id"]): row for row in rows}


def build_scenario(db: Database):
    """Three ranked sources whose observations form two merges and two singletons."""
    alpha = add_source(db, "alpha", 1)
    beta = add_source(db, "beta", 2)
    gamma = add_source(db, "gamma", 3)
    plan = [
        (
            alpha,
            [
                observation(
                    alpha,
                    "kiasmos",
                    title="Kiasmos Live",
                    start_time=datetime(2026, 8, 12, 20, 0),
                    venue_name="The Midway",
                ),
                observation(
                    alpha,
                    "poetry",
                    title="Poetry Slam",
                    start_time=datetime(2026, 8, 15, 19, 0),
                    venue_name="The Chapel",
                ),
            ],
        ),
        (
            beta,
            [
                observation(
                    beta,
                    "kiasmos",
                    title="Kiasmos Live!",
                    start_time=datetime(2026, 8, 12, 20, 30),
                    venue_name="Envelop at The Midway",
                ),
                observation(
                    beta,
                    "market",
                    title="Night Market",
                    start_time=datetime(2026, 8, 14, 18, 0),
                    venue_name="Mission Bazaar",
                ),
            ],
        ),
        (
            gamma,
            [
                observation(
                    gamma,
                    "market",
                    title="Night Market",
                    start_time=datetime(2026, 8, 14, 18, 0),
                    venue_name="Mission Bazaar",
                ),
                observation(
                    gamma,
                    "film",
                    title="Film Night",
                    start_time=datetime(2026, 8, 16, 19, 30),
                    venue_name="The Roxie",
                ),
            ],
        ),
    ]
    return (alpha, beta, gamma), plan


def apply_plan(db: Database, plan, rng: Random | None = None) -> None:
    ordered = list(plan)
    if rng:
        rng.shuffle(ordered)
    for source, events in ordered:
        batch = list(events)
        if rng:
            rng.shuffle(batch)
        observe(db, source, batch)


def fingerprint(db: Database) -> list[tuple]:
    return sorted(
        (event.title, event.start_time, event.venue_name, event.status, event.source_count)
        for event in projected(db)
    )


def test_shuffled_observation_order_produces_identical_events(tmp_path):
    expected = None
    for seed in range(5):
        db = Database(tmp_path / f"seed-{seed}.db")
        sources, plan = build_scenario(db)
        apply_plan(db, plan, Random(seed))

        db.rebuild_projection(configs(*sources), now=NOW)

        current = fingerprint(db)
        assert len(current) == 4
        assert expected is None or current == expected
        expected = current


def test_two_observations_from_one_source_never_merge(tmp_path):
    db = Database(tmp_path / "events.db")
    source = add_source(db, "alpha", 1)
    observe(
        db,
        source,
        [
            observation(source, "first", title="Open Mic", start_time=datetime(2026, 8, 12, 19, 0)),
            observation(
                source, "second", title="Open Mic", start_time=datetime(2026, 8, 12, 19, 0)
            ),
        ],
    )

    db.rebuild_projection(configs(source), now=NOW)

    assert len(projected(db)) == 2


def test_a_bridging_source_cannot_merge_two_observations_of_one_source(tmp_path):
    db = Database(tmp_path / "events.db")
    alpha = add_source(db, "alpha", 1)
    beta = add_source(db, "beta", 2)
    observe(
        db,
        alpha,
        [
            observation(alpha, "early", title="Open Mic", start_time=datetime(2026, 8, 12, 20, 0)),
            observation(alpha, "late", title="Open Mic", start_time=datetime(2026, 8, 12, 21, 0)),
        ],
    )
    observe(
        db,
        beta,
        [observation(beta, "bridge", title="Open Mic", start_time=datetime(2026, 8, 12, 20, 30))],
    )

    db.rebuild_projection(configs(alpha, beta), now=NOW)

    events = projected(db)
    assert len(events) == 2
    assert sorted(event.source_count for event in events) == [1, 2]


def test_the_same_title_at_two_venues_stays_two_events(tmp_path):
    db = Database(tmp_path / "events.db")
    alpha = add_source(db, "alpha", 1)
    beta = add_source(db, "beta", 2)
    observe(
        db,
        alpha,
        [
            observation(
                alpha,
                "one",
                title="Open Mic Night",
                start_time=datetime(2026, 8, 12, 19, 0),
                venue_name="The Knockout",
            )
        ],
    )
    observe(
        db,
        beta,
        [
            observation(
                beta,
                "two",
                title="Open Mic Night",
                start_time=datetime(2026, 8, 12, 19, 0),
                venue_name="Madrone Art Bar",
            )
        ],
    )

    db.rebuild_projection(configs(alpha, beta), now=NOW)

    assert len(projected(db)) == 2


def test_two_showtimes_of_one_run_stay_two_events(tmp_path):
    db = Database(tmp_path / "events.db")
    alpha = add_source(db, "alpha", 1)
    beta = add_source(db, "beta", 2)
    for source, source_event_id, hour in [(alpha, "early", 19), (beta, "late", 21)]:
        observe(
            db,
            source,
            [
                observation(
                    source,
                    source_event_id,
                    title="Kiasmos - II Reworked",
                    start_time=datetime(2026, 8, 12, hour, 30),
                    venue_name="Envelop at The Midway",
                )
            ],
        )

    db.rebuild_projection(configs(alpha, beta), now=NOW)

    assert len(projected(db)) == 2


def test_the_source_filter_matches_every_source_backing_a_merged_event(tmp_path):
    db = Database(tmp_path / "events.db")
    first = add_source(db, "first", 1)
    second = add_source(db, "second", 2)
    for source in (first, second):
        observe(
            db,
            source,
            [
                observation(
                    source,
                    "shared",
                    title="Shared Event",
                    start_time=datetime(2026, 8, 12, 20, 0),
                    venue_name="The Venue",
                )
            ],
        )

    db.rebuild_projection(configs(first, second), now=NOW)

    # The merged row's own source_id is the anchor's; filtering on the other source has to
    # go through provenance to find it.
    events = db.get_events(EventFilters(source_id=second.id))
    assert len(events) == 1
    assert events[0].source_count == 2


def test_a_rescrape_with_changed_fields_updates_the_canonical_row(tmp_path):
    db = Database(tmp_path / "events.db")
    source = add_source(db, "alpha", 1)
    observe(
        db,
        source,
        [observation(source, "one", title="Kiasmos Live", start_time=datetime(2026, 8, 12, 20, 0))],
    )
    db.rebuild_projection(configs(source), now=NOW)
    original_id = projected(db)[0].id

    observe(
        db,
        source,
        [
            observation(
                source,
                "one",
                title="Kiasmos Live (Rescheduled)",
                start_time=datetime(2026, 8, 12, 21, 30),
                description="Doors at nine.",
            )
        ],
        now=NOW + timedelta(hours=1),
    )
    db.rebuild_projection(configs(source), now=NOW + timedelta(hours=1))

    updated = projected(db)[0]
    assert updated.id == original_id
    assert updated.title == "Kiasmos Live (Rescheduled)"
    assert updated.start_time == datetime(2026, 8, 12, 21, 30)
    assert updated.description == "Doors at nine."


def test_the_higher_priority_source_wins_each_conflicting_field(tmp_path):
    db = Database(tmp_path / "events.db")
    trusted = add_source(db, "trusted", 1)
    other = add_source(db, "other", 2)
    observe(
        db,
        trusted,
        [
            observation(
                trusted,
                "one",
                title="Kiasmos Live",
                start_time=datetime(2026, 8, 12, 20, 0),
                category="Music",
            )
        ],
    )
    observe(
        db,
        other,
        [
            observation(
                other,
                "one",
                title="Kiasmos Live Tour",
                start_time=datetime(2026, 8, 12, 20, 30),
                category="Community",
            )
        ],
    )

    db.rebuild_projection(configs(trusted, other), now=NOW)

    event = projected(db)[0]
    assert event.title == "Kiasmos Live"
    assert event.start_time == datetime(2026, 8, 12, 20, 0)
    assert event.category == "Music"


def test_a_field_the_trusted_source_omits_falls_through_to_a_lower_priority_source(tmp_path):
    db = Database(tmp_path / "events.db")
    trusted = add_source(db, "trusted", 1)
    other = add_source(db, "other", 2)
    observe(
        db,
        trusted,
        [
            observation(
                trusted, "one", title="Kiasmos Live", start_time=datetime(2026, 8, 12, 20, 0)
            )
        ],
    )
    observe(
        db,
        other,
        [
            observation(
                other,
                "one",
                title="Kiasmos Live",
                start_time=datetime(2026, 8, 12, 20, 0),
                description="A full description from the second source.",
                price="Free",
            )
        ],
    )

    db.rebuild_projection(configs(trusted, other), now=NOW)

    event = projected(db)[0]
    assert event.description == "A full description from the second source."
    assert event.price == "Free"


def test_equally_ranked_sources_resolve_to_the_freshest_observation(tmp_path):
    db = Database(tmp_path / "events.db")
    first = add_source(db, "first", 4)
    second = add_source(db, "second", 4)
    observe(
        db,
        first,
        [observation(first, "one", title="Kiasmos Live", start_time=datetime(2026, 8, 12, 20, 0))],
        now=NOW - timedelta(days=2),
    )
    observe(
        db,
        second,
        [
            observation(
                second,
                "one",
                title="Kiasmos Live Rescheduled",
                start_time=datetime(2026, 8, 12, 20, 0),
            )
        ],
        now=NOW,
    )

    db.rebuild_projection(configs(first, second), now=NOW)

    assert projected(db)[0].title == "Kiasmos Live Rescheduled"


@pytest.mark.parametrize(
    "value",
    [
        "javascript:alert(1)",
        "JavaScript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
        "//example.com/scheme-relative",
        "http://[malformed",
        "",
        None,
    ],
)
def test_unsafe_relative_or_malformed_urls_are_withheld(value):
    assert safe_url(value) is None


@pytest.mark.parametrize("value", ["https://example.com/event", "http://example.com"])
def test_http_and_https_urls_pass_through(value):
    assert safe_url(value) == value


def test_an_unsafe_url_falls_through_to_the_next_trusted_source(tmp_path):
    db = Database(tmp_path / "events.db")
    trusted = add_source(db, "trusted", 1)
    backup = add_source(db, "backup", 2)
    start = datetime(2026, 8, 12, 20, 0)
    observe(
        db,
        trusted,
        [
            observation(
                trusted,
                "gig",
                title="Kiasmos Live",
                start_time=start,
                url="javascript:alert(1)",
                image_url="data:image/svg+xml,<svg onload=alert(1)>",
            )
        ],
    )
    observe(db, backup, [observation(backup, "gig", title="Kiasmos Live", start_time=start)])

    db.rebuild_projection(configs(trusted, backup), now=NOW)

    event = projected(db)[0]
    assert event.url == "https://backup.example/gig"
    assert event.image_url is None


def test_projection_churn_never_reassigns_a_freed_event_id(tmp_path):
    """A retired event's id must not resurface on an unrelated event (stale links 404)."""
    db = Database(tmp_path / "events.db")
    source = add_source(db, "solo", 1)
    observe(
        db,
        source,
        [observation(source, "first", title="First Show", start_time=datetime(2026, 8, 12, 20, 0))],
    )
    db.rebuild_projection(configs(source), now=NOW)
    [first] = projected(db)

    observe(
        db,
        source,
        [observation(source, "second", title="Second Show", start_time=datetime(2026, 8, 13, 20, 0))],
    )
    db.rebuild_projection(configs(source), now=NOW)

    [second] = projected(db)
    assert second.title == "Second Show"
    assert second.id != first.id
    assert db.get_event_by_id(first.id) is None


def test_a_cluster_with_no_safe_url_projects_an_empty_url(tmp_path):
    db = Database(tmp_path / "events.db")
    source = add_source(db, "solo", 1)
    observe(
        db,
        source,
        [
            observation(
                source,
                "gig",
                title="Kiasmos Live",
                start_time=datetime(2026, 8, 12, 20, 0),
                url="javascript:alert(1)",
            )
        ],
    )

    db.rebuild_projection(configs(source), now=NOW)

    assert projected(db)[0].url == ""


def test_a_live_cancellation_outranks_a_higher_priority_scheduled_observation(tmp_path):
    db = Database(tmp_path / "events.db")
    trusted = add_source(db, "trusted", 1)
    venue = add_source(db, "venue", 5)
    observe(
        db,
        trusted,
        [observation(trusted, "zayn", title="ZAYN", start_time=datetime(2026, 8, 28, 20, 0))],
    )
    observe(
        db,
        venue,
        [
            observation(
                venue,
                "zayn",
                title="ZAYN",
                start_time=datetime(2026, 8, 28, 20, 0),
                status="cancelled",
            )
        ],
    )

    db.rebuild_projection(configs(trusted, venue), now=NOW)

    events = projected(db)
    assert len(events) == 1
    assert events[0].status == "cancelled"
    assert {item.status for item in db.get_event_sources(events[0].id)} == {
        "scheduled",
        "cancelled",
    }


def test_a_retired_source_contributes_nothing_until_it_is_restored(tmp_path):
    db = Database(tmp_path / "events.db")
    alpha = add_source(db, "alpha", 1)
    beta = add_source(db, "beta", 2)
    observe(
        db,
        alpha,
        [observation(alpha, "one", title="Kept Show", start_time=datetime(2026, 8, 12, 20, 0))],
    )
    observe(
        db,
        beta,
        [
            observation(
                beta,
                "one",
                title="Retired Show",
                start_time=datetime(2026, 8, 13, 20, 0),
                venue_name="Rickshaw Stop",
            )
        ],
    )

    db.rebuild_projection(configs(alpha), now=NOW)
    assert [event.title for event in projected(db)] == ["Kept Show"]

    db.rebuild_projection([*configs(alpha), *configs(beta, enabled=False)], now=NOW)
    assert [event.title for event in projected(db)] == ["Kept Show"]

    db.rebuild_projection(configs(alpha, beta), now=NOW)
    assert sorted(event.title for event in projected(db)) == ["Kept Show", "Retired Show"]


def test_a_source_past_its_success_ttl_is_suppressed_until_it_succeeds_again(tmp_path):
    db = Database(tmp_path / "events.db")
    alpha = add_source(db, "alpha", 1)
    stalled = add_source(db, "stalled", 2, succeeded_at=NOW - timedelta(days=10))
    observe(
        db,
        alpha,
        [observation(alpha, "one", title="Fresh Show", start_time=datetime(2026, 8, 12, 20, 0))],
    )
    observe(
        db,
        stalled,
        [
            observation(
                stalled,
                "one",
                title="Ghost Show",
                start_time=datetime(2026, 8, 13, 20, 0),
                venue_name="Rickshaw Stop",
            )
        ],
    )

    db.rebuild_projection(configs(alpha, stalled), now=NOW)
    assert [event.title for event in projected(db)] == ["Fresh Show"]

    db.update_source_stats(stalled.id, success=True, events_found=1, now=NOW)
    db.rebuild_projection(configs(alpha, stalled), now=NOW)

    assert sorted(event.title for event in projected(db)) == ["Fresh Show", "Ghost Show"]


def test_a_past_event_stays_projected_once_it_leaves_the_latest_run(tmp_path):
    db = Database(tmp_path / "events.db")
    source = add_source(db, "alpha", 1)
    observe(
        db,
        source,
        [
            observation(
                source, "past", title="Last Week's Show", start_time=datetime(2026, 8, 1, 20, 0)
            ),
            observation(
                source,
                "upcoming",
                title="Next Week's Show",
                start_time=datetime(2026, 8, 12, 20, 0),
            ),
        ],
    )
    db.rebuild_projection(configs(source), now=NOW)
    assert len(projected(db)) == 2

    observe(db, source, [])
    db.rebuild_projection(configs(source), now=NOW)

    assert [event.title for event in projected(db)] == ["Last Week's Show"]


def test_an_event_past_the_retention_window_is_pruned_with_its_observations(tmp_path):
    db = Database(tmp_path / "events.db")
    source = add_source(db, "alpha", 1)
    observe(
        db,
        source,
        [
            observation(
                source, "ancient", title="Ancient Show", start_time=datetime(2026, 6, 1, 20, 0)
            ),
            observation(
                source,
                "upcoming",
                title="Next Week's Show",
                start_time=datetime(2026, 8, 12, 20, 0),
            ),
        ],
    )

    db.rebuild_projection(configs(source), now=NOW)

    assert [event.title for event in projected(db)] == ["Next Week's Show"]
    assert set(stored_observations(db)) == {(source.id, "upcoming")}


def test_reprojecting_unchanged_observations_keeps_every_event_id(tmp_path):
    db = Database(tmp_path / "events.db")
    sources, plan = build_scenario(db)
    apply_plan(db, plan)
    db.rebuild_projection(configs(*sources), now=NOW)
    before = {event.title: event.id for event in projected(db)}

    db.rebuild_projection(configs(*sources), now=NOW + timedelta(hours=2))

    assert {event.title: event.id for event in projected(db)} == before


def test_rescraping_the_same_events_keeps_their_ids_and_rows(tmp_path):
    db = Database(tmp_path / "events.db")
    sources, plan = build_scenario(db)
    apply_plan(db, plan)
    db.rebuild_projection(configs(*sources), now=NOW)
    before = event_rows(db)

    later = NOW + timedelta(days=1)
    for source, events in plan:
        observe(db, source, events, now=later)
    db.rebuild_projection(configs(*sources), now=later)

    assert event_rows(db) == before


def test_removing_an_anchor_observation_leaves_other_clusters_untouched(tmp_path):
    db = Database(tmp_path / "events.db")
    sources, plan = build_scenario(db)
    alpha = sources[0]
    apply_plan(db, plan)
    db.rebuild_projection(configs(*sources), now=NOW)
    before = {event.title: event.id for event in projected(db)}

    observe(db, alpha, [event for event in plan[0][1] if event.source_event_id == "poetry"])
    db.rebuild_projection(configs(*sources), now=NOW)

    after = {event.title: event.id for event in projected(db)}
    assert after["Poetry Slam"] == before["Poetry Slam"]
    assert after["Night Market"] == before["Night Market"]
    assert after["Film Night"] == before["Film Night"]
    assert after["Kiasmos Live!"] == before["Kiasmos Live"]


def test_a_cross_source_merge_reports_both_sources(tmp_path):
    db = Database(tmp_path / "events.db")
    station = add_source(db, "sfstation", 1)
    dothebay = add_source(db, "dothebay", 2)
    observe(
        db,
        station,
        [
            observation(
                station,
                "one",
                title="Charles Wesley Godwin",
                start_time=datetime(2026, 8, 12, 20, 0),
                venue_name="The Regency Ballroom",
            )
        ],
    )
    observe(
        db,
        dothebay,
        [
            observation(
                dothebay,
                "one",
                title="Charles Wesley Godwin!",
                start_time=datetime(2026, 8, 12, 20, 0),
                venue_name="Regency Ballroom",
            )
        ],
    )

    db.rebuild_projection(configs(station, dothebay), now=NOW)

    events = projected(db)
    assert len(events) == 1
    assert events[0].source_count == 2
    assert {item.source_name for item in db.get_event_sources(events[0].id)} == {
        "Sfstation",
        "Dothebay",
    }


def test_projected_titles_are_searchable_until_their_cluster_disappears(tmp_path):
    db = Database(tmp_path / "events.db")
    source = add_source(db, "alpha", 1)
    observe(
        db,
        source,
        [
            observation(
                source, "one", title="Zephyr Quartet", start_time=datetime(2026, 8, 12, 20, 0)
            )
        ],
    )
    db.rebuild_projection(configs(source), now=NOW)

    assert [event.title for event in db.get_events(EventFilters(search="Zephyr"))] == [
        "Zephyr Quartet"
    ]

    observe(db, source, [])
    db.rebuild_projection(configs(source), now=NOW)

    assert db.get_events(EventFilters(search="Zephyr")) == []


def test_a_desynced_legacy_search_index_survives_the_first_projection(tmp_path):
    path = tmp_path / "events.db"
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
        INSERT INTO sources (id, name) VALUES (1, 'SF Funcheap');
        INSERT INTO events (id, title, start_time, venue_name, url, source_id, source_event_id)
        VALUES (1, 'Orphan Show', '2026-08-12 20:00:00', 'The Chapel',
                'https://funcheap.com/orphan', 1, 'funcheap-1');
        CREATE VIRTUAL TABLE events_fts USING fts5(
            title, description, venue_name, content=events, content_rowid=id
        );
        """
    )
    legacy.commit()
    legacy.close()

    db = Database(path)
    db.rebuild_projection([], now=NOW)

    assert projected(db) == []


def test_a_cluster_resolve_failure_logs_its_observation_and_source_context(tmp_path, caplog):
    db = Database(tmp_path / "events.db")
    source = add_source(db, "alpha", 1)
    observe(
        db,
        source,
        [observation(source, "one", title="Kiasmos Live", start_time=datetime(2026, 8, 12, 20, 0))],
    )
    observation_id = stored_observations(db)[(source.id, "one")]["id"]

    with db.connection(immediate=True) as conn:
        conn.execute(
            "UPDATE event_observations SET start_time = 'not-a-date' WHERE source_event_id = 'one'"
        )

    # A bare connection (no PARSE_DECLTYPES) mirrors what reaches parse_datetime: through
    # db.connection(), sqlite3's own DATETIME converter would already have raised while
    # reading the row, before projection ever sees it.
    raw_conn = sqlite3.connect(db.db_path)
    raw_conn.row_factory = sqlite3.Row
    try:
        with caplog.at_level(logging.ERROR), pytest.raises(ValueError):
            project(raw_conn, configs(source), NOW)
    finally:
        raw_conn.close()

    assert str(observation_id) in caplog.text
    assert str(source.id) in caplog.text
    assert "Kiasmos Live" in caplog.text


def test_projecting_twice_writes_nothing_the_second_time(tmp_path):
    db = Database(tmp_path / "events.db")
    sources, plan = build_scenario(db)
    apply_plan(db, plan)
    db.rebuild_projection(configs(*sources), now=NOW)
    before = event_rows(db)

    db.rebuild_projection(configs(*sources), now=NOW + timedelta(days=1))

    assert event_rows(db) == before


def test_events_within_the_window_match_across_a_date_boundary():
    late = Event(
        title="Late Set", venue_name="The Knockout", start_time=datetime(2026, 8, 12, 23, 30)
    )
    after_midnight = Event(
        title="Late Set", venue_name="The Knockout", start_time=datetime(2026, 8, 13, 0, 30)
    )

    assert events_match(late, after_midnight)


def test_an_all_day_observation_never_matches_a_timed_one():
    all_day = Event(
        title="Street Fair",
        venue_name="Valencia Street",
        start_time=datetime(2026, 8, 12, 0, 0),
        is_all_day=True,
    )
    timed = Event(
        title="Street Fair", venue_name="Valencia Street", start_time=datetime(2026, 8, 12, 0, 30)
    )

    assert not events_match(all_day, timed)


def test_two_all_day_observations_on_one_date_match():
    first = Event(
        title="Street Fair",
        venue_name="Valencia Street",
        start_time=datetime(2026, 8, 12, 0, 0),
        is_all_day=True,
    )
    second = Event(
        title="Street Fair!",
        venue_name="Valencia St",
        start_time=datetime(2026, 8, 12, 9, 0),
        is_all_day=True,
    )
    next_day = Event(
        title="Street Fair",
        venue_name="Valencia Street",
        start_time=datetime(2026, 8, 13, 0, 0),
        is_all_day=True,
    )

    assert events_match(first, second)
    assert not events_match(first, next_day)

import asyncio
import logging
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from eventscout.config import settings
from eventscout.conftest import make_event
from eventscout.database import Database, Event, EventFilters
from eventscout.scraper.engine import ScraperEngine, build_source_urls
from eventscout.scraper.parsers.base import BaseParser, SourceConfig


def test_build_source_urls_expands_date_template_and_deduplicates():
    config = SourceConfig(
        name="SF Station",
        url="https://www.sfstation.com/calendar/{date}",
        parser="sfstation",
        extra={"days_ahead": 3, "date_format": "%m-%d-%Y"},
    )

    urls = build_source_urls(config, datetime(2026, 8, 4, 12, 0))

    assert urls == [
        "https://www.sfstation.com/calendar/08-04-2026",
        "https://www.sfstation.com/calendar/08-05-2026",
        "https://www.sfstation.com/calendar/08-06-2026",
    ]


class StubParser(BaseParser):
    """Replays a fixed set of events, or raises, without touching the network."""

    def __init__(self, config: SourceConfig, events: list[Event]):
        super().__init__(config)
        self.events = events
        self.error: Exception | None = None

    async def parse_events(self, html=None, page=None, *, source_url=None, reference_time=None):
        if self.error:
            raise self.error
        return [replace(event) for event in self.events]


class StubEngine(ScraperEngine):
    async def _fetch(self, parser: BaseParser, url: str) -> str:
        return ""


@pytest.fixture
def engine(tmp_path) -> StubEngine:
    return StubEngine(db=Database(tmp_path / "engine.db"))


def future(days: int = 30, hour: int = 20) -> datetime:
    return (datetime.now() + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )


def events_for(key: str, count: int, *, venue: str = "The Chapel") -> list[Event]:
    return [
        make_event(
            source_event_id=f"{key}-{index}",
            title=f"{key.title()} Show {index}",
            start_time=future(days=30 + index),
            venue_name=venue,
            url=f"https://{key}.example/e/{index}",
        )
        for index in range(count)
    ]


def register(
    engine: StubEngine, key: str, events: list[Event], *, priority: int = 1, minimum: int = 1
) -> StubParser:
    config = SourceConfig(
        key=key,
        name=key.title(),
        url=f"https://{key}.example/events",
        parser="stub",
        priority=priority,
        extra={"minimum_expected_events": minimum},
    )
    parser = StubParser(config, events)
    engine.parsers[key] = parser
    engine.source_configs[key] = config
    engine.db.get_or_create_source(key, config.name, priority)
    return parser


def write_sources(path: Path, **entries: dict) -> Path:
    lines = ["sources:"]
    for key, entry in entries.items():
        lines.append(f"  {key}:")
        for field, value in entry.items():
            lines.append(f'    {field}: "{value}"')
    path.write_text("\n".join(lines) + "\n")
    return path


def data_dump(db: Database) -> dict[str, list[tuple]]:
    """Every row of the two tables a scrape is allowed to write."""
    with db.connection() as conn:
        return {
            table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY id")]
            for table in ("events", "event_observations")
        }


def observation_count(db: Database, source_id: int) -> int:
    with db.connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS count FROM event_observations WHERE source_id = ?", (source_id,)
        ).fetchone()
    return row["count"]


def projected_titles(db: Database) -> set[str]:
    return {event.title for event in db.get_events(EventFilters(limit=500))}


@pytest.mark.asyncio
async def test_failed_run_leaves_event_data_untouched(engine):
    parser = register(engine, "alpha", events_for("alpha", 3))
    await engine._run_scraper("alpha")
    before = data_dump(engine.db)
    source = engine.db.get_or_create_source("alpha")

    parser.error = RuntimeError("parser exploded")
    result = await engine._run_scraper("alpha")

    assert result.error == "parser exploded"
    assert data_dump(engine.db) == before
    after = engine.db.get_or_create_source("alpha")
    assert not after.last_success
    assert (after.last_success_at, after.events_found) == (
        source.last_success_at,
        source.events_found,
    )


@pytest.mark.asyncio
async def test_concurrent_runs_both_land_in_the_projection(engine):
    register(engine, "alpha", events_for("alpha", 2))
    register(engine, "beta", events_for("beta", 2, venue="Bimbo's"), priority=2)

    results = await asyncio.gather(engine._run_scraper("alpha"), engine._run_scraper("beta"))

    assert [result.error for result in results] == [None, None]
    assert projected_titles(engine.db) == {
        "Alpha Show 0",
        "Alpha Show 1",
        "Beta Show 0",
        "Beta Show 1",
    }


@pytest.mark.asyncio
async def test_drop_ratio_fails_a_collapsed_run_and_allows_the_boundary(engine):
    parser = register(engine, "alpha", events_for("alpha", 40))
    await engine._run_scraper("alpha")
    source = engine.db.get_or_create_source("alpha")

    parser.events = events_for("alpha", 10)
    collapsed = await engine._run_scraper("alpha")

    assert "last successful run found 40" in collapsed.error
    assert observation_count(engine.db, source.id) == 40

    parser.events = events_for("alpha", 20)
    boundary = await engine._run_scraper("alpha")

    assert boundary.error is None
    assert observation_count(engine.db, source.id) == 20


@pytest.mark.asyncio
async def test_drop_ratio_baseline_survives_a_failed_run(engine):
    parser = register(engine, "alpha", events_for("alpha", 40))
    await engine._run_scraper("alpha")

    parser.error = RuntimeError("site down")
    await engine._run_scraper("alpha")

    parser.error = None
    parser.events = events_for("alpha", 10)
    result = await engine._run_scraper("alpha")

    assert "last successful run found 40" in result.error


@pytest.mark.asyncio
async def test_first_scrape_has_no_drop_ratio_baseline(engine):
    register(engine, "alpha", events_for("alpha", 2), minimum=1)
    register(engine, "beta", events_for("beta", 0), minimum=1, priority=2)

    small = await engine._run_scraper("alpha")
    empty = await engine._run_scraper("beta")

    assert small.error is None
    assert projected_titles(engine.db) == {"Alpha Show 0", "Alpha Show 1"}
    assert "minimum is 1" in empty.error


@pytest.mark.asyncio
async def test_recovering_source_reappears_in_the_run_that_revived_it(engine):
    register(engine, "alpha", events_for("alpha", 2))
    await engine._run_scraper("alpha")
    source = engine.db.get_or_create_source("alpha")
    gone_quiet = datetime.now() - timedelta(days=settings.stale_after_days + 3)
    with engine.db.connection() as conn:
        conn.execute("UPDATE sources SET last_success_at = ? WHERE id = ?", (gone_quiet, source.id))

    assert engine.db.rebuild_projection(engine.source_configs.values()) == 0
    assert projected_titles(engine.db) == set()

    result = await engine._run_scraper("alpha")

    assert result.error is None
    assert projected_titles(engine.db) == {"Alpha Show 0", "Alpha Show 1"}


@pytest.mark.asyncio
async def test_malformed_schedule_skips_only_that_source(tmp_path, caplog):
    sources = write_sources(
        tmp_path / "sources.yaml",
        broken={
            "name": "Broken",
            "url": "https://broken.example/",
            "parser": "funcheap",
            "schedule": "every other tuesday",
        },
        funcheap={
            "name": "SF Funcheap",
            "url": "https://sf.funcheap.com/",
            "parser": "funcheap",
            "schedule": "0 */2 * * *",
        },
    )
    engine = StubEngine(db=Database(tmp_path / "engine.db"), sources_path=sources)

    with caplog.at_level(logging.ERROR):
        await engine.start()
    try:
        assert set(engine.parsers) == {"funcheap"}
        assert set(engine.source_configs) == {"broken", "funcheap"}
        assert "Skipping source with unusable config: broken" in caplog.text
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_broken_parser_import_skips_only_that_source(tmp_path, caplog):
    sources = write_sources(
        tmp_path / "sources.yaml",
        broken={
            "name": "Broken",
            "url": "https://broken.example/",
            "parser": "does_not_exist",
            "schedule": "0 */2 * * *",
        },
        funcheap={
            "name": "SF Funcheap",
            "url": "https://sf.funcheap.com/",
            "parser": "funcheap",
            "schedule": "0 */2 * * *",
        },
    )
    engine = StubEngine(db=Database(tmp_path / "engine.db"), sources_path=sources)

    with caplog.at_level(logging.ERROR):
        await engine.start()
    try:
        assert set(engine.parsers) == {"funcheap"}
        assert set(engine.source_configs) == {"broken", "funcheap"}
        assert "Parser module not found: does_not_exist" in caplog.text
    finally:
        await engine.stop()


@pytest.mark.asyncio
async def test_startup_rebuild_repairs_a_corrupted_event_row(tmp_path):
    sources = write_sources(
        tmp_path / "sources.yaml",
        alpha={
            "name": "Alpha",
            "url": "https://alpha.example/",
            "parser": "funcheap",
            "schedule": "0 */2 * * *",
        },
    )
    db_path = tmp_path / "engine.db"
    engine = StubEngine(db=Database(db_path), sources_path=sources)
    register(engine, "alpha", events_for("alpha", 2))
    await engine._run_scraper("alpha")
    with engine.db.connection() as conn:
        conn.execute("UPDATE events SET title = 'corrupted' WHERE title = 'Alpha Show 0'")
    assert "Alpha Show 0" not in projected_titles(engine.db)

    restarted = StubEngine(db=Database(db_path), sources_path=sources)
    await restarted.start()
    try:
        assert projected_titles(restarted.db) == {"Alpha Show 0", "Alpha Show 1"}
    finally:
        await restarted.stop()


@pytest.mark.asyncio
async def test_startup_rebuild_skips_when_all_sources_are_stale(tmp_path, caplog):
    sources = write_sources(
        tmp_path / "sources.yaml",
        alpha={
            "name": "Alpha",
            "url": "https://alpha.example/",
            "parser": "funcheap",
            "schedule": "0 */2 * * *",
        },
    )
    db_path = tmp_path / "engine.db"
    engine = StubEngine(db=Database(db_path), sources_path=sources)
    register(engine, "alpha", events_for("alpha", 2))
    await engine._run_scraper("alpha")
    source = engine.db.get_or_create_source("alpha")
    gone_quiet = datetime.now() - timedelta(days=settings.stale_after_days + 3)
    with engine.db.connection() as conn:
        conn.execute("UPDATE sources SET last_success_at = ? WHERE id = ?", (gone_quiet, source.id))

    restarted = StubEngine(db=Database(db_path), sources_path=sources)
    with caplog.at_level(logging.WARNING):
        await restarted.start()
    try:
        assert "all sources stale" in caplog.text
        assert projected_titles(restarted.db) == {"Alpha Show 0", "Alpha Show 1"}
    finally:
        await restarted.stop()


@pytest.mark.asyncio
async def test_startup_without_sources_leaves_the_projection_alone(tmp_path, caplog):
    db_path = tmp_path / "engine.db"
    engine = StubEngine(db=Database(db_path))
    register(engine, "alpha", events_for("alpha", 2))
    await engine._run_scraper("alpha")

    restarted = StubEngine(db=Database(db_path), sources_path=tmp_path / "absent.yaml")
    with caplog.at_level(logging.WARNING):
        await restarted.start()
    try:
        assert "skipping startup projection rebuild" in caplog.text
        assert projected_titles(restarted.db) == {"Alpha Show 0", "Alpha Show 1"}
    finally:
        await restarted.stop()

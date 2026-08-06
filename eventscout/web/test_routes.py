from datetime import datetime, timedelta

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient

from eventscout.database import Database, Event
from eventscout.projection import ProjectionSource, project
from eventscout.web.app import create_app


def observation(source_event_id: str, *, title: str, **overrides) -> Event:
    """One source listing; `seed` attaches it to the source it replaces observations for."""
    return Event(
        title=title,
        venue_name=overrides.pop("venue_name", "The Test Venue"),
        url=overrides.pop("url", f"https://example.com/{source_event_id}"),
        source_event_id=source_event_id,
        **overrides,
    )


def seed(db: Database, events: list[Event], *, key: str = "test", name: str = "Test Source"):
    """Seed the way the scraper does: replace a source's observations, then project."""
    source = db.get_or_create_source(key, name, priority=1)
    for event in events:
        event.source_id = source.id
    now = datetime.now()
    configs = [
        ProjectionSource(key=item.key, priority=item.priority or 1) for item in db.get_all_sources()
    ]
    with db.connection(immediate=True) as conn:
        db.record_source_run(conn, source.id, True, len(events), now)
        db.replace_source_observations(conn, source.id, events, now)
        project(conn, configs, now)
    return source


def client_for(db: Database) -> tuple:
    app = create_app()
    app.state.db = db
    return app, ASGITransport(app=app)


@pytest.mark.asyncio
async def test_html_routes_and_provenance_api_render_against_real_database(tmp_path):
    db = Database(tmp_path / "events.db")
    seed(
        db,
        [
            observation(
                "http-show-1",
                title="HTTP Behavior Show",
                start_time=datetime.now() + timedelta(days=1),
                venue_address="1 Test Street, San Francisco, CA",
                url="https://example.com/http-behavior-show",
                category="Music",
            )
        ],
    )
    event_id = db.get_events()[0].id
    app, transport = client_for(db)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            home = await client.get("/")
            partial = await client.get("/events", params={"date": "upcoming"})
            detail = await client.get(f"/event/{event_id}")
            calendar = await client.get("/calendar")
            health = await client.get("/health")
            stats = await client.get("/api/stats")
            provenance = await client.get(f"/api/events/{event_id}/sources")

    assert home.status_code == 200
    assert "EventScout" in home.text
    assert "HTTP Behavior Show" in home.text
    home_soup = BeautifulSoup(home.text, "html.parser")
    assert home_soup.select_one("h1").get_text(strip=True) == "What’s happening in the city."
    assert home_soup.select_one('form[role="search"]') is not None
    assert home_soup.select_one('input[type="search"]#event-search') is not None
    assert home_soup.select_one('a[aria-current="page"]') is not None
    assert home_soup.select_one("time[datetime]") is not None
    assert partial.status_code == 200
    assert "HTTP Behavior Show" in partial.text
    assert detail.status_code == 200
    assert "Test Source" in detail.text
    assert "https://example.com/http-behavior-show" in detail.text
    assert calendar.status_code == 200
    assert 'role="dialog"' in calendar.text
    assert 'aria-modal="true"' in calendar.text
    assert "initialView: isMobile ? 'mobileDay'" in calendar.text
    assert health.json() == {
        "status": "ok",
        "canonical_events": 1,
        "source_observations": 1,
        "duplicates_collapsed": 0,
    }
    assert stats.status_code == 200
    assert stats.json()["canonical_events"] == 1
    assert provenance.json()[0]["source"] == "Test Source"


@pytest.mark.asyncio
async def test_a_javascript_url_never_reaches_a_rendered_href_or_the_json_payload(tmp_path):
    db = Database(tmp_path / "events.db")
    seed(
        db,
        [
            observation(
                "hostile-1",
                title="Hostile Listing Show",
                start_time=datetime.now() + timedelta(days=1),
                url="javascript:alert(1)",
                image_url="data:image/svg+xml,<svg onload=alert(1)>",
            )
        ],
    )
    event_id = db.get_events()[0].id
    app, transport = client_for(db)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            home = await client.get("/")
            detail = await client.get(f"/event/{event_id}")
            provenance = await client.get(f"/api/events/{event_id}/sources")

    assert home.status_code == 200
    assert detail.status_code == 200
    assert "Hostile Listing Show" in detail.text
    for page in (home, detail):
        assert "javascript:" not in page.text
        assert "data:image" not in page.text
    [listing] = provenance.json()
    assert listing["url"] == ""


@pytest.mark.asyncio
async def test_event_results_paginate_in_exact_fifty_event_pages(tmp_path):
    db = Database(tmp_path / "events.db")
    start = datetime.now() + timedelta(days=1)
    seed(
        db,
        [
            observation(
                f"paged-{index}",
                title=f"Paged Event {index:02d}",
                start_time=start + timedelta(hours=index * 2),
                venue_name="Pagination Hall",
                category="Music",
            )
            for index in range(51)
        ],
        key="pagination",
        name="Pagination Source",
    )
    app, transport = client_for(db)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            first_page = await client.get("/")
            second_page = await client.get("/events", params={"page": 2, "date": "upcoming"})

    first_soup = BeautifulSoup(first_page.text, "html.parser")
    second_soup = BeautifulSoup(second_page.text, "html.parser")
    assert len(first_soup.select("article")) == 50
    assert first_soup.select_one('nav[aria-label="Event result pages"]') is not None
    assert first_soup.find(string=lambda value: value and "Next 50" in value)
    assert len(second_soup.select("article")) == 1
    assert "Paged Event 50" in second_page.text
    assert second_soup.find(string=lambda value: value and "Previous" in value)
    assert second_soup.find(string=lambda value: value and "Next 50" in value) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "term", ["don't", "rock-n-roll", "(rock", '"quoted"', '"', "*", "a\x00b", "\x00"]
)
async def test_search_terms_that_are_fts_syntax_do_not_crash_the_listing(tmp_path, term):
    db = Database(tmp_path / "events.db")
    seed(
        db,
        [
            observation(
                "rock-show",
                title="Don't Stop the Rock-n-Roll",
                start_time=datetime.now() + timedelta(days=1),
            )
        ],
    )
    app, transport = client_for(db)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            page = await client.get("/", params={"search": term})
            partial = await client.get("/events", params={"search": term})

    assert page.status_code == 200
    assert partial.status_code == 200


@pytest.mark.asyncio
async def test_cancelled_event_stays_visible_until_its_date_passes(tmp_path):
    db = Database(tmp_path / "events.db")
    seed(
        db,
        [
            observation(
                "cancelled-upcoming",
                title="Cancelled Warehouse Party",
                start_time=datetime.now() + timedelta(days=1),
                status="cancelled",
            ),
            observation(
                "cancelled-past",
                title="Cancelled Last Week Gig",
                start_time=datetime.now() - timedelta(days=3),
                venue_name="Old Hall",
                status="cancelled",
            ),
        ],
    )
    app, transport = client_for(db)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            home = await client.get("/")
            partial = await client.get("/events", params={"date": "upcoming"})
            feed = await client.get("/api/events")

    home_soup = BeautifulSoup(home.text, "html.parser")
    badges = [badge.get_text(strip=True) for badge in home_soup.select("article .badge-cancelled")]
    assert badges == ["Cancelled"]
    assert "Cancelled Warehouse Party" in home.text
    assert "Cancelled Warehouse Party" in partial.text
    partial_soup = BeautifulSoup(partial.text, "html.parser")
    assert partial_soup.select_one(".badge-cancelled").get_text(strip=True) == "Cancelled"

    titles = {item["title"]: item["extendedProps"]["status"] for item in feed.json()}
    assert titles == {"Cancelled Warehouse Party": "cancelled"}
    assert "Cancelled Last Week Gig" not in home.text


@pytest.mark.asyncio
async def test_index_header_count_matches_the_listed_events(tmp_path):
    db = Database(tmp_path / "events.db")
    start = datetime.now() + timedelta(days=1)
    seed(
        db,
        [
            observation("live-1", title="Scheduled One", start_time=start),
            observation(
                "live-2",
                title="Scheduled Two",
                start_time=start + timedelta(hours=3),
                venue_name="Second Venue",
            ),
            observation(
                "off-1",
                title="Called Off Show",
                start_time=start + timedelta(hours=6),
                venue_name="Third Venue",
                status="cancelled",
            ),
            # Projected and stored, but behind the default "upcoming" filter: the header
            # count has to drop it exactly as the listing does.
            observation(
                "past-1",
                title="Last Week Gig",
                start_time=datetime.now() - timedelta(days=3),
                venue_name="Old Hall",
            ),
        ],
    )
    app, transport = client_for(db)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            home = await client.get("/")

    assert db.get_event_count() == 4
    soup = BeautifulSoup(home.text, "html.parser")
    listed = soup.select("article")
    assert len(listed) == 3
    assert "Last Week Gig" not in home.text
    assert soup.select_one("strong.display-face").get_text(strip=True) == str(len(listed))


@pytest.mark.asyncio
async def test_all_day_event_renders_all_day_and_flags_the_calendar_feed(tmp_path):
    db = Database(tmp_path / "events.db")
    tomorrow = (datetime.now() + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    seed(
        db,
        [
            observation(
                "all-day-fair",
                title="Neighborhood Street Fair",
                start_time=tomorrow,
                is_all_day=True,
            )
        ],
    )
    event_id = db.get_events()[0].id
    app, transport = client_for(db)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            home = await client.get("/")
            detail = await client.get(f"/event/{event_id}")
            feed = await client.get("/api/events")

    assert (
        BeautifulSoup(home.text, "html.parser").select_one("article time").get_text(strip=True)
        == "All day"
    )
    assert "All day" in detail.text
    assert feed.json()[0]["allDay"] is True


@pytest.mark.asyncio
async def test_an_all_day_event_stays_listed_after_its_midnight_start(tmp_path):
    db = Database(tmp_path / "events.db")
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    seed(
        db,
        [
            observation(
                "all-day-today",
                title="Street Fair Today",
                start_time=today,
                is_all_day=True,
            ),
            # Control: same instant, but a timed event, so the day is genuinely over for it.
            observation(
                "timed-at-midnight",
                title="Midnight Timed Set",
                start_time=today,
                venue_name="Morning Hall",
            ),
        ],
    )
    app, transport = client_for(db)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # The default "upcoming" filter starts at the current time of day, which is
            # past midnight for every run but one.
            home = await client.get("/")

    assert "Street Fair Today" in home.text
    assert "Midnight Timed Set" not in home.text
    soup = BeautifulSoup(home.text, "html.parser")
    listed = soup.select("article")
    assert soup.select_one("strong.display-face").get_text(strip=True) == str(len(listed))


@pytest.mark.asyncio
async def test_unknown_event_id_returns_a_friendly_not_found_page(tmp_path):
    db = Database(tmp_path / "events.db")
    app, transport = client_for(db)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            missing = await client.get("/event/99999")

    assert missing.status_code == 404
    soup = BeautifulSoup(missing.text, "html.parser")
    assert "updated or removed" in soup.get_text()
    assert soup.select_one('a[href="/"]') is not None

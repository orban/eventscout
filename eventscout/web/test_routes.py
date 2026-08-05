from datetime import datetime, timedelta

import pytest
from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient

from eventscout.database import Database, Event
from eventscout.web.app import create_app


@pytest.mark.asyncio
async def test_html_routes_and_provenance_api_render_against_real_database(tmp_path):
    db = Database(tmp_path / "events.db")
    source = db.get_or_create_source("Test Source")
    event = db.upsert_event(
        Event(
            title="HTTP Behavior Show",
            start_time=datetime.now() + timedelta(days=1),
            venue_name="The Test Venue",
            venue_address="1 Test Street, San Francisco, CA",
            url="https://example.com/http-behavior-show",
            category="Music",
            source_id=source.id,
            source_event_id="http-show-1",
        )
    )
    app = create_app()
    app.state.db = db
    transport = ASGITransport(app=app)

    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            home = await client.get("/")
            partial = await client.get("/events", params={"date": "upcoming"})
            detail = await client.get(f"/event/{event.id}")
            calendar = await client.get("/calendar")
            health = await client.get("/health")
            stats = await client.get("/api/stats")
            provenance = await client.get(f"/api/events/{event.id}/sources")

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
async def test_event_results_paginate_in_exact_fifty_event_pages(tmp_path):
    db = Database(tmp_path / "events.db")
    source = db.get_or_create_source("Pagination Source")
    start = datetime.now() + timedelta(days=1)
    for index in range(51):
        db.upsert_event(
            Event(
                title=f"Paged Event {index:02d}",
                start_time=start + timedelta(hours=index * 2),
                venue_name="Pagination Hall",
                url=f"https://example.com/paged-{index}",
                category="Music",
                source_id=source.id,
                source_event_id=f"paged-{index}",
            )
        )

    app = create_app()
    app.state.db = db
    transport = ASGITransport(app=app)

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

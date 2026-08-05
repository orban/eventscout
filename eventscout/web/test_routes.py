from datetime import datetime, timedelta

import pytest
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
    assert partial.status_code == 200
    assert "HTTP Behavior Show" in partial.text
    assert detail.status_code == 200
    assert "Test Source" in detail.text
    assert "https://example.com/http-behavior-show" in detail.text
    assert calendar.status_code == 200
    assert health.json() == {
        "status": "ok",
        "canonical_events": 1,
        "source_observations": 1,
        "duplicates_collapsed": 0,
    }
    assert stats.status_code == 200
    assert stats.json()["canonical_events"] == 1
    assert provenance.json()[0]["source"] == "Test Source"

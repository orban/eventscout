import json
from datetime import timedelta

from eventscout.conftest import NOW, make_event, observe, project_all
from eventscout.database import Database
from eventscout.export import export_static, slugify


def seeded_db(tmp_path, monkeypatch) -> Database:
    db_path = tmp_path / "events.db"
    monkeypatch.setattr("eventscout.export.Database", lambda: Database(db_path))
    db = Database(db_path)
    source = db.get_or_create_source("test", "Test Source", priority=1)
    events = [
        make_event(
            source,
            "gig",
            title="Export Gig",
            start_time=NOW + timedelta(days=1),
            category="Music",
        ),
        make_event(
            source,
            "market",
            title="Night Market",
            start_time=NOW + timedelta(days=2),
            venue_name="Mission Bazaar",
            category="Community",
        ),
    ]
    observe(db, source, events, record_stats=True)
    project_all(db, source)
    return db


def test_export_writes_pages_with_rewritten_links_and_no_htmx(tmp_path, monkeypatch):
    db = seeded_db(tmp_path, monkeypatch)
    output = tmp_path / "site"

    summary = export_static(output, base_path="/sfevents", now=NOW)

    index = (output / "index.html").read_text()
    assert 'href="/sfevents/calendar/"' in index
    assert "hx-get" not in index
    assert "htmx.org" not in index
    assert "__ES_STATIC__" in index
    assert "Snapshot updated" in index

    [event] = [e for e in db.get_events() if e.title == "Export Gig"]
    detail = (output / "event" / str(event.id) / "index.html").read_text()
    assert "Export Gig" in detail

    assert (output / "today" / "index.html").exists()
    assert (output / "category" / "music" / "index.html").exists()
    assert (output / "calendar" / "index.html").exists()
    assert summary["list_pages"] >= 6
    assert summary["detail_pages"] == 2


def test_export_calendar_reads_static_json(tmp_path, monkeypatch):
    seeded_db(tmp_path, monkeypatch)
    output = tmp_path / "site"

    export_static(output, base_path="/sfevents", now=NOW)

    calendar = (output / "calendar" / "index.html").read_text()
    assert "fetch(`/sfevents/api/events.json`)" in calendar
    assert "fetch('/sfevents/api/stats.json')" in calendar
    assert "/api/events?" not in calendar

    feed = json.loads((output / "api" / "events.json").read_text())
    assert all(item["url"].startswith("/sfevents/event/") for item in feed)
    index = json.loads((output / "api" / "search-index.json").read_text())
    assert {entry["title"] for entry in index} == {"Export Gig", "Night Market"}
    assert all(entry["href"].startswith("/sfevents/event/") for entry in index)


def test_export_at_site_root_keeps_absolute_links(tmp_path, monkeypatch):
    seeded_db(tmp_path, monkeypatch)
    output = tmp_path / "site"

    export_static(output, base_path="/", now=NOW)

    index = (output / "index.html").read_text()
    assert 'href="/calendar/"' in index
    assert 'href="//' not in index


def test_slugify_flattens_category_names():
    assert slugify("Food & Drink") == "food-drink"
    assert slugify("Sports & Fitness") == "sports-fitness"

"""FastAPI routes for EventScout web interface."""

from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from eventscout.database import Database, EventFilters

router = APIRouter()


def get_db(request: Request) -> Database:
    """Dependency to get database instance."""
    return request.app.state.db


def get_templates(request: Request):
    """Dependency to get templates."""
    return request.app.state.templates


@router.get("/", response_class=HTMLResponse)
async def index(
    request: Request,
    db: Annotated[Database, Depends(get_db)],
):
    """Main page - event list view."""
    templates = get_templates(request)

    # Get filter parameters
    search = request.query_params.get("search", "")
    category = request.query_params.get("category", "")
    date_filter = request.query_params.get("date", "upcoming")

    # Build filters
    filters = EventFilters(limit=50)

    if search:
        filters.search = search

    if category:
        filters.category = category

    # Date filtering
    now = datetime.now()
    if date_filter == "today":
        filters.start_date = now.replace(hour=0, minute=0, second=0)
        filters.end_date = now.replace(hour=23, minute=59, second=59)
    elif date_filter == "tomorrow":
        tomorrow = now + timedelta(days=1)
        filters.start_date = tomorrow.replace(hour=0, minute=0, second=0)
        filters.end_date = tomorrow.replace(hour=23, minute=59, second=59)
    elif date_filter == "week":
        filters.start_date = now
        filters.end_date = now + timedelta(days=7)
    elif date_filter == "upcoming":
        filters.start_date = now

    events = db.get_events(filters)
    categories = db.get_categories()
    total_count = db.get_event_count(include_inactive=False)

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "request": request,
            "events": events,
            "categories": categories,
            "total_count": total_count,
            "current_search": search,
            "current_category": category,
            "current_date": date_filter,
        },
    )


@router.get("/events", response_class=HTMLResponse)
async def events_partial(
    request: Request,
    db: Annotated[Database, Depends(get_db)],
    search: str = "",
    category: str = "",
    date: str = "upcoming",
    page: int = 1,
):
    """HTMX partial - event list only (for dynamic filtering)."""
    templates = get_templates(request)

    filters = EventFilters(
        limit=50,
        offset=(page - 1) * 50,
    )

    if search:
        filters.search = search

    if category:
        filters.category = category

    # Date filtering
    now = datetime.now()
    if date == "today":
        filters.start_date = now.replace(hour=0, minute=0, second=0)
        filters.end_date = now.replace(hour=23, minute=59, second=59)
    elif date == "tomorrow":
        tomorrow = now + timedelta(days=1)
        filters.start_date = tomorrow.replace(hour=0, minute=0, second=0)
        filters.end_date = tomorrow.replace(hour=23, minute=59, second=59)
    elif date == "week":
        filters.start_date = now
        filters.end_date = now + timedelta(days=7)
    elif date == "upcoming":
        filters.start_date = now

    events = db.get_events(filters)

    return templates.TemplateResponse(
        request=request,
        name="partials/event_list.html",
        context={
            "request": request,
            "events": events,
        },
    )


@router.get("/event/{event_id}", response_class=HTMLResponse)
async def event_detail(
    request: Request,
    event_id: int,
    db: Annotated[Database, Depends(get_db)],
):
    """Event detail page."""
    templates = get_templates(request)

    event = db.get_event_by_id(event_id)
    if not event:
        return HTMLResponse("Event not found", status_code=404)
    event_sources = db.get_event_sources(event_id)

    return templates.TemplateResponse(
        request=request,
        name="event_detail.html",
        context={
            "request": request,
            "event": event,
            "event_sources": event_sources,
        },
    )


@router.get("/calendar", response_class=HTMLResponse)
async def calendar_view(
    request: Request,
):
    """Calendar view page."""
    templates = get_templates(request)

    return templates.TemplateResponse(
        request=request,
        name="calendar.html",
        context={
            "request": request,
        },
    )


@router.get("/health")
async def health(db: Annotated[Database, Depends(get_db)]):
    """Report application and database readiness."""
    return {"status": "ok", **db.get_deduplication_stats()}


@router.get("/api/events")
async def api_events(
    db: Annotated[Database, Depends(get_db)],
    start: str | None = None,
    end: str | None = None,
    category: str | None = None,
):
    """API endpoint for calendar events (FullCalendar format)."""
    # Parse dates
    start_date = datetime.fromisoformat(start) if start else datetime.now()
    end_date = datetime.fromisoformat(end) if end else start_date + timedelta(days=30)

    events = db.get_events_for_calendar(start_date, end_date)

    # Filter by category if specified
    if category:
        events = [e for e in events if e.get("extendedProps", {}).get("category") == category]

    return events


@router.get("/api/events/{event_id}/sources")
async def api_event_sources(
    event_id: int,
    db: Annotated[Database, Depends(get_db)],
):
    """Return every source observation backing one canonical event."""
    return [
        {
            "source": item.source_name,
            "url": item.url,
            "title": item.title,
            "start_time": item.start_time.isoformat(),
            "venue": item.venue_name,
            "status": item.status,
            "last_seen": item.last_seen.isoformat() if item.last_seen else None,
            "is_stale": item.is_stale,
        }
        for item in db.get_event_sources(event_id)
    ]


@router.get("/api/sources")
async def api_sources(
    db: Annotated[Database, Depends(get_db)],
):
    """API endpoint for source status."""
    sources = db.get_all_sources()
    return [
        {
            "id": s.id,
            "name": s.name,
            "last_scraped": s.last_scraped.isoformat() if s.last_scraped else None,
            "last_success": s.last_success,
            "events_found": s.events_found,
        }
        for s in sources
    ]


@router.get("/api/stats")
async def api_stats(
    db: Annotated[Database, Depends(get_db)],
):
    """API endpoint for statistics."""
    return {
        **db.get_deduplication_stats(),
        "categories": db.get_categories(),
        "sources": len(db.get_all_sources()),
    }

# EventScout

A personal event discovery tool that continuously scrapes Bay Area event sources and presents them in a searchable web interface with list and calendar views.

## Features

- **Multiple Event Sources**: Scrapes SF Funcheap, Do Bay, 19hz, and more
- **Full-Text Search**: SQLite FTS5-powered search across event titles, descriptions, and venues
- **List & Calendar Views**: Browse events in a filterable list or visual calendar
- **Background Scraping**: APScheduler-based continuous scraping with configurable intervals
- **Playwright Support**: Handles JavaScript-heavy sites with headless browser automation

## Quick Start

```bash
# Install dependencies
pip install -e .

# Install Playwright browsers (for JS-heavy sites)
playwright install chromium

# Run the application
python -m eventscout.main

# Or run specific commands
python -m eventscout.main --web-only      # Web server only
python -m eventscout.main --scrape-now    # Scrape all sources once
python -m eventscout.main --debug         # Debug mode with auto-reload
```

Then open http://localhost:8000 in your browser.

## Project Structure

```
eventscout/
├── eventscout/
│   ├── __init__.py
│   ├── main.py              # Entry point
│   ├── config.py            # Settings
│   ├── database.py          # SQLite models + FTS5
│   ├── scraper/
│   │   ├── __init__.py
│   │   ├── engine.py        # Scheduler + runner
│   │   ├── browser.py       # Playwright wrapper
│   │   └── parsers/
│   │       ├── base.py      # Base parser class
│   │       ├── funcheap.py  # SF Funcheap
│   │       ├── dobay.py     # Do Bay
│   │       └── nineteenhz.py # 19hz
│   └── web/
│       ├── __init__.py
│       ├── app.py           # FastAPI app
│       ├── routes.py        # API endpoints
│       └── templates/       # Jinja2 templates
├── sources.yaml             # Source configurations
├── pyproject.toml
└── README.md
```

## Configuration

Settings can be configured via environment variables (prefixed with `EVENTSCOUT_`) or a `.env` file:

```env
EVENTSCOUT_HOST=0.0.0.0
EVENTSCOUT_PORT=8000
EVENTSCOUT_DEBUG=true
EVENTSCOUT_BROWSER_HEADLESS=true
EVENTSCOUT_SCRAPE_INTERVAL_MINUTES=60
```

## Event Sources

Configure sources in `sources.yaml`. Each source needs:

```yaml
sources:
  funcheap:
    name: "SF Funcheap"
    url: "https://sf.funcheap.com/today/"
    parser: "funcheap"
    schedule: "0 */3 * * *"  # Cron expression
    requires_js: false
    enabled: true
```

## Adding New Sources

1. Create a new parser in `eventscout/scraper/parsers/`:

```python
from eventscout.scraper.parsers.base import BaseParser
from eventscout.database import Event

class MyParser(BaseParser):
    source_name = "mysource"

    async def parse_events(self, html=None, page=None):
        # Parse HTML and return list of Event objects
        events = []
        soup = self.make_soup(html)
        # ... parsing logic ...
        return events
```

2. Add the source to `sources.yaml`
3. Export in `parsers/__init__.py`

## API Endpoints

- `GET /` - Event list view (HTML)
- `GET /calendar` - Calendar view (HTML)
- `GET /event/{id}` - Event detail (HTML)
- `GET /events` - Event list partial (HTMX)
- `GET /api/events` - Events JSON (for FullCalendar)
- `GET /api/sources` - Source status JSON
- `GET /api/stats` - Statistics JSON

## Tech Stack

- **Python 3.11+**
- **FastAPI** - Web framework
- **Playwright** - Browser automation
- **APScheduler** - Job scheduling
- **SQLite + FTS5** - Database with full-text search
- **HTMX** - Dynamic UI without heavy JavaScript
- **Tailwind CSS** - Styling (via CDN)
- **FullCalendar** - Calendar component

## Development

```bash
# Install with dev dependencies
pip install -e ".[dev]"

# Run with auto-reload
python -m eventscout.main --debug

# Test a specific scraper
python -m eventscout.scraper.engine --source funcheap --once

# Check database
sqlite3 data/eventscout.db "SELECT COUNT(*) FROM events"
```

## License

MIT

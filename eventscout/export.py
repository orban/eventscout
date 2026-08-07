"""Static-site exporter: render every page through the ASGI app into a directory.

The exported tree serves the same UI from a static host (e.g. GitHub Pages) under an
optional base path. Query-parameter routes become directory paths, HTMX-driven search
and filtering become a small inline script over a JSON index, and the calendar reads
pre-rendered JSON instead of the live API.
"""

import asyncio
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
from httpx import ASGITransport, AsyncClient

from eventscout.database import Database, EventFilters
from eventscout.web.app import create_app

logger = logging.getLogger(__name__)

DATE_FILTERS = ("today", "tomorrow", "week")
MAX_LIST_PAGES = 200
SEARCH_RESULT_CAP = 100


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-") or "other"


def _list_path(page: int, date: str, category: str) -> str:
    """Map a list view's query parameters onto its static directory path."""
    if category:
        root = f"/category/{slugify(category)}/"
    elif date and date != "upcoming":
        root = f"/{date}/"
    else:
        root = "/"
    if page > 1:
        root = f"{root}page/{page}/"
    return root


class _Rewriter:
    def __init__(self, base_path: str):
        # "" means site root; otherwise "/sfevents" (no trailing slash).
        self.base = base_path.rstrip("/")

    def map_href(self, href: str) -> str:
        if not href.startswith("/") or href.startswith("//"):
            return href
        parts = urlsplit(href)
        path = parts.path
        query = parse_qs(parts.query)
        if path in ("/", "/events"):
            page = int(query.get("page", ["1"])[0] or 1)
            date = query.get("date", ["upcoming"])[0]
            category = query.get("category", [""])[0]
            mapped = _list_path(page, date, category)
        elif path == "/calendar":
            mapped = "/calendar/"
        elif match := re.fullmatch(r"/event/(\d+)", path):
            mapped = f"/event/{match.group(1)}/"
        else:
            mapped = path
        fragment = f"#{parts.fragment}" if parts.fragment else ""
        return f"{self.base}{mapped}{fragment}" or "/"

    def rewrite_page(self, html: str, *, config: dict) -> str:
        soup = BeautifulSoup(html, "html.parser")
        for script in soup.find_all("script", src=True):
            if "htmx" in script["src"]:
                script.decompose()
        for tag in soup.find_all(True):
            for attr in [a for a in tag.attrs if a.startswith("hx-")]:
                del tag[attr]
        for tag in soup.find_all(href=True):
            tag["href"] = self.map_href(str(tag["href"]))
        for form in soup.find_all("form"):
            form["onsubmit"] = "return false"
        footer = soup.find("footer")
        if footer and footer.div:
            stamp = soup.new_tag("p")
            stamp["class"] = "text-xs"
            # The export's `now` stays naive-local for database queries; the visible
            # stamp takes its own aware UTC reading so the label is truthful.
            stamped = datetime.now(UTC).strftime("%b %d, %Y %H:%M UTC")
            stamp.string = f"Snapshot updated {stamped}"
            footer.div.append(stamp)
        body = soup.find("body")
        if body:
            config_tag = soup.new_tag("script")
            config_tag.string = f"window.__ES_STATIC__ = {json.dumps(config)};"
            body.append(config_tag)
            runtime = soup.new_tag("script")
            runtime.string = STATIC_RUNTIME_JS
            body.append(runtime)
        return str(soup)


# Client-side stand-in for the HTMX search/filter controls. Data flows through
# textContent/DOM construction only, so index values never become markup.
STATIC_RUNTIME_JS = """
(function () {
  var cfg = window.__ES_STATIC__ || {};
  var dateSelect = document.getElementById('date-filter');
  if (dateSelect) dateSelect.addEventListener('change', function () {
    window.location.href = (cfg.datePaths || {})[this.value] || cfg.root;
  });
  var catSelect = document.getElementById('category-filter');
  if (catSelect) catSelect.addEventListener('change', function () {
    window.location.href = (cfg.categoryPaths || {})[this.value] || cfg.root;
  });
  var input = document.getElementById('event-search');
  var list = document.getElementById('event-list');
  if (!input || !list) return;
  var original = list.innerHTML;
  var index = null;
  var pending = null;
  function card(entry) {
    var article = document.createElement('article');
    article.className = 'event-card overflow-hidden rounded-2xl';
    var pad = document.createElement('div');
    pad.className = 'p-5';
    var when = document.createElement('time');
    when.className = 'block text-xs font-black uppercase tracking-[0.12em] text-[#f05a2a]';
    when.textContent = entry.when;
    var heading = document.createElement('h4');
    heading.className = 'mt-1 text-lg font-black leading-snug text-[#121722]';
    var link = document.createElement('a');
    link.href = entry.href;
    link.className = 'hover:text-[#2f55e7] hover:underline hover:underline-offset-4';
    link.textContent = entry.title;
    heading.appendChild(link);
    var meta = document.createElement('p');
    meta.className = 'mt-1 text-sm text-[#5d6573]';
    meta.textContent = [entry.venue, entry.category, entry.price]
      .filter(Boolean).join(' \\u00b7 ');
    pad.appendChild(when); pad.appendChild(heading); pad.appendChild(meta);
    if (entry.status && entry.status !== 'scheduled') {
      var badge = document.createElement('span');
      badge.className = 'badge badge-' + entry.status;
      badge.textContent = entry.status;
      var badgeRow = document.createElement('p');
      badgeRow.className = 'mt-2';
      badgeRow.appendChild(badge);
      pad.appendChild(badgeRow);
    }
    article.appendChild(pad);
    return article;
  }
  function render(query) {
    var tokens = query.toLowerCase().split(/\\s+/).filter(Boolean);
    if (!tokens.length) { list.innerHTML = original; return; }
    var matches = index.filter(function (entry) {
      var haystack = [entry.title, entry.venue, entry.category]
        .filter(Boolean).join(' ').toLowerCase();
      return tokens.every(function (token) { return haystack.indexOf(token) !== -1; });
    });
    list.textContent = '';
    var count = document.createElement('p');
    count.className = 'mb-5 text-sm font-semibold text-[#5d6573]';
    var shown = Math.min(matches.length, cfg.searchCap);
    count.textContent = matches.length
      ? 'Showing ' + shown + ' of ' + matches.length + ' matching events'
      : 'No matching events \\u2014 try a broader search.';
    list.appendChild(count);
    var stack = document.createElement('div');
    stack.className = 'space-y-4';
    matches.slice(0, cfg.searchCap).forEach(function (entry) { stack.appendChild(card(entry)); });
    list.appendChild(stack);
  }
  input.addEventListener('input', function () {
    var query = this.value;
    clearTimeout(pending);
    pending = setTimeout(function () {
      if (index) { render(query); return; }
      fetch(cfg.searchIndex).then(function (resp) { return resp.json(); }).then(function (data) {
        index = data;
        render(query);
      });
    }, 250);
  });
})();
"""


def _write(output: Path, relative: str, content: str | bytes) -> None:
    target = output / relative.lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        target.write_text(content, encoding="utf-8")
    else:
        target.write_bytes(content)


async def _crawl_list(client: AsyncClient, date: str, category: str) -> list[tuple[int, str]]:
    """Fetch every page of one list view; returns (page number, raw html) pairs."""
    pages = []
    for page in range(1, MAX_LIST_PAGES + 1):
        params = {"page": page, "date": date, "category": category}
        response = await client.get("/", params=params)
        response.raise_for_status()
        pages.append((page, response.text))
        if f"page={page + 1}" not in response.text:
            break
    return pages


async def _export(output: Path, base_path: str, now: datetime) -> dict:
    db = Database()
    app = create_app()
    app.state.db = db
    rewriter = _Rewriter(base_path)
    base = rewriter.base
    written: dict = {"list_pages": 0, "detail_pages": 0}

    categories = db.get_categories()
    date_paths = {"upcoming": f"{base}/" or "/"}
    for date in DATE_FILTERS:
        date_paths[date] = f"{base}{_list_path(1, date, '')}"
    category_paths = {"": f"{base}/" or "/"}
    for category in categories:
        category_paths[category] = f"{base}{_list_path(1, 'upcoming', category)}"

    def page_config(root_for_reset: str) -> dict:
        return {
            "root": root_for_reset,
            "datePaths": date_paths,
            "categoryPaths": category_paths,
            "searchIndex": f"{base}/api/search-index.json",
            "searchCap": SEARCH_RESULT_CAP,
        }

    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://export") as client:
            views = [("upcoming", "")] + [(date, "") for date in DATE_FILTERS]
            views += [("upcoming", category) for category in categories]
            for date, category in views:
                for page, html in await _crawl_list(client, date, category):
                    relative = _list_path(page, date, category) + "index.html"
                    rendered = rewriter.rewrite_page(
                        html, config=page_config(f"{base}/" or "/")
                    )
                    _write(output, relative, rendered)
                    written["list_pages"] += 1

            events = db.get_events(EventFilters(limit=1_000_000))
            for event in events:
                response = await client.get(f"/event/{event.id}")
                if response.status_code != 200:
                    continue
                rendered = rewriter.rewrite_page(
                    response.text, config=page_config(f"{base}/" or "/")
                )
                _write(output, f"/event/{event.id}/index.html", rendered)
                written["detail_pages"] += 1

            calendar = await client.get("/calendar")
            calendar_html = calendar.text.replace(
                "fetch(`/api/events?${params}`)", f"fetch(`{base}/api/events.json`)"
            ).replace("fetch('/api/stats')", f"fetch('{base}/api/stats.json')")
            rendered = rewriter.rewrite_page(
                calendar_html, config=page_config(f"{base}/" or "/")
            )
            _write(output, "/calendar/index.html", rendered)

            window_start = (now - timedelta(days=60)).date().isoformat()
            window_end = (now + timedelta(days=400)).date().isoformat()
            feed = await client.get(
                "/api/events", params={"start": window_start, "end": window_end}
            )
            calendar_events = feed.json()
            for item in calendar_events:
                item["url"] = rewriter.map_href(item["url"])
            _write(output, "/api/events.json", json.dumps(calendar_events))

            stats = await client.get("/api/stats")
            _write(output, "/api/stats.json", stats.text)

    start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    searchable = db.get_events(EventFilters(start_date=start_of_today, limit=1_000_000))
    search_index = [
        {
            "title": event.title,
            "venue": event.venue_name,
            "category": event.category,
            "price": event.price,
            "status": event.status,
            "when": event.start_time.strftime("%a · %b %d") if event.start_time else "TBA",
            "href": f"{base}/event/{event.id}/",
        }
        for event in searchable
    ]
    _write(output, "/api/search-index.json", json.dumps(search_index))

    written["calendar_events"] = len(calendar_events)
    written["search_index_entries"] = len(search_index)
    written["generated_at"] = now.isoformat()
    written["base_path"] = base or "/"
    return written


def export_static(output_dir: Path, base_path: str = "/", now: datetime | None = None) -> dict:
    """Render the whole site into `output_dir`, links rooted at `base_path`."""
    output_dir.mkdir(parents=True, exist_ok=True)
    return asyncio.run(_export(output_dir, base_path, now or datetime.now()))

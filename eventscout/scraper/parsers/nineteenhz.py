"""Parser for the 19Hz Bay Area electronic-music table."""

import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urljoin

from eventscout.database import Event
from eventscout.scraper.metadata import fetch_metadata_batch
from eventscout.scraper.parsers.base import BaseParser

if TYPE_CHECKING:
    from playwright.async_api import Page


class NineteenhzParser(BaseParser):
    source_name = "19hz"

    async def parse_events(
        self,
        html: str | None = None,
        page: "Page | None" = None,
        *,
        source_url: str | None = None,
        reference_time: datetime | None = None,
    ) -> list[Event]:
        if not html:
            return []
        soup = self.make_soup(html)
        table = soup.find("table")
        if not table:
            return []

        city = self.config.extra.get("city", "San Francisco")
        reference_time = reference_time or datetime.now()
        events = []
        for row in table.select("tr"):
            cells = row.find_all("td")
            if len(cells) < 4:
                continue
            event = self._parse_row(cells, city, reference_time)
            if event:
                events.append(event)

        if events and self.config.extra.get("enrich_metadata", False):
            await self._enrich_with_metadata(events)
        self.logger.info("Parsed %d %s events from 19Hz", len(events), city)
        return events

    def _parse_row(self, cells, city: str, reference_time: datetime) -> Event | None:
        row_text = self.clean_text(" ".join(cell.get_text(" ", strip=True) for cell in cells))
        title_cell_text = self.clean_text(cells[1].get_text(" ", strip=True))
        city_pattern = rf"\({re.escape(city)}\)\s*$"
        if not re.search(city_pattern, title_cell_text, re.IGNORECASE):
            return None

        start_time = self._parse_date(cells[0].get_text(" ", strip=True), reference_time)
        if not start_time:
            return None

        link = cells[1].find("a", href=True)
        if link:
            title = self.clean_text(link.get_text(" ", strip=True))
            url = urljoin(self.config.url, link.get("href", ""))
        else:
            title = self.clean_text(title_cell_text.split("@")[0])
            url = ""
        if not title:
            return None

        venue_match = re.search(r"@\s*(.*?)\s*\([^()]+\)\s*$", title_cell_text)
        venue_name = self.clean_text(venue_match.group(1)) if venue_match else None
        source_event_id = self.generate_event_id(
            url or title, start_time.isoformat(), venue_name or ""
        )
        if not url:
            url = f"{self.config.url}#event-{source_event_id}"

        tags = self.clean_text(cells[2].get_text(" ", strip=True))
        organizer = self.clean_text(cells[4].get_text(" ", strip=True)) if len(cells) > 4 else ""
        description_parts = []
        if tags:
            description_parts.append(f"Genre: {tags}")
        if organizer:
            description_parts.append(f"Organizer: {organizer}")

        return Event(
            title=title,
            description="\n".join(description_parts) or None,
            start_time=start_time,
            venue_name=venue_name,
            url=url,
            price=self._parse_price(cells[3].get_text(" ", strip=True)),
            category="Music",
            status=self.event_status(f"{title} {row_text}"),
            source_event_id=source_event_id,
        )

    def _parse_date(self, value: str, reference_time: datetime) -> datetime | None:
        match = re.search(
            r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[:\s]+([A-Za-z]+)\s+(\d{1,2})",
            value,
            re.IGNORECASE,
        )
        if not match:
            return None
        month_lookup = {
            "jan": 1,
            "feb": 2,
            "mar": 3,
            "apr": 4,
            "may": 5,
            "jun": 6,
            "jul": 7,
            "aug": 8,
            "sep": 9,
            "oct": 10,
            "nov": 11,
            "dec": 12,
        }
        month = month_lookup.get(match.group(1).casefold()[:3])
        if not month:
            return None
        try:
            event_date = datetime(reference_time.year, month, int(match.group(2))).date()
        except ValueError:
            return None
        if event_date < (reference_time - timedelta(days=30)).date():
            event_date = event_date.replace(year=reference_time.year + 1)
        start, _ = self.parse_time_range(event_date, value)
        return start

    def _parse_price(self, value: str) -> str | None:
        if "free" in value.casefold():
            return "Free"
        return self.extract_price_from_text(value)

    async def _enrich_with_metadata(self, events: list[Event]) -> None:
        urls = [event.url for event in events if event.url.startswith("http")]
        metadata = await fetch_metadata_batch(urls, max_concurrent=5, timeout=8.0)
        for event in events:
            item = metadata.get(event.url)
            if not item:
                continue
            if item.description and len(item.description) > len(event.description or ""):
                event.description = item.description
            if item.image_url:
                event.image_url = item.image_url

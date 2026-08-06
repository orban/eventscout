"""Parser for the San Francisco-only Funcheap calendar table."""

import re
from datetime import datetime, time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from eventscout.database import Event
from eventscout.scraper.parsers.base import BaseParser

if TYPE_CHECKING:
    from playwright.async_api import Page


class FuncheapParser(BaseParser):
    source_name = "funcheap"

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
        events: list[Event] = []
        current_date = None
        for row in soup.select("tr"):
            heading = row.find(["h2", "h3"])
            if heading:
                parsed = self.parse_datetime(heading.get_text(" ", strip=True))
                if parsed:
                    current_date = parsed.date()
                    continue
            if not current_date:
                continue

            event = self._parse_row(row, current_date)
            if event:
                events.append(event)

        self.logger.info("Parsed %d San Francisco events from Funcheap", len(events))
        return events

    def _parse_row(self, row, event_date) -> Event | None:
        links = []
        for link in row.find_all("a", href=True):
            href = link.get("href", "")
            text = self.clean_text(link.get_text(" ", strip=True))
            path = urlsplit(href).path
            if (
                "sf.funcheap.com" in href
                and text
                and text.casefold() != "more..."
                and path not in {"/", "/events/", "/events/san-francisco/"}
            ):
                links.append((text, href))
        if not links:
            return None

        title, url = max(links, key=lambda item: len(item[0]))
        row_text = self.clean_text(row.get_text(" ", strip=True))
        start_time, end_time = self.parse_time_range(event_date, row_text)
        is_all_day = start_time is None
        if is_all_day:
            start_time = datetime.combine(event_date, time.min)

        venue = None
        venue_element = row.select_one(".venue, .location, [class*='venue'], [class*='location']")
        if venue_element:
            venue = self.clean_text(venue_element.get_text(" ", strip=True))

        price = self._extract_funcheap_price(row_text)
        description_element = row.select_one(".description, .excerpt, .entry-content, p")
        description = None
        if description_element:
            description = self.clean_text(description_element.get_text(" ", strip=True))[:1000]

        category = self._category_from_row(row, title)
        source_event_id = self.generate_event_id(url, start_time.isoformat())
        return Event(
            title=title,
            description=description,
            start_time=start_time,
            end_time=end_time,
            venue_name=venue,
            url=url,
            price=price,
            category=category,
            is_all_day=is_all_day,
            status=self.event_status(f"{title} {row_text}"),
            source_event_id=source_event_id,
        )

    def _extract_funcheap_price(self, text: str) -> str | None:
        if re.search(r"\bFREE\b", text, re.IGNORECASE):
            return "Free"
        if re.search(r"pay what you wish|donation|sliding scale", text, re.IGNORECASE):
            return "Donation"
        match = re.search(r"\$\s*\d+(?:\.\d{1,2})?(?:\s*[-–]\s*\$?\s*\d+(?:\.\d{1,2})?)?", text)
        return self.normalize_price(match.group(0)) if match else None

    def _category_from_row(self, row, title: str) -> str:
        classes = " ".join(row.get("class", []))
        text = f"{classes} {title}".casefold()
        rules = [
            ("comedy", "Comedy"),
            ("live-music", "Music"),
            ("concert", "Music"),
            ("theater", "Theater"),
            ("film", "Film"),
            ("art-museum", "Arts"),
            ("gallery", "Arts"),
            ("eating-drinking", "Food & Drink"),
            ("workshop", "Education"),
            ("lecture", "Education"),
            ("fitness", "Sports & Fitness"),
            ("yoga", "Sports & Fitness"),
        ]
        for needle, category in rules:
            if needle in text:
                return category
        return "Community"

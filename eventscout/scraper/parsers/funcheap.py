"""Parser for SF Funcheap (sf.funcheap.com)."""

import re
from datetime import datetime
from typing import TYPE_CHECKING

from eventscout.database import Event
from eventscout.scraper.parsers.base import BaseParser

if TYPE_CHECKING:
    from playwright.async_api import Page


class FuncheapParser(BaseParser):
    """Parser for SF Funcheap events.

    Funcheap is a static HTML site listing free and cheap events in SF.
    Events are displayed in a list format with date, title, venue, and price.
    """

    source_name = "funcheap"

    async def parse_events(
        self, html: str | None = None, page: "Page | None" = None
    ) -> list[Event]:
        """Parse events from Funcheap HTML.

        Args:
            html: Raw HTML content
            page: Not used (Funcheap is static)

        Returns:
            List of parsed events
        """
        if not html:
            return []

        soup = self.make_soup(html)
        events = []

        # Funcheap uses article elements for event listings
        # Look for common patterns in event listing sites
        event_elements = soup.select("article.post, .event-item, .listing-item")

        # Fallback: look for elements with event-like content
        if not event_elements:
            event_elements = soup.select("[class*='event'], [class*='listing']")

        # Another fallback: look for h2/h3 headings that are links (typical event titles)
        if not event_elements:
            event_elements = soup.find_all(
                lambda tag: tag.name in ["article", "div"]
                and tag.find(["h2", "h3"])
                and tag.find("a")
            )

        self.logger.info(f"Found {len(event_elements)} potential event elements")

        for elem in event_elements:
            try:
                event = self._parse_event_element(elem)
                if event and event.title and event.url:
                    events.append(event)
            except Exception as e:
                self.logger.debug(f"Failed to parse element: {e}")
                continue

        self.logger.info(f"Parsed {len(events)} events from Funcheap")
        return events

    def _parse_event_element(self, elem) -> Event | None:
        """Parse a single event element."""
        event = Event()

        # Find title - usually in h2, h3, or a with class containing 'title'
        title_elem = (
            elem.select_one("h2 a, h3 a, .entry-title a, [class*='title'] a")
            or elem.select_one("h2, h3, .entry-title")
            or elem.find("a")
        )

        if title_elem:
            event.title = title_elem.get_text(strip=True)
            # Get URL from link
            if title_elem.name == "a":
                event.url = title_elem.get("href", "")
            else:
                link = title_elem.find("a")
                if link:
                    event.url = link.get("href", "")

        if not event.title or not event.url:
            return None

        # Generate unique event ID from URL
        event.source_event_id = self.generate_event_id(event.url)

        # Find date/time - look for date-related elements
        date_elem = elem.select_one(
            ".date, .event-date, [class*='date'], time, .when"
        )
        if date_elem:
            date_text = date_elem.get_text(strip=True)
            event.start_time = self._parse_date(date_text)

        # If no date element, try to extract from text
        if not event.start_time:
            full_text = elem.get_text()
            event.start_time = self._extract_date_from_text(full_text)

        # Default to today if no date found (Funcheap shows "today" events)
        if not event.start_time:
            event.start_time = datetime.now().replace(
                hour=19, minute=0, second=0, microsecond=0
            )

        # Find venue
        venue_elem = elem.select_one(
            ".venue, .location, [class*='venue'], [class*='location']"
        )
        if venue_elem:
            event.venue_name = venue_elem.get_text(strip=True)

        # Find description - look for content/excerpt elements
        desc_elem = elem.select_one(
            ".excerpt, .description, .content, .entry-content, p"
        )
        if desc_elem:
            event.description = desc_elem.get_text(strip=True)[:1000]

        # Find price - Funcheap specializes in free/cheap events
        price_elem = elem.select_one(".price, .cost, [class*='price']")
        if price_elem:
            event.price = price_elem.get_text(strip=True)
        else:
            # Look for price in full text
            full_text = elem.get_text()
            event.price = self.extract_price_from_text(full_text)

        # Default to "Free" for Funcheap (their focus)
        if not event.price:
            event.price = "Free"

        # Find category
        cat_elem = elem.select_one(
            ".category, .tag, [class*='category'], [rel='tag']"
        )
        if cat_elem:
            event.category = cat_elem.get_text(strip=True)
        else:
            event.category = self._guess_category(event.title, event.description)

        return event

    def _parse_date(self, date_text: str) -> datetime | None:
        """Parse a date string."""
        if not date_text:
            return None

        date_text = self.clean_text(date_text)

        # Handle relative dates
        lower_text = date_text.lower()
        today = datetime.now().replace(hour=19, minute=0, second=0, microsecond=0)

        if "today" in lower_text:
            return today
        if "tomorrow" in lower_text:
            from datetime import timedelta
            return today + timedelta(days=1)

        # Try standard formats
        return self.parse_datetime(date_text)

    def _extract_date_from_text(self, text: str) -> datetime | None:
        """Try to extract a date from freeform text."""
        if not text:
            return None

        # Look for common date patterns
        patterns = [
            r"(\w+day,?\s+\w+\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?)",
            r"(\w+\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?)",
            r"(\d{1,2}/\d{1,2}(?:/\d{2,4})?)",
        ]

        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                dt = self.parse_datetime(match.group(1))
                if dt:
                    return dt

        return None

    def _guess_category(self, title: str | None, desc: str | None) -> str:
        """Guess event category from title/description."""
        text = f"{title or ''} {desc or ''}".lower()

        if any(w in text for w in ["concert", "music", "band", "dj", "live"]):
            return "Music"
        if any(w in text for w in ["art", "gallery", "museum", "exhibit"]):
            return "Arts"
        if any(w in text for w in ["tech", "startup", "hack", "code", "developer"]):
            return "Tech"
        if any(w in text for w in ["food", "drink", "beer", "wine", "tasting"]):
            return "Food & Drink"
        if any(w in text for w in ["comedy", "standup", "improv"]):
            return "Arts"
        if any(w in text for w in ["film", "movie", "screening"]):
            return "Arts"
        if any(w in text for w in ["festival", "fair", "market"]):
            return "Community"
        if any(w in text for w in ["yoga", "fitness", "run", "hike"]):
            return "Sports & Fitness"

        return "Community"  # Default for Funcheap

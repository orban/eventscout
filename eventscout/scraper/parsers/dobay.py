"""Parser for Do Bay (dobay.co) - curated Bay Area events."""

import re
from datetime import datetime
from typing import TYPE_CHECKING

from eventscout.database import Event
from eventscout.scraper.parsers.base import BaseParser

if TYPE_CHECKING:
    from playwright.async_api import Page


class DobayParser(BaseParser):
    """Parser for Do Bay events.

    Do Bay is a curated events site that requires JavaScript rendering.
    Events are displayed in a card/grid layout.
    """

    source_name = "dobay"

    async def parse_events(
        self, html: str | None = None, page: "Page | None" = None
    ) -> list[Event]:
        """Parse events from Do Bay HTML.

        Args:
            html: Raw HTML content (after JS rendering)
            page: Playwright page (not used directly here)

        Returns:
            List of parsed events
        """
        if not html:
            return []

        soup = self.make_soup(html)
        events = []

        # Do Bay uses event cards - look for common patterns
        event_cards = soup.select(
            ".event-card, .event-item, [class*='event'], article"
        )

        self.logger.info(f"Found {len(event_cards)} potential event elements")

        for card in event_cards:
            try:
                event = self._parse_event_card(card)
                if event and event.title and event.url:
                    events.append(event)
            except Exception as e:
                self.logger.debug(f"Failed to parse card: {e}")
                continue

        self.logger.info(f"Parsed {len(events)} events from Do Bay")
        return events

    def _parse_event_card(self, card) -> Event | None:
        """Parse a single event card."""
        event = Event()

        # Find title - typically in h2, h3, or a with title class
        title_elem = card.select_one(
            "h2 a, h3 a, .title a, .event-title a, [class*='title'] a"
        )
        if not title_elem:
            title_elem = card.select_one("h2, h3, .title, .event-title")

        if title_elem:
            event.title = title_elem.get_text(strip=True)
            if title_elem.name == "a":
                event.url = title_elem.get("href", "")
            else:
                link = title_elem.find("a") or card.find("a")
                if link:
                    event.url = link.get("href", "")

        if not event.title or not event.url:
            return None

        # Ensure full URL
        if event.url and not event.url.startswith("http"):
            event.url = f"https://dobay.co{event.url}"

        # Generate event ID
        event.source_event_id = self.generate_event_id(event.url)

        # Find date - Do Bay often shows dates prominently
        date_elem = card.select_one(
            ".date, .event-date, time, [class*='date'], [datetime]"
        )
        if date_elem:
            # Check for datetime attribute first
            datetime_attr = date_elem.get("datetime")
            if datetime_attr:
                try:
                    event.start_time = datetime.fromisoformat(
                        datetime_attr.replace("Z", "+00:00")
                    )
                except ValueError:
                    pass

            if not event.start_time:
                date_text = date_elem.get_text(strip=True)
                event.start_time = self._parse_date(date_text)

        # Find venue
        venue_elem = card.select_one(
            ".venue, .location, [class*='venue'], [class*='location']"
        )
        if venue_elem:
            event.venue_name = venue_elem.get_text(strip=True)

        # Find description
        desc_elem = card.select_one(
            ".description, .excerpt, .summary, p"
        )
        if desc_elem:
            event.description = desc_elem.get_text(strip=True)[:500]

        # Find price
        price_elem = card.select_one(".price, [class*='price'], [class*='cost']")
        if price_elem:
            event.price = price_elem.get_text(strip=True)
        else:
            # Look in full text
            full_text = card.get_text()
            event.price = self.extract_price_from_text(full_text)

        # Find category - Do Bay categorizes events
        cat_elem = card.select_one(".category, .tag, [class*='category']")
        if cat_elem:
            event.category = cat_elem.get_text(strip=True)
        else:
            event.category = self._guess_category(event.title, event.description)

        return event

    def _parse_date(self, date_text: str) -> datetime | None:
        """Parse date from various formats."""
        if not date_text:
            return None

        date_text = self.clean_text(date_text)

        # Handle relative dates
        lower = date_text.lower()
        now = datetime.now()

        if "today" in lower:
            return now.replace(hour=19, minute=0, second=0, microsecond=0)
        if "tonight" in lower:
            return now.replace(hour=20, minute=0, second=0, microsecond=0)
        if "tomorrow" in lower:
            from datetime import timedelta
            return (now + timedelta(days=1)).replace(
                hour=19, minute=0, second=0, microsecond=0
            )

        # Try to extract month/day patterns
        # e.g., "Jan 25", "January 25th", "1/25"
        return self.parse_datetime(date_text)

    def _guess_category(self, title: str | None, desc: str | None) -> str:
        """Guess event category from content."""
        text = f"{title or ''} {desc or ''}".lower()

        if any(w in text for w in ["concert", "music", "band", "dj", "show", "live"]):
            return "Music"
        if any(w in text for w in ["art", "gallery", "museum", "exhibit"]):
            return "Arts"
        if any(w in text for w in ["tech", "startup", "code", "developer", "ai"]):
            return "Tech"
        if any(w in text for w in ["food", "drink", "beer", "wine", "brunch"]):
            return "Food & Drink"
        if any(w in text for w in ["comedy", "standup", "improv", "laugh"]):
            return "Arts"
        if any(w in text for w in ["film", "movie", "screening", "cinema"]):
            return "Arts"
        if any(w in text for w in ["fitness", "yoga", "run", "hike", "workout"]):
            return "Sports & Fitness"
        if any(w in text for w in ["party", "social", "mixer", "networking"]):
            return "Social"

        return "Community"

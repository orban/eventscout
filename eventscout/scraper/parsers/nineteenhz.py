"""Parser for 19hz.info - Bay Area electronic music events."""

import re
from datetime import datetime
from typing import TYPE_CHECKING

from eventscout.database import Event
from eventscout.scraper.metadata import fetch_metadata_batch
from eventscout.scraper.parsers.base import BaseParser

if TYPE_CHECKING:
    from playwright.async_api import Page


class NineteenhzParser(BaseParser):
    """Parser for 19hz electronic music events.

    19hz uses a well-structured table with columns:
    - Date/Time
    - Event Title @ Venue
    - Tags (genre)
    - Price | Age
    - Organizers
    - Links
    """

    source_name = "19hz"

    async def parse_events(
        self, html: str | None = None, page: "Page | None" = None
    ) -> list[Event]:
        """Parse events from 19hz HTML."""
        if not html:
            return []

        soup = self.make_soup(html)
        events = []

        # Find the main events table
        table = soup.find("table")
        if not table:
            self.logger.warning("No table found on 19hz page")
            return []

        # Find all data rows (skip header)
        rows = table.find_all("tr")

        self.logger.info(f"Found {len(rows)} table rows")

        for row in rows:
            cells = row.find_all("td")
            if len(cells) < 4:
                continue  # Skip header or malformed rows

            try:
                event = self._parse_row(cells)
                if event and event.title and event.url:
                    events.append(event)
            except Exception as e:
                self.logger.debug(f"Failed to parse row: {e}")
                continue

        self.logger.info(f"Parsed {len(events)} events from 19hz table")

        # Fetch metadata (descriptions and images) from linked event pages
        if events:
            await self._enrich_with_metadata(events)

        self.logger.info(f"Returning {len(events)} events from 19hz")
        return events

    async def _enrich_with_metadata(self, events: list[Event]) -> None:
        """Fetch og:description and og:image from event URLs."""
        # Collect URLs that need metadata
        urls = [e.url for e in events if e.url and e.url.startswith("http")]
        if not urls:
            return

        self.logger.info(f"Fetching metadata from {len(urls)} event pages...")

        # Fetch metadata in batch (5 concurrent requests)
        metadata_map = await fetch_metadata_batch(urls, max_concurrent=5, timeout=10.0)

        # Merge metadata into events
        enriched = 0
        for event in events:
            if event.url in metadata_map:
                meta = metadata_map[event.url]
                if meta.description:
                    # Prepend genre info if we have it, then add actual description
                    if event.description and event.description.startswith("Genre:"):
                        event.description = f"{event.description}\n\n{meta.description}"
                    else:
                        event.description = meta.description
                    enriched += 1
                if meta.image_url:
                    event.image_url = meta.image_url

        self.logger.info(f"Enriched {enriched} events with metadata")

    def _parse_row(self, cells) -> Event | None:
        """Parse a single table row into an Event."""
        event = Event()

        # Cell 0: Date/Time - e.g., "Mon: Jan 19 (7pm-2am)"
        date_cell = cells[0]
        date_text = date_cell.get_text(separator=" ", strip=True)
        event.start_time = self._parse_date(date_text)

        # Cell 1: Event Title @ Venue
        title_cell = cells[1]
        link = title_cell.find("a")
        if link:
            event.title = link.get_text(strip=True)
            event.url = link.get("href", "")
        else:
            # No link, get raw text
            text = title_cell.get_text(strip=True)
            if "@" in text:
                event.title = text.split("@")[0].strip()
            else:
                event.title = text

        if not event.title:
            return None

        # Extract venue from title cell (after the link, contains "@ Venue (City)")
        title_cell_text = title_cell.get_text(strip=True)
        venue_match = re.search(r"@\s*(.+)$", title_cell_text)
        if venue_match:
            event.venue_name = venue_match.group(1).strip()

        # Ensure URL is absolute
        if event.url and not event.url.startswith("http"):
            event.url = f"https://19hz.info/{event.url}"

        # Generate unique ID
        event.source_event_id = self.generate_event_id(event.url or event.title)

        # Cell 2: Tags (genre) - this becomes the description
        if len(cells) > 2:
            tags_cell = cells[2]
            tags = tags_cell.get_text(strip=True)
            if tags:
                event.description = f"Genre: {tags}"

        # Cell 3: Price | Age
        if len(cells) > 3:
            price_cell = cells[3]
            price_text = price_cell.get_text(strip=True)
            event.price = self._parse_price(price_text)

        # Cell 4: Organizers (optional, add to description)
        if len(cells) > 4:
            org_cell = cells[4]
            org = org_cell.get_text(strip=True)
            if org and event.description:
                event.description += f"\nOrganizer: {org}"
            elif org:
                event.description = f"Organizer: {org}"

        # Cell 5: Links (optional, additional links)
        if len(cells) > 5:
            links_cell = cells[5]
            extra_links = links_cell.find_all("a")
            for extra_link in extra_links:
                link_text = extra_link.get_text(strip=True)
                link_url = extra_link.get("href", "")
                if link_text and link_url and event.description:
                    event.description += f"\n{link_text}: {link_url}"

        # All 19hz events are electronic music
        event.category = "Music"

        return event

    def _parse_date(self, date_text: str) -> datetime | None:
        """Parse date from format like 'Mon: Jan 19 (7pm-2am)'."""
        if not date_text:
            return None

        # Clean up the text
        date_text = self.clean_text(date_text)

        # Extract the date part: "Mon: Jan 19" or "Tue: Jan 20"
        # Format is: Day: Mon DD (time)
        date_match = re.search(
            r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[:\s]+(\w+)\s+(\d{1,2})",
            date_text,
            re.IGNORECASE,
        )

        if not date_match:
            return None

        month_str = date_match.group(1)
        day = int(date_match.group(2))

        # Map month abbreviations
        month_map = {
            "jan": 1, "feb": 2, "mar": 3, "apr": 4,
            "may": 5, "jun": 6, "jul": 7, "aug": 8,
            "sep": 9, "oct": 10, "nov": 11, "dec": 12,
        }
        month = month_map.get(month_str.lower()[:3])
        if not month:
            return None

        # Determine year (assume current or next year)
        now = datetime.now()
        year = now.year
        try:
            dt = datetime(year, month, day)
            # If date is more than 30 days in the past, assume next year
            if dt < now - __import__("datetime").timedelta(days=30):
                dt = datetime(year + 1, month, day)
        except ValueError:
            return None

        # Try to extract start time from format like "(7pm-2am)" or "(9:30pm-2am)"
        time_match = re.search(r"\((\d{1,2})(?::(\d{2}))?\s*(am|pm)", date_text, re.IGNORECASE)
        if time_match:
            hour = int(time_match.group(1))
            minute = int(time_match.group(2)) if time_match.group(2) else 0
            ampm = time_match.group(3).lower()

            if ampm == "pm" and hour != 12:
                hour += 12
            elif ampm == "am" and hour == 12:
                hour = 0

            dt = dt.replace(hour=hour, minute=minute)
        else:
            # Default to 9pm for evening events
            dt = dt.replace(hour=21, minute=0)

        return dt

    def _parse_price(self, price_text: str) -> str | None:
        """Parse price from format like '$27.27 | All ages' or 'free | 21+'."""
        if not price_text:
            return None

        price_text = price_text.lower().strip()

        # Check for free
        if "free" in price_text:
            return "Free"

        # Extract dollar amount
        price_match = re.search(r"\$(\d+(?:\.\d{2})?)", price_text)
        if price_match:
            amount = float(price_match.group(1))
            # Return whole number if no cents
            if amount == int(amount):
                return f"${int(amount)}"
            return f"${amount:.2f}"

        # Check for just age restriction (no price = free?)
        if re.match(r"^\d+\+$", price_text):
            return None  # Just age, no price info

        return None

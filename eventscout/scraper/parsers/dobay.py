"""Parser for DoTheBay schema.org event cards."""

import re
from datetime import date, datetime
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit

from eventscout.database import Event
from eventscout.scraper.parsers.base import BaseParser

if TYPE_CHECKING:
    from playwright.async_api import Page


class DobayParser(BaseParser):
    source_name = "dothebay"
    base_url = "https://dothebay.com"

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
        listing_date = self._date_from_url(source_url)
        city = self.config.extra.get("city", "San Francisco").casefold()
        soup = self.make_soup(html)
        events = []
        for card in soup.select(".ds-listing.event-card"):
            event = self._parse_card(card, listing_date, city)
            if event:
                events.append(event)
        self.logger.info("Parsed %d %s events from DoTheBay", len(events), city)
        return events

    def _parse_card(self, card, listing_date: date | None, city: str) -> Event | None:
        try:
            return self._build_event(card, listing_date, city)
        except Exception:
            self.logger.warning("Skipping malformed DoTheBay card", exc_info=True)
            return None

    def _build_event(self, card, listing_date: date | None, city: str) -> Event | None:
        title_element = card.select_one(
            ".ds-listing-event-title-text[itemprop='name'], .ds-listing-event-title-text"
        )
        link = card.select_one("a.ds-listing-event-title[href]")
        if not title_element or not link:
            return None

        location = card.select_one("[itemprop='location']")
        locality = self._content(location, "[itemprop='addressLocality']")
        if locality.casefold() != city:
            return None

        source_start = self._metadata_datetime(card, "startDate")
        clock = self.parse_clock(self._content(card, ".ds-event-time"))
        if listing_date and clock:
            start_time = datetime.combine(listing_date, clock)
        elif source_start:
            start_time = source_start.replace(tzinfo=None)
        else:
            return None

        source_end = self._metadata_datetime(card, "endDate")
        end_time = None
        if source_end and source_start and (source_end.date() - source_start.date()).days <= 1:
            end_time = source_end.replace(tzinfo=None)
            if listing_date:
                end_time = datetime.combine(listing_date, end_time.time())
                if end_time <= start_time:
                    from datetime import timedelta

                    end_time += timedelta(days=1)

        url = urljoin(self.base_url, link.get("href", ""))
        venue_name = self._content(location, "[itemprop='name']")
        address = self.join_address(
            self._content(location, "[itemprop='streetAddress']"),
            locality,
            self._content(location, "[itemprop='addressRegion']"),
            self._content(location, "[itemprop='postalCode']"),
        )
        latitude = self._float_content(location, "[itemprop='latitude']")
        longitude = self._float_content(location, "[itemprop='longitude']")
        image_url = self._image_from_style(card)
        category = self._category_from_classes(card.get("class", []))
        card_text = card.get_text(" ", strip=True)
        price = "Free" if "free" in card_text.casefold() else None
        title = self.clean_text(title_element.get_text(" ", strip=True))
        byline = card.select_one(".ds-byline")
        description = self.clean_text(byline.get_text(" ", strip=True)) if byline else None
        source_event_id = self.generate_event_id(url, start_time.isoformat())

        return Event(
            title=title,
            description=description or None,
            start_time=start_time,
            end_time=end_time,
            venue_name=venue_name or None,
            venue_address=address,
            latitude=latitude,
            longitude=longitude,
            url=url,
            image_url=image_url,
            price=price,
            category=category,
            status=self.event_status(f"{title} {card_text}"),
            source_event_id=source_event_id,
        )

    @staticmethod
    def _date_from_url(url: str | None) -> date | None:
        if not url:
            return None
        match = re.search(r"/events/(\d{4})/(\d{1,2})/(\d{1,2})(?:/|$)", urlsplit(url).path)
        if not match:
            return None
        try:
            return date(*(int(value) for value in match.groups()))
        except ValueError:
            return None

    @staticmethod
    def _metadata_datetime(card, property_name: str) -> datetime | None:
        element = card.select_one(f"[itemprop='{property_name}']")
        if not element:
            return None
        value = element.get("content") or element.get("datetime")
        if not value:
            return None
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None

    def _content(self, root, selector: str) -> str:
        if not root:
            return ""
        element = root.select_one(selector)
        if not element:
            return ""
        return self.clean_text(element.get("content") or element.get_text(" ", strip=True))

    def _float_content(self, root, selector: str) -> float | None:
        value = self._content(root, selector)
        if not value:
            element = root.select_one(selector) if root else None
            value_title = element.select_one(".value-title") if element else None
            value = value_title.get("title", "") if value_title else ""
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _image_from_style(card) -> str | None:
        image = card.select_one(".ds-cover-image")
        if not image:
            return None
        match = re.search(r"url\(['\"]?(.*?)['\"]?\)", image.get("style", ""))
        return match.group(1) if match and match.group(1) else None

    def _category_from_classes(self, classes: list[str]) -> str:
        prefix = "ds-event-category-"
        raw = next(
            (item[len(prefix) :] for item in classes if item.startswith(prefix)),
            "community",
        )
        return self.normalize_category(raw)

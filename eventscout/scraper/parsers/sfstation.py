"""Parser for SF Station schema.org calendar listings."""

from datetime import datetime
from typing import TYPE_CHECKING
from urllib.parse import urljoin

from eventscout.database import Event
from eventscout.scraper.parsers.base import BaseParser

if TYPE_CHECKING:
    from playwright.async_api import Page


class SfstationParser(BaseParser):
    source_name = "sfstation"
    base_url = "https://www.sfstation.com"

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
        city = self.config.extra.get("city", "San Francisco").casefold()
        soup = self.make_soup(html)
        events = []
        for wrapper in soup.select(".event-wrapper[itemtype$='/Event'], .event-wrapper"):
            event = self._parse_wrapper(wrapper, city)
            if event:
                events.append(event)
        self.logger.info("Parsed %d %s events from SF Station", len(events), city)
        return events

    def _parse_wrapper(self, wrapper, city: str) -> Event | None:
        title_element = wrapper.select_one("h4 [itemprop='name']")
        link = wrapper.select_one("h4 a[href]")
        location = wrapper.select_one("[itemprop='location']")
        if not title_element or not link or not location:
            return None

        locality = self._content(location, "[itemprop='addressLocality']")
        if locality.casefold() != city:
            return None

        start_date_element = wrapper.select_one("[itemprop='startDate']")
        date_value = (start_date_element.get("content") if start_date_element else None) or (
            start_date_element.get_text(" ", strip=True) if start_date_element else ""
        )
        try:
            event_date = datetime.strptime(date_value, "%Y-%m-%d").date()
        except ValueError:
            return None

        time_element = wrapper.select_one(".event-time")
        time_value = time_element.get_text(" ", strip=True) if time_element else ""
        start_time, end_time = self.parse_time_range(event_date, time_value)
        if not start_time:
            return None

        title = self.clean_text(title_element.get_text(" ", strip=True))
        url = urljoin(self.base_url, link.get("href", ""))
        venue_name = self._content(location, "[itemprop='name']")
        venue_address = self.join_address(
            self._content(location, "[itemprop='streetAddress']"),
            locality,
            self._content(location, "[itemprop='addressRegion']"),
            self._content(location, "[itemprop='postalCode']"),
        )
        image = wrapper.select_one("[itemprop='image']")
        image_url = image.get("src") or image.get("content") if image else None
        text = wrapper.get_text(" ", strip=True)
        price = "Free" if "FREE" in text.upper() else None

        return Event(
            title=title,
            start_time=start_time,
            end_time=end_time,
            venue_name=venue_name or None,
            venue_address=venue_address,
            url=url,
            image_url=image_url,
            price=price,
            category=self._guess_category(title),
            status=self.event_status(f"{title} {text}"),
            source_event_id=self.generate_event_id(url, start_time.isoformat()),
        )

    def _content(self, root, selector: str) -> str:
        element = root.select_one(selector)
        if not element:
            return ""
        return self.clean_text(element.get("content") or element.get_text(" ", strip=True))

    @staticmethod
    def _guess_category(title: str) -> str:
        value = title.casefold()
        rules = [
            (["concert", "music", "dj", "band"], "Music"),
            (["comedy", "improv", "stand-up", "standup"], "Comedy"),
            (["theater", "theatre", "play", "musical"], "Theater"),
            (["film", "movie", "screening"], "Film"),
            (["art", "museum", "exhibit", "gallery"], "Arts"),
            (["class", "workshop", "lecture", "talk"], "Education"),
            (["food", "drink", "beer", "wine"], "Food & Drink"),
        ]
        for needles, category in rules:
            if any(needle in value for needle in needles):
                return category
        return "Community"

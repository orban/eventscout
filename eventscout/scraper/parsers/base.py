"""Shared contracts and normalization helpers for event source parsers."""

import hashlib
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING

from bs4 import BeautifulSoup

from eventscout.database import Event

if TYPE_CHECKING:
    from playwright.async_api import Page


@dataclass
class SourceConfig:
    name: str
    url: str
    parser: str
    key: str = ""
    priority: int = 0
    schedule: str = "0 */2 * * *"
    requires_js: bool = False
    enabled: bool = True
    extra: dict = field(default_factory=dict)


class BaseParser(ABC):
    """Turn one source page into normalized event observations."""

    source_name = "unknown"

    def __init__(self, config: SourceConfig):
        self.config = config
        self.source_name = config.name
        self.logger = logging.getLogger(f"{__name__}.{self.source_name}")

    @abstractmethod
    async def parse_events(
        self,
        html: str | None = None,
        page: "Page | None" = None,
        *,
        source_url: str | None = None,
        reference_time: datetime | None = None,
    ) -> list[Event]:
        """Parse a fetched listing page."""

    def make_soup(self, html: str) -> BeautifulSoup:
        return BeautifulSoup(html, "lxml")

    def generate_event_id(self, *parts: str) -> str:
        combined = "|".join(str(part) for part in parts if part)
        return hashlib.sha256(combined.encode()).hexdigest()[:20]

    def normalize_event(self, event: Event) -> Event:
        event.title = self.clean_text(event.title)
        if event.description:
            event.description = self.clean_text(event.description)[:5000]
        if event.venue_name:
            event.venue_name = self.clean_text(event.venue_name)
        if event.venue_address:
            event.venue_address = self.clean_text(event.venue_address)
        if event.category:
            event.category = self.normalize_category(event.category)
        if event.price:
            event.price = self.normalize_price(event.price)
        return event

    @staticmethod
    def clean_text(text: str | None) -> str:
        return re.sub(r"\s+", " ", text or "").strip()

    def normalize_category(self, category: str) -> str:
        category = category.casefold().strip().replace("_", "-")
        mapping = {
            "music": "Music",
            "concert": "Music",
            "live-music": "Music",
            "comedy": "Comedy",
            "the-arts": "Arts",
            "art": "Arts",
            "arts": "Arts",
            "theater": "Theater",
            "theatre": "Theater",
            "film": "Film",
            "food": "Food & Drink",
            "food-drink": "Food & Drink",
            "tech": "Tech",
            "lecture-education": "Education",
            "education": "Education",
            "sports": "Sports & Fitness",
            "variety": "Community",
            "community": "Community",
        }
        return mapping.get(category, category.replace("-", " ").title())

    @staticmethod
    def event_status(text: str) -> str:
        """Normalize explicit cancellation and postponement markers."""
        normalized = text.casefold()
        if re.search(r"\b(cancelled|canceled)\b", normalized):
            return "cancelled"
        if re.search(r"\b(postponed|rescheduled)\b", normalized):
            return "postponed"
        return "scheduled"

    def normalize_price(self, price: str) -> str:
        value = self.clean_text(price).casefold()
        if any(word in value for word in ["free", "no cover", "no charge", "$0"]):
            return "Free"
        if "donation" in value or "sliding" in value or "pay what" in value:
            return "Donation"
        price_range = re.search(
            r"\$\s*(\d+(?:\.\d{1,2})?)\s*[-–]\s*\$?\s*(\d+(?:\.\d{1,2})?)",
            value,
        )
        if price_range:
            return f"${price_range.group(1)}-${price_range.group(2)}"
        amount = re.search(r"\$\s*(\d+(?:\.\d{1,2})?)", value)
        if amount:
            number = float(amount.group(1))
            return f"${number:.0f}" if number.is_integer() else f"${number:.2f}"
        return self.clean_text(price)

    def extract_price_from_text(self, text: str | None) -> str | None:
        if not text:
            return None
        if re.search(r"\bfree\b", text, re.IGNORECASE):
            return "Free"
        match = re.search(r"\$\s*\d+(?:\.\d{1,2})?(?:\s*[-–]\s*\$?\s*\d+(?:\.\d{1,2})?)?", text)
        return self.normalize_price(match.group(0)) if match else None

    def parse_datetime(
        self,
        date_str: str,
        time_str: str | None = None,
        formats: list[str] | None = None,
    ) -> datetime | None:
        value = self.clean_text(f"{date_str} {time_str or ''}")
        formats = formats or [
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d",
            "%m/%d/%Y %I:%M %p",
            "%m/%d/%Y",
            "%B %d, %Y %I:%M %p",
            "%B %d, %Y",
            "%A, %B %d, %Y",
            "%b %d, %Y %I:%M %p",
            "%b %d, %Y",
        ]
        for item in formats:
            try:
                return datetime.strptime(value, item)
            except ValueError:
                continue
        return None

    @staticmethod
    def parse_clock(value: str) -> time | None:
        value = value.casefold().strip().replace(".", "")
        value = value.replace("noon", "12pm").replace("midnight", "12am")
        value = re.sub(r"\s+", "", value)
        match = re.search(r"(\d{1,2})(?::(\d{2}))?\s*([ap])m?\b", value)
        if not match:
            return None
        hour = int(match.group(1))
        minute = int(match.group(2) or 0)
        meridiem = match.group(3)
        if not 1 <= hour <= 12 or minute > 59:
            return None
        if meridiem == "p" and hour != 12:
            hour += 12
        if meridiem == "a" and hour == 12:
            hour = 0
        return time(hour, minute)

    def parse_time_range(
        self, event_date: date, value: str
    ) -> tuple[datetime | None, datetime | None]:
        clocks = re.findall(
            r"(?:\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?|[ap])|12\s*noon|noon|midnight)",
            value,
            re.IGNORECASE,
        )
        if not clocks:
            return None, None
        start_clock = self.parse_clock(clocks[0])
        if not start_clock:
            return None, None
        start = datetime.combine(event_date, start_clock)
        end = None
        if len(clocks) > 1:
            end_clock = self.parse_clock(clocks[1])
            if end_clock:
                end = datetime.combine(event_date, end_clock)
                if end <= start:
                    end += timedelta(days=1)
        return start, end

    @staticmethod
    def join_address(*parts: str | None) -> str | None:
        values = [re.sub(r"\s+", " ", part).strip(" ,") for part in parts if part]
        return ", ".join(values) if values else None

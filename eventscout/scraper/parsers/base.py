"""Base parser class for event sources."""

import hashlib
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from bs4 import BeautifulSoup

from eventscout.database import Event

if TYPE_CHECKING:
    from playwright.async_api import Page

logger = logging.getLogger(__name__)


@dataclass
class SourceConfig:
    """Configuration for an event source."""

    name: str
    url: str
    parser: str  # Parser class name
    schedule: str = "0 */2 * * *"  # Default: every 2 hours
    requires_js: bool = False
    enabled: bool = True
    extra: dict = field(default_factory=dict)


class BaseParser(ABC):
    """Abstract base class for event source parsers.

    Subclasses must implement:
    - parse_events(): Parse HTML/page content into Event objects
    """

    # Override in subclasses
    source_name: str = "unknown"

    def __init__(self, config: SourceConfig):
        """Initialize parser with source configuration."""
        self.config = config
        self.source_name = config.name
        self.logger = logging.getLogger(f"{__name__}.{self.source_name}")

    @abstractmethod
    async def parse_events(
        self, html: str | None = None, page: "Page | None" = None
    ) -> list[Event]:
        """Parse events from HTML content or Playwright page.

        Args:
            html: Raw HTML string for static sites
            page: Playwright Page object for JS-heavy sites

        Returns:
            List of parsed Event objects
        """
        pass

    def make_soup(self, html: str) -> BeautifulSoup:
        """Create BeautifulSoup object from HTML."""
        return BeautifulSoup(html, "lxml")

    def generate_event_id(self, *parts: str) -> str:
        """Generate a unique event ID from parts (title, date, venue, etc.)."""
        combined = "|".join(str(p) for p in parts if p)
        return hashlib.md5(combined.encode()).hexdigest()[:16]

    def normalize_event(self, event: Event) -> Event:
        """Normalize event data (clean text, validate fields)."""
        # Clean title
        if event.title:
            event.title = self.clean_text(event.title)

        # Clean description
        if event.description:
            event.description = self.clean_text(event.description)
            # Truncate very long descriptions
            if len(event.description) > 5000:
                event.description = event.description[:5000] + "..."

        # Clean venue name
        if event.venue_name:
            event.venue_name = self.clean_text(event.venue_name)

        # Normalize category
        if event.category:
            event.category = self.normalize_category(event.category)

        # Normalize price
        if event.price:
            event.price = self.normalize_price(event.price)

        return event

    def clean_text(self, text: str) -> str:
        """Clean text by removing extra whitespace and special chars."""
        if not text:
            return ""
        # Replace multiple whitespace with single space
        text = re.sub(r"\s+", " ", text)
        # Strip leading/trailing whitespace
        text = text.strip()
        return text

    def normalize_category(self, category: str) -> str:
        """Normalize event category to standard values."""
        category = category.lower().strip()

        # Map variations to standard categories
        category_map = {
            # Music
            "music": "Music",
            "concert": "Music",
            "concerts": "Music",
            "live music": "Music",
            "show": "Music",
            "dj": "Music",
            # Tech
            "tech": "Tech",
            "technology": "Tech",
            "startup": "Tech",
            "programming": "Tech",
            "coding": "Tech",
            "hackathon": "Tech",
            # Arts
            "art": "Arts",
            "arts": "Arts",
            "gallery": "Arts",
            "museum": "Arts",
            "theater": "Arts",
            "theatre": "Arts",
            "film": "Arts",
            "movie": "Arts",
            # Social
            "social": "Social",
            "networking": "Social",
            "meetup": "Social",
            "party": "Social",
            "festival": "Social",
            # Food & Drink
            "food": "Food & Drink",
            "drink": "Food & Drink",
            "drinks": "Food & Drink",
            "beer": "Food & Drink",
            "wine": "Food & Drink",
            "dining": "Food & Drink",
            # Sports & Fitness
            "sports": "Sports & Fitness",
            "fitness": "Sports & Fitness",
            "yoga": "Sports & Fitness",
            "running": "Sports & Fitness",
            # Community
            "community": "Community",
            "volunteer": "Community",
            "charity": "Community",
            "fundraiser": "Community",
            # Education
            "education": "Education",
            "class": "Education",
            "workshop": "Education",
            "lecture": "Education",
            "talk": "Education",
        }

        return category_map.get(category, category.title())

    def normalize_price(self, price: str) -> str:
        """Normalize price string."""
        if not price:
            return ""

        price = price.lower().strip()

        # Free variations
        if any(word in price for word in ["free", "no cover", "no charge", "$0"]):
            return "Free"

        # Extract dollar amount if present
        match = re.search(r"\$\s*(\d+(?:\.\d{2})?)", price)
        if match:
            amount = float(match.group(1))
            if amount == 0:
                return "Free"
            return f"${amount:.0f}" if amount == int(amount) else f"${amount:.2f}"

        # Donation-based
        if "donation" in price or "sliding" in price:
            return "Donation"

        return price.title()

    def parse_datetime(
        self,
        date_str: str,
        time_str: str | None = None,
        formats: list[str] | None = None,
    ) -> datetime | None:
        """Parse date/time strings into datetime object.

        Args:
            date_str: Date string to parse
            time_str: Optional time string
            formats: List of format strings to try

        Returns:
            Parsed datetime or None if parsing fails
        """
        if not date_str:
            return None

        # Combine date and time if both provided
        if time_str:
            date_str = f"{date_str} {time_str}"

        # Default formats to try
        if formats is None:
            formats = [
                "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M",
                "%Y-%m-%d",
                "%m/%d/%Y %I:%M %p",
                "%m/%d/%Y %H:%M",
                "%m/%d/%Y",
                "%B %d, %Y %I:%M %p",
                "%B %d, %Y",
                "%b %d, %Y %I:%M %p",
                "%b %d, %Y",
                "%A, %B %d, %Y",
                "%A, %B %d",
            ]

        # Clean the string
        date_str = self.clean_text(date_str)

        for fmt in formats:
            try:
                return datetime.strptime(date_str, fmt)
            except ValueError:
                continue

        self.logger.warning(f"Could not parse date: {date_str}")
        return None

    def extract_price_from_text(self, text: str) -> str | None:
        """Extract price information from text."""
        if not text:
            return None

        text = text.lower()

        # Check for free
        if re.search(r"\bfree\b", text):
            return "Free"

        # Look for dollar amounts
        match = re.search(r"\$\s*(\d+(?:\.\d{2})?)", text)
        if match:
            return f"${match.group(1)}"

        # Look for price ranges
        match = re.search(r"\$\s*(\d+)\s*[-–]\s*\$?\s*(\d+)", text)
        if match:
            return f"${match.group(1)}-${match.group(2)}"

        return None

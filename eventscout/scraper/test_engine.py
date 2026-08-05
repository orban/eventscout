from datetime import datetime

from eventscout.scraper.engine import build_source_urls
from eventscout.scraper.parsers.base import SourceConfig


def test_build_source_urls_expands_date_template_and_deduplicates():
    config = SourceConfig(
        name="SF Station",
        url="https://www.sfstation.com/calendar/{date}",
        parser="sfstation",
        extra={"days_ahead": 3, "date_format": "%m-%d-%Y"},
    )

    urls = build_source_urls(config, datetime(2026, 8, 4, 12, 0))

    assert urls == [
        "https://www.sfstation.com/calendar/08-04-2026",
        "https://www.sfstation.com/calendar/08-05-2026",
        "https://www.sfstation.com/calendar/08-06-2026",
    ]

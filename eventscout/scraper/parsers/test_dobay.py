import logging
from datetime import datetime

import pytest

from eventscout.scraper.parsers.base import SourceConfig
from eventscout.scraper.parsers.dobay import DobayParser

HTML = """
<div class="ds-listing event-card ds-event-category-music"
     data-permalink="/events/2026/6/11/summer-series-tickets">
  <div class="ds-cover-image" style="background-image:url('https://images.example/summer.jpg')"></div>
  <a class="ds-listing-event-title" href="/events/2026/6/11/summer-series-tickets">
    <span class="ds-byline">A Promoter Presents</span>
    <span class="ds-listing-event-title-text" itemprop="name">Summer Series</span>
  </a>
  <div class="ds-venue-name" itemprop="location">
    <span itemprop="name">The Venue</span>
    <span itemprop="address">
      <meta itemprop="streetAddress" content="123 Main St">
      <meta itemprop="addressLocality" content="San Francisco">
      <meta itemprop="addressRegion" content="CA">
      <meta itemprop="postalCode" content="94103">
    </span>
    <span itemprop="geo">
      <meta itemprop="latitude" content="37.77">
      <meta itemprop="longitude" content="-122.41">
    </span>
  </div>
  <div class="ds-event-time">7:30PM</div>
  <meta itemprop="startDate" content="2026-06-11T19:30-0700">
  <meta itemprop="endDate" content="2026-09-03T22:00-0700">
</div>
<div class="ds-listing event-card ds-event-category-music"
     data-permalink="/events/2026/8/4/oakland-event">
  <a class="ds-listing-event-title" href="/events/2026/8/4/oakland-event">
    <span itemprop="name">Oakland Event</span>
  </a>
  <div class="ds-venue-name" itemprop="location">
    <span itemprop="name">Oakland Arena</span>
    <span itemprop="address"><meta itemprop="addressLocality" content="Oakland"></span>
  </div>
  <div class="ds-event-time">8:00PM</div>
  <meta itemprop="startDate" content="2026-08-04T20:00-0700">
</div>
"""


NO_TIME_HTML = """
<div class="ds-listing event-card ds-event-category-music"
     data-permalink="/events/2026/8/4/timeless-show">
  <a class="ds-listing-event-title" href="/events/2026/8/4/timeless-show">
    <span class="ds-listing-event-title-text" itemprop="name">Timeless Show</span>
  </a>
  <div class="ds-venue-name" itemprop="location">
    <span itemprop="name">The Venue</span>
    <span itemprop="address"><meta itemprop="addressLocality" content="San Francisco"></span>
  </div>
  <meta itemprop="startDate" content="2026-08-04T21:15-0700">
</div>
"""

MALFORMED_CARD_HTML = """
<div class="ds-listing event-card ds-event-category-music">
  <a class="ds-listing-event-title" href="http://[">
    <span class="ds-listing-event-title-text" itemprop="name">Broken Card</span>
  </a>
  <div class="ds-venue-name" itemprop="location">
    <span itemprop="name">Nowhere</span>
    <span itemprop="address"><meta itemprop="addressLocality" content="San Francisco"></span>
  </div>
  <div class="ds-event-time">6:00PM</div>
  <meta itemprop="startDate" content="2026-08-04T18:00-0700">
</div>
<div class="ds-listing event-card ds-event-category-music">
  <a class="ds-listing-event-title" href="/events/2026/8/4/good-card">
    <span class="ds-listing-event-title-text" itemprop="name">Good Card</span>
  </a>
  <div class="ds-venue-name" itemprop="location">
    <span itemprop="name">The Venue</span>
    <span itemprop="address"><meta itemprop="addressLocality" content="San Francisco"></span>
  </div>
  <div class="ds-event-time">8:00PM</div>
  <meta itemprop="startDate" content="2026-08-04T20:00-0700">
</div>
"""


def make_parser():
    return DobayParser(
        SourceConfig(
            name="DoTheBay",
            url="https://dothebay.com/events/{date}",
            parser="dobay",
            extra={"city": "San Francisco"},
        )
    )


@pytest.mark.asyncio
async def test_uses_listing_date_for_series_occurrence_and_filters_to_sf():
    parser = make_parser()

    events = await parser.parse_events(
        HTML,
        source_url="https://dothebay.com/events/2026/08/04",
    )

    assert len(events) == 1
    event = events[0]
    assert event.title == "Summer Series"
    assert event.start_time == datetime(2026, 8, 4, 19, 30)
    assert event.venue_name == "The Venue"
    assert event.venue_address == "123 Main St, San Francisco, CA, 94103"
    assert event.latitude == 37.77
    assert event.image_url == "https://images.example/summer.jpg"
    assert event.category == "Music"


@pytest.mark.asyncio
async def test_card_without_event_time_falls_back_to_metadata_start():
    parser = make_parser()

    events = await parser.parse_events(
        NO_TIME_HTML,
        source_url="https://dothebay.com/events/2026/08/04",
    )

    assert len(events) == 1
    assert events[0].title == "Timeless Show"
    assert events[0].start_time == datetime(2026, 8, 4, 21, 15)


@pytest.mark.asyncio
async def test_malformed_card_is_skipped_while_siblings_parse(caplog):
    parser = make_parser()

    with caplog.at_level(logging.WARNING):
        events = await parser.parse_events(
            MALFORMED_CARD_HTML,
            source_url="https://dothebay.com/events/2026/08/04",
        )

    assert [event.title for event in events] == ["Good Card"]
    assert "Skipping malformed DoTheBay card" in caplog.text

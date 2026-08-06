from datetime import datetime

import pytest

from eventscout.scraper.parsers.base import SourceConfig
from eventscout.scraper.parsers.sfstation import SfstationParser

HTML = """
<div class="event-wrapper" itemscope itemtype="http://schema.org/Event">
  <div class="event-date hidden" content="2026-08-04" itemprop="startDate"></div>
  <div class="event-date hidden" content="2026-08-04" itemprop="endDate"></div>
  <div class="event-time hidden">7pm - 9:30pm</div>
  <div class="ev_in">
    <h4><a href="/matcha-showdown-e15771860"><span itemprop="name">Matcha Showdown</span></a></h4>
    <span itemprop="location">
      <span><a><span itemprop="name">The Commons - KQED Headquarters</span></a></span>
      <span itemprop="address">
        <span itemprop="streetAddress">2601 Mariposa Street</span>
        <span itemprop="addressLocality">San Francisco</span>
        <span itemprop="addressRegion">CA</span>
      </span>
    </span>
  </div>
  <img itemprop="image" src="https://images.example/matcha.jpg">
  <a href="https://tickets.example/matcha">Buy Tickets</a>
</div>
<div class="event-wrapper" itemscope itemtype="http://schema.org/Event">
  <div class="event-date hidden" content="2026-08-04" itemprop="startDate"></div>
  <div class="event-time hidden">8pm</div>
  <h4><a href="/oakland-event-e2"><span itemprop="name">Oakland Event</span></a></h4>
  <span itemprop="location"><span itemprop="name">Oakland Venue</span>
    <span itemprop="address"><span itemprop="addressLocality">Oakland</span></span>
  </span>
</div>
"""


@pytest.mark.asyncio
async def test_parses_microdata_and_filters_to_sf():
    parser = SfstationParser(
        SourceConfig(
            name="SF Station",
            url="https://www.sfstation.com/calendar/{date}",
            parser="sfstation",
            extra={"city": "San Francisco"},
        )
    )

    events = await parser.parse_events(HTML)

    assert len(events) == 1
    event = events[0]
    assert event.title == "Matcha Showdown"
    assert event.start_time == datetime(2026, 8, 4, 19, 0)
    assert event.end_time == datetime(2026, 8, 4, 21, 30)
    assert event.venue_name == "The Commons - KQED Headquarters"
    assert event.venue_address == "2601 Mariposa Street, San Francisco, CA"
    assert event.url == "https://www.sfstation.com/matcha-showdown-e15771860"
    assert event.image_url == "https://images.example/matcha.jpg"
    assert event.status == "scheduled"


@pytest.mark.asyncio
async def test_marks_explicitly_cancelled_listing_inactive():
    parser = SfstationParser(
        SourceConfig(
            name="SF Station",
            url="https://www.sfstation.com/calendar/{date}",
            parser="sfstation",
            extra={"city": "San Francisco"},
        )
    )

    cancelled_html = HTML.replace("Matcha Showdown", "ZAYN - cancelled")
    events = await parser.parse_events(cancelled_html)

    assert events[0].status == "cancelled"

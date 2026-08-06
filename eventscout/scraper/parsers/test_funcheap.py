from datetime import datetime

import pytest

from eventscout.scraper.parsers.base import SourceConfig
from eventscout.scraper.parsers.funcheap import FuncheapParser

HTML = """
<table>
  <tr><td><h2>Tuesday, August 4, 2026</h2></td></tr>
  <tr class="post category-san-francisco" id="post-1">
    <td>7:00 pm</td>
    <td><a href="https://sf.funcheap.com/test-event/">Test Event</a></td>
    <td>FREE*</td>
  </tr>
  <tr><td><h2>Wednesday, August 5, 2026</h2></td></tr>
  <tr class="post region-san-francisco" id="post-2">
    <td>12noon</td>
    <td><a href="https://sf.funcheap.com/lunch-show/">Lunch Show</a></td>
    <td>$20*</td>
  </tr>
</table>
"""


ALL_DAY_HTML = """
<table>
  <tr><td><h2>Tuesday, August 4, 2026</h2></td></tr>
  <tr class="post category-san-francisco" id="post-1">
    <td>All Day</td>
    <td><a href="https://sf.funcheap.com/street-fair/">Street Fair</a></td>
    <td>FREE</td>
  </tr>
  <tr class="post category-san-francisco" id="post-2">
    <td>7:00 pm</td>
    <td><a href="https://sf.funcheap.com/evening-show/">Evening Show</a></td>
    <td>$15</td>
  </tr>
</table>
"""


def make_parser():
    return FuncheapParser(
        SourceConfig(
            name="SF Funcheap",
            url="https://sf.funcheap.com/events/san-francisco/",
            parser="funcheap",
        )
    )


@pytest.mark.asyncio
async def test_parses_dated_table_rows_without_1900_fallbacks():
    parser = make_parser()

    events = await parser.parse_events(HTML)

    assert [(event.title, event.start_time, event.price) for event in events] == [
        ("Test Event", datetime(2026, 8, 4, 19, 0), "Free"),
        ("Lunch Show", datetime(2026, 8, 5, 12, 0), "$20"),
    ]
    assert all(event.start_time.year == 2026 for event in events)
    assert not any(event.is_all_day for event in events)


@pytest.mark.asyncio
async def test_date_only_row_becomes_an_all_day_event():
    parser = make_parser()

    events = await parser.parse_events(ALL_DAY_HTML)

    assert [(event.title, event.start_time, event.is_all_day) for event in events] == [
        ("Street Fair", datetime(2026, 8, 4, 0, 0), True),
        ("Evening Show", datetime(2026, 8, 4, 19, 0), False),
    ]
    assert events[0].end_time is None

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


@pytest.mark.asyncio
async def test_parses_dated_table_rows_without_1900_fallbacks():
    parser = FuncheapParser(
        SourceConfig(
            name="SF Funcheap",
            url="https://sf.funcheap.com/events/san-francisco/",
            parser="funcheap",
        )
    )

    events = await parser.parse_events(HTML)

    assert [(event.title, event.start_time, event.price) for event in events] == [
        ("Test Event", datetime(2026, 8, 4, 19, 0), "Free"),
        ("Lunch Show", datetime(2026, 8, 5, 12, 0), "$20"),
    ]
    assert all(event.start_time.year == 2026 for event in events)

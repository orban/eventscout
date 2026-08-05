from datetime import datetime

import pytest

from eventscout.scraper.parsers.base import SourceConfig
from eventscout.scraper.parsers.nineteenhz import NineteenhzParser

HTML = """
<table>
  <tr><th>Date/Time</th><th>Event Title @ Venue</th><th>Tags</th><th>Price | Age</th></tr>
  <tr>
    <td>Tue: Aug 4 (9pm-2am)</td>
    <td><a href="https://ra.co/events/1">Interzone</a> @ F8 (San Francisco)</td>
    <td>darkwave</td><td>free b4 10:30 / $5 | 21+</td>
  </tr>
  <tr>
    <td>Tue: Aug 4 (8pm)</td>
    <td><a href="https://ra.co/events/2">Oakland Show</a> @ The New Parish (Oakland)</td>
    <td>house</td><td>$20 | 21+</td>
  </tr>
</table>
"""


@pytest.mark.asyncio
async def test_parses_only_san_francisco_rows():
    parser = NineteenhzParser(
        SourceConfig(
            name="19Hz",
            url="https://19hz.info/eventlisting_BayArea.php",
            parser="nineteenhz",
            extra={"city": "San Francisco", "enrich_metadata": False},
        )
    )

    events = await parser.parse_events(HTML, reference_time=datetime(2026, 8, 4, 12, 0))

    assert len(events) == 1
    assert events[0].title == "Interzone"
    assert events[0].start_time == datetime(2026, 8, 4, 21, 0)
    assert events[0].venue_name == "F8"
    assert events[0].price == "Free"

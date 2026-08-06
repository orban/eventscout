from datetime import date, datetime

import pytest

from eventscout.database import Event
from eventscout.scraper.parsers.base import BaseParser, SourceConfig

EVENT_DATE = date(2026, 8, 4)


class StubParser(BaseParser):
    async def parse_events(self, html=None, page=None, *, source_url=None, reference_time=None):
        return []


@pytest.fixture
def parser():
    return StubParser(SourceConfig(name="Stub", url="https://example.test/", parser="stub"))


@pytest.mark.parametrize(
    "value",
    [
        "Party 4 a Cause fundraiser",
        "Top 10 annual picks",
        "Suite 3 a la carte tasting",
        "Bring 2 people for the panel",
        "Poster sale: 5 artists",
        "free 4 all block party",
    ],
)
def test_prose_with_digits_yields_no_time(parser, value):
    assert parser.parse_time_range(EVENT_DATE, value) == (None, None)


def test_bare_meridiem_letter_does_not_steal_the_real_time(parser):
    start, end = parser.parse_time_range(EVENT_DATE, "Fun for 2 people | 7pm")

    assert start == datetime(2026, 8, 4, 19, 0)
    assert end is None


@pytest.mark.parametrize(
    "value",
    ["7-10pm Concert", "7 - 10 pm Concert", "7–10pm Concert"],
)
def test_range_end_meridiem_applies_to_bare_start(parser, value):
    assert parser.parse_time_range(EVENT_DATE, value) == (
        datetime(2026, 8, 4, 19, 0),
        datetime(2026, 8, 4, 22, 0),
    )


def test_range_with_minutes_on_the_bare_start(parser):
    assert parser.parse_time_range(EVENT_DATE, "7:30-10pm") == (
        datetime(2026, 8, 4, 19, 30),
        datetime(2026, 8, 4, 22, 0),
    )


def test_cross_meridiem_range_flips_the_start_to_keep_ordering(parser):
    assert parser.parse_time_range(EVENT_DATE, "Brunch 11-2pm") == (
        datetime(2026, 8, 4, 11, 0),
        datetime(2026, 8, 4, 14, 0),
    )


def test_overnight_bare_start_flips_to_the_shorter_span(parser):
    assert parser.parse_time_range(EVENT_DATE, "Late set 10-2am") == (
        datetime(2026, 8, 4, 22, 0),
        datetime(2026, 8, 5, 2, 0),
    )


def test_overnight_bare_start_close_to_midnight_flips_too(parser):
    assert parser.parse_time_range(EVENT_DATE, "Late set 11-1am") == (
        datetime(2026, 8, 4, 23, 0),
        datetime(2026, 8, 5, 1, 0),
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("7:00 pm", datetime(2026, 8, 4, 19, 0)),
        ("12noon", datetime(2026, 8, 4, 12, 0)),
        ("midnight", datetime(2026, 8, 4, 0, 0)),
        ("2 for 1 drinks at 8pm", datetime(2026, 8, 4, 20, 0)),
        ("Doors 7p", datetime(2026, 8, 4, 19, 0)),
    ],
)
def test_single_times_still_parse(parser, value, expected):
    start, _ = parser.parse_time_range(EVENT_DATE, value)

    assert start == expected


def test_explicit_meridiem_on_both_ends_is_unchanged(parser):
    assert parser.parse_time_range(EVENT_DATE, "8 p.m. - 11 p.m.") == (
        datetime(2026, 8, 4, 20, 0),
        datetime(2026, 8, 4, 23, 0),
    )


def test_normalize_event_is_still_reachable_through_the_stub(parser):
    event = parser.normalize_event(
        Event(title="  Spaced   Title ", start_time=datetime(2026, 8, 4, 19, 0), category="tech")
    )

    assert event.title == "Spaced Title"
    assert event.category == "Tech"

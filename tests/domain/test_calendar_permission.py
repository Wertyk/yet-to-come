from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from keeper.domain.world import CalendarEvent


@pytest.mark.parametrize(
    ("errand", "expected"),
    [
        ("Ask Sam to move the year-end call to Tuesday afternoon.", "Year-end call with Sam"),
        ("Move my call with Sam to Tuesday.", "Year-end call with Sam"),
        ("Cancel the dentist on Tuesday.", "Dentist"),
        ("Cancel the Harbor review.", "Harbor review"),
        ("Ask Sam to cancel the Harbor review.", "Harbor review"),
        ("Move dinner to New Year's Eve.", None),
        ("Tell Sam that the pool is closed and cancel the dentist.", "Dentist"),
        ("Cancel everything on Tuesday.", None),
        ("Send Sam the hours before the call.", None),
        ("Cancel Sam.", None),
        ("Cancel my call with Mia.", None),
        ("Ask Sam if I should cancel the dentist.", None),
        ("Tell Sam I cancelled the Harbor review.", None),
        ("Move dinner before the call.", None),
        ("Cancel dinner after the dentist.", None),
        ("Don't move my call with Sam to Tuesday.", None),
    ],
)
def test_only_the_named_demo_meeting_can_be_removed(errand: str, expected: str | None) -> None:
    from keeper.domain.calendar_permission import permits_removal

    titles = ("Year-end call with Sam", "Dentist", "Swimming", "Harbor review")
    assert [t for t in titles if permits_removal(errand, t)] == ([expected] if expected else [])


@pytest.mark.parametrize(
    "title",
    [
        "New Year's Eve",
        "Tuesday",
        "March",
        "Month end",
        "End of the year",
        "Start of the week",
        "Day",
        "Week",
        "Year",
        "Noon",
        "Midnight",
        "Hour",
        "Quarter end",
    ],
)
def test_time_alone_cannot_name_an_event(title: str) -> None:
    from keeper.domain.calendar_permission import permits_removal

    assert not permits_removal(f"Cancel {title}.", title)


def test_a_shared_name_cannot_distinguish_two_meetings() -> None:
    from keeper.domain.calendar_permission import permits_removal

    start = datetime(2026, 12, 31, tzinfo=UTC)
    events = (CalendarEvent("a", "Call with Sam", start, start), CalendarEvent("b", "Call with Mia", start, start))
    for event in events:
        assert not permits_removal("Move my call to Tuesday.", event.title, events)


@pytest.mark.parametrize(
    ("errand", "event", "allowed"),
    [
        ("Move the dentist to Friday.", "Dentist", True),
        ("Move the dentist to Friday.", "Year-end call with Sam", False),
        ("Cancel everything on Tuesday.", "Dentist", False),
        ("If dinner collides with the dentist, move it.", "Dentist", False),
        ("Don\u2019t move the dentist.", "Dentist", False),
        ("Confirm dinner. Do not cancel the dentist.", "Dentist", False),
        ("Cancel the call with Sam, but keep the dentist.", "Dentist", False),
        ("Cancel the call with Sam, but keep the dentist.", "Year-end call with Sam", True),
    ],
)
def test_removal_requires_an_unnegated_clause_naming_the_event(errand: str, event: str, *, allowed: bool) -> None:
    from keeper.domain.calendar_permission import permits_removal

    assert permits_removal(errand, event) == allowed


@pytest.mark.parametrize(
    ("current", "proposed", "duplicate"),
    [
        ("Year-end   call", "Moved YEAR-endcall with Sam", True),
        ("Call", "Call back", True),
        ("Call back", "Call", False),
        ("NYE", "NYE dinner", False),
        ("N Y E", "NYE dinner", False),
    ],
)
def test_only_a_long_enough_existing_title_blocks_an_addition(current: str, proposed: str, *, duplicate: bool) -> None:
    from keeper.domain.calendar_permission import matching_title

    start = datetime(2026, 12, 31, tzinfo=UTC)
    event = CalendarEvent("uid", current, start, start)
    assert matching_title(proposed, (event,)) == (current if duplicate else None)


def test_overlap_uses_instants_including_the_repeated_hour() -> None:
    from keeper.domain.calendar_permission import overlaps

    first = datetime(2026, 11, 1, 1, tzinfo=ZoneInfo("America/New_York"))
    second = first.replace(fold=1)
    meeting = CalendarEvent("a", "Meeting", first, second)
    midway = first + timedelta(minutes=30)
    assert overlaps(meeting, CalendarEvent("b", "Call", midway, second))
    assert not overlaps(meeting, CalendarEvent("c", "Call", second, second + timedelta(hours=1)))
    assert not overlaps(meeting, CalendarEvent("d", "Call", midway, midway))

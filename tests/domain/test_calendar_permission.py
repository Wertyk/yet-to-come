from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from keeper.domain.world import CalendarEvent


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

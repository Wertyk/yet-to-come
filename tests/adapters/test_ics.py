from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from keeper.adapters.ics import CalendarCodec
from keeper.domain.world import CalendarEvent

JERUSALEM = ZoneInfo("Asia/Jerusalem")


def document(*properties: str) -> bytes:
    # TASK-3 recorded Box metadata for calendar.ics, but no calendar bytes.
    return "\r\n".join(
        ("BEGIN:VCALENDAR", "VERSION:2.0", "BEGIN:VEVENT", *properties, "END:VEVENT", "END:VCALENDAR", "")
    ).encode()


def test_jerusalem_event_round_trips_in_local_time() -> None:
    codec = CalendarCodec(JERUSALEM)
    start = datetime(2026, 12, 30, 19, tzinfo=JERUSALEM)
    title = "Dinner, soup;\n🍲 " + "x" * 200
    event = CalendarEvent("menu", title, start, start + timedelta(hours=2))
    raw = codec.render((event,))
    assert b"BEGIN:VTIMEZONE\r\n" in raw
    assert b"TZID:Asia/Jerusalem\r\n" in raw
    assert b"DTSTART;TZID=Asia/Jerusalem:20261230T190000\r\n" in raw
    assert codec.parse(raw) == (event,)
    assert codec.parse(raw)[0].start.tzinfo == JERUSALEM


def test_all_day_has_an_exclusive_end_and_survives_writing() -> None:
    codec = CalendarCodec(JERUSALEM)
    raw = document("DTSTART;VALUE=DATE:20261230", "SUMMARY:Dinner")
    (event,) = codec.parse(raw)
    assert event.uid
    assert codec.parse(raw)[0].uid == event.uid
    assert event.uid != codec.parse(raw.replace(b"Dinner", b"Lunch"))[0].uid
    assert event.start == datetime(2026, 12, 30, tzinfo=JERUSALEM)
    assert event.end == event.start + timedelta(days=1)
    assert b"DTSTART;VALUE=DATE:20261230" in codec.render((event,))
    midnight = CalendarEvent("night", "Night", event.start, event.end)
    assert b"DTSTART;TZID=Asia/Jerusalem:20261230T000000" in codec.render((midnight,))


def test_floating_time_and_duration_use_the_supplied_zone() -> None:
    codec = CalendarCodec("Asia/Jerusalem")
    (event,) = codec.parse(document("UID:meal", "DTSTART:20261230T190000", "DURATION:PT90M", "SUMMARY:Dinner"))
    assert event.start == datetime(2026, 12, 30, 19, tzinfo=JERUSALEM)
    assert event.end == event.start + timedelta(minutes=90)
    assert event.end.tzinfo == JERUSALEM


@pytest.mark.parametrize("repeat", ["RRULE:FREQ=DAILY", "RDATE:20261231T190000"])
def test_repeating_events_are_refused(repeat: str) -> None:
    with pytest.raises(ValueError, match="Yet to Come cannot keep repeating events"):
        CalendarCodec("Asia/Jerusalem").parse(document("DTSTART:20261230T190000", repeat))


def test_fixed_offsets_and_precise_instants_survive_rendering() -> None:
    codec = CalendarCodec(JERUSALEM)
    start = datetime(2026, 11, 1, 1, 30, 0, 123, fold=1, tzinfo=ZoneInfo("America/New_York"))
    end = start.astimezone(timezone(timedelta(hours=2))) + timedelta(hours=1)
    event = CalendarEvent("hours", "Hours", start, end)
    raw = codec.render((event,))
    (restored,) = codec.parse(raw)
    assert restored.start.astimezone(UTC) == start.astimezone(UTC)
    assert restored.start.tzinfo == start.tzinfo
    assert restored.end == end
    assert restored.end.utcoffset() == end.utcoffset()


def test_calendar_edit_preserves_unfolded_source_components() -> None:
    codec = CalendarCodec("UTC")
    source = document(
        "UID:keep",
        "X-EXTRA:one",
        " two",
        "DTSTART:20261230T100000Z",
        "SUMMARY:Coffee",
        "DESCRIPTION:Bring a mug",
        "ATTENDEE:mailto:a@example.com",
        "LOCATION:Home",
        "BEGIN:VALARM",
        "ACTION:DISPLAY",
        "TRIGGER:-PT15M",
        "END:VALARM",
    )
    source = source.replace(b"VERSION:2.0", b"VERSION:2.0\r\nX-HEADER:original")
    (keep,) = codec.parse(source)
    added = replace(keep, uid="new")
    raw = codec.apply(source, (), (added,))
    before = source.partition(b"END:VCALENDAR")[0].replace(b"\r\n ", b"")
    assert before in raw.replace(b"\r\n ", b"")
    assert codec.parse(raw) == (keep, added)
    assert codec.parse(codec.apply(raw, ("keep",), ())) == (added,)

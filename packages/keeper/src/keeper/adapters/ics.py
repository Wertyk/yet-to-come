import re
from datetime import UTC, date, datetime, time, tzinfo
from hashlib import sha256
from typing import Literal
from zoneinfo import ZoneInfo

from icalendar import Calendar, Component, Event, Timezone
from icalendar.timezone.tzid import tzid_from_dt

from keeper.application.errors import RepeatingEvents
from keeper.domain.world import CalendarEvent

type _TimeField = Literal["DTSTART", "DTEND"]


def _ical(component: Component) -> bytes:
    raw: object = component.to_ical()
    if not isinstance(raw, bytes):
        raise ValueError("Expected iCalendar bytes.")
    return raw


def _write_moment(component: Event, field: _TimeField, moment: datetime, *, all_day: bool) -> None:
    # Component.add accepts arbitrary objects. Only these two property names take a date or datetime here.
    params = {}
    if not all_day:
        # RFC 5545 has whole seconds and chooses the first occurrence of an ambiguous local time.
        if moment.microsecond:
            params["X-YTC-MICROSECOND"] = str(moment.microsecond)
        if moment.fold:
            params["X-YTC-FOLD"] = "1"
    component.add(field, moment.date() if all_day else moment, parameters=params)


def _moment(component: Event, field: _TimeField, value: date, zone: tzinfo) -> datetime:
    if not isinstance(value, datetime):
        return datetime.combine(value, time.min, zone)
    prop = component.get(field)
    params = getattr(prop, "params", {})
    if value.tzinfo is None and "TZID" in params:
        raise ValueError("Unknown iCalendar time zone.")
    return value.replace(
        tzinfo=value.tzinfo or zone,
        microsecond=int(params.get("X-YTC-MICROSECOND", value.microsecond)),
        fold=int(params.get("X-YTC-FOLD", value.fold)),
    )


def _components(content: bytes) -> list[tuple[int, int]]:
    """Locate direct children without re-encoding their properties or their nested components."""
    spans = []
    depth = 0
    start = 0
    for line in re.finditer(rb"(?m)^(?:BEGIN|END):[^\r\n]*(?:\r?\n[ \t][^\r\n]*)*(?:\r?\n|$)", content, re.I):
        if line[0][:6].upper() == b"BEGIN:":
            if depth == 1:
                start = line.start()
            depth += 1
        else:
            depth -= 1
            if depth == 1:
                spans.append((start, line.end()))
    return spans


def _uid(item: Component) -> str:
    return str(item.get("UID", "")) or sha256(_ical(item)).hexdigest()


class CalendarCodec:
    def __init__(self, zone: str | tzinfo) -> None:
        self._zone = ZoneInfo(zone) if isinstance(zone, str) else zone

    def parse(self, content: bytes) -> tuple[CalendarEvent, ...]:
        result = []
        calendar = Calendar.from_ical(content)
        if not isinstance(calendar, Calendar):
            raise ValueError("Expected a VCALENDAR.")
        for item in calendar.events:
            if "RRULE" in item or "RDATE" in item:
                raise RepeatingEvents("Yet to Come cannot keep repeating events.")
            start = item.start
            result.append(
                CalendarEvent(
                    _uid(item),
                    str(item.get("SUMMARY", "")),
                    _moment(item, "DTSTART", start, self._zone),
                    _moment(item, "DTEND", item.end, self._zone),
                    all_day=not isinstance(start, datetime),
                )
            )
        return tuple(result)

    def apply(self, source: bytes, removed: tuple[str, ...], added: tuple[CalendarEvent, ...]) -> bytes:
        calendar = Calendar.from_ical(source)
        replaced = set(removed) | {event.uid for event in added}
        chunks: list[bytes] = []
        previous = 0
        zones = set()
        for (start, end), item in zip(_components(source), calendar.subcomponents, strict=True):
            if item.name == "VTIMEZONE":
                zones.add(str(item.get("TZID")))
            if item.name == "VEVENT" and _uid(item) in replaced:
                chunks.append(source[previous:start])
                previous = end
        closing = re.search(rb"(?im)^END:VCALENDAR\s*\Z", source)
        if closing is None:
            raise ValueError("Missing calendar ending.")
        chunks.append(source[previous : closing.start()])
        generated = Calendar.from_ical(self.render(added))
        for item in generated.subcomponents:
            if item.name != "VTIMEZONE" or str(item.get("TZID")) not in zones:
                chunks.append(_ical(item))
        chunks.append(source[closing.start() :])
        return b"".join(chunks)

    def render(self, events: tuple[CalendarEvent, ...]) -> bytes:
        calendar = Calendar()
        calendar.add("VERSION", "2.0")
        calendar.add("PRODID", "-//Yet to Come//Keeper//EN")
        zones: dict[str, tzinfo] = {}
        for event in events:
            component = Event()
            component.add("UID", event.uid)
            component.add("SUMMARY", event.title)
            component.add("DTSTAMP", event.start.astimezone(UTC))
            _write_moment(component, "DTSTART", event.start, all_day=event.all_day)
            _write_moment(component, "DTEND", event.end, all_day=event.all_day)
            if not event.all_day:
                for moment in (event.start, event.end):
                    name = tzid_from_dt(moment)
                    if moment.tzinfo is not None and name and name != "UTC":
                        zones[name] = moment.tzinfo
            calendar.add_component(component)
        if zones:
            years = [dt.year for event in events for dt in (event.start, event.end)]
            first, last = date(max(1, min(years) - 1), 1, 1), date(min(9999, max(years) + 1), 12, 31)
            for name, zone in zones.items():
                calendar.add_component(Timezone.from_tzinfo(zone, name, first, last))
        return _ical(calendar)

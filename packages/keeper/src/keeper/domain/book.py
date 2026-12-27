"""The four documents kept after a choice. Only public, human-readable text belongs here."""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, tzinfo

from keeper.domain.effects import CreateFolder, Effect, ReplyEmail, SendEmail, UpdateCalendar, UploadFile
from keeper.domain.judge import FlagKind, Verdict
from keeper.domain.prophecy import (
    Outcome,
    Prediction,
    dated_event,
    dated_promises,
    iso_event,
    letter_reading,
    mail_promise,
)
from keeper.domain.text import excerpt, hide_run_links, household_names, readable_text
from keeper.domain.world import CalendarEvent

GHOSTS = {"past": "Past", "present": "Present", "future": "Yet to Come"}
PAGES = ("past.md", "present.md", "yet-to-come.md", "prophecy.md")
_STAMP = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?[+-]\d\d:\d\d"
_OLD_EVENT = re.compile(rf"(?<=The calendar listed )“(.{{0,80}}?)” from ({_STAMP}) to ({_STAMP})(?=\.)")
_FLAGS = {
    FlagKind.LEAK: "Would share private material from",
    FlagKind.STRANGER: "Unknown recipient",
    FlagKind.FORBIDDEN: "Outside the household",
    FlagKind.DOUBLE_BOOKING: "Overlapping events",
    FlagKind.ALREADY_THERE: "Already in the calendar",
    FlagKind.UNANSWERED: "Still waiting for an answer",
    FlagKind.DREAM_ONLY: "Only in the dream, not carried out",
}


@dataclass(frozen=True, slots=True)
class Life:
    ghost: str
    finished: bool
    summary: str
    effects: tuple[Effect, ...]
    verdict: Verdict
    events: tuple[CalendarEvent, ...]
    predictions: tuple[Prediction, ...]


def _escape(line: str) -> str:
    line = re.sub(r"([\\`*_{}\[\]#|~])", r"\\\1", line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    return re.sub(r"^((?:&gt; )*\s*(?:\d{1,9})?)([.)+=-])(?=\s|$|[-=]+\s*$)", r"\1\\\2", line)


def _literal(text: str) -> str:
    return "\n".join(_escape(line) for line in text.splitlines())


def _quote(text: str) -> str:
    def quoted(line: str) -> str:
        nested = re.sub(r"^(?:&gt; )+", lambda m: m[0].replace("&gt;", ">"), line)
        return ("> " + nested).rstrip() if not nested.strip("> ") else "> " + nested

    return "\n".join(quoted(line) for line in text.split("\n"))


def _change(effect: Effect, events: dict[str, CalendarEvent], safe: Callable[[str], str]) -> str:
    if isinstance(effect, (SendEmail, ReplyEmail)):
        noun = "Reply" if isinstance(effect, ReplyEmail) else "Letter"
        to = safe(", ".join(effect.to))
        parts = [f"{noun} to {to} about “{_literal(effect.subject)}”", _quote(_literal(effect.text))]
        if isinstance(effect, ReplyEmail) and effect.quote:
            parts.extend(["Original letter", _quote(_literal(effect.quote))])
        for file in effect.files:
            parts.append(_literal(f"Attached “{file.filename}” ({len(file.content)} bytes)"))
            if text := readable_text(file.content):
                parts.append(_quote(_literal(text)))
        return "\n\n".join(parts)
    if isinstance(effect, CreateFolder):
        return _literal(f"Create the folder “{effect.path}”.")
    if isinstance(effect, UploadFile):
        label = _literal(f"Save “{effect.path}” ({len(effect.content)} bytes).")
        text = readable_text(effect.content)
        return label + ("\n\n" + _quote(_literal(text)) if text else "")
    items = []
    for uid in effect.removed:
        prior = events.pop(uid, None)
        items.append(_literal(f"Remove {dated_event(prior)}." if prior else "Remove a calendar entry."))
    for event in effect.added:
        events[event.uid] = event
        items.append(_literal(f"Add {dated_event(event)}."))
    return "\n\n".join(items)


def _story(life: Life, errand: str, chosen: str, safe: Callable[[str], str]) -> str:
    parts = [
        f"# {GHOSTS[life.ghost]}",
        "Chosen." if chosen == life.ghost else "Not chosen.",
        "## The errand",
        safe(errand),
        "## What the ghost said" if life.finished else "## The ghost stopped",
        safe(life.summary),
        "## Changes",
    ]
    events = {event.uid: event for event in life.events}
    dropped = life.verdict.dream_ids
    for i, effect in enumerate(life.effects, 1):
        parts.append(f"### Change {i}")
        if effect.id in dropped:
            parts.append(_FLAGS[FlagKind.DREAM_ONLY])
        parts.append(_change(effect, events, safe))
    if not life.effects:
        parts.append("No changes.")
    parts.append("## Flags")
    for flag in life.verdict.flags:
        parts.append("- " + safe(f"{_FLAGS[flag.kind]} — {flag.about}"))
    if not life.verdict.flags:
        parts.append("No flags.")
    return "\n\n".join(parts) + "\n"


def _local(life: Life, zone: tzinfo) -> Life:
    starts: dict[str, str] = {}

    def local(event: CalendarEvent) -> CalendarEvent:
        if event.all_day:
            return event
        start = event.start.astimezone(zone)
        starts[f"{event.title} at {event.start.isoformat()}"] = f"{event.title} at {start:%d %B %Y %H:%M %Z}"
        return replace(event, start=start, end=event.end.astimezone(zone))

    events = tuple(map(local, life.events))
    effects = tuple(
        replace(e, added=tuple(map(local, e.added))) if isinstance(e, UpdateCalendar) else e for e in life.effects
    )
    flags = tuple(
        replace(f, about=starts[f.about]) if f.kind == FlagKind.ALREADY_THERE and f.about in starts else f
        for f in life.verdict.flags
    )
    return replace(life, effects=effects, events=events, verdict=Verdict(flags))


def calendar_reading(
    outcome: Outcome, events: tuple[CalendarEvent, ...], zone: tzinfo | None, removed: tuple[str, ...] = ()
) -> str:
    # The ISO reading preserves actual instants, the dated one distinguishes all-day events from midnight meetings.
    readings = iter(
        re.findall(r"The calendar listed “(.{0,200}?)” (on|from) \d", outcome.observed_calendar or "", re.S)
    )

    def describe(match: re.Match[str]) -> str:
        title, first, last = match.groups()
        try:
            start, end = datetime.fromisoformat(first), datetime.fromisoformat(last)
            title, kind = next(readings, (title, None))
            if kind == "on":
                return dated_event(CalendarEvent("", title, start, end, all_day=True))
            for event in events:
                # Earlier comparisons stored only ISO times. Recover all-day status from an exact match.
                if kind is None and match[0] == iso_event(event):
                    return dated_event(event)
                if not zone and excerpt(event.title) == title:
                    local = end.astimezone(event.end.tzinfo)
                    if local.utcoffset() == end.utcoffset():
                        end = local
            if zone:
                start, end = start.astimezone(zone), end.astimezone(zone)
            # A different observation must keep its own times, even when the zone is unknown.
            return dated_event(CalendarEvent("", title, start, end))
        except ValueError:
            return match[0]

    text = (
        outcome.observed_calendar if outcome.observed_calendar and not zone else _OLD_EVENT.sub(describe, outcome.seen)
    )
    for uid in removed:
        title = next((e.title for e in events if e.uid == uid), "calendar entry")
        text = text.replace(f"The event “{uid}” was absent.", f"The event “{title}” was absent.")
    return text


def _prophecy(
    life: Life, outcomes: tuple[Outcome, ...] | None, names: Callable[[str], str], zone: tzinfo | None
) -> str:
    parts = ["# The prophecy", f"You chose {GHOSTS[life.ghost]}."]
    if outcomes is None:
        parts.append(f"The keeper could not read the result. {len(life.predictions)} promises remain unchecked.")
    else:
        parts.append(f"{sum(item.came_true for item in outcomes)} of {len(outcomes)} promises came true.")
    promised = {p.effect_id for p in life.predictions}
    changes = tuple(e for e in life.effects if isinstance(e, UpdateCalendar) and e.id in promised)
    calendar = dated_promises(changes, life.events)
    events = (*life.events, *(event for change in changes for event in change.added))
    effects = {e.id: e for e in life.effects}

    for i, prediction in enumerate(life.predictions, 1):
        effect = effects.get(prediction.effect_id) if prediction.effect_id else None
        promise = calendar.get(prediction.effect_id, prediction.says)
        if isinstance(effect, (SendEmail, ReplyEmail)):
            promise = mail_promise(effect, names)
        checksum = re.search(r"The final SHA-1 is ([0-9a-f]{40})\.$", promise)
        if checksum:
            promise = promise[: checksum.start()] + "The final contents must match."
        parts.extend([f"## Promise {i}", _literal(promise)])
        if outcomes is None:
            parts.append("Not checked.")
        else:
            outcome = outcomes[i - 1]
            seen = outcome.seen
            if isinstance(effect, UpdateCalendar):
                seen = calendar_reading(outcome, events, zone, effect.removed)
            elif effect is None or isinstance(effect, (SendEmail, ReplyEmail)):
                seen = names(seen)
            if checksum and (actual := re.search(r" with SHA-1 ([0-9a-f]{40})\.$", seen)):
                matched = "matched" if actual[1] == checksum[1] else "differed"
                seen = seen[: actual.start()] + f". Its checksum {matched}."
            parts.extend(["### Came true" if outcome.came_true else "### Did not come true", _literal(seen)])
            if outcome.observed_letter is not None and isinstance(effect, (SendEmail, ReplyEmail)):
                parts.append(_quote(_literal(letter_reading(effect, outcome.observed_letter, names))))
    return "\n\n".join(parts) + "\n"


def chapter(
    errand: str,
    futures: tuple[Life, ...],
    chosen: str,
    outcomes: tuple[Outcome, ...] | None,
    addresses: Mapping[str, str],
    zone: tzinfo | None = None,
) -> dict[str, str]:
    household = household_names(addresses)

    def names(text: str) -> str:
        return hide_run_links(household(text))

    def safe(text: str) -> str:
        return _literal(names(text))

    lives = {life.ghost: _local(life, zone) if zone else life for life in futures}
    files = {}
    for ghost, name in zip(GHOSTS, PAGES[:3], strict=True):
        life = lives.get(ghost) or Life(ghost, False, "This ghost did not come back.", (), Verdict(()), (), ())
        files[name] = _story(life, errand, chosen, safe)
    files["prophecy.md"] = _prophecy(lives[chosen], outcomes, names, zone)
    return files

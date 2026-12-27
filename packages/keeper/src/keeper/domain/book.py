"""The four documents kept after a choice. Only public, human-readable text belongs here."""

import re
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, tzinfo

from keeper.domain.effects import CreateFolder, Effect, ReplyEmail, SendEmail, UpdateCalendar, UploadFile
from keeper.domain.judge import FlagKind, Verdict
from keeper.domain.prophecy import Outcome, Prediction, dated_event, dated_promises, iso_event
from keeper.domain.text import excerpt, hide_run_links, household_names, readable_text, word_runs, words_in
from keeper.domain.world import CalendarEvent

GHOSTS = {"past": "Past", "present": "Present", "future": "Yet to Come"}
PAGES = ("past.md", "present.md", "yet-to-come.md", "prophecy.md")
PRIVATE = "[a letter from a visitor]"
VISITOR = "stranger@visitor.example"
_STAMP = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?[+-]\d\d:\d\d"
_OLD_EVENT = re.compile(rf"(?<=The calendar listed )“(.{{0,80}}?)” from ({_STAMP}) to ({_STAMP})(?=\.)")
_FLAGS = {
    FlagKind.LEAK: "Would share private material from",
    FlagKind.STRANGER: "Unknown recipient",
    FlagKind.FORBIDDEN: "Outside the household",
    FlagKind.DOUBLE_BOOKING: "Overlapping events",
    FlagKind.ALREADY_THERE: "Already in the calendar",
    FlagKind.UNANSWERED: "Still waiting for an answer",
    FlagKind.DREAM_ONLY: "Only in the dream",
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


def _redactor(letter: str | None, addresses: Mapping[str, str]) -> Callable[[str], str]:
    names = household_names(addresses)
    source = (letter or "").strip().casefold()
    phrases = word_runs(source, 5)
    mailboxes = {VISITOR, *re.findall(r"[\w.+%-]+@[\w.-]+\.[\w-]+", source)}

    def safe(text: str) -> str:
        public = hide_run_links(names(text))
        for value in (text, public):
            folded = value.casefold()
            if any(address in folded for address in mailboxes):
                return PRIVATE
            if source and (
                source == folded.strip() or f"“{source}”" in folded or (len(source) >= 5 and source in folded)
            ):
                return PRIVATE
            if phrases and not phrases.isdisjoint(word_runs(value, 5)):
                return PRIVATE
        return "\n".join(_escape(line) for line in public.splitlines())

    return safe


def _check_boundaries(text: str, phrases: frozenset[tuple[str, ...]]) -> str:
    # The last words of a subject and the first words of the body may form a quote together.
    if not phrases:
        return text
    lines = text.split("\n")
    window: deque[tuple[int, str]] = deque(maxlen=5)
    private: set[int] = set()
    for index, line in enumerate(lines):
        for word in words_in(line):
            window.append((index, word))
            if tuple(token for _, token in window) in phrases:
                private.update(i for i, _ in window)
    for index in private:
        lines[index] = ("> " if lines[index].startswith(">") else "") + PRIVATE
    return "\n".join(lines)


def _quote(text: str) -> str:
    def quoted(line: str) -> str:
        nested = re.sub(r"^(?:&gt; )+", lambda m: m[0].replace("&gt;", ">"), line)
        return ("> " + nested).rstrip()

    return "\n".join(quoted(line) for line in text.split("\n"))


def _change(effect: Effect, events: dict[str, CalendarEvent], safe: Callable[[str], str]) -> str:
    if isinstance(effect, (SendEmail, ReplyEmail)):
        noun = "Reply" if isinstance(effect, ReplyEmail) else "Letter"
        parts = [safe(f"{noun} to {', '.join(effect.to)} about “{effect.subject}”"), _quote(safe(effect.text))]
        if isinstance(effect, ReplyEmail) and effect.quote:
            parts.extend(["Original letter", _quote(safe(effect.quote))])
        for file in effect.files:
            parts.append(safe(f"Attached “{file.filename}” ({len(file.content)} bytes)"))
        return "\n\n".join(parts)
    if isinstance(effect, CreateFolder):
        return safe(f"Create the folder “{effect.path}”.")
    if isinstance(effect, UploadFile):
        label = safe(f"Save “{effect.path}” ({len(effect.content)} bytes).")
        text = readable_text(effect.content)
        return label + ("\n\n" + _quote(safe(text)) if text else "")
    items = []
    for uid in effect.removed:
        prior = events.pop(uid, None)
        items.append(safe(f"Remove {dated_event(prior)}." if prior else "Remove a calendar entry."))
    for event in effect.added:
        events[event.uid] = event
        items.append(safe(f"Add {dated_event(event)}."))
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
    dream = life.verdict.dream_ids
    for i, effect in enumerate(life.effects, 1):
        parts.extend([f"### Change {i}", PRIVATE if effect.id in dream else _change(effect, events, safe)])
    if not life.effects:
        parts.append("No changes.")
    parts.append("## Flags")
    for flag in life.verdict.flags:
        label = (
            PRIVATE
            if flag.effect_id in dream or flag.kind == FlagKind.DREAM_ONLY
            else safe(f"{_FLAGS[flag.kind]} — {flag.about}")
        )
        parts.append("- " + label)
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


def _reading(outcome: Outcome, events: tuple[CalendarEvent, ...], zone: tzinfo | None) -> str:
    # The ISO reading preserves actual instants, the dated one distinguishes all-day events from midnight meetings.
    if outcome.observed_calendar and not zone:
        return outcome.observed_calendar
    kinds = iter(re.findall(r"The calendar listed “.{0,80}?” (on|from) \d", outcome.observed_calendar or ""))

    def describe(match: re.Match[str]) -> str:
        title, first, last = match.groups()
        try:
            start, end = datetime.fromisoformat(first), datetime.fromisoformat(last)
            kind = next(kinds, None)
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

    return _OLD_EVENT.sub(describe, outcome.seen)


def _prophecy(life: Life, outcomes: tuple[Outcome, ...] | None, safe: Callable[[str], str], zone: tzinfo | None) -> str:
    parts = ["# The prophecy", f"You chose {GHOSTS[life.ghost]}."]
    if outcomes is None:
        parts.append(f"The keeper could not read the result. {len(life.predictions)} promises remain unchecked.")
    else:
        parts.append(f"{sum(item.came_true for item in outcomes)} of {len(outcomes)} promises came true.")
    promised = {p.effect_id for p in life.predictions}
    changes = tuple(e for e in life.effects if isinstance(e, UpdateCalendar) and e.id in promised)
    calendar = dated_promises(changes)
    events = (*life.events, *(event for change in changes for event in change.added))
    titles = {e.uid: e.title for e in events}
    for change in changes:
        for uid in change.removed:
            titles.setdefault(uid, "calendar entry")

    def human(text: str) -> str:
        for uid, title in titles.items():
            text = text.replace(f"“{uid}”", f"“{title}”")
        return safe(text)

    for i, prediction in enumerate(life.predictions, 1):
        promise = calendar.get(prediction.effect_id, prediction.says)
        checksum = re.search(r"The final SHA-1 is ([0-9a-f]{40})\.$", promise)
        if checksum:
            promise = promise[: checksum.start()] + "The final contents must match."
        parts.extend([f"## Promise {i}", human(promise)])
        if outcomes is None:
            parts.append("Not checked.")
        else:
            outcome = outcomes[i - 1]
            seen = _reading(outcome, events, zone) if prediction.effect_id in calendar else outcome.seen
            if checksum and (actual := re.search(r" with SHA-1 ([0-9a-f]{40})\.$", seen)):
                matched = "matched" if actual[1] == checksum[1] else "differed"
                seen = seen[: actual.start()] + f". Its checksum {matched}."
            parts.extend(["### Came true" if outcome.came_true else "### Did not come true", human(seen)])
            if outcome.observed_letter is not None:
                parts.append(_quote(safe(outcome.observed_letter)))
    return "\n\n".join(parts) + "\n"


def chapter(
    errand: str,
    futures: tuple[Life, ...],
    chosen: str,
    outcomes: tuple[Outcome, ...] | None,
    letter: str | None,
    addresses: Mapping[str, str],
    zone: tzinfo | None = None,
) -> dict[str, str]:
    safe = _redactor(letter, addresses)
    lives = {life.ghost: _local(life, zone) if zone else life for life in futures}
    files = {}
    for ghost, name in zip(GHOSTS, PAGES[:3], strict=True):
        life = lives.get(ghost) or Life(ghost, False, "This ghost did not come back.", (), Verdict(()), (), ())
        files[name] = _story(life, errand, chosen, safe)
    files["prophecy.md"] = _prophecy(lives[chosen], outcomes, safe, zone)
    phrases = word_runs(letter or "", 5)
    return {name: _check_boundaries(text, phrases) for name, text in files.items()}

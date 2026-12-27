import re
from collections.abc import Iterable
from datetime import UTC

from keeper.domain.effects import Effect, UpdateCalendar
from keeper.domain.world import CalendarEvent

_MOVE = re.compile(r"\b(?:move|remove|reschedule|postpone|delete|cancel|shift)\b")
_UNCERTAIN = re.compile(r"\b(?:not|never|no|without|keep|unless|avoid|if|whether|should)\b|n['\u2019]t\b")
_FILLER = re.compile(
    r"an|the|my|our|your|please|of|start|beginning|end|years?|new|eve|nye|days?|weeks?|months?|weekend|"
    r"morning|afternoon|evening|"
    r"night|today|tomorrow|tonight|this|next|last|noon|midnight|hours?|minutes?|quarters?|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"mon|tues?|wed|thu|thurs|fri|sat|sun|january|february|march|april|may|june|july|august|september|october|"
    r"november|december|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec"
)
_BOUNDARY = re.compile(r"\b(?:to|on|at|from|for|by|until|before|after|and|then|instead)\b")


def _meeting_name(text: str) -> tuple[str, ...]:
    # A participant or a date alone does not identify a meeting.
    subject = text.casefold().partition(" with ")[0]
    return tuple(m[0] for m in re.finditer(r"\b[^\W\d_]{2,}\b", subject) if not _FILLER.fullmatch(m[0]))


def permits_removal(
    errand: str, title: str, events: Iterable[CalendarEvent] = (), contact_names: Iterable[str] = ()
) -> bool:
    name = _meeting_name(title)
    people = {word for person in contact_names for word in _meeting_name(person)}
    if not set(name).difference(people) or sum(_meeting_name(e.title) == name for e in events) > 1:
        return False
    for clause in re.split(r"[.;!?,\n]|\bbut\b", errand.casefold()):
        if _UNCERTAIN.search(clause) or not (verb := _MOVE.search(clause)):
            continue
        # Match the object of the request, excluding the person asked and the destination.
        subject = _BOUNDARY.split(clause[verb.end() :], maxsplit=1)[0].strip()
        if _meeting_name(subject) != name:
            continue
        participant = subject.partition(" with ")[2]
        if not participant or participant == title.casefold().partition(" with ")[2]:
            return True
    return False


def overlaps(first: CalendarEvent, second: CalendarEvent) -> bool:
    start = max(first.start.astimezone(UTC), second.start.astimezone(UTC))
    end = min(first.end.astimezone(UTC), second.end.astimezone(UTC))
    return start < end


def overlapping_additions(event: CalendarEvent, changes: Iterable[Effect]) -> tuple[str, ...]:
    additions: dict[str, CalendarEvent] = {}
    for change in changes:
        if isinstance(change, UpdateCalendar):
            for uid in change.removed:
                additions.pop(uid, None)
            additions.update((added.uid, added) for added in change.added)
    return tuple(uid for uid, added in additions.items() if uid != event.uid and overlaps(added, event))


def matching_title(title: str, events: Iterable[CalendarEvent]) -> str | None:
    proposed = "".join(title.casefold().split())
    for event in events:
        existing = "".join(event.title.casefold().split())
        if len(existing) >= 4 and existing in proposed:
            return event.title
    return None

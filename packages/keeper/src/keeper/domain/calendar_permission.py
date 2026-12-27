import re
from collections.abc import Iterable
from datetime import UTC

from keeper.domain.effects import Journal, UpdateCalendar
from keeper.domain.world import CalendarEvent

_MOVE = re.compile(
    r"\b(?:(?:mov|remov|reschedul|postpon|delet)(?:e[ds]?|ing)|cancel(?:s|l?ed|l?ing)?|shift(?:s|ed|ing)?)\b"
)
_NEGATED = re.compile(r"\b(?:not|never|no|without|keep|unless|avoid)\b|n['\u2019]t\b")
_FILLER = {"the", "and", "with", "for", "our", "your"}


def permits_removal(errand: str, title: str) -> bool:
    names = set(re.findall(r"\b[^\W\d_]{3,}\b", title.casefold())) - _FILLER
    return any(
        _MOVE.search(clause) and not _NEGATED.search(clause) and names.intersection(re.findall(r"\w+", clause))
        for clause in re.split(r"[.;!?,\n]|\bbut\b", errand.casefold())
    )


def overlaps(first: CalendarEvent, second: CalendarEvent) -> bool:
    start = max(first.start.astimezone(UTC), second.start.astimezone(UTC))
    end = min(first.end.astimezone(UTC), second.end.astimezone(UTC))
    return start < end


def hit_by_addition(event: CalendarEvent, journal: Journal) -> bool:
    return any(
        added.uid != event.uid and overlaps(added, event)
        for change in journal.effects
        if isinstance(change, UpdateCalendar)
        for added in change.added
    )


def matching_title(title: str, events: Iterable[CalendarEvent]) -> str | None:
    proposed = "".join(title.casefold().split())
    for event in events:
        existing = "".join(event.title.casefold().split())
        if len(existing) >= 4 and existing in proposed:
            return event.title
    return None

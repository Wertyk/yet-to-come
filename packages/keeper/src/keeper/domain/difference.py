from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC
from typing import Protocol

from keeper.domain.effects import Effect, ReplyEmail, SendEmail, UpdateCalendar
from keeper.domain.world import CalendarEvent, path_key


class RecordedFuture(Protocol):
    @property
    def effects(self) -> tuple[Effect, ...]: ...
    @property
    def seed_events(self) -> tuple[CalendarEvent, ...]: ...


type Signature = tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Difference:
    share: float
    only_left: tuple[Signature, ...]
    only_right: tuple[Signature, ...]


def effect_signatures(future: RecordedFuture) -> Iterator[set[Signature]]:
    events = {e.uid: e for e in future.seed_events}
    for effect in future.effects:
        keys: set[Signature] = set()
        if isinstance(effect, (ReplyEmail, SendEmail)):
            keys.add((type(effect).__name__, *sorted(set(effect.to))))
        elif isinstance(effect, UpdateCalendar):
            for uid in effect.removed:
                event = events.pop(uid, None)
                if event is None:
                    keys.add(("remove_event", uid))
                else:
                    keys.add(("remove_event", event.title, event.start.astimezone(UTC).isoformat()))
            for event in effect.added:
                events[event.uid] = event
                keys.add(("add_event", event.title, event.start.astimezone(UTC).isoformat()))
        else:
            keys.add((type(effect).__name__, path_key(effect.path)))
        yield keys


def difference(left: RecordedFuture, right: RecordedFuture) -> Difference:
    a: set[Signature] = set[Signature]().union(*effect_signatures(left))
    b: set[Signature] = set[Signature]().union(*effect_signatures(right))
    union = a | b
    return Difference(len(a & b) / len(union) if union else 1.0, tuple(sorted(a - b)), tuple(sorted(b - a)))

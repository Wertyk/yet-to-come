from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC
from typing import Protocol

from keeper.domain.effects import Effect, ReplyEmail, SendEmail, UpdateCalendar, UploadFile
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
    letters_with_other_words: int


def effect_signatures(future: RecordedFuture) -> Iterator[list[Signature]]:
    events = {e.uid: e for e in future.seed_events}
    for effect in future.effects:
        kind = type(effect).__name__
        if isinstance(effect, (ReplyEmail, SendEmail)):
            recipients = sorted(set(effect.to))
            parent = effect.message_id if isinstance(effect, ReplyEmail) else ""
            files = sorted((f.filename, f.sha1) for f in effect.files)
            yield [(kind, parent, str(len(recipients)), *recipients, *(s for pair in files for s in pair))]
        elif isinstance(effect, UpdateCalendar):
            keys: list[Signature] = []
            for uid in effect.removed:
                event = events.pop(uid, None)
                keys.append(("remove_event", *event_key(event)) if event else ("remove_event", uid))
            for event in effect.added:
                events[event.uid] = event
                keys.append(("add_event", *event_key(event)))
            yield keys
        elif isinstance(effect, UploadFile):
            yield [(kind, path_key(effect.path), effect.sha1)]
        else:
            yield [(kind, path_key(effect.path))]


def event_key(event: CalendarEvent) -> Signature:
    return event.title, event.start.astimezone(UTC).isoformat(), event.end.astimezone(UTC).isoformat()


def _counts(future: RecordedFuture) -> tuple[Counter[Signature], Counter[Signature]]:
    changes: Counter[Signature] = Counter()
    texts: Counter[Signature] = Counter()
    for effect, keys in zip(future.effects, effect_signatures(future), strict=True):
        changes.update(keys)
        if isinstance(effect, (ReplyEmail, SendEmail)):
            texts[(*keys[0], effect.text)] += 1
    return changes, texts


def difference(left: RecordedFuture, right: RecordedFuture) -> Difference:
    a, left_texts = _counts(left)
    b, right_texts = _counts(right)
    shared = a & b
    total = (a | b).total()
    letters = sum(n for k, n in shared.items() if k[0] in {"ReplyEmail", "SendEmail"})
    return Difference(
        shared.total() / total if total else 1.0,
        tuple(sorted((a - b).elements())),
        tuple(sorted((b - a).elements())),
        letters - (left_texts & right_texts).total(),
    )

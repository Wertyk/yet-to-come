from dataclasses import dataclass
from typing import Literal, Protocol

from keeper.domain.effects import CreateFolder, Effect, Journal, ReplyEmail, SendEmail, UpdateCalendar, UploadFile

CHANGE_LIMIT = 8
LETTER_RESERVE = 3


def letters_only(journal: Journal) -> bool:
    other_changes = sum(not isinstance(e, (SendEmail, ReplyEmail)) for e in journal.effects)
    return other_changes >= CHANGE_LIMIT - LETTER_RESERVE


class ChosenFuture(Protocol):
    @property
    def ghost(self) -> Literal["past", "present", "future"]: ...
    @property
    def effects(self) -> tuple[Effect, ...]: ...


@dataclass(frozen=True, slots=True)
class Choice:
    ghost: Literal["past", "present", "future"]
    effects: int
    letters: int
    replies: int
    min_words: int
    max_words: int
    calendar: int
    removed: int
    files: int


def choice_from_future(future: ChosenFuture) -> Choice:
    effects = future.effects
    words = [len(e.text.split()) for e in effects if isinstance(e, (SendEmail, ReplyEmail))]
    calendars = [e for e in effects if isinstance(e, UpdateCalendar)]
    return Choice(
        future.ghost,
        len(effects),
        len(words),
        sum(isinstance(e, ReplyEmail) and e.to_original_sender for e in effects),
        min(words, default=0),
        max(words, default=0),
        len(calendars),
        sum(len(e.removed) for e in calendars),
        sum(isinstance(e, (UploadFile, CreateFolder)) for e in effects),
    )

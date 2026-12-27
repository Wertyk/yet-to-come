from dataclasses import dataclass
from hashlib import sha1

from keeper.domain.world import CalendarEvent, bare_address, check_path


def reply_subject(parent_subject: str) -> str:
    return parent_subject if parent_subject[:3].casefold() == "re:" else f"Re: {parent_subject}"


@dataclass(frozen=True, slots=True)
class OutgoingFile:
    filename: str
    content_type: str
    content: bytes

    def __post_init__(self) -> None:
        if "/" in self.filename:
            raise ValueError(f"Expected a single filename, got {self.filename!r}")
        check_path(self.filename)

    @property
    def sha1(self) -> str:
        return sha1(self.content, usedforsecurity=False).hexdigest()


@dataclass(frozen=True, slots=True)
class SendEmail:
    id: str
    to: tuple[str, ...]
    subject: str
    text: str
    files: tuple[OutgoingFile, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "to", tuple(bare_address(address) for address in self.to))


@dataclass(frozen=True, slots=True)
class ReplyEmail:
    id: str
    message_id: str
    to: tuple[str, ...]
    subject: str
    text: str
    files: tuple[OutgoingFile, ...] = ()
    quote: str | None = None
    to_original_sender: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "to", tuple(bare_address(address) for address in self.to))


def writes_to_others(letter: SendEmail | ReplyEmail, owner: str) -> bool:
    return any(address != owner for address in letter.to)


@dataclass(frozen=True, slots=True)
class CreateFolder:
    id: str
    path: str

    def __post_init__(self) -> None:
        check_path(self.path)


@dataclass(frozen=True, slots=True)
class UploadFile:
    id: str
    path: str
    content: bytes

    def __post_init__(self) -> None:
        check_path(self.path)

    @property
    def sha1(self) -> str:
        return sha1(self.content, usedforsecurity=False).hexdigest()


@dataclass(frozen=True, slots=True)
class UpdateCalendar:
    id: str
    added: tuple[CalendarEvent, ...] = ()
    removed: tuple[str, ...] = ()
    # A removal outside the errand needs at least one of these overlapping additions to survive.
    requires_overlap: tuple[str, ...] = ()

    def changes(self) -> dict[str, CalendarEvent | None]:
        """Return the last change to each UID. Removals precede additions."""
        changes: dict[str, CalendarEvent | None] = {uid: None for uid in self.removed}
        changes.update((event.uid, event) for event in self.added)
        return changes


type Effect = SendEmail | ReplyEmail | CreateFolder | UploadFile | UpdateCalendar


@dataclass(frozen=True, slots=True)
class Journal:
    effects: tuple[Effect, ...] = ()

    def __post_init__(self) -> None:
        seen: set[str] = set()
        for effect in self.effects:
            if effect.id in seen:
                raise ValueError(f"Duplicate effect id {effect.id!r}")
            seen.add(effect.id)

    def add(self, effect: Effect) -> Journal:
        return Journal((*self.effects, effect))

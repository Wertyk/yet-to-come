from dataclasses import dataclass
from hashlib import sha1

from keeper.domain.world import CalendarEvent, bare_address, check_path


@dataclass(frozen=True, slots=True)
class OutgoingFile:
    filename: str
    content_type: str
    content: bytes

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

    def __post_init__(self) -> None:
        object.__setattr__(self, "to", tuple(bare_address(address) for address in self.to))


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


@dataclass(frozen=True, slots=True)
class UpdateCalendar:
    id: str
    added: tuple[CalendarEvent, ...] = ()
    removed: tuple[str, ...] = ()


type Effect = SendEmail | ReplyEmail | CreateFolder | UploadFile | UpdateCalendar


@dataclass(frozen=True, slots=True)
class Journal:
    effects: tuple[Effect, ...] = ()

    def add(self, effect: Effect) -> Journal:
        if any(previous.id == effect.id for previous in self.effects):
            raise ValueError(f"Duplicate effect id {effect.id!r}")
        return Journal((*self.effects, effect))

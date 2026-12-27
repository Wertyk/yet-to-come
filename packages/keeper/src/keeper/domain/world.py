import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.errors import HeaderParseError
from email.headerregistry import Address
from enum import StrEnum
from hashlib import sha256
from json import dumps


class Origin(StrEnum):
    REAL = "real"
    DREAM = "dream"


def bare_address(address: str) -> str:
    try:
        mailbox = Address(addr_spec=address)
    except HeaderParseError, ValueError:
        raise ValueError("Expected a single bare address") from None
    if not mailbox.username or not mailbox.domain:
        raise ValueError("Expected a single bare address")
    return mailbox.addr_spec.casefold()


def check_path(path: str) -> None:
    parts = path.split("/")
    if (
        re.match(r"[A-Za-z]:/", path)
        or "\\" in path
        or not path.isprintable()
        or any(ord(char) > 0xFFFF for char in path)
        or any(part in {"", ".", ".."} or part != part.strip() for part in parts)
    ):
        raise ValueError(f"Expected a relative Box path, got {path!r}")


def path_key(path: str) -> str:
    """Box compares names without case and preserves their original spelling."""
    return path.casefold()


def _require_aware(moment: datetime) -> None:
    if moment.utcoffset() is None:
        raise ValueError("Expected a timezone-aware datetime")


@dataclass(frozen=True, slots=True)
class Attachment:
    id: str
    filename: str
    content_type: str
    sha1: str
    size: int
    content: bytes | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class Message:
    id: str
    thread_id: str
    sender: str
    to: tuple[str, ...]
    subject: str
    text: str
    received_at: datetime
    attachments: tuple[Attachment, ...] = ()
    origin: Origin = Origin.REAL
    full_text: str | None = None

    @property
    def quoted_text(self) -> str:
        return self.full_text if self.full_text is not None else self.text

    def __post_init__(self) -> None:
        _require_aware(self.received_at)
        object.__setattr__(self, "sender", bare_address(self.sender))
        object.__setattr__(self, "to", tuple(bare_address(address) for address in self.to))


@dataclass(frozen=True, slots=True)
class StoredFile:
    id: str
    path: str
    sha1: str
    size: int
    content: bytes | None = field(default=None, repr=False, compare=False)
    etag: str | None = None

    def __post_init__(self) -> None:
        check_path(self.path)


@dataclass(frozen=True, slots=True)
class PrivateText:
    path: str
    sha1: str
    text: str

    def __post_init__(self) -> None:
        check_path(self.path)


@dataclass(frozen=True, slots=True)
class CalendarEvent:
    uid: str
    title: str
    start: datetime
    end: datetime
    all_day: bool = False

    def __post_init__(self) -> None:
        _require_aware(self.start)
        _require_aware(self.end)
        if self.end.astimezone(UTC) < self.start.astimezone(UTC):
            raise ValueError("Event end precedes its start")


@dataclass(frozen=True, slots=True)
class World:
    owner: str
    now: datetime
    messages: tuple[Message, ...]
    files: tuple[StoredFile, ...]
    folders: tuple[str, ...]
    events: tuple[CalendarEvent, ...]
    contacts: frozenset[str]
    private: tuple[PrivateText, ...]
    calendar_source: bytes | None = None
    contact_names: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        _require_aware(self.now)
        object.__setattr__(self, "owner", bare_address(self.owner))
        object.__setattr__(self, "contacts", frozenset(bare_address(address) for address in self.contacts))
        for folder in self.folders:
            check_path(folder)

    def fingerprint(self) -> str:
        snapshot = {
            "owner": self.owner,
            "contacts": sorted(self.contacts),
            "private": sorted((path_key(p.path), p.sha1) for p in self.private),
            "messages": sorted(
                (
                    m.id,
                    m.sender,
                    sorted(m.to),
                    m.subject,
                    m.text,
                    m.quoted_text,
                    m.received_at.astimezone(UTC).isoformat(),
                    sorted((a.filename, a.sha1, a.size) for a in m.attachments),
                )
                for m in self.messages
                if m.origin == Origin.REAL
            ),
            "files": sorted((path_key(f.path), f.sha1, f.size) for f in self.files),
            "folders": sorted(path_key(path) for path in self.folders),
            "events": sorted(
                (e.uid, e.title, e.start.astimezone(UTC).isoformat(), e.end.astimezone(UTC).isoformat(), e.all_day)
                for e in self.events
            ),
        }
        encoded = dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return sha256(encoded).hexdigest()

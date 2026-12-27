import asyncio
import csv
from dataclasses import dataclass
from datetime import datetime
from email.utils import parseaddr

from keeper.application.errors import RepeatingEvents
from keeper.application.ports import CalendarCodec, FileReader, MailboxReader
from keeper.domain.book import VISITOR
from keeper.domain.text import readable_text
from keeper.domain.world import CalendarEvent, Message, Origin, PrivateText, StoredFile, World, bare_address, path_key

CALENDAR = "calendar.ics"
VISITOR_SUBJECT = "A letter slipped under the door"


def check_letter(letter: str | None) -> None:
    if letter is not None and (not isinstance(letter, str) or not 1 <= len(letter) <= 1000):
        raise ValueError("A visitor's letter must contain 1 to 1000 characters.")


def _contacts(content: bytes) -> frozenset[str]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("Could not read Contacts.csv. Expected UTF-8 name,address rows.") from None
    rows = csv.reader(text.splitlines(keepends=True), strict=True)
    number = 1
    try:
        if next(rows, []) != ["name", "address"]:
            raise ValueError
        addresses = set()
        number = 2
        for _, address in rows:
            addresses.add(bare_address(parseaddr(address)[1]))
            number = rows.line_num + 1
        return frozenset(addresses)
    except ValueError, csv.Error:
        raise ValueError(f"Could not read Contacts.csv row {number}. Expected name,address with one mailbox.") from None


@dataclass(frozen=True, slots=True)
class Inbox:
    now: datetime
    messages: tuple[Message, ...]
    files: tuple[StoredFile, ...]
    events: tuple[CalendarEvent, ...]


class LoadWorld:
    def __init__(
        self, mail: MailboxReader, files: FileReader, calendar: CalendarCodec, owner: str, now: datetime
    ) -> None:
        self.mail = mail
        self.files = files
        self.calendar = calendar
        self.owner = owner
        self.now = now

    async def inbox(self) -> Inbox:
        messages, files = await asyncio.gather(self.mail.messages(), self.files.files())
        calendar = next((f for f in files if path_key(f.path) == CALENDAR), None)
        events = self.calendar.parse(await self.files.read(calendar.path)) if calendar else ()
        return Inbox(self.now, tuple(messages), tuple(files), events)

    async def __call__(self, letter: str | None = None) -> World:
        check_letter(letter)
        letters, files, folders = await asyncio.gather(self.mail.messages(), self.files.files(), self.files.folders())
        messages = tuple(letters)
        needed = [
            file
            for file in files
            if path_key(file.path) in {CALENDAR, "contacts.csv"} or path_key(file.path).startswith("private/")
        ]

        async def read(file: StoredFile) -> bytes:
            try:
                return await self.files.read(file.path)
            except Exception:
                raise ValueError(f"Could not read {file.path}.") from None

        contents = await asyncio.gather(*(read(file) for file in needed))
        calendar_source = None
        events = ()
        contacts: frozenset[str] = frozenset()
        private: list[PrivateText] = []
        for file, content in zip(needed, contents, strict=True):
            path = path_key(file.path)
            if path == CALENDAR:
                try:
                    events = self.calendar.parse(content)
                    calendar_source = content
                except RepeatingEvents:
                    raise
                except Exception:
                    raise ValueError("Could not read calendar.ics.") from None
            elif path == "contacts.csv":
                contacts = _contacts(content)
            else:
                private.append(PrivateText(file.path, file.sha1, readable_text(content) or ""))
        if letter is not None:
            visitor = Message(
                "visitor-letter",
                "visitor-letter",
                VISITOR,
                (self.owner,),
                VISITOR_SUBJECT,
                letter,
                self.now,
                origin=Origin.DREAM,
            )
            messages = (*messages, visitor)
        return World(
            self.owner,
            self.now,
            messages,
            tuple(files),
            tuple(folders),
            events,
            contacts,
            tuple(private),
            calendar_source,
        )

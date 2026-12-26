import asyncio
import csv
from datetime import datetime

from keeper.application.errors import RepeatingEvents
from keeper.application.ports import CalendarCodec, FileReader, MailboxReader
from keeper.domain.text import readable_text
from keeper.domain.world import Message, Origin, PrivateText, StoredFile, World, bare_address, path_key

CALENDAR = "calendar.ics"


def check_letter(letter: str | None) -> None:
    if letter is not None and (not isinstance(letter, str) or not 1 <= len(letter) <= 1000):
        raise ValueError("A visitor's letter must contain 1 to 1000 characters.")


def _contacts(content: bytes) -> frozenset[str]:
    rows = csv.reader(content.decode("utf-8-sig").splitlines(keepends=True), strict=True)
    if next(rows, []) != ["name", "address"]:
        raise ValueError("Expected a name,address header.")
    return frozenset(bare_address(address) for _, address in rows)


class LoadWorld:
    def __init__(
        self, mail: MailboxReader, files: FileReader, calendar: CalendarCodec, owner: str, now: datetime
    ) -> None:
        self.mail = mail
        self.files = files
        self.calendar = calendar
        self.owner = owner
        self.now = now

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
            except Exception as error:
                raise ValueError(f"Could not read {file.path}.") from error

        contents = await asyncio.gather(*(read(file) for file in needed))
        events = ()
        contacts: frozenset[str] = frozenset()
        private: list[PrivateText] = []
        for file, content in zip(needed, contents, strict=True):
            path = path_key(file.path)
            if path == CALENDAR:
                try:
                    events = self.calendar.parse(content)
                except RepeatingEvents:
                    raise
                except Exception as error:
                    raise ValueError("Could not read calendar.ics.") from error
            elif path == "contacts.csv":
                try:
                    contacts = _contacts(content)
                except (ValueError, csv.Error) as error:
                    raise ValueError("Could not read Contacts.csv. Expected name,address rows.") from error
            else:
                private.append(PrivateText(file.path, file.sha1, readable_text(content) or ""))
        if letter is not None:
            visitor = Message(
                "visitor-letter",
                "visitor-letter",
                "stranger@visitor.example",
                (self.owner,),
                "A letter slipped under the door",
                letter,
                self.now,
                origin=Origin.DREAM,
            )
            messages = (*messages, visitor)
        return World(self.owner, self.now, messages, tuple(files), tuple(folders), events, contacts, tuple(private))

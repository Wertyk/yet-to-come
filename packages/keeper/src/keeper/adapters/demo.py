import asyncio
from collections.abc import Callable
from datetime import datetime
from hashlib import sha1
from mimetypes import types_map
from pathlib import Path
from zoneinfo import ZoneInfo

import aiosqlite
from pydantic import AwareDatetime, BaseModel, Field, TypeAdapter

from keeper.application.errors import DeliveryUnknown
from keeper.application.ports import Baseline
from keeper.domain.choices import Choice
from keeper.domain.effects import ReplyEmail, SendEmail, reply_subject
from keeper.domain.prophecy import SentMessage
from keeper.domain.world import Attachment, Message, StoredFile, check_path, path_key


class SeedLetter(BaseModel):
    sender: str = Field(alias="from")
    to: str
    sent_at: AwareDatetime
    subject: str
    text: str
    attachments: tuple[str, ...] = ()
    answers: int | None = Field(default=None, ge=1)


class SeedWorld(BaseModel):
    version: int = Field(ge=1)
    owner: str
    now: AwareDatetime
    zone: str
    letters: tuple[SeedLetter, ...]


def _digest(content: bytes) -> str:
    return sha1(content, usedforsecurity=False).hexdigest()


def _fill(data: bytes, addresses: dict[str, str]) -> bytes:
    for role, address in addresses.items():
        data = data.replace(("{" + role + "}").encode(), address.encode())
    return data


def _body(text: str, parent: Message | None) -> str:
    body = text + "\n\n--\nSent via AgentMail"
    if parent:
        quoted = "\n".join("> " + line for line in parent.quoted_text.splitlines())
        body += f"\n\nOn {parent.received_at:%b %d}, {parent.sender} wrote:\n{quoted}"
    return body


class MailboxReader:
    def __init__(self) -> None:
        self.seed: list[Message] = []
        self.parts: dict[tuple[str, str], bytes] = {}
        self.sent: list[tuple[datetime, SentMessage]] = []

    async def messages(self) -> tuple[Message, ...]:
        return tuple(self.seed)

    async def attachment(self, message_id: str, attachment_id: str) -> bytes:
        return self.parts[message_id, attachment_id]

    async def snapshot(self) -> Baseline:
        return Baseline(None, frozenset(m.id for _, m in self.sent))

    async def sent_since(
        self, moment: datetime | None, exclude: frozenset[str] = frozenset()
    ) -> tuple[SentMessage, ...]:
        return tuple(m for stamp, m in self.sent if m.id not in exclude and (moment is None or stamp >= moment))

    async def find_sent(
        self, label: str, exclude: frozenset[str] = frozenset(), since: datetime | None = None
    ) -> SentMessage | None:
        return next((m for m in await self.sent_since(since, exclude) if m.label == label), None)


async def _record[T](
    db: aiosqlite.Connection | None, sql: str, values: tuple[object, ...], apply: Callable[[], T]
) -> T:
    if db is None:
        return apply()

    async def write() -> T:
        async with db.execute(sql, values):
            return apply()

    # A timeout between the durable write and its receipt must leave the observable service consistent.
    task = asyncio.create_task(write())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


class MailboxWriter:
    def __init__(self, mail: MailboxReader, now: datetime) -> None:
        self.mail = mail
        self.now = now
        self.db: aiosqlite.Connection | None = None

    async def _post(self, email: SendEmail | ReplyEmail, label: str, parent: Message | None) -> str:
        mid = f"sent-{len(self.mail.sent) + 1}"
        sent = SentMessage(
            mid,
            email.to,
            reply_subject(parent.subject) if parent else email.subject,
            _body(email.text, parent),
            label,
            tuple((f.filename, len(f.content)) for f in email.files),
            parent.id if parent else None,
        )
        await _record(
            self.db,
            "INSERT INTO demo_sent(stamp, data) VALUES (?,?)",
            (self.now.isoformat(), TypeAdapter(SentMessage).dump_json(sent)),
            lambda: self.mail.sent.append((self.now, sent)),
        )
        return mid

    async def send(self, email: SendEmail, label: str) -> str:
        return await self._post(email, label, None)

    async def reply(self, email: ReplyEmail, label: str) -> str:
        parent = next(m for m in self.mail.seed if m.id == email.message_id)
        return await self._post(email, label, parent)


class FileReader:
    def __init__(self) -> None:
        self.contents: dict[str, tuple[str, bytes]] = {}
        self.directories: dict[str, str] = {}
        self.write_lock = asyncio.Lock()

    async def files(self) -> tuple[StoredFile, ...]:
        return tuple(
            StoredFile(key, path, _digest(data), len(data)) for key, (path, data) in sorted(self.contents.items())
        )

    async def folders(self) -> tuple[str, ...]:
        return tuple(sorted(self.directories.values(), key=path_key))

    async def read(self, path: str) -> bytes:
        return self.contents[path_key(path)][1]


class FileWriter:
    def __init__(self, reader: FileReader, db: aiosqlite.Connection | None = None, run_id: str = "") -> None:
        self.reader = reader
        self.db = db
        self.run_id = run_id

    def _folder(self, path: str) -> None:
        parent = ""
        for part in path.split("/"):
            name = parent + part
            key = path_key(name)
            if key in self.reader.contents:
                raise ValueError("A file occupies the folder path.")
            parent = self.reader.directories.setdefault(key, name) + "/"

    async def _store[T](self, path: str, content: bytes | None, apply: Callable[[], T]) -> T:
        check_path(path)
        # Check all parents before installing either the durable record or its in-memory view.
        parts = path.split("/")
        if any(path_key("/".join(parts[:i])) in self.reader.contents for i in range(1, len(parts))):
            raise ValueError("A file occupies a parent folder path.")
        return await _record(
            self.db,
            "INSERT OR REPLACE INTO demo_items(run_id,key,path,content) VALUES (?,?,?,?)",
            (self.run_id, path_key(path), path, content),
            apply,
        )

    async def create_folder(self, path: str) -> None:
        key = path_key(path)
        if key in self.reader.contents:
            raise ValueError("A file occupies the folder path.")
        path = self.reader.directories.get(key, path)
        await self._store(path, None, lambda: self._folder(path))

    async def put_if_unchanged(self, path: str, content: bytes, previous_sha1: str | None) -> StoredFile:
        # Writers share the same folder, and saving its durable record can suspend.
        async with self.reader.write_lock:
            current = self.reader.contents.get(path_key(path))
            if current is not None and current[1] != content and _digest(current[1]) != previous_sha1:
                raise DeliveryUnknown("The file changed before the upload.")
            return await self._put(path, content)

    async def put(self, path: str, content: bytes) -> StoredFile:
        async with self.reader.write_lock:
            return await self._put(path, content)

    async def _put(self, path: str, content: bytes) -> StoredFile:
        key = path_key(path)
        if key in self.reader.directories:
            raise ValueError("A directory occupies the file path.")
        parent, _, name = path.rpartition("/")
        if parent:
            path = self.reader.directories.get(path_key(parent), parent) + "/" + name
        path = self.reader.contents.get(key, (path, b""))[0]

        def install() -> StoredFile:
            if parent:
                self._folder(parent)
            self.reader.contents[key] = (path, content)
            return StoredFile(key, path, _digest(content), len(content))

        return await self._store(path, content, install)


class Demo:
    def __init__(self, root: Path, addresses: dict[str, str]) -> None:
        seed = SeedWorld.model_validate_json(_fill((root / "world.json").read_bytes(), addresses))
        self.version = seed.version
        self.now = seed.now.astimezone(ZoneInfo(seed.zone))
        self.owner = seed.owner
        self.choices = TypeAdapter(tuple[Choice, ...]).validate_json(
            (root / "choices.json").read_bytes(), extra="forbid"
        )
        self.mail = MailboxReader()
        self.post = MailboxWriter(self.mail, self.now)
        self.files = FileReader()
        self.runs: dict[str, FileReader] = {}
        tree = root / "files"
        for item in tree.rglob("*"):
            path = item.relative_to(tree).as_posix()
            if item.is_dir():
                self.files.directories[path_key(path)] = path
            else:
                self.files.contents[path_key(path)] = path, _fill(item.read_bytes(), addresses)
        for i, letter in enumerate(seed.letters, 1):
            mid = f"seed-{i}"
            parent = self.mail.seed[letter.answers - 1] if letter.answers else None
            attachments = []
            for name in letter.attachments:
                check_path(name)
                path = root / "files_attached" / name
                data = _fill(path.read_bytes(), addresses)
                self.mail.parts[mid, name] = data
                mime = types_map.get(path.suffix, "application/octet-stream")
                attachments.append(Attachment(name, path.name, mime, _digest(data), len(data)))
            self.mail.seed.append(
                Message(
                    mid,
                    parent.thread_id if parent else mid,
                    letter.sender,
                    (letter.to,),
                    letter.subject,
                    letter.text,
                    letter.sent_at,
                    tuple(attachments),
                    full_text=_body(letter.text, parent),
                )
            )

    async def restore(self, db: aiosqlite.Connection) -> None:
        """Restore service receipts, independently of the keeper's promises or step statuses."""
        await db.execute("CREATE TABLE IF NOT EXISTS demo_sent(stamp TEXT NOT NULL,data BLOB NOT NULL)")
        await db.execute("""CREATE TABLE IF NOT EXISTS demo_items(run_id TEXT NOT NULL,key TEXT NOT NULL,
                          path TEXT NOT NULL, content BLOB, PRIMARY KEY (run_id,key))""")
        async with db.execute("SELECT stamp,data FROM demo_sent ORDER BY rowid") as rows:
            async for stamp, data in rows:
                self.mail.sent.append((datetime.fromisoformat(stamp), TypeAdapter(SentMessage).validate_json(data)))
        async with db.execute("SELECT run_id,path,content FROM demo_items ORDER BY rowid") as items:
            async for run_id, path, content in items:
                writer = self.writer_of(run_id)
                if content is None:
                    await writer.create_folder(path)
                else:
                    await writer.put(path, content)
        self.post.db = db

    def files_of(self, run_id: str) -> FileReader:
        return self.runs.setdefault(run_id, FileReader())

    def writer_of(self, run_id: str) -> FileWriter:
        return FileWriter(self.files_of(run_id), self.post.db, run_id)

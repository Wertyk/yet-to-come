"""Install the versioned demo and compare it through the same read path as a run."""

import asyncio
import fcntl
import json
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import AwareDatetime, BaseModel, TypeAdapter

from keeper.adapters.agentmail import MailboxReader
from keeper.adapters.box import FileWriter
from keeper.adapters.demo import Demo
from keeper.adapters.gateway import ReadFailure
from keeper.application import ports
from keeper.application.errors import DeliveryRejected
from keeper.application.load_world import LoadWorld
from keeper.domain.effects import OutgoingFile, ReplyEmail, SendEmail
from keeper.domain.world import Message, World, path_key


def save_private(path: Path, data: bytes) -> bool:
    if path.exists() and path.read_bytes() == data and path.stat().st_mode & 0o777 == 0o600:
        return False
    with NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(data)
    Path(out.name).replace(path)
    return True


def _letter_key(m: Message) -> tuple[object, ...]:
    return (
        m.sender,
        m.to,
        m.subject,
        m.text.replace("\r\n", "\n"),
        tuple((a.filename, a.content_type, a.size, a.sha1) for a in m.attachments),
        m.received_at,
    )


class UnresolvedDelivery(ValueError):
    """The operator must resolve the pending seed intent before another send."""


class Receipt(BaseModel):
    message_id: str
    received_at: AwareDatetime


STORY = TypeAdapter(dict[str, Receipt])
LEGACY = TypeAdapter(dict[str, AwareDatetime])


def story_times(data: bytes) -> dict[str, datetime]:
    records = json.loads(data)
    if any(isinstance(value, str) for value in records.values()):
        return LEGACY.validate_python(records)
    return {entry.message_id: entry.received_at for entry in STORY.validate_python(records).values()}


def _reference(mid: str) -> str:
    # AgentMail message IDs can look like addresses. Keep those out of installation logs.
    if re.fullmatch(r"[a-zA-Z0-9._-]+", mid):
        return mid
    return "sha256-" + sha256(mid.encode()).hexdigest()[:12]


def _threads(messages: tuple[Message, ...]) -> Counter[frozenset[tuple[tuple[object, ...], int]]]:
    groups: dict[str, Counter[tuple[object, ...]]] = {}
    for message in messages:
        groups.setdefault(message.thread_id, Counter())[_letter_key(message)] += 1
    return Counter(frozenset(group.items()) for group in groups.values())


class Seed:
    def __init__(
        self,
        demo: Demo,
        calendar: ports.CalendarCodec,
        owner: str,
        story_file: Path,
        owner_mail: Callable[[Mapping[str, datetime]], ports.MailboxReader],
        mailboxes: dict[str, tuple[MailboxReader, ports.MailboxWriter]],
        files: ports.FileReader,
        writer: FileWriter,
    ) -> None:
        self.demo = demo
        self.calendar = calendar
        self.owner = owner
        self.story = story_file
        self.owner_mail = owner_mail
        self.mailboxes = mailboxes
        self.files = files
        self.writer = writer

    async def write(self) -> tuple[int, int]:
        with self.story.with_suffix(".seed-lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return await self._files(), await self._mail()

    async def _files(self) -> int:
        written_count = 0
        ledger = self.story.with_suffix(".box.json")
        owned = TypeAdapter(dict[str, str]).validate_json(ledger.read_bytes()) if ledger.exists() else {}
        existing = {path_key(f.path): f for f in await self.files.files()}
        folders = {path_key(p) for p in await self.files.folders()}
        for p in await self.demo.files.folders():
            if path_key(p) not in folders:
                await self.writer.create_folder(p)
        for expected in await self.demo.files.files():
            key = path_key(expected.path)
            actual = existing.get(key)
            if actual is not None and actual.sha1 == expected.sha1 and actual.size == expected.size:
                continue
            permitted = frozenset([owned[key]]) if key in owned else frozenset()
            written = await self.writer.put(
                expected.path, await self.demo.files.read(expected.path), replace_ids=permitted
            )
            written_count += 1
            owned[key] = written.id
            save_private(ledger, json.dumps(owned, sort_keys=True).encode())

        return written_count

    def _story(self, messages: Sequence[Message]) -> dict[str, Receipt]:
        if not self.story.exists():
            return {}
        records = json.loads(self.story.read_bytes())
        if not any(isinstance(value, str) for value in records.values()):
            return STORY.validate_python(records)
        # Older installations have only IDs and the demo's distinct, fixed letter times.
        labels = {m.received_at: f"ytc-seed-{self.demo.version}-{i}" for i, m in enumerate(messages, 1)}
        old = LEGACY.validate_python(records)
        if len(labels) != len(messages) or len(set(old.values())) != len(old) or set(old.values()) - labels.keys():
            raise UnresolvedDelivery("Cannot match the old seed story to the demo. Check the letter times.")
        return {labels[stamp]: Receipt(message_id=mid, received_at=stamp) for mid, stamp in old.items()}

    async def _existing(self, m: Message, label: str, receipt: Receipt | None, *, pending: bool) -> str | None:
        reader, _ = self.mailboxes[m.sender]
        replacement = None
        for attempt in range(11 if receipt or pending else 1):
            if attempt:
                await asyncio.sleep(1)
            if receipt:
                # The label index can lag. Only an explicit 404 in both inboxes counts as absence.
                for address in (m.sender, *m.to):
                    try:
                        await self.mailboxes[address][0]._letter(receipt.message_id)
                    except ReadFailure as error:
                        if error.status != 404:
                            raise
                    else:
                        return receipt.message_id
            if found := await reader.find_sent(label):
                if receipt is None or found.id == receipt.message_id:
                    return found.id
                # Preserve the recorded copy if it reappears during the wait.
                replacement = found.id
        return replacement

    async def _mail(self) -> int:
        sent_count = 0
        ids = {}
        messages = await self.demo.mail.messages()
        prefix = f"ytc-seed-{self.demo.version}-"
        story = {k: v for k, v in self._story(messages).items() if k.startswith(prefix)}
        intent = self.story.with_suffix(".pending")
        for number, m in enumerate(messages, 1):
            label = f"{prefix}{number}"
            _, writer = self.mailboxes[m.sender]
            if not all(addr in self.mailboxes for addr in m.to):
                raise ValueError("Unknown seed recipient.")
            pending = intent.exists() and intent.read_text() == label
            mid = await self._existing(m, label, story.get(label), pending=pending)
            if mid is None:
                if pending:
                    raise UnresolvedDelivery(
                        f"The delivery of seed letter {number} is still unresolved. Look into the inbox, then delete "
                        f"{intent} to send it again, or run this again later."
                    )
                if intent.exists() and intent.read_text() != label:
                    raise ValueError("Resolve the pending seed delivery first.")
                attachments = tuple(
                    [
                        OutgoingFile(a.filename, a.content_type, await self.demo.mail.attachment(m.id, a.id))
                        for a in m.attachments
                    ]
                )
                save_private(intent, label.encode())
                try:
                    if m.thread_id != m.id:
                        parent = ids[m.thread_id]
                        reply = ReplyEmail(label, parent, m.to, m.subject, m.text, attachments)
                        # Delivery into the owner's inbox can lag the sender's receipt.
                        for attempt in range(10):
                            try:
                                mid = await writer.reply(reply, label)
                                break
                            except DeliveryRejected as error:
                                if getattr(error, "status", None) != 404 or attempt == 9:
                                    raise
                                await asyncio.sleep(1)
                        else:
                            raise RuntimeError("Seed reply deadline expired.")
                    else:
                        mid = await writer.send(SendEmail(label, m.to, m.subject, m.text, attachments), label)
                    sent_count += 1
                except DeliveryRejected:
                    intent.unlink()
                    raise
            story[label] = Receipt(message_id=mid, received_at=m.received_at)
            save_private(self.story, STORY.dump_json(story))
            if intent.exists() and intent.read_text() == label:
                intent.unlink()
            ids[m.id] = mid
        return sent_count

    async def check(self) -> list[str]:
        issues = []
        messages = await self.demo.mail.messages()
        story = self._story(messages)
        for number, message in enumerate(messages, 1):
            reader, _ = self.mailboxes[message.sender]
            label = f"ytc-seed-{self.demo.version}-{number}"
            # Count and identify duplicates from the same observation of the label index.
            copies = {
                h.message_id
                async for h in reader._headers(labels=label, ascending="true", include_spam="true")
                if "sent" in h.labels and label in h.labels
            }
            if len(copies) == 1:
                continue
            issue = f"Seed letter {number} was delivered {len(copies)} times."
            if copies:
                issue += f" {label} copies: {', '.join(sorted(map(_reference, copies)))}."
                if kept := story.get(label):
                    issue += f" Keep {_reference(kept.message_id)} from the story."
            issues.append(issue)
        if not self.story.exists():
            return [*issues, "The seed story is missing."]
        expected = await LoadWorld(self.demo.mail, self.demo.files, self.calendar, self.owner, self.demo.now)()

        async def load(stamps: Mapping[str, datetime]) -> World:
            return await LoadWorld(self.owner_mail(stamps), self.files, self.calendar, self.owner, self.demo.now)()

        try:
            actual = await load({r.message_id: r.received_at for r in story.values()})
        except ReadFailure as error:
            if "seed letter is missing" not in str(error):
                raise
            issues.append("A seed letter is missing.")
            actual = await load({})
        else:
            remaining = Counter(map(_letter_key, actual.messages))
            for number, message in enumerate(expected.messages, 1):
                key = _letter_key(message)
                if remaining[key]:
                    remaining[key] -= 1
                else:
                    subject = f' "{message.subject}"' if "@" not in message.subject else ""
                    issues.append(f"Seed letter {number}{subject} differs.")
            if (
                not any(remaining.values())
                and len(expected.messages) == len(actual.messages)
                and _threads(expected.messages) != _threads(actual.messages)
            ):
                issues.append("Seed letters belong to different threads.")
            if len(actual.messages) > len(expected.messages):
                issues.append(f"Unexpected seed letters ({len(actual.messages) - len(expected.messages)}).")

        expected_files = {path_key(f.path): (f.sha1, f.size) for f in expected.files}
        actual_files = {path_key(f.path): (f.sha1, f.size) for f in actual.files}
        for f in expected.files:
            key = path_key(f.path)
            # Only print names from the local demo. A provider-controlled name may contain an inbox address.
            name = f.path if "@" not in f.path else "seed file"
            if key not in actual_files:
                issues.append(f'Missing file "{name}".')
            elif actual_files[key] != expected_files[key]:
                issues.append(f'Contents differ for "{name}".')
        if extra := len(actual_files.keys() - expected_files.keys()):
            issues.append(f"Unexpected files ({extra}).")

        def compare[T](name: str, wanted: Counter[T], found: Counter[T]) -> None:
            if wanted != found:
                missing = (wanted - found).total()
                extra = (found - wanted).total()
                issues.append(f"Different {name} ({missing} missing, {extra} unexpected).")

        compare("folders", Counter(map(path_key, expected.folders)), Counter(map(path_key, actual.folders)))
        compare("events", Counter(expected.events), Counter(actual.events))
        compare("contacts", Counter(expected.contacts), Counter(actual.contacts))
        return issues

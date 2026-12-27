import asyncio
import codecs
import json
import logging
import re
from base64 import b64encode
from collections import OrderedDict
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from hashlib import sha1
from html.parser import HTMLParser
from urllib.parse import quote
from weakref import WeakValueDictionary

from pydantic import AwareDatetime, BaseModel, Field, field_validator
from ytc_contract.messages import FILE_BYTES

from keeper.adapters.gateway import ContentTooLarge, Gateway, ReadFailure
from keeper.application.ports import Baseline
from keeper.domain.effects import ReplyEmail, SendEmail
from keeper.domain.prophecy import SentMessage
from keeper.domain.text import readable_text
from keeper.domain.world import Attachment, Message, bare_address

_LOG = logging.getLogger(__name__)
_CACHE_BYTES = 20 * 1024**2


class _Header(BaseModel):
    message_id: str
    labels: list[str]
    timestamp: AwareDatetime


class _Page(BaseModel):
    messages: list[_Header]
    next_page_token: str | None = None


class _Attachment(BaseModel):
    attachment_id: str
    filename: str
    size: int = Field(ge=0)
    content_type: str


class _Letter(_Header):
    in_reply_to: str | None = None
    thread_id: str
    sender: str | None = Field(default=None, alias="from")
    to: list[str]
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str = ""
    attachments: list[_Attachment] = Field(default_factory=list)
    text: str | None = None
    extracted_text: str | None = None
    html: str | None = None

    @field_validator("sender", mode="before")
    @classmethod
    def _sender_header(cls, value: object) -> str | None:
        return value if isinstance(value, str) else None

    @field_validator("to", "cc", "bcc")
    @classmethod
    def _addresses(cls, values: list[str]) -> list[str]:
        return [_address(value) for value in values]


class _Download(BaseModel):
    download_url: str
    size: int = Field(ge=0)


class _Receipt(BaseModel):
    message_id: str = Field(min_length=1)


class _PlainText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"head", "script", "style"}:
            self.hidden += 1
        elif not self.hidden and tag in {"br", "p", "div", "li", "tr", "blockquote"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"head", "script", "style"} and self.hidden:
            self.hidden -= 1
        elif not self.hidden and tag in {"p", "div", "li", "tr", "blockquote"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def _text(letter: _Letter, *, full: bool) -> str:
    text = letter.text if full else (letter.extracted_text or letter.text)
    if not text and not letter.html:
        text = letter.extracted_text or ""
    if not text:
        parser = _PlainText()
        try:
            parser.feed(letter.html or "")
            parser.close()
        except ValueError, AssertionError:
            raise ReadFailure("Could not read the HTML of a letter.", operation="read a letter") from None
        text = "".join(parser.parts).strip()
        if not full:
            text = re.sub(r"(?:^|\n)Sent via AgentMail\s*\Z", "", text).rstrip()
    if full:
        return text
    return re.sub(r"(?:^|(?:\r?\n)+)--\r?\nSent via AgentMail\s*\Z", "", text)


def _address(header: str) -> str:
    return bare_address(parseaddr(header)[1])


def _base(inbox: str) -> str:
    return f"/v0/inboxes/{quote(inbox, safe='')}/messages"


class _AddressBook:
    def __init__(self, book: Mapping[str, str] | None) -> None:
        self.logical: dict[str, str] = {}
        self.real: dict[str, str] = {}
        for source, alias in (book or {}).items():
            source, alias = bare_address(source), bare_address(alias)
            if source in self.logical or alias in self.real:
                raise ValueError("The mailbox address book must be one to one.")
            self.logical[source] = alias
            self.real[alias] = source
        addresses = "|".join(re.escape(a) for a in sorted(self.logical, key=len, reverse=True))
        self.pattern = re.compile(
            r"(?<![\w.!#$%&'*+/=?^_`{|}~-])(?P<quote>['`]?)" + rf"(?P<address>{addresses})(?P=quote)(?![\w@-]|\.[\w-])",
            re.I,
        )

    def translate(self, text: str) -> str:
        return (
            self.pattern.sub(lambda m: m["quote"] + self.logical[m["address"].casefold()] + m["quote"], text)
            if self.logical
            else text
        )

    def attachment(self, content: bytes) -> bytes:
        if not self.logical or (text := readable_text(content)) is None:
            return content
        translated = self.translate(text)
        if translated == text:
            return content
        for bom, encoding in (
            (codecs.BOM_UTF32_LE, "utf-32-le"),
            (codecs.BOM_UTF32_BE, "utf-32-be"),
            (codecs.BOM_UTF16_LE, "utf-16-le"),
            (codecs.BOM_UTF16_BE, "utf-16-be"),
            (codecs.BOM_UTF8, "utf-8"),
        ):
            if content.startswith(bom):
                return bom + translated.encode(encoding)
        return translated.encode()


class MailboxReader:
    def __init__(
        self,
        gateway: Gateway,
        inbox: str,
        story: Mapping[str, datetime] | None = None,
        address_book: Mapping[str, str] | None = None,
    ) -> None:
        self._gateway = gateway
        self._base = _base(inbox)
        self._book = _AddressBook(address_book)
        self._listing = asyncio.Lock()
        self._current: set[str] = set()
        self._story = dict(story) if story is not None else None
        self._slots = asyncio.Semaphore(5)
        self._letters: dict[str, _Letter] = {}
        self._world: dict[str, Message | None] = {}
        self._parts: OrderedDict[tuple[str, str], bytes] = OrderedDict()
        self._oversize: set[tuple[str, str]] = set()
        self._part_bytes = 0
        self._locks: WeakValueDictionary[tuple[str, ...], asyncio.Lock] = WeakValueDictionary()

    async def _headers(self, first_page: bool = False, /, **params: str) -> AsyncIterator[_Header]:
        tokens: set[str] = set()
        while True:
            async with self._slots:
                page = await self._gateway.read_json(
                    "list letters", self._base, _Page.model_validate_json, params=params
                )
            for item in page.messages:
                yield item
            if first_page or not page.next_page_token:
                return
            if page.next_page_token in tokens:
                raise ReadFailure(
                    "Could not list letters. The service repeated a page token.", operation="list letters"
                )
            tokens.add(page.next_page_token)
            params["page_token"] = page.next_page_token

    async def _letter(self, mid: str, *, sent: bool = False) -> _Letter:
        async with self._locks.setdefault((mid,), asyncio.Lock()):
            if mid not in self._letters:
                async with self._slots:
                    letter = await self._gateway.read_json(
                        "read a letter", f"{self._base}/{quote(mid, safe='')}", _Letter.model_validate_json
                    )
                if letter.message_id != mid:
                    raise ReadFailure("Could not read the requested letter. Its id changed.", operation="read a letter")
                if sent:
                    self._letters[mid] = letter
                    if len(self._letters) > 200:
                        oldest = min(self._letters.values(), key=lambda item: item.timestamp)
                        del self._letters[oldest.message_id]
                return letter
            return self._letters[mid]

    async def messages(self) -> tuple[Message, ...]:
        async with self._listing:
            return await self._messages()

    async def _messages(self) -> tuple[Message, ...]:
        story = self._story
        ids: dict[str, None] = {}
        if story == {}:
            return ()
        if story is None:
            headers = self._headers(ascending="false", limit="50")
        else:
            headers = self._headers(ascending="true", limit="50", include_spam="true")
        async for header in headers:
            if story is None or header.message_id in story:
                ids[header.message_id] = None
            if len(ids) == (50 if story is None else len(story)):
                break
        self._current = set(ids)
        self._world = {mid: m for mid, m in self._world.items() if mid in ids}
        for key in list(self._parts):
            if key[0] not in ids:
                self._part_bytes -= len(self._parts.pop(key))
        self._oversize = {key for key in self._oversize if key[0] in ids}
        if story is not None and story.keys() - ids.keys():
            raise ReadFailure("Could not load the story. A seed letter is missing.", operation="list letters")
        letters = await asyncio.gather(*(self._message(mid) for mid in ids))
        self._world = dict(zip(ids, letters, strict=True))
        return tuple(sorted((m for m in letters if m is not None), key=lambda m: m.received_at.astimezone(UTC)))

    async def _message(self, mid: str) -> Message | None:
        if mid in self._world:
            return self._world[mid]
        letter = await self._letter(mid)
        try:
            sender = _address(letter.sender or "")
        except ValueError:
            _LOG.warning("Skipped a letter with an unreadable sender.")
            return None
        attachments = []
        for item in letter.attachments:
            key = (mid, item.attachment_id)
            size = item.size
            if item.size > FILE_BYTES and mid in self._current:
                self._oversize.add(key)
            try:
                content = await self._raw_attachment(*key)
            except ContentTooLarge:
                # The bytes cannot be read. Bind this stand-in to the immutable provider ids and size.
                identity = json.dumps([*key, item.size]).encode()
                digest = "oversize-" + sha1(identity, usedforsecurity=False).hexdigest()
            else:
                if len(content) != item.size:
                    raise ReadFailure(
                        "Could not read an attachment. The listed size differs.", operation="read an attachment"
                    )
                content = self._book.attachment(content)
                size = len(content)
                digest = sha1(content, usedforsecurity=False).hexdigest()
            attachments.append(
                Attachment(item.attachment_id, self._book.translate(item.filename), item.content_type, digest, size)
            )
        received = letter.timestamp if self._story is None else self._story[mid]
        message = Message(
            mid,
            letter.thread_id,
            self._book.translate(sender),
            tuple(self._book.translate(a) for a in (*letter.to, *letter.cc, *letter.bcc)),
            self._book.translate(letter.subject),
            self._book.translate(_text(letter, full=False)),
            received,
            tuple(attachments),
            full_text=self._book.translate(_text(letter, full=True)),
        )
        return message

    async def attachment(self, message_id: str, attachment_id: str) -> bytes:
        return self._book.attachment(await self._raw_attachment(message_id, attachment_id))

    async def _raw_attachment(self, message_id: str, attachment_id: str) -> bytes:
        key = (message_id, attachment_id)
        async with self._locks.setdefault(key, asyncio.Lock()):
            if key in self._oversize:
                raise ContentTooLarge("Cannot read an attachment over 256 KiB.", operation="read an attachment")
            if key in self._parts:
                self._parts.move_to_end(key)
                return self._parts[key]
            path = f"{self._base}/{quote(message_id, safe='')}/attachments/{quote(attachment_id, safe='')}"
            async with self._slots:
                meta = await self._gateway.read_json("locate an attachment", path, _Download.model_validate_json)
                try:
                    if meta.size > FILE_BYTES:
                        raise ContentTooLarge("Cannot read an attachment over 256 KiB.", operation="read an attachment")
                    content = await self._gateway.download(
                        "read an attachment", meta.download_url, FILE_BYTES, host="agentmail.to"
                    )
                except ContentTooLarge:
                    if message_id in self._current:
                        self._oversize.add(key)
                    raise
            if message_id not in self._current:
                return content
            while self._part_bytes + len(content) > _CACHE_BYTES:
                _, evicted = self._parts.popitem(last=False)
                self._part_bytes -= len(evicted)
            self._parts[key] = content
            self._part_bytes += len(content)
            return content

    async def _sent(self, header: _Header, label: str | None = None) -> SentMessage | None:
        letter = await self._letter(header.message_id, sent=True)
        if "sent" not in letter.labels or (label is not None and label not in letter.labels):
            return None
        return SentMessage(
            letter.message_id,
            tuple(self._book.translate(a) for a in (*letter.to, *letter.cc, *letter.bcc)),
            self._book.translate(letter.subject),
            self._book.translate(_text(letter, full=True)),
            next((v for v in letter.labels if v.startswith("ytc-")), None),
            tuple((self._book.translate(a.filename), a.size) for a in letter.attachments),
            letter.in_reply_to,
        )

    async def count_sent(self, label: str) -> int:
        return len(
            {
                h.message_id
                async for h in self._headers(labels=label, ascending="true", include_spam="true")
                if "sent" in h.labels and label in h.labels
            }
        )

    async def find_sent(
        self, label: str, exclude: frozenset[str] = frozenset(), since: datetime | None = None
    ) -> SentMessage | None:
        async for header in self._headers(labels=label, ascending="true", include_spam="true"):
            if header.message_id in exclude or (since is not None and header.timestamp < since):
                continue
            if "sent" in header.labels and label in header.labels and (message := await self._sent(header, label)):
                return message
        return None

    async def snapshot(self) -> Baseline:
        headers = [
            h
            async for h in self._headers(True, labels="sent", ascending="false", limit="50", include_spam="true")
            if "sent" in h.labels
        ]
        return Baseline(min((h.timestamp for h in headers), default=None), frozenset(h.message_id for h in headers))

    async def sent_since(
        self, moment: datetime | None, exclude: frozenset[str] = frozenset()
    ) -> tuple[SentMessage, ...]:
        sent = []
        # The provider's after filter is exclusive. Include the boundary and compare its exact timestamp locally.
        params = {}
        if moment is not None:
            after = moment.astimezone(UTC) - timedelta(microseconds=1)
            params["after"] = after.isoformat().replace("+00:00", "Z")
        async for header in self._headers(labels="sent", ascending="true", include_spam="true", **params):
            if header.message_id in exclude or (moment is not None and header.timestamp < moment):
                continue
            if "sent" in header.labels and (message := await self._sent(header)):
                sent.append(message)
        return tuple(sent)


class MailboxWriter:
    def __init__(self, gateway: Gateway, inbox: str, address_book: Mapping[str, str] | None = None) -> None:
        self._book = _AddressBook(address_book)
        self._gateway = gateway
        self._base = _base(inbox)

    async def send(self, email: SendEmail, label: str) -> str:
        return await self._post("send a letter", self._base + "/send", email, label)

    async def reply(self, email: ReplyEmail, label: str) -> str:
        path = f"{self._base}/{quote(email.message_id, safe='')}/reply"
        return await self._post("reply to a letter", path, email, label)

    async def _post(self, operation: str, path: str, email: SendEmail | ReplyEmail, label: str) -> str:
        payload: dict[str, object] = {
            "to": [self._book.real.get(a, a) for a in email.to],
            "text": email.text,
            "labels": [label],
        }
        if isinstance(email, SendEmail):
            payload["subject"] = email.subject
        if email.files:
            payload["attachments"] = [
                {
                    "filename": f.filename,
                    "content_type": f.content_type,
                    "content": b64encode(f.content).decode("ascii"),
                }
                for f in email.files
            ]
        receipt = await self._gateway.write_json(operation, path, _Receipt.model_validate_json, json=payload)
        return receipt.message_id

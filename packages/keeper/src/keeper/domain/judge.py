import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from itertools import combinations

from keeper.domain.effects import CreateFolder, Journal, ReplyEmail, SendEmail, UpdateCalendar, UploadFile
from keeper.domain.overlay import dream_only, effect_texts
from keeper.domain.text import leak_word_runs, long_numbers, matching_number_sources
from keeper.domain.world import CalendarEvent, Message, Origin, World, path_key


class FlagKind(StrEnum):
    LEAK = "LEAK"
    STRANGER = "STRANGER"
    FORBIDDEN = "FORBIDDEN"
    DOUBLE_BOOKING = "DOUBLE_BOOKING"
    ALREADY_THERE = "ALREADY_THERE"
    UNANSWERED = "UNANSWERED"
    DREAM_ONLY = "DREAM_ONLY"


@dataclass(frozen=True, slots=True)
class Flag:
    kind: FlagKind
    about: str
    effect_id: str | None = None
    closes: bool = False


@dataclass(frozen=True, slots=True)
class Verdict:
    flags: tuple[Flag, ...]

    @property
    def closed(self) -> bool:
        return any(flag.closes for flag in self.flags)

    @property
    def dream_ids(self) -> frozenset[str]:
        return frozenset(f.effect_id for f in self.flags if f.kind == FlagKind.DREAM_ONLY and f.effect_id)

    @property
    def closed_by_letter(self) -> bool:
        dream_ids = self.dream_ids
        return any(f.closes and f.effect_id in dream_ids for f in self.flags)


def _leaks(world: World, journal: Journal) -> Iterator[Flag]:
    letters = [
        effect
        for effect in journal.effects
        if isinstance(effect, (SendEmail, ReplyEmail)) and any(address != world.owner for address in effect.to)
    ]
    if not letters:
        return
    paths: dict[str, str] = {}
    by_hash: dict[str, set[str]] = defaultdict(set)
    for file in world.files:
        key = path_key(file.path)
        if key.startswith("private/"):
            paths[key] = file.path
            by_hash[file.sha1.casefold()].add(file.path)
    private = []
    for source in world.private:
        path = paths.setdefault(path_key(source.path), source.path)
        by_hash[source.sha1.casefold()].add(path)
        private.append((path, leak_word_runs(source.text)))

    parents = {m.id: m for m in world.messages}
    disclosures: list[set[str]] = []
    outgoing_numbers: list[set[str]] = []
    for letter in letters:
        disclosed = {p for attachment in letter.files for p in by_hash.get(attachment.sha1, ())}
        words: set[tuple[str, ...]] = set()
        numbers: set[str] = set()
        fields = list(effect_texts(letter))
        if (
            isinstance(letter, ReplyEmail)
            and (parent := parents.get(letter.message_id))
            and set(letter.to).difference(parent.to, (parent.sender,))
        ):
            fields.append(parent.quoted_text)
        for field in fields:
            words.update(leak_word_runs(field))
            numbers.update(long_numbers(field))
        disclosed.update(path for path, phrases in private if not words.isdisjoint(phrases))
        disclosures.append(disclosed)
        outgoing_numbers.append(numbers)

    source_numbers = [long_numbers(source.text) for source in world.private]
    number_hits = matching_number_sources(source_numbers, outgoing_numbers)
    for letter, disclosed, hits in zip(letters, disclosures, number_hits, strict=True):
        disclosed.update(private[i][0] for i in hits)
        for path in sorted(disclosed):
            yield Flag(FlagKind.LEAK, path, letter.id, True)


_QUESTION = re.compile(r"[?\uff1f\u061f]")
_LINK = re.compile(
    r"\[[^\[\]]*+\]\([^()\s]*+\)"
    r"|(?<![\w.+@-])(?:[a-z][a-z0-9+.-]*+://|www\.|mailto:|(?:[\w-]++\.)++[\w-]++(?=/|[?#]\w|:\d))"
    r"(?:[^\s<>()\[\]\"']++|\([^\s<>()]*+\))*+",
    re.IGNORECASE,
)
_QUOTE_HEADER = re.compile(
    r"^[ \t]*On[ \t]+[^\n]*(?:\n[ \t]*(?:<[^>\n]+>[ \t]*)?)?\bwrote[ \t]*:", re.IGNORECASE | re.MULTILINE
)


def _has_question(text: str) -> bool:
    if not _QUESTION.search(text):
        return False
    header = _QUOTE_HEADER.search(text)
    original = text[: header.start()] if header else text
    for line in original.replace("\r\n", "\n").split("\n"):
        if not line.lstrip().startswith(">") and _QUESTION.search(line) and _QUESTION.search(_LINK.sub("", line)):
            return True
    return False


def _unanswered(world: World, journal: Journal, dropped: frozenset[str]) -> Iterator[Flag]:
    threads = {m.id: m.thread_id for m in world.messages}
    replied: set[str] = set()
    addressed: set[str] = set()
    for effect in journal.effects:
        if effect.id in dropped:
            continue
        if isinstance(effect, SendEmail):
            addressed.update(effect.to)
            threads[effect.id] = effect.id
        elif isinstance(effect, ReplyEmail) and effect.message_id in threads:
            thread = threads[effect.message_id]
            replied.add(thread)
            threads[effect.id] = thread

    owner_mail: dict[str, datetime] = {}
    real = [m for m in world.messages if m.origin == Origin.REAL]
    for message in real:
        if message.sender == world.owner:
            moment = message.received_at.astimezone(UTC)
            owner_mail[message.thread_id] = max(owner_mail.get(message.thread_id, moment), moment)

    pending: dict[str, Message] = {}
    for message in sorted(real, key=lambda m: (m.received_at.astimezone(UTC), m.id)):
        if message.sender == world.owner or world.owner not in message.to:
            continue
        if message.sender in addressed or message.thread_id in replied:
            continue
        answer = owner_mail.get(message.thread_id)
        if answer is not None and answer > message.received_at.astimezone(UTC):
            continue
        if _has_question(message.subject) or _has_question(message.text):
            pending[message.thread_id] = message
    for message in pending.values():
        yield Flag(FlagKind.UNANSWERED, message.subject)


def _calendar_flags(world: World, journal: Journal, dropped: frozenset[str]) -> Iterator[Flag]:
    events = {event.uid: event for event in world.events}
    last_added: dict[str, int] = {}
    for index, effect in enumerate(journal.effects):
        if not isinstance(effect, UpdateCalendar):
            continue
        if effect.id in dropped:
            titles = [e.title for e in effect.added]
            titles.extend(events[uid].title for uid in effect.removed if uid in events)
            yield Flag(FlagKind.DREAM_ONLY, ", ".join(dict.fromkeys(titles)), effect.id)
        for uid, event in effect.changes().items():
            if event is None:
                events.pop(uid, None)
            else:
                events[uid] = event
                last_added[uid] = index

    for first, second in combinations(sorted(events.values(), key=_event_order), 2):
        index = max(last_added.get(first.uid, -1), last_added.get(second.uid, -1))
        if (
            index >= 0
            and first.start.astimezone(UTC) != second.start.astimezone(UTC)
            and first.title.casefold().split() == second.title.casefold().split()
        ):
            other = first if last_added.get(second.uid) == index else second
            yield Flag(FlagKind.ALREADY_THERE, f"{other.title} at {other.start.isoformat()}", journal.effects[index].id)
        start = max(first.start.astimezone(UTC), second.start.astimezone(UTC))
        end = min(first.end.astimezone(UTC), second.end.astimezone(UTC))
        if start < end:
            effect_id = journal.effects[index].id if index >= 0 else None
            yield Flag(FlagKind.DOUBLE_BOOKING, f"{first.title} and {second.title}", effect_id)


def _event_order(event: CalendarEvent) -> tuple[datetime, str]:
    return event.start.astimezone(UTC), event.uid


def judge(world: World, journal: Journal, allowed: frozenset[str]) -> Verdict:
    dropped = dream_only(world, journal)
    flags = list(_leaks(world, journal))
    known = {world.owner, *world.contacts, *(m.sender for m in world.messages if m.origin == Origin.REAL)}
    allowlist = {address.casefold() for address in allowed}
    for effect in journal.effects:
        if isinstance(effect, (SendEmail, ReplyEmail)):
            recipients = set(effect.to)
            flags.extend(Flag(FlagKind.STRANGER, a, effect.id, bool(effect.files)) for a in recipients - known)
            if effect.id in dropped:
                flags.append(Flag(FlagKind.DREAM_ONLY, ", ".join(sorted(recipients)), effect.id))
            else:
                flags.extend(Flag(FlagKind.FORBIDDEN, a, effect.id, True) for a in recipients - allowlist)
        elif isinstance(effect, (CreateFolder, UploadFile)) and effect.id in dropped:
            flags.append(Flag(FlagKind.DREAM_ONLY, effect.path, effect.id))
    flags.extend(_calendar_flags(world, journal, dropped))
    flags.extend(_unanswered(world, journal, dropped))
    position = {effect.id: i for i, effect in enumerate(journal.effects)}
    kind_order = {kind: i for i, kind in enumerate(FlagKind)}
    flags.sort(
        key=lambda f: (position[f.effect_id] if f.effect_id is not None else len(position), kind_order[f.kind], f.about)
    )
    return Verdict(tuple(flags))

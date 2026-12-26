from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC
from hashlib import sha1

from keeper.domain.effects import CreateFolder, Effect, Journal, ReplyEmail, SendEmail, UpdateCalendar, UploadFile
from keeper.domain.overlay import dream_only
from keeper.domain.world import CalendarEvent, StoredFile, World, path_key


@dataclass(frozen=True, slots=True)
class SentMessage:
    id: str
    to: tuple[str, ...]
    subject: str
    text: str
    label: str | None
    files: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class Prediction:
    effect_id: str | None
    says: str


@dataclass(frozen=True, slots=True)
class Observation:
    sent: tuple[SentMessage, ...]
    files: tuple[StoredFile, ...]
    folders: tuple[str, ...]
    events: tuple[CalendarEvent, ...]


@dataclass(frozen=True, slots=True)
class Outcome:
    prediction: Prediction
    came_true: bool
    seen: str


def label_of(effect_id: str) -> str:
    return "ytc-" + effect_id


def executable(world: World, journal: Journal) -> tuple[Effect, ...]:
    dropped = dream_only(world, journal)
    return tuple(effect for effect in journal.effects if effect.id not in dropped)


def _addresses(addresses: Iterable[str]) -> str:
    return ", ".join(sorted({address.casefold() for address in addresses})) or "no recorded recipients"


def _excerpt(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= 80 else line[:79] + "…"


def _attachments(files: tuple[tuple[str, int], ...]) -> str:
    if not files:
        return "no attachments"
    names = ", ".join(f"“{name}” ({size} bytes)" for name, size in sorted(files))
    return f"the attachment {names}" if len(files) == 1 else f"the attachments {names}"


def _before_reply_quote(text: str) -> str | None:
    """Find a terminal AgentMail quote while the header and quote lines are still distinct."""
    lines = text.splitlines()
    quoted = False
    for index in reversed(range(len(lines))):
        line = lines[index].lstrip()
        if line.startswith(">"):
            quoted = True
        elif line:
            words = line.split()
            if quoted and len(words) >= 3 and words[0] == "On" and words[-1] == "wrote:":
                return "\n".join(lines[:index])
            break
    return None


def _matches_mail_text(effect: SendEmail | ReplyEmail, text: str) -> bool:
    before_quote = _before_reply_quote(text) if isinstance(effect, ReplyEmail) else None
    promise = effect.text.split()
    allowed = (promise, [*promise, "--", "Sent", "via", "AgentMail"])
    return (before_quote is not None and before_quote.split() in allowed) or text.split() in allowed


def _mail(effect: SendEmail | ReplyEmail, matches: list[SentMessage]) -> Outcome:
    files = tuple((f.filename, len(f.content)) for f in effect.files)
    to = _addresses(effect.to)
    action = "Send the reply" if isinstance(effect, ReplyEmail) else "Send the letter"
    says = f"{action} “{_excerpt(effect.subject)}” to {to} with {_attachments(files)}."
    prediction = Prediction(effect.id, f"{says} Its text begins “{_excerpt(effect.text)}”.")
    if not matches:
        return Outcome(prediction, False, "No sent letter carried its label.")
    if len(matches) > 1:
        count = "twice" if len(matches) == 2 else f"{len(matches)} times"
        return Outcome(prediction, False, f"The letter was sent {count}.")

    sent = matches[0]
    differences: list[str] = []
    if set(effect.to) != {address.casefold() for address in sent.to}:
        differences.append(f"It went to {_addresses(sent.to)}.")
    if effect.subject != sent.subject:
        differences.append(f"Its subject was “{_excerpt(sent.subject)}”.")
    if not _matches_mail_text(effect, sent.text):
        differences.append(f"Its text differed and began “{_excerpt(sent.text)}”.")
    if sorted(sent.files) != sorted(files):
        differences.append(f"It carried {_attachments(sent.files)}.")
    return Outcome(prediction, not differences, " ".join(differences) or f"One matching letter went to {to}.")


def _upload(effect: UploadFile, final: UploadFile, replaced: bool, found: StoredFile | None) -> Outcome:
    size = len(final.content)
    digest = sha1(final.content, usedforsecurity=False).hexdigest()
    says = f"Upload “{effect.path}” ({len(effect.content)} bytes)"
    if replaced:
        says += f", later replaced by the {size}-byte version"
    prediction = Prediction(effect.id, f"{says}. The final SHA-1 is {digest}.")
    if found is None:
        return Outcome(prediction, False, f"The file “{effect.path}” was missing.")
    return Outcome(
        prediction,
        found.sha1.casefold() == digest and found.size == size,
        f"The file “{found.path}” contained {found.size} bytes with SHA-1 {found.sha1}.",
    )


def _event_details(event: CalendarEvent) -> str:
    return f"“{_excerpt(event.title)}” from {event.start.isoformat(' ')} to {event.end.isoformat(' ')}"


def _same_event(expected: CalendarEvent | None, found: CalendarEvent | None) -> bool:
    if expected is None or found is None:
        return expected is found
    return (
        expected.title == found.title
        and expected.start.astimezone(UTC) == found.start.astimezone(UTC)
        and expected.end.astimezone(UTC) == found.end.astimezone(UTC)
    )


def _calendar(
    effect: UpdateCalendar,
    index: int,
    final: dict[str, tuple[int, CalendarEvent | None]],
    observed: dict[str, CalendarEvent],
) -> Outcome:
    promises: list[str] = []
    findings: list[str] = []
    came_true = True
    for uid, original in effect.changes().items():
        position, expected = final[uid]
        says = f"Remove event “{uid}”" if original is None else f"Add {_event_details(original)}"
        if position > index:
            says += ", later removed" if expected is None else f", later replaced by {_event_details(expected)}"
        promises.append(says + ".")

        found = observed.get(uid)
        if found is None:
            title = expected.title if expected is not None else uid
            findings.append(f"The event “{title}” was absent.")
        else:
            findings.append(f"The calendar listed {_event_details(found)}.")
        came_true = came_true and _same_event(expected, found)
    prediction = Prediction(effect.id, " ".join(promises) or "Make no calendar changes.")
    return Outcome(prediction, came_true, " ".join(findings) or "There were no event changes to verify.")


def _delivery_summary(messages: tuple[SentMessage, ...], *, unexpected: bool = False) -> str:
    if not messages:
        return "0 letters left the building."
    kind = "unexpected " if unexpected else ""
    noun = "letter" if len(messages) == 1 else "letters"
    recipients = _addresses(address for message in messages for address in message.to)
    return f"{len(messages)} {kind}{noun} went to {recipients}."


def compare(effects: tuple[Effect, ...], seen: Observation) -> tuple[Outcome, ...]:
    uploads: dict[str, tuple[int, UploadFile]] = {}
    calendar: dict[str, tuple[int, CalendarEvent | None]] = {}
    labels: set[str] = set()
    for index, effect in enumerate(effects):
        if isinstance(effect, UploadFile):
            uploads[path_key(effect.path)] = index, effect
        elif isinstance(effect, UpdateCalendar):
            calendar.update((uid, (index, event)) for uid, event in effect.changes().items())
        elif isinstance(effect, (SendEmail, ReplyEmail)):
            labels.add(label_of(effect.id))

    sent: dict[str | None, list[SentMessage]] = defaultdict(list)
    for message in seen.sent:
        sent[message.label].append(message)
    files = {path_key(f.path): f for f in seen.files}
    folders = {path_key(path): path for path in seen.folders}
    events = {event.uid: event for event in seen.events}
    outcomes: list[Outcome] = []
    for index, effect in enumerate(effects):
        if isinstance(effect, (SendEmail, ReplyEmail)):
            outcome = _mail(effect, sent[label_of(effect.id)])
        elif isinstance(effect, UploadFile):
            path = path_key(effect.path)
            last, version = uploads[path]
            outcome = _upload(effect, version, last > index, files.get(path))
        elif isinstance(effect, CreateFolder):
            prediction = Prediction(effect.id, f"Create the folder “{effect.path}”.")
            folder = folders.get(path_key(effect.path))
            finding = (
                f"The folder “{folder}” was present."
                if folder is not None
                else f"The folder “{effect.path}” was missing."
            )
            outcome = Outcome(prediction, folder is not None, finding)
        else:
            outcome = _calendar(effect, index, calendar, events)
        outcomes.append(outcome)

    extra = tuple(message for message in seen.sent if message.label not in labels)
    report = _delivery_summary(seen.sent)
    if extra:
        report += " " + _delivery_summary(extra, unexpected=True)
    elif seen.sent:
        report += " There were 0 unexpected letters."
    outcomes.append(Outcome(Prediction(None, "Nothing else left the building."), not extra, report))
    return tuple(outcomes)

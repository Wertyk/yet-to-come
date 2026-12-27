from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC

from keeper.domain.effects import CreateFolder, Effect, Journal, ReplyEmail, SendEmail, UpdateCalendar, UploadFile
from keeper.domain.overlay import dream_only
from keeper.domain.text import excerpt
from keeper.domain.world import CalendarEvent, StoredFile, World, path_key

EMPTY_MAIL_LIST = "The mail service listed 0 letters."


@dataclass(frozen=True, slots=True)
class SentMessage:
    id: str
    to: tuple[str, ...]
    subject: str
    text: str
    label: str | None
    files: tuple[tuple[str, int], ...] = ()
    in_reply_to: str | None = None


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
    calendar_present: bool = True


@dataclass(frozen=True, slots=True)
class Outcome:
    prediction: Prediction
    came_true: bool
    seen: str
    letters_observed: int | None = None
    observed_letter: str | None = None
    # The ISO times in seen retain precision but lose the all-day flag and zone name.
    observed_calendar: str | None = None


def label_of(effect_id: str) -> str:
    return "ytc-" + effect_id


def executable(world: World, journal: Journal) -> tuple[Effect, ...]:
    dropped = dream_only(world, journal)
    return tuple(effect for effect in journal.effects if effect.id not in dropped)


def _addresses(addresses: Iterable[str]) -> str:
    return ", ".join(sorted({address.casefold() for address in addresses})) or "no recorded recipients"


def _attachments(files: tuple[tuple[str, int], ...]) -> str:
    if not files:
        return "no attachments"
    names = ", ".join(f"“{name}” ({size} bytes)" for name, size in sorted(files))
    return f"the attachment {names}" if len(files) == 1 else f"the attachments {names}"


def _reply_parts(text: str) -> tuple[str, str] | None:
    lines = text.replace("\r\n", "\n").split("\n")
    tail: list[str] = []
    for index in reversed(range(len(lines))):
        line = lines[index].strip(" \t")
        if not line:
            continue
        if line.startswith(">"):
            tail.append(line[1:].lstrip(" \t"))
            continue
        words = line.split()
        if tail and len(words) >= 3 and words[0] == "On" and words[-1] == "wrote:":
            return "\n".join(lines[:index]), "\n".join(reversed(tail))
        break
    return None


def _without_footer(text: str) -> list[str]:
    words = text.split()
    footer = ["--", "Sent", "via", "AgentMail"]
    return words[:-4] if words[-4:] == footer else words


def _matches_quote(original: str | None, quote: str) -> bool:
    if original is None:
        return False
    if _without_footer(quote) == _without_footer(original):
        return True
    nested = _reply_parts(original)
    if nested is None:
        return False
    # The service may omit its footer and all nested history, or truncate within that history.
    words = quote.split()
    return _without_footer(quote) == _without_footer(nested[0]) or (
        len(words) >= len(nested[0].split()) and words == original.split()[: len(words)]
    )


def mail_promise(effect: SendEmail | ReplyEmail, names: Callable[[str], str] | None = None) -> str:
    files = tuple((f.filename, len(f.content)) for f in effect.files)
    to = _addresses(effect.to)
    subject = effect.subject if names else excerpt(effect.subject)
    if names:
        to = names(to)
    action = "Send the reply" if isinstance(effect, ReplyEmail) else "Send the letter"
    says = f"{action} “{subject}” to {to} with {_attachments(files)}."
    if isinstance(effect, ReplyEmail):
        says += " The reply includes the original letter as a quote."
    return f"{says} Its text begins “{excerpt(effect.text)}”."


def letter_reading(effect: SendEmail | ReplyEmail, text: str, names: Callable[[str], str]) -> str:
    # Only the service's attribution names a sender. Leave the two letter bodies intact.
    if isinstance(effect, ReplyEmail):
        body, marker, tail = text.rpartition("\nOn ")
        sender, newline, quote = tail.partition("\n")
        if marker and sender.rstrip().endswith(" wrote:") and quote.startswith(">") and body.startswith(effect.text):
            return body + marker + names(sender) + newline + quote
    return text


def _mail(effect: SendEmail | ReplyEmail, prediction: Prediction, matches: list[SentMessage]) -> Outcome:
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
        differences.append(f"Its subject was “{excerpt(sent.subject)}”.")
    text = sent.text
    if isinstance(effect, ReplyEmail):
        if sent.in_reply_to != effect.message_id:
            differences.append("Its reply parent differed.")
        text, quote = _reply_parts(text) or (text, "")
        if not _without_footer(quote):
            differences.append("The quoted letter was missing.")
        elif not _matches_quote(effect.quote, quote):
            differences.append("The quoted letter differed.")
    if text.split() != effect.text.split() and _without_footer(text) != effect.text.split():
        authored = " ".join(_without_footer(text))
        differences.append(f"Its text differed and began “{excerpt(authored)}”.")
    if sorted(sent.files) != sorted((f.filename, len(f.content)) for f in effect.files):
        differences.append(f"It carried {_attachments(sent.files)}.")
    return Outcome(
        prediction,
        not differences,
        " ".join(differences) or f"One matching letter went to {_addresses(effect.to)}.",
        observed_letter=sent.text,
    )


def _upload_prediction(effect: UploadFile, final: UploadFile, replaced: bool) -> Prediction:
    says = f"Upload “{effect.path}” ({len(effect.content)} bytes)"
    if replaced:
        says += f", later replaced by the {len(final.content)}-byte version"
    return Prediction(effect.id, f"{says}. The final SHA-1 is {final.sha1}.")


def _upload(path: str, final: UploadFile, prediction: Prediction, found: StoredFile | None) -> Outcome:
    if found is None:
        return Outcome(prediction, False, f"The file “{path}” was missing.")
    return Outcome(
        prediction,
        found.sha1.casefold() == final.sha1 and found.size == len(final.content),
        f"The file “{found.path}” contained {found.size} bytes with SHA-1 {found.sha1}.",
    )


def iso_event(event: CalendarEvent) -> str:
    return f"“{excerpt(event.title)}” from {event.start.isoformat(' ')} to {event.end.isoformat(' ')}"


def dated_event(event: CalendarEvent) -> str:
    if event.all_day:
        return f"“{event.title}” on {event.start:%d %B %Y} (all day)"
    return f"“{event.title}” from {event.start:%d %B %Y %H:%M} to {event.end:%d %B %Y %H:%M %Z}"


def _same_event(expected: CalendarEvent | None, found: CalendarEvent | None) -> bool:
    if expected is None or found is None:
        return expected is found
    return (
        expected.title == found.title
        and expected.all_day == found.all_day
        and expected.start.astimezone(UTC) == found.start.astimezone(UTC)
        and expected.end.astimezone(UTC) == found.end.astimezone(UTC)
    )


type FinalEvents = dict[str, tuple[int, CalendarEvent | None]]


def _calendar_prediction(
    effect: UpdateCalendar,
    index: int,
    final: FinalEvents,
    describe: Callable[[CalendarEvent], str] = iso_event,
    titles: dict[str, str] | None = None,
) -> Prediction:
    promises: list[str] = []
    for uid, original in effect.changes().items():
        position, expected = final[uid]
        title = uid if titles is None else titles.get(uid, "calendar entry")
        says = f"Remove event “{title}”" if original is None else f"Add {describe(original)}"
        if position > index:
            says += ", later removed" if expected is None else f", later replaced by {describe(expected)}"
        promises.append(says + ".")
    return Prediction(effect.id, " ".join(promises) or "Make no calendar changes.")


def _calendar(
    effect: UpdateCalendar, prediction: Prediction, final: FinalEvents, observed: dict[str, CalendarEvent]
) -> Outcome:
    findings: list[str] = []
    reading: list[str] = []
    came_true = True
    for uid in effect.changes():
        _, expected = final[uid]
        found = observed.get(uid)
        if found is None:
            title = expected.title if expected is not None else uid
            findings.append(f"The event “{title}” was absent.")
            reading.append(findings[-1])
        else:
            findings.append(f"The calendar listed {iso_event(found)}.")
            reading.append(f"The calendar listed {dated_event(found)}.")
        came_true = came_true and _same_event(expected, found)
    return Outcome(
        prediction,
        came_true,
        " ".join(findings) or "There were no event changes to verify.",
        observed_calendar=" ".join(reading) if reading != findings else None,
    )


def _delivery_summary(messages: tuple[SentMessage, ...], *, unexpected: bool = False) -> str:
    if not messages:
        return EMPTY_MAIL_LIST
    kind = "unexpected " if unexpected else ""
    noun = "letter" if len(messages) == 1 else "letters"
    recipients = _addresses(address for message in messages for address in message.to)
    return f"{len(messages)} {kind}{noun} went to {recipients}."


def _final_versions(effects: tuple[Effect, ...]) -> tuple[dict[str, tuple[int, UploadFile]], FinalEvents]:
    uploads: dict[str, tuple[int, UploadFile]] = {}
    calendar: dict[str, tuple[int, CalendarEvent | None]] = {}
    for index, effect in enumerate(effects):
        if isinstance(effect, UploadFile):
            uploads[path_key(effect.path)] = index, effect
        elif isinstance(effect, UpdateCalendar):
            calendar.update((uid, (index, event)) for uid, event in effect.changes().items())
    return uploads, calendar


def dated_promises(changes: tuple[UpdateCalendar, ...], seed: tuple[CalendarEvent, ...] = ()) -> dict[str, str]:
    """Use the original events, since even identical ISO ranges can differ on all-day status."""
    _, final = _final_versions(changes)
    titles = {e.uid: e.title for e in seed}
    titles.update((e.uid, e.title) for change in changes for e in change.added)
    return {
        effect.id: _calendar_prediction(effect, index, final, dated_event, titles).says
        for index, effect in enumerate(changes)
    }


def predictions(effects: tuple[Effect, ...]) -> tuple[Prediction, ...]:
    uploads, calendar = _final_versions(effects)
    promises: list[Prediction] = []
    for index, effect in enumerate(effects):
        if isinstance(effect, (SendEmail, ReplyEmail)):
            promise = Prediction(effect.id, mail_promise(effect))
        elif isinstance(effect, UploadFile):
            last, version = uploads[path_key(effect.path)]
            promise = _upload_prediction(effect, version, last > index)
        elif isinstance(effect, CreateFolder):
            promise = Prediction(effect.id, f"Create the folder “{effect.path}”.")
        else:
            promise = _calendar_prediction(effect, index, calendar)
        promises.append(promise)
    return (*promises, Prediction(None, "Nothing else left the building."))


def compare(effects: tuple[Effect, ...], seen: Observation) -> tuple[Outcome, ...]:
    uploads, calendar = _final_versions(effects)
    promises = predictions(effects)
    labels = {label_of(e.id) for e in effects if isinstance(e, (SendEmail, ReplyEmail))}

    sent: dict[str | None, list[SentMessage]] = defaultdict(list)
    for message in seen.sent:
        sent[message.label].append(message)
    files = {path_key(f.path): f for f in seen.files}
    folders = {path_key(path): path for path in seen.folders}
    events = {event.uid: event for event in seen.events}
    outcomes: list[Outcome] = []
    for effect, prediction in zip(effects, promises[:-1], strict=True):
        if isinstance(effect, (SendEmail, ReplyEmail)):
            outcome = _mail(effect, prediction, sent[label_of(effect.id)])
        elif isinstance(effect, UploadFile):
            path = path_key(effect.path)
            _, version = uploads[path]
            outcome = _upload(effect.path, version, prediction, files.get(path))
        elif isinstance(effect, CreateFolder):
            folder = folders.get(path_key(effect.path))
            finding = (
                f"The folder “{folder}” was present."
                if folder is not None
                else f"The folder “{effect.path}” was missing."
            )
            outcome = Outcome(prediction, folder is not None, finding)
        elif seen.calendar_present:
            outcome = _calendar(effect, prediction, calendar, events)
        else:
            outcome = Outcome(prediction, False, "The calendar file was missing.")
        outcomes.append(outcome)

    # Each promise accounts for at most one copy, even when the service repeated the label.
    extra = tuple(message for label, group in sent.items() for message in (group[1:] if label in labels else group))
    report = _delivery_summary(seen.sent)
    if extra:
        report += " " + _delivery_summary(extra, unexpected=True)
    elif seen.sent:
        report += " There were 0 unexpected letters."
    outcomes.append(Outcome(promises[-1], not extra, report, len(seen.sent)))
    return tuple(outcomes)

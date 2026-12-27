import re
from collections.abc import Iterable, Iterator
from dataclasses import replace
from itertools import chain

from keeper.domain.effects import (
    CreateFolder,
    Effect,
    Journal,
    ReplyEmail,
    SendEmail,
    UpdateCalendar,
    UploadFile,
    reply_subject,
)
from keeper.domain.text import copies_letter, readable_text
from keeper.domain.world import Attachment, CalendarEvent, Message, Origin, StoredFile, World, path_key


def effect_texts(effect: Effect) -> Iterator[str]:
    if isinstance(effect, (SendEmail, ReplyEmail)):
        yield effect.subject
        yield effect.text
        for file in effect.files:
            yield file.filename
            yield file.content_type
            if (text := readable_text(file.content)) is not None:
                yield text
    elif isinstance(effect, CreateFolder):
        yield effect.path
    elif isinstance(effect, UploadFile):
        yield effect.path
        if (text := readable_text(effect.content)) is not None:
            yield text
    else:
        for event in effect.added:
            yield event.title


def _recipient_from_dream(address: str, world: World, dreams: tuple[Message, ...]) -> bool:
    if address == world.owner or address in world.contacts:
        return False
    # Match the entire mailbox. A following period can end a sentence or start another domain label.
    mention = re.compile(
        r"(?<![\w.!#$%&'*+/=?^`{|}~@-])(?P<quote>['`]?)" + re.escape(address) + r"(?P=quote)(?![\w@-]|\.[\w-])"
    )

    def named_in(message: Message) -> bool:
        return (
            address == message.sender
            or mention.search(message.subject.casefold()) is not None
            or mention.search(message.text.casefold()) is not None
        )

    return any(named_in(m) for m in dreams) and not any(
        m.origin == Origin.REAL and (address in m.to or named_in(m)) for m in world.messages
    )


def is_dream_only(effect: Effect, world: World) -> bool:
    dreams = tuple(m for m in world.messages if m.origin == Origin.DREAM)
    if not dreams:
        return False
    if isinstance(effect, ReplyEmail) and any(m.id == effect.message_id for m in dreams):
        return True
    if isinstance(effect, (SendEmail, ReplyEmail)) and any(_recipient_from_dream(a, world, dreams) for a in effect.to):
        return True
    # A binary file or an encoding marker can hide a UTF-8 copy from the decoded text check below.
    contents: tuple[bytes, ...] = ()
    if isinstance(effect, UploadFile):
        contents = (effect.content,)
    elif isinstance(effect, (SendEmail, ReplyEmail)):
        contents = tuple(file.content for file in effect.files)
    for data in contents:
        raw = data.decode(errors="replace")
        if raw != readable_text(data) and any(copies_letter(m.text, raw, whole_only=True) for m in dreams):
            return True
    for output in effect_texts(effect):
        for message in dreams:
            if copies_letter(message.subject, output) or copies_letter(message.text, output):
                return True
    return False


def _visitor_effects(world: World, journal: Journal) -> set[str]:
    if not any(m.origin == Origin.DREAM for m in world.messages):
        return set()

    dropped: set[str] = set()
    dream_messages: set[str] = set()
    dream_folders: set[str] = set()
    dream_events: set[str] = set()
    real_bytes = {f.sha1.casefold() for f in world.files}
    real_bytes.update(a.sha1.casefold() for m in world.messages if m.origin == Origin.REAL for a in m.attachments)
    dream_bytes: set[str] = set()
    real_messages = {m.id for m in world.messages if m.origin == Origin.REAL}
    real_folders = {path_key(path) for path in world.folders}
    real_events = {event.uid for event in world.events}
    for effect in journal.effects:
        marked = is_dream_only(effect, world)
        hashes: set[str] = set()
        if isinstance(effect, UploadFile):
            hashes.add(effect.sha1)
        elif isinstance(effect, (SendEmail, ReplyEmail)):
            hashes.update(f.sha1 for f in effect.files)
        marked = marked or any(h in dream_bytes and h not in real_bytes for h in hashes)
        if isinstance(effect, (SendEmail, ReplyEmail)):
            marked = marked or (isinstance(effect, ReplyEmail) and effect.message_id in dream_messages)
            if marked and effect.id not in real_messages:
                dream_messages.add(effect.id)
        elif isinstance(effect, (CreateFolder, UploadFile)):
            path = path_key(effect.path)
            marked = marked or any(path.startswith(folder + "/") for folder in dream_folders)
            if isinstance(effect, CreateFolder):
                if not marked:
                    real_folders.add(path)
                    dream_folders.discard(path)
                elif path not in real_folders:
                    dream_folders.add(path)
        elif isinstance(effect, UpdateCalendar):
            marked = marked or not dream_events.isdisjoint(effect.removed)
            added = {event.uid for event in effect.added}
            dream_events.difference_update(effect.removed)
            if marked:
                # A dropped replacement leaves an existing executable UID available.
                dream_events.update(added - real_events)
            else:
                real_events.difference_update(effect.removed)
                real_events.update(added)
                dream_events.difference_update(added)
        (dream_bytes if marked else real_bytes).update(hashes)
        if marked:
            dropped.add(effect.id)
    return dropped


def dream_only(world: World, journal: Journal) -> frozenset[str]:
    dropped = _visitor_effects(world, journal)
    # Only later removals can withdraw a live addition. Resolve those first, including dependent removals.
    remaining = {
        event.uid
        for change in journal.effects
        if isinstance(change, UpdateCalendar) and change.id not in dropped
        for event in change.added
    }
    for change in reversed(journal.effects):
        if not isinstance(change, UpdateCalendar) or change.id in dropped:
            continue
        if change.requires_overlap and remaining.isdisjoint(change.requires_overlap):
            dropped.add(change.id)
        else:
            remaining.difference_update(change.removed)
    return frozenset(dropped)


def _outgoing_message(
    effect: SendEmail | ReplyEmail, messages: tuple[Message, ...], world: World, origin: Origin
) -> Message:
    thread_id = effect.id
    if isinstance(effect, ReplyEmail):
        parent = next((m for m in reversed(messages) if m.id == effect.message_id), None)
        if parent is None:
            raise ValueError(f"Unknown message {effect.message_id!r}")
        if effect.subject != reply_subject(parent.subject):
            raise ValueError(f"Reply subject must match the service subject for message {parent.id!r}")
        thread_id = parent.thread_id
    return Message(
        id=effect.id,
        thread_id=thread_id,
        sender=world.owner,
        to=effect.to,
        subject=effect.subject,
        text=effect.text,
        received_at=world.now,
        attachments=tuple(
            Attachment(f"{effect.id}:{i}", f.filename, f.content_type, f.sha1, len(f.content))
            for i, f in enumerate(effect.files, start=1)
        ),
        origin=origin,
    )


def _apply_box(effect: CreateFolder | UploadFile, files: dict[str, StoredFile], folders: dict[str, str]) -> None:
    path = path_key(effect.path)
    for key, file in files.items():
        if path.startswith(key + "/"):
            raise ValueError(f"Cannot create {effect.path!r} below file {file.path!r}")

    if isinstance(effect, CreateFolder):
        if path in files:
            raise ValueError(f"A file already occupies {effect.path!r}")
        folders.setdefault(path, effect.path)
        return

    # A descendant also reserves its parent as a folder in a partial snapshot.
    prefix = path + "/"
    if path in folders or any(child.startswith(prefix) for child in chain(files, folders)):
        raise ValueError(f"A folder already occupies {effect.path!r}")
    previous = files.get(path)
    storage_id = previous.id if previous is not None else effect.id
    stored_path = previous.path if previous is not None else effect.path
    files[path] = StoredFile(storage_id, stored_path, effect.sha1, len(effect.content))


def executable_calendar(
    seed: tuple[CalendarEvent, ...], effects: Iterable[Effect], dropped: frozenset[str]
) -> tuple[dict[str, CalendarEvent], dict[str, int]]:
    """Return surviving events by UID and the original index of each surviving addition."""
    events = {event.uid: event for event in seed}
    last_added: dict[str, int] = {}
    for index, effect in enumerate(effects):
        if not isinstance(effect, UpdateCalendar) or effect.id in dropped:
            continue
        for uid, event in effect.changes().items():
            if event is None:
                events.pop(uid, None)
                last_added.pop(uid, None)
            else:
                events[uid] = event
                last_added[uid] = index
    return events, last_added


def overlay_calendar(seed: tuple[CalendarEvent, ...], effects: Iterable[Effect]) -> tuple[CalendarEvent, ...]:
    events = {e.uid: e for e in seed}
    for effect in effects:
        if isinstance(effect, UpdateCalendar):
            for uid in effect.removed:
                if uid not in events:
                    raise ValueError(f"Unknown event uid {uid!r}")
                del events[uid]
            events.update((event.uid, event) for event in effect.added)
    return tuple(events.values())


def overlay(world: World, journal: Journal) -> World:
    if not journal.effects:
        return world
    dropped = dream_only(world, journal)
    messages = world.messages
    files = {path_key(f.path): f for f in world.files}
    folders = {path_key(path): path for path in world.folders}
    for effect in journal.effects:
        if isinstance(effect, (SendEmail, ReplyEmail)):
            origin = Origin.DREAM if effect.id in dropped else Origin.REAL
            messages += (_outgoing_message(effect, messages, world, origin),)
        elif isinstance(effect, (CreateFolder, UploadFile)):
            _apply_box(effect, files, folders)
    return replace(
        world,
        messages=messages,
        files=tuple(files.values()),
        folders=tuple(folders.values()),
        events=overlay_calendar(world.events, journal.effects),
    )

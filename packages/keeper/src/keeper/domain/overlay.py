import re
from collections.abc import Iterator
from dataclasses import replace
from hashlib import sha1

from keeper.domain.effects import CreateFolder, Effect, Journal, ReplyEmail, SendEmail, UpdateCalendar, UploadFile
from keeper.domain.text import shares_words
from keeper.domain.world import Attachment, Message, Origin, StoredFile, World


def _decoded(content: bytes) -> Iterator[str]:
    try:
        yield content.decode("utf-8")
    except UnicodeDecodeError:
        return


def effect_texts(effect: Effect) -> Iterator[str]:
    if isinstance(effect, (SendEmail, ReplyEmail)):
        yield effect.subject
        yield effect.text
        for file in effect.files:
            yield file.filename
            yield from _decoded(file.content)
    elif isinstance(effect, CreateFolder):
        yield effect.path
    elif isinstance(effect, UploadFile):
        yield effect.path
        yield from _decoded(effect.content)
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
    return any(
        shares_words(source, output)
        for output in effect_texts(effect)
        for message in dreams
        for source in (message.subject, message.text)
    )


def dream_only(world: World, journal: Journal) -> frozenset[str]:
    if not any(m.origin == Origin.DREAM for m in world.messages):
        return frozenset()

    dropped: set[str] = set()
    dream_messages: set[str] = set()
    dream_folders: set[str] = set()
    dream_events: set[str] = set()
    real_messages = {m.id for m in world.messages if m.origin == Origin.REAL}
    real_folders = {path.casefold() for path in world.folders}
    real_events = {event.uid for event in world.events}
    for effect in journal.effects:
        marked = is_dream_only(effect, world)
        if isinstance(effect, (SendEmail, ReplyEmail)):
            marked = marked or (isinstance(effect, ReplyEmail) and effect.message_id in dream_messages)
            if marked and effect.id not in real_messages:
                dream_messages.add(effect.id)
        elif isinstance(effect, (CreateFolder, UploadFile)):
            path = effect.path.casefold()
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
        if marked:
            dropped.add(effect.id)
    return frozenset(dropped)


def _outgoing_message(
    effect: SendEmail | ReplyEmail, messages: tuple[Message, ...], world: World, origin: Origin
) -> Message:
    thread_id = effect.id
    if isinstance(effect, ReplyEmail):
        parent = next((m for m in reversed(messages) if m.id == effect.message_id), None)
        if parent is None:
            raise ValueError(f"Unknown message {effect.message_id!r}")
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


def overlay(world: World, journal: Journal) -> World:
    if not journal.effects:
        return world
    dropped = dream_only(world, journal)
    messages = world.messages
    files = {f.path.casefold(): f for f in world.files}
    folders = {path.casefold(): path for path in world.folders}
    events = {e.uid: e for e in world.events}
    for effect in journal.effects:
        if isinstance(effect, (SendEmail, ReplyEmail)):
            origin = Origin.DREAM if effect.id in dropped else Origin.REAL
            messages += (_outgoing_message(effect, messages, world, origin),)
        elif isinstance(effect, CreateFolder):
            folders.setdefault(effect.path.casefold(), effect.path)
        elif isinstance(effect, UploadFile):
            path = effect.path.casefold()
            previous = files.get(path)
            storage_id = previous.id if previous is not None else effect.id
            stored_path = previous.path if previous is not None else effect.path
            digest = sha1(effect.content, usedforsecurity=False).hexdigest()
            files[path] = StoredFile(storage_id, stored_path, digest, len(effect.content))
        else:
            for uid in effect.removed:
                if uid not in events:
                    raise ValueError(f"Unknown event uid {uid!r}")
                del events[uid]
            events.update((event.uid, event) for event in effect.added)
    return replace(
        world,
        messages=messages,
        files=tuple(files.values()),
        folders=tuple(folders.values()),
        events=tuple(events.values()),
    )

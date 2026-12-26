import re
from collections.abc import Iterator
from dataclasses import replace
from hashlib import sha1

from keeper.domain.effects import CreateFolder, Effect, Journal, ReplyEmail, SendEmail, UploadFile
from keeper.domain.text import shares_words
from keeper.domain.world import Attachment, Message, Origin, StoredFile, World


def _decoded(content: bytes) -> Iterator[str]:
    try:
        yield content.decode("utf-8")
    except UnicodeDecodeError:
        return


def _effect_texts(effect: Effect) -> Iterator[str]:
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
        shares_words(output, source)
        for output in _effect_texts(effect)
        for message in dreams
        for source in (message.subject, message.text)
    )


def _outgoing_message(effect: SendEmail | ReplyEmail, messages: tuple[Message, ...], world: World) -> Message:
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
        origin=Origin.DREAM if is_dream_only(effect, world) else Origin.REAL,
    )


def overlay(world: World, journal: Journal) -> World:
    if not journal.effects:
        return world
    messages = world.messages
    files = {f.path: f for f in world.files}
    folders = dict.fromkeys(world.folders)
    events = {e.uid: e for e in world.events}
    for effect in journal.effects:
        if isinstance(effect, (SendEmail, ReplyEmail)):
            messages += (_outgoing_message(effect, messages, world),)
        elif isinstance(effect, CreateFolder):
            folders[effect.path] = None
        elif isinstance(effect, UploadFile):
            previous = files.get(effect.path)
            storage_id = previous.id if previous is not None else effect.id
            digest = sha1(effect.content, usedforsecurity=False).hexdigest()
            files[effect.path] = StoredFile(storage_id, effect.path, digest, len(effect.content))
        else:
            for uid in effect.removed:
                if uid not in events:
                    raise ValueError(f"Unknown event uid {uid!r}")
                del events[uid]
            events.update((event.uid, event) for event in effect.added)
    return replace(
        world, messages=messages, files=tuple(files.values()), folders=tuple(folders), events=tuple(events.values())
    )

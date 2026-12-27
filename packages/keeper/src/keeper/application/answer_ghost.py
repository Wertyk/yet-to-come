import json
from base64 import b64decode, b64encode
from collections.abc import Callable, Iterator
from datetime import datetime

from pydantic import ValidationError
from ytc_contract import tools
from ytc_contract.messages import FILE_BYTES, Ghost, ToolCall, ToolResult, WireModel, clip_text

from keeper.application.errors import ToolRefused, warn_attempt
from keeper.application.load_world import CALENDAR
from keeper.application.ports import CalendarCodec, FileReader, MailboxReader
from keeper.domain.calendar_permission import matching_title, overlapping_additions, overlaps, permits_removal
from keeper.domain.choices import CHANGE_LIMIT, LETTER_RESERVE, Choice, letters_only
from keeper.domain.effects import (
    CreateFolder,
    Effect,
    Journal,
    OutgoingFile,
    ReplyEmail,
    SendEmail,
    UpdateCalendar,
    UploadFile,
    reply_subject,
    writes_to_others,
)
from keeper.domain.overlay import effect_texts, is_dream_only, overlay, overlay_calendar
from keeper.domain.prophecy import executable
from keeper.domain.text import excerpt, readable_text
from keeper.domain.world import CalendarEvent, Message, World, check_path, path_key

PRIVATE_ADDRESS = "This text holds a private address of the household. Use the name instead."


def _json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _message(view: World, alias: str) -> tuple[int, Message]:
    for index, message in enumerate(view.messages):
        if alias == f"m{index + 1}":
            return index, message
    raise ToolRefused("Use a message id from list_messages, such as m1.")


def _listed(message: Message, alias: str) -> dict[str, object]:
    return {
        "id": alias,
        "sender": message.sender,
        "to": message.to,
        "subject": message.subject,
        "received_at": message.received_at.isoformat(),
        "attachments": [
            {"id": f"a{i}", "filename": a.filename, "content_type": a.content_type, "size": a.size}
            for i, a in enumerate(message.attachments, 1)
        ],
    }


def _outgoing(files: list[tools.WireFile]) -> tuple[OutgoingFile, ...]:
    return tuple(OutgoingFile(f.filename, f.content_type, b64decode(f.content_b64, validate=True)) for f in files)


def _time(stamp: str, now: datetime) -> datetime:
    parsed = datetime.fromisoformat(stamp)
    return parsed.replace(tzinfo=now.tzinfo) if parsed.tzinfo is None else parsed


def _size(size: int) -> None:
    if size > FILE_BYTES:
        raise ToolRefused("Choose a file of at most 256 KiB.")


def _download(seq: int, name: str, content: bytes, line: str) -> tuple[ToolResult, str]:
    _size(len(content))
    decoded = readable_text(content)
    preview = line if decoded is None else line + "\n" + clip_text(decoded, 4000)
    if decoded and len(decoded) > 4000:
        preview += "\n[More text in the saved file.]"
    return ToolResult(
        seq=seq, ok=True, text=preview, filename=name, content_b64=b64encode(content).decode("ascii")
    ), line


def _destination(view: World, path: str) -> None:
    check_path(path)
    key = path_key(path)
    if key == CALENDAR or key.startswith(CALENDAR + "/"):
        raise ToolRefused("Use add_event or remove_event to change calendar.ics.")
    parent = key.rpartition("/")[0]
    if parent and not any(path_key(folder) == parent for folder in view.folders):
        raise ToolRefused("Choose a parent from list_files or create the missing folder first.")


def _check_change(
    args: WireModel, world: World, view: World, journal: Journal, ghost: Ghost, errand: str
) -> tuple[str, ...]:
    if ghost == "future" and not isinstance(args, (tools.SendEmail, tools.Reply)) and letters_only(journal):
        raise ToolRefused(
            f"The last {LETTER_RESERVE} changes are kept for letters. Write to the people waiting, or finish."
        )
    if isinstance(args, tools.RemoveEvent):
        event = next((e for e in view.events if e.uid == args.uid), None)
        if event and permits_removal(errand, event.title, view.events, world.contact_names):
            return ()
        if ghost != "future":
            raise ToolRefused(
                f"The Ghost of {ghost.title()} never moves or cancels anything. Name the problem in your summary."
            )
        if event is None:
            raise ToolRefused("Use an event uid from list_events.")
        changes = executable(world, journal)
        if hits := overlapping_additions(event, changes):
            return hits
        if not any(isinstance(change, UpdateCalendar) and change.added for change in changes):
            raise ToolRefused(
                "Add the errand's date first, if any. If it overlaps, remove this event "
                "and add it again at a free time. Otherwise leave it and mention it in your summary."
            )
        raise ToolRefused("Nothing you added overlaps this event. Leave it in place and mention it in your summary.")
    if ghost == "future" and isinstance(args, tools.AddEvent) and (title := matching_title(args.title, view.events)):
        raise ToolRefused(
            f"“{excerpt(title, 40)}” is already in the calendar. Add the errand's date first. "
            "If it overlaps, remove the meeting and add it again."
        )
    return ()


def _change_texts(effect: Effect, view: World) -> Iterator[str]:
    yield from effect_texts(effect)
    # Include the fields the keeper resolves on behalf of the ghost.
    if isinstance(effect, (SendEmail, ReplyEmail)):
        yield from effect.to
        if isinstance(effect, ReplyEmail) and effect.quote:
            yield effect.quote
    elif isinstance(effect, UpdateCalendar) and effect.removed:
        yield from effect.removed
        yield from (event.title for event in view.events if event.uid in effect.removed)


def _future_receipt(line: str, errand: str, effect: Effect, world: World, journal: Journal) -> str:
    receipt = f"{line}\nThe errand is still only this: {errand} Finish as soon as it is done."
    if isinstance(effect, UpdateCalendar) and effect.added and not is_dream_only(effect, world):
        events = overlay_calendar(world.events, executable(world, journal))
        hits = [f"“{e.title}”" for e in events if overlaps(effect.added[0], e)]
        if hits:
            target = "that event" if len(hits) == 1 else "each of those events"
            receipt += (
                f"\nIt overlaps {', '.join(hits)}. Remove {target}, add it again at a free time, "
                "and tell the person it was with."
            )
    return receipt


def _change(
    args: WireModel,
    view: World,
    seed_count: int,
    effect_id: str,
    requires_overlap: tuple[str, ...],
) -> tuple[Effect, str]:
    if isinstance(args, tools.SendEmail):
        send = SendEmail(effect_id, tuple(args.to), args.subject, args.text, _outgoing(args.files))
        return send, f"Sent “{send.subject}” to {', '.join(send.to)}."
    if isinstance(args, tools.Reply):
        index, parent = _message(view, args.message_id)
        if index >= seed_count:
            raise ToolRefused("Reply to an original inbox letter or use send_email for a new letter.")
        to = (parent.sender,) if args.to is None else tuple(args.to)
        reply = ReplyEmail(
            effect_id,
            parent.id,
            to,
            reply_subject(parent.subject),
            args.text,
            _outgoing(args.files),
            parent.quoted_text,
            to_original_sender={a.casefold() for a in to} == {parent.sender},
        )
        return reply, f"Replied to “{parent.subject}” for {', '.join(reply.to)}."
    if isinstance(args, (tools.CreateFolder, tools.SaveFile)):
        _destination(view, args.path)
        if isinstance(args, tools.CreateFolder):
            return CreateFolder(effect_id, args.path), f"Created the folder “{args.path}”."
        return UploadFile(effect_id, args.path, b64decode(args.content_b64, validate=True)), f"Saved “{args.path}”."
    if isinstance(args, tools.AddEvent):
        uid = effect_id
        existing = {event.uid for event in view.events}
        while uid in existing:
            uid += "-event"
        event = CalendarEvent(uid, args.title, _time(args.start, view.now), _time(args.end, view.now))
        return UpdateCalendar(effect_id, added=(event,)), f"Added “{event.title}” to the calendar."
    if isinstance(args, tools.RemoveEvent):
        for event in view.events:
            if event.uid == args.uid:
                change = UpdateCalendar(effect_id, removed=(event.uid,), requires_overlap=requires_overlap)
                return change, f"Removed “{event.title}” from the calendar."
        raise ToolRefused("Use an event uid from list_events.")
    raise ToolRefused("Choose a tool from the list of available tools.")


class AnswerGhost:
    def __init__(
        self,
        mail: MailboxReader,
        files: FileReader,
        calendar: CalendarCodec,
        private: Callable[[str], bool] = lambda _: False,
    ) -> None:
        self.mail = mail
        self.files = files
        self.calendar = calendar
        self.private = private

    async def __call__(
        self,
        world: World,
        journal: Journal,
        call: ToolCall,
        *,
        run_id: str,
        ghost: Ghost,
        errand: str = "",
        choices: tuple[Choice, ...] = (),
        owner_name: str = "Noa",
    ) -> tuple[Journal, ToolResult, Effect | None, str]:
        try:
            model = tools.TOOL_ARGUMENTS.get(call.name)
            if model is None:
                raise ToolRefused("Choose a tool from the list of available tools.")
            args = model.model_validate(call.arguments)
            view = overlay(world, journal)
            result = await self._read(args, view, journal, len(world.messages), call.seq)
            if result is not None:
                reply, line = result
                return journal, reply, None, excerpt(line, 160)
            history = choices[-10:]
            limit = min(CHANGE_LIMIT, max(c.effects for c in history)) if ghost == "past" and history else CHANGE_LIMIT
            if len(journal.effects) >= limit:
                if limit < CHANGE_LIMIT:
                    raise ToolRefused(f"{owner_name.split()[0]} never did more than this in one errand. Finish now.")
                raise ToolRefused(f"All {limit} changes are used. Read the world or finish with a summary.")
            requires_overlap = _check_change(args, world, view, journal, ghost, errand)
            # An encoded recipient may not even parse as a mailbox. Give the same guidance for it.
            if isinstance(args, (tools.SendEmail, tools.Reply)) and any(map(self.private, args.to or ())):
                raise ToolRefused(PRIVATE_ADDRESS)
            effect_id = f"{run_id}-{ghost}-{len(journal.effects) + 1}"
            effect, line = _change(args, view, len(world.messages), effect_id, requires_overlap)
            if any(map(self.private, _change_texts(effect, view))):
                raise ToolRefused(PRIVATE_ADDRESS)
            if isinstance(effect, (SendEmail, ReplyEmail)) and not writes_to_others(effect, view.owner):
                raise ToolRefused(
                    "The owner reads your summary. Write only to other people, and to nobody if nobody waits."
                )
            updated = journal.add(effect)
            overlay(world, updated)  # Check the same path and identity rules the next read will use.
            line = excerpt(line, 160)
            count = len(updated.effects)
            receipt = (
                _future_receipt(line, errand, effect, world, journal)
                if ghost == "future"
                else f"{line}\nChange {count} of {limit}."
            )
            if count == limit:
                receipt += " Finish now."
            return updated, ToolResult(seq=call.seq, ok=True, text=receipt), effect, line
        except ToolRefused as error:
            guidance = str(error)
        except ValidationError as error:
            detail = error.errors(include_input=False, include_url=False)[0]
            field = ".".join(str(part) for part in detail["loc"])
            guidance = f"Check {field or 'the arguments'} for {call.name}. {detail['msg']}."
        except ValueError:
            if call.name in {"send_email", "reply"}:
                guidance = "Use bare email addresses and a single valid filename for each attachment."
            elif call.name == "add_event":
                guidance = "Use ISO dates and times with the end at or after the start."
            else:
                guidance = "Choose a valid relative path from list_files. Files and folders need distinct names."
        except Exception as error:
            warn_attempt(run_id, "read for ghost", error)
            # Reader errors can contain private service ids or signed URLs.
            guidance = "Refresh the list and try reading the item again."
        line = excerpt(guidance, 160)
        return journal, ToolResult(seq=call.seq, ok=False, text=line), None, line

    async def _read(
        self,
        args: WireModel,
        view: World,
        journal: Journal,
        seed_count: int,
        seq: int,
    ) -> tuple[ToolResult, str] | None:
        if isinstance(args, tools.ListMessages):
            text = _json([_listed(m, f"m{i}") for i, m in enumerate(view.messages, 1)])
            count = len(view.messages)
            line = f"Looked through {count} {'letter' if count == 1 else 'letters'}."
        elif isinstance(args, tools.ReadMessage):
            _, message = _message(view, args.id)
            text = _json({**_listed(message, args.id), "text": message.text})
            line = f"Read “{message.subject}” from {message.sender}."
        elif isinstance(args, tools.SaveAttachment):
            index, message = _message(view, args.message_id)
            for i, attachment in enumerate(message.attachments):
                if args.attachment_id == f"a{i + 1}":
                    _size(attachment.size)
                    if index < seed_count:
                        content = attachment.content
                        if content is None:
                            content = await self.mail.attachment(message.id, attachment.id)
                    else:
                        source = next(
                            e for e in journal.effects if isinstance(e, (SendEmail, ReplyEmail)) and e.id == message.id
                        )
                        content = source.files[i].content
                    return _download(seq, attachment.filename, content, f"Read the attachment “{attachment.filename}”.")
            raise ToolRefused("Use an attachment id from read_message, such as a1.")
        elif isinstance(args, tools.ListFiles):
            paths = [file.path for file in view.files]
            if not any(path_key(path) == CALENDAR for path in paths):
                paths.append(CALENDAR)
            text = _json({"folders": view.folders, "files": paths})
            count = len(paths)
            line = f"Looked through {count} {'file' if count == 1 else 'files'}."
        elif isinstance(args, tools.ReadFile):
            return await self._read_file(seq, args.path, view, journal)
        elif isinstance(args, tools.ListEvents):
            text = _json(
                [
                    {"uid": e.uid, "title": e.title, "start": e.start.isoformat(), "end": e.end.isoformat()}
                    for e in view.events
                ]
            )
            line = "Looked at the calendar."
        else:
            return None
        return ToolResult(seq=seq, ok=True, text=text), line

    async def _read_file(self, seq: int, path: str, view: World, journal: Journal) -> tuple[ToolResult, str]:
        check_path(path)
        key = path_key(path)
        if key == CALENDAR:
            return _download(seq, CALENDAR, self.calendar.render(view.events), "Read the calendar.")
        file = next((f for f in view.files if path_key(f.path) == key), None)
        if file is None:
            raise ToolRefused("Use a file path from list_files.")
        _size(file.size)
        latest = next(
            (e for e in reversed(journal.effects) if isinstance(e, UploadFile) and path_key(e.path) == key), None
        )
        content = latest.content if latest is not None else file.content
        if content is None:
            content = await self.files.read(file.path)
        return _download(seq, file.path.rpartition("/")[2], content, f"Read “{file.path}”.")

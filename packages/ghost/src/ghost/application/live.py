from base64 import b64decode, b64encode
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from dataclasses import replace
from mimetypes import types_map
from posixpath import basename, splitext

from pydantic import TypeAdapter, ValidationError
from ytc_contract.calls import selected_calls
from ytc_contract.messages import (
    CHAT_BYTES,
    FILE_BYTES,
    GHOST_PACKET_BYTES,
    MODEL_TURNS,
    SUMMARY_LIMIT,
    Brief,
    ChatMessage,
    Failed,
    Finished,
    JsonObject,
    ModelCall,
    ToolInvocation,
    ToolResult,
    ToolSpec,
    WireModel,
    clip_text,
)
from ytc_contract.tools import ReadFile, SaveAttachment

from ghost.application import tools
from ghost.application.ports import Disk, Keeper, Shell, ToolRefused
from ghost.application.prompt import system_prompt
from ghost.domain.loop import Batch, Call, End, Life, Message

_JSON = TypeAdapter(JsonObject)
RESULT_LIMIT = 20_000
type Use = Callable[[str, JsonObject], Awaitable[ToolResult]]


def _calls(kept: list[ToolInvocation]) -> tuple[Call, ...]:
    # Half a chat message leaves room for 20,000 characters even if every character needs JSON escaping.
    reference_bytes = sum(len(c.model_dump_json(exclude={"arguments"}).encode()) for c in kept)
    compact = reference_bytes > CHAT_BYTES // 2
    assign_ids = compact or len({c.id for c in kept if c.id}) != len(kept)
    return tuple(
        Call(
            f"call-{i}" if assign_ids else c.id,
            c.name if c.name and (not compact or c.name in tools.ARGUMENTS) else "(unknown)",
            _JSON.dump_json(c.arguments).decode(),
        )
        for i, c in enumerate(kept, 1)
    )


def _message(m: Message) -> ChatMessage:
    calls = [ToolInvocation(id=c.id, name=c.name, arguments=_JSON.validate_json(c.arguments)) for c in m.calls]
    try:
        return ChatMessage(
            role=m.role, content=m.content, tool_calls=calls, tool_name=m.tool_name, tool_call_id=m.tool_call_id
        )
    except ValidationError:
        if m.role != "assistant":
            raise
        # ModelAnswer has no per-message byte bound. Preserve call identities for all the following tool replies.
        compact = [ToolInvocation(id=c.id, name=c.name, arguments={}) for c in calls]
        return ChatMessage(
            role="assistant",
            content=clip_text(m.content, RESULT_LIMIT) + "\n[Large model answer shortened.]",
            tool_calls=compact,
        )


def _question(life: Life, offered: list[ToolSpec], seq: int) -> list[ChatMessage]:
    """Keep the prompt, the errand and as many complete recent turns as fit on the wire."""
    prompt, errand, *history = life.question()
    first = [_message(prompt), _message(errand)]
    envelope = ModelCall(seq=seq, messages=first, tools=offered)
    remaining = GHOST_PACKET_BYTES - len(envelope.model_dump_json().encode())
    recent: list[ChatMessage] = []
    for entry in reversed(history):
        message = _message(entry)
        remaining -= len(message.model_dump_json().encode()) + 1  # Include the separating comma.
        if remaining < 0:
            break
        recent.append(message)
    while recent and recent[-1].role != "assistant":
        recent.pop()
    return [*first, *reversed(recent)]


@contextmanager
def _access(action: str) -> Generator[None]:
    try:
        yield
    except ToolRefused:
        raise
    except FileNotFoundError as error:
        raise ToolRefused(f"{action} could not find the file. Check the local path.") from error
    except Exception as error:
        raise ToolRefused(f"{action} failed ({type(error).__name__}).") from error


def _encode(data: bytes) -> str:
    if len(data) > FILE_BYTES:
        raise ToolRefused("Choose a file of at most 256 KiB.")
    return b64encode(data).decode("ascii")


class Live:
    def __init__(self, keeper: Keeper, shell: Shell, disk: Disk) -> None:
        self.keeper = keeper
        self.shell = shell
        self.disk = disk

    async def __call__(self, brief: Brief) -> Finished | Failed:
        seq = 1

        async def use(tool: str, arguments: JsonObject) -> ToolResult:
            nonlocal seq
            with _access(tool):
                reply = await self.keeper.use(tool, arguments)
            seq = reply.seq + 1
            return reply

        try:
            state: Life | Batch | End = Life.start(system_prompt(brief), brief.errand, MODEL_TURNS)
            while not isinstance(state, End):
                if isinstance(state, Batch):
                    state = await self._batch(state, use)
                else:
                    offered = [t for t in tools.TOOLS if state.remaining > 1 or t.name == "finish"]
                    reply = await self.keeper.ask_model(_question(state, offered, seq), offered)
                    seq = reply.seq + 1
                    kept, dropped = selected_calls(reply.tool_calls, last_turn=False)
                    state = state.answer(reply.text, _calls(kept), dropped)
            if state.kind == "finished":
                return Finished(seq=seq, summary=clip_text(state.text, SUMMARY_LIMIT))
            return Failed(seq=seq, reason=state.text)
        except Exception as error:
            return Failed(seq=seq, reason=type(error).__name__)

    async def _batch(self, batch: Batch, use: Use) -> Life | End:
        replies: list[str] = []
        life = batch.life
        failed_call = False
        for index, call in enumerate(batch.calls):
            notice = batch.notice(index)
            try:
                if life.remaining == 0 and call.name != "finish":
                    raise ToolRefused("Only finish is available on the last turn.")
                result = await self._tool(call, use)
                if isinstance(result, End):
                    refusal_text = life.finish_refusal(failed_call=failed_call)
                    if refusal_text is None:
                        return result
                    if not life.remaining:
                        return End("failed", refusal_text)
                    if not failed_call:
                        life = replace(life, summary_checked=True)
                    result = refusal_text
                elif call.name in {"send_email", "reply", "create_folder", "save_file", "add_event", "remove_event"}:
                    life = replace(
                        life,
                        changes=(*life.changes, result.partition("\n")[0]),
                        has_letter=life.has_letter or call.name in {"reply", "send_email"},
                    )
            except ToolRefused as refusal:
                failed_call = True
                result = str(refusal)
            try:
                replies.append(self._preview(result, notice))
            except ToolRefused as refusal:
                failed_call = True
                replies.append(str(refusal) + notice)
        return replace(batch, life=life).resume(tuple(replies))

    def _preview(self, result: str, notice: str) -> str:
        if len(result) + len(notice) <= RESULT_LIMIT:
            return result + notice
        try:
            with _access("Saving the full tool result"):
                path = self.disk.save("tool-result.txt", result.encode())
        except ToolRefused as error:
            raise ToolRefused(
                "The tool result was too large and could not be saved. Request a smaller result."
            ) from error
        suffix = f'\n[Remaining output omitted. Full tool result in "{path}".]{notice}'
        return clip_text(result, RESULT_LIMIT - len(suffix)) + suffix

    def _read(self, path: str) -> bytes:
        with _access("Reading the local file"):
            return self.disk.read(path)

    def _arguments(self, args: WireModel) -> JsonObject:
        if isinstance(args, tools.SaveFile):
            data = args.text.encode() if args.text is not None else self._read(args.local_file or "")
            return {"path": args.path, "content_b64": _encode(data)}
        if isinstance(args, (tools.SendEmail, tools.Reply)):
            arguments = args.model_dump(mode="json", exclude={"attachments"})
            files = []
            for path in args.attachments:
                name = basename(path)
                mime = types_map.get(splitext(name)[1].lower(), "application/octet-stream")
                files.append({"filename": name, "content_type": mime, "content_b64": _encode(self._read(path))})
            arguments["files"] = files
            return _JSON.validate_python(arguments)
        return _JSON.validate_python(args.model_dump(mode="json"))

    async def _tool(self, call: Call, use: Use) -> str | End:
        schema = tools.ARGUMENTS.get(call.name)
        if schema is None:
            raise ToolRefused(f"Unknown tool {call.name}. Choose a listed tool.")
        try:
            args = schema.model_validate_json(call.arguments)
        except ValidationError as error:
            detail = error.errors(include_input=False, include_url=False)[0]
            field = ".".join(str(p) for p in detail["loc"]) or "the arguments"
            raise ToolRefused(f"Check {field} for {call.name}. {detail['msg']}") from error

        if isinstance(args, tools.Finish):
            return End.finished(args.summary)
        if isinstance(args, tools.Run):
            with _access("The shell command"):
                shell = await self.shell.run(args.command)
            status = " (timed out)" if shell.timed_out else ""
            report = f"Exit code {shell.exit_code}{status}\n{shell.output}"
            if shell.timed_out or shell.exit_code:
                raise ToolRefused(report)
            return report

        reply = await use(call.name, self._arguments(args))
        if not reply.ok:
            raise ToolRefused("Refused. " + reply.text)
        if isinstance(args, (ReadFile, SaveAttachment)):
            if reply.filename is None or reply.content_b64 is None:
                raise ToolRefused("The keeper returned an incomplete file. Request it again.")
            try:
                data = b64decode(reply.content_b64, validate=True)
            except ValueError as error:
                raise ToolRefused("The keeper returned unreadable file data.") from error
            with _access("Saving the downloaded file"):
                path = self.disk.save(reply.filename, data)
            return f'Saved to "{path}" on your own computer ({len(data)} bytes).\n{reply.text}'
        return reply.text

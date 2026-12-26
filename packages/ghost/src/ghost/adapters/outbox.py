import asyncio

from ytc_contract.messages import (
    ChatMessage,
    Failed,
    Finished,
    GhostRequest,
    JsonObject,
    KeeperReply,
    ModelAnswer,
    ModelCall,
    ToolCall,
    ToolResult,
    ToolSpec,
)


class RunClosed(Exception):
    pass


class ReplyConflict(Exception):
    pass


class Outbox:
    """One event loop owns the slot. Publishing and accepting a reply have no suspension point."""

    def __init__(self) -> None:
        self._kinds: list[str] = []
        self._open: GhostRequest | None = None
        self._waiting: asyncio.Future[KeeperReply] | None = None
        self._changed = asyncio.Event()
        self._closed = False

    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    def _publish(self, packet: GhostRequest) -> None:
        if self._closed:
            raise RunClosed
        if self._open is not None or packet.seq != len(self._kinds) + 1:
            raise RuntimeError("Only one numbered request can be open at a time.")
        self._open = packet
        self._kinds.append(packet.kind)
        self._notify()

    async def _exchange(self, request: ModelCall | ToolCall) -> KeeperReply:
        self._publish(request)
        waiting = asyncio.Future[KeeperReply]()
        self._waiting = waiting
        return await waiting

    async def ask_model(self, messages: list[ChatMessage], tools: list[ToolSpec]) -> ModelAnswer:
        reply = await self._exchange(ModelCall(seq=len(self._kinds) + 1, messages=messages, tools=tools))
        if not isinstance(reply, ModelAnswer):
            raise RuntimeError("Expected a model answer.")
        return reply

    async def use(self, tool: str, arguments: JsonObject) -> ToolResult:
        reply = await self._exchange(ToolCall(seq=len(self._kinds) + 1, name=tool, arguments=arguments))
        if not isinstance(reply, ToolResult):
            raise RuntimeError("Expected a tool result.")
        return reply

    def finish(self, end: Finished | Failed) -> None:
        self._publish(end)

    async def next(self, after: int) -> GhostRequest:
        while not self._closed:
            if self._open is not None and self._open.seq > after:
                return self._open
            await self._changed.wait()
        raise RunClosed

    def reply(self, answer: KeeperReply) -> None:
        if self._closed:
            raise RunClosed
        if answer.seq > len(self._kinds) or self._kinds[answer.seq - 1] != answer.kind:
            raise ReplyConflict
        if self._open is None or answer.seq < self._open.seq:
            return
        if self._waiting is None:
            raise ReplyConflict
        self._waiting.set_result(answer)
        self._waiting = None
        self._open = None
        self._notify()

    def close(self) -> None:
        self._closed = True
        if self._waiting is not None:
            self._waiting.cancel()
        self._notify()

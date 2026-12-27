from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, Field, TypeAdapter
from ytc_contract.messages import ChatMessage, JsonObject, ToolInvocation, ToolSpec

from keeper.adapters.gateway import Gateway


class _Function(BaseModel):
    name: str = Field(min_length=1)
    arguments: JsonObject | str


class _Call(BaseModel):
    id: str | None = None
    function: _Function


class _Answer(BaseModel):
    role: Literal["assistant"]
    content: str
    tool_calls: list[_Call] = Field(default_factory=list)


class _Chat(BaseModel):
    message: _Answer
    done: Literal[True]


_ARGUMENTS = TypeAdapter(JsonObject)


def _answer(data: bytes) -> tuple[str, list[ToolInvocation]]:
    message = _Chat.model_validate_json(data).message
    ids = {call.id for call in message.tool_calls if call.id}
    if len(ids) != sum(bool(call.id) for call in message.tool_calls):
        raise ValueError("Duplicate tool call ids.")
    invocations = []
    serial = 1
    for call in message.tool_calls:
        identifier = call.id
        if not identifier:
            while f"call-{serial}" in ids:
                serial += 1
            identifier = f"call-{serial}"
            ids.add(identifier)
        args = call.function.arguments
        arguments = _ARGUMENTS.validate_json(args) if isinstance(args, str) else args
        invocations.append(ToolInvocation(id=identifier, name=call.function.name, arguments=arguments))
    return message.content, invocations


def _message(message: ChatMessage) -> dict[str, object]:
    data: dict[str, object] = {"role": message.role, "content": message.content}
    if message.role == "tool":
        data.update(tool_name=message.tool_name, tool_call_id=message.tool_call_id)
    if message.tool_calls:
        data["tool_calls"] = [
            {"id": call.id, "function": {"name": call.name, "arguments": call.arguments}} for call in message.tool_calls
        ]
    return data


class LanguageModel:
    def __init__(self, gateway: Gateway, model: str, options: Mapping[str, object]) -> None:
        self._gateway = gateway
        self._model = model
        self._options = dict(options)

    async def chat(self, messages: list[ChatMessage], tools: list[ToolSpec]) -> tuple[str, list[ToolInvocation]]:
        payload = {
            "model": self._model,
            "stream": False,
            "think": False,
            "options": self._options,
            "messages": [_message(m) for m in messages],
            "tools": [{"type": "function", "function": tool.model_dump()} for tool in tools],
        }
        return await self._gateway.model_json(f"ask model {self._model}", "/api/chat", _answer, json=payload)

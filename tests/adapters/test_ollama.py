import json

import httpx
import pytest
from keeper.adapters.ollama import LanguageModel
from keeper.application.errors import ModelUnavailable
from ytc_contract.messages import ChatMessage, ToolInvocation, ToolSpec

from tests.adapters.support import Connect, body, response, route


async def test_chat_preserves_the_tool_conversation_and_drops_thinking(connect: Connect) -> None:
    requests = []

    def chat(request: httpx.Request) -> httpx.Response:
        assert route(request) == "/api/chat"
        assert request.extensions["timeout"]["read"] == 120
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            answer = body("ollama/chat_tool_call")
            answer["message"]["thinking"] = "Internal thinking"
            return httpx.Response(200, json=answer)
        return response("ollama/chat_after_tool")

    model = LanguageModel(connect(chat), "deepseek-v4.1-flash", {"temperature": 0.3})
    messages = [ChatMessage(role="user", content="When is dinner?")]
    tools = [ToolSpec(name="list_events", description="Read the calendar", parameters={"type": "object"})]
    text, calls = await model.chat(messages, tools)
    assert text == body("ollama/chat_tool_call")["message"]["content"]
    assert calls == [ToolInvocation(id="call_avt815dp", name="list_events", arguments={"day": "2026-12-30"})]
    messages.extend(
        [
            ChatMessage(role="assistant", content=text, tool_calls=calls),
            ChatMessage(role="tool", content="Dinner at seven", tool_name=calls[0].name, tool_call_id=calls[0].id),
        ]
    )
    assert await model.chat(messages, tools) == (body("ollama/chat_after_tool")["message"]["content"], [])
    payload = requests[-1]
    assert all(request["think"] is False for request in requests)
    assert payload["stream"] is False
    assert payload["model"] == "deepseek-v4.1-flash"
    assert payload["options"] == {"temperature": 0.3}
    assert payload["tools"] == [{"type": "function", "function": tools[0].model_dump()}]
    assert payload["messages"][1]["tool_calls"] == [
        {"id": calls[0].id, "function": {"name": "list_events", "arguments": calls[0].arguments}}
    ]
    assert payload["messages"][2] == messages[2].model_dump(exclude_defaults=True)


async def test_missing_ids_and_string_arguments(connect: Connect) -> None:
    def chat(request: httpx.Request) -> httpx.Response:
        answer = body("ollama/chat_tool_call")
        fn = {"function": {"name": "run", "arguments": '{"command":"pwd"}'}}
        answer["message"]["tool_calls"] = [fn, {**fn, "id": "call-1"}, fn]
        return httpx.Response(200, json=answer)

    _, calls = await LanguageModel(connect(chat), "local:cloud", {}).chat([], [])
    assert len({call.id for call in calls}) == 3
    assert calls[1].id == "call-1"
    assert all(call.arguments == {"command": "pwd"} for call in calls)


@pytest.mark.parametrize("bad", [None, [], "null", "[]", "not-json"])
async def test_non_object_arguments_make_the_model_unavailable(connect: Connect, bad: object) -> None:
    def chat(request: httpx.Request) -> httpx.Response:
        answer = body("ollama/chat_tool_call")
        answer["message"]["tool_calls"][0]["function"]["arguments"] = bad
        return httpx.Response(200, json=answer)

    with pytest.raises(ModelUnavailable):
        await LanguageModel(connect(chat), "local:cloud", {}).chat([], [])


@pytest.mark.parametrize("failure", ["timeout", "connect", "dropped", "429", "500", "unknown"])
async def test_model_failures_are_returned_without_a_retry(connect: Connect, failure: str) -> None:
    calls = []

    def unavailable(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if failure == "unknown":
            return response("ollama/chat_unknown_model")
        if failure == "timeout":
            raise httpx.ReadTimeout("timeout")
        if failure == "connect":
            raise httpx.ConnectError("unavailable")
        if failure == "dropped":
            raise httpx.RemoteProtocolError("dropped")
        return httpx.Response(int(failure))

    with pytest.raises(ModelUnavailable, match="no-such-model"):
        await LanguageModel(connect(unavailable), "no-such-model", {}).chat([], [])
    assert len(calls) == 1

import base64

import pytest
from pydantic import TypeAdapter, ValidationError
from ytc_contract.messages import Brief, ChatMessage, GhostRequest, KeeperReply, ModelCall
from ytc_contract.tools import TOOL_ARGUMENTS

REQUEST = TypeAdapter(GhostRequest)
REPLY = TypeAdapter(KeeperReply)


def test_discriminators_and_round_trip() -> None:
    call = REQUEST.validate_python(
        {
            "kind": "model",
            "seq": 1,
            "messages": [
                {"role": "system", "content": "Help."},
                {"role": "user", "content": "Read my mail."},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"id": "c1", "name": "list_messages", "arguments": {}}],
                },
                {"role": "tool", "content": "[]", "tool_name": "list_messages", "tool_call_id": "c1"},
            ],
            "tools": [{"name": "list_messages", "description": "List mail", "parameters": {"type": "object"}}],
        }
    )
    assert isinstance(call, ModelCall)
    assert REQUEST.validate_json(call.model_dump_json()) == call
    answer = REPLY.validate_python({"kind": "model", "seq": 1, "text": "Done.", "tool_calls": []})
    assert REPLY.validate_json(answer.model_dump_json()) == answer
    with pytest.raises(ValidationError, match="frozen"):
        setattr(answer, "seq", 2)  # noqa: B010


@pytest.mark.parametrize(
    "packet",
    [
        {"kind": "oops", "seq": 1},
        {"kind": "finished", "seq": 0, "summary": "done"},
        {"kind": "finished", "seq": True, "summary": ""},
        {"kind": "failed", "seq": 1, "reason": "x" * 501},
        {"kind": "finished", "seq": 1, "summary": "x" * 2001},
        {"kind": "failed", "seq": 1, "reason": "", "extra": 0},
        {"kind": "model", "seq": 1, "messages": [{"role": "user", "content": ""}] * 156, "tools": []},
        {"kind": "model", "seq": 1, "messages": [], "tools": [{"name": "n", "description": "", "parameters": {}}] * 21},
    ],
)
def test_bad_request_schema(packet: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        REQUEST.validate_python(packet)


@pytest.mark.parametrize(
    "message",
    [
        {"role": "tool", "content": "ok"},
        {"role": "user", "content": "x", "tool_call_id": "a"},
        {"role": "user", "content": "", "tool_calls": [{"id": "c", "name": "x", "arguments": {}}]},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c", "name": "x", "arguments": "[]"}]},
        {"role": "user", "content": "🌏" * 65536},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c", "name": "x", "arguments": {"x": "a" * 262144}}],
        },
    ],
)
def test_chat_message_shape_and_utf8_size(message: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ChatMessage.model_validate(message)


def test_brief_requires_an_opaque_url_component_and_a_zoned_date() -> None:
    values = dict(run_id="r012de", ghost="past", persona="Remember.", errand="Read.", owner="o@o.example")
    brief = Brief.model_validate({**values, "now": "2026-12-28T09:00:00+02:00"})
    assert Brief.model_validate_json(brief.model_dump_json()) == brief
    for changes in ({"run_id": "two/runs"}, {"now": "2026-12-28T09:00:00"}):
        with pytest.raises(ValidationError):
            Brief.model_validate({**brief.model_dump(), **changes})


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("list_messages", {"unread": True}),
        ("send_email", {"to": ["x"] * 11, "subject": "", "text": "", "files": []}),
        ("send_email", {"to": ["x"], "subject": "s" * 201, "text": "", "files": []}),
        ("reply", {"message_id": "m1", "text": "x" * 20001, "files": []}),
        ("add_event", {"title": "x" * 201, "start": "2026-12-28", "end": "2026-12-29"}),
        (
            "reply",
            {
                "message_id": "m1",
                "text": "ok",
                "files": [{"filename": "x", "content_type": "x", "content_b64": ""}] * 6,
            },
        ),
        ("save_file", {"path": "x", "content_b64": "!!!!"}),
    ],
)
def test_tool_limits_in_the_schema(tool: str, args: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        TOOL_ARGUMENTS[tool].model_validate(args)


@pytest.mark.parametrize("size", [262144, 262145])
def test_file_limit_counts_decoded_bytes(size: int) -> None:
    encoded = base64.b64encode(b"a" * size).decode()
    for name, args in (
        ("save_file", {"path": "note", "content_b64": encoded}),
        (
            "reply",
            {
                "message_id": "m1",
                "text": "",
                "files": [{"filename": "note", "content_type": "text/plain", "content_b64": encoded}],
            },
        ),
    ):
        if size == 262144:
            TOOL_ARGUMENTS[name].model_validate(args)
        else:
            with pytest.raises(ValidationError):
                TOOL_ARGUMENTS[name].model_validate(args)


@pytest.mark.parametrize("content", ["!", base64.b64encode(b"x" * 262145).decode()], ids=["bad-base64", "oversize"])
def test_binary_tool_replies_obey_the_same_file_limit(content: str) -> None:
    with pytest.raises(ValidationError):
        REPLY.validate_python({"kind": "tool", "seq": 1, "ok": True, "text": "File.", "content_b64": content})


def test_only_the_rehearsal_prefix_can_extend_a_full_errand() -> None:
    from ytc_contract.messages import REHEARSAL_PREFIX, Errand

    validate = TypeAdapter(Errand).validate_python
    assert validate(REHEARSAL_PREFIX + "e" * 300) == REHEARSAL_PREFIX + "e" * 300
    for invalid in ("e" * 301, REHEARSAL_PREFIX + "e" * 301):
        with pytest.raises(ValidationError):
            validate(invalid)

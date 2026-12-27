from base64 import b64encode
from dataclasses import replace

import pytest
from keeper.application.answer_ghost import AnswerGhost
from keeper.domain.effects import CreateFolder, Journal
from keeper.domain.world import CalendarEvent
from ytc_contract.messages import ToolCall

from tests.application.fakes import FAMILY, NOW, Desk, tool

PRIVATE = "mailbox@private.example"
REFUSAL = "This text holds a private address of the household. Use the name instead."


def attachment(name: str = "menu.txt", content: bytes = b"Soup") -> dict[str, str]:
    return {"filename": name, "content_type": "application/octet-stream", "content_b64": b64encode(content).decode()}


@pytest.mark.parametrize(
    "call",
    [
        tool(1, "send_email", to=[FAMILY, PRIVATE], subject="Plan", text="Yes."),
        tool(1, "send_email", to=[FAMILY], subject=f"For {PRIVATE}", text="Yes."),
        tool(1, "send_email", to=[FAMILY], subject="Plan", text=f"Ask {PRIVATE}."),
        tool(1, "send_email", to=[FAMILY], subject="Plan", text="Yes.", files=[attachment(PRIVATE + ".txt")]),
        tool(1, "reply", message_id="m1", to=[PRIVATE], text="Yes."),
        tool(1, "reply", message_id="m1", text=PRIVATE),
        tool(
            1, "reply", message_id="m1", text="Yes.", files=[attachment(), attachment(content=PRIVATE.encode("utf-16"))]
        ),
        tool(1, "reply", message_id="m2", text="Thanks."),
        tool(1, "create_folder", path="Notes for " + PRIVATE),
        tool(1, "save_file", path=PRIVATE + ".txt", content_b64=""),
        tool(1, "save_file", path="note", content_b64=b64encode(("x" * 5000 + PRIVATE).encode("utf-32")).decode()),
        tool(1, "add_event", title="Visit with " + PRIVATE, start="2026-12-30", end="2026-12-31"),
        tool(1, "remove_event", uid="visit"),
    ],
    ids=[
        "recipient",
        "subject",
        "body",
        "attachment-name",
        "reply-recipient",
        "reply-body",
        "attachment-text",
        "visitor-quote",
        "folder",
        "filename",
        "file-text",
        "event-title",
        "removed-title",
    ],
)
async def test_refused_change_leaves_the_first_slot_for_a_safe_retry(desk: Desk, call: ToolCall) -> None:
    desk.live.answer = AnswerGhost(desk.mail, desk.seed, desk.calendar, private=lambda text: PRIVATE in text)
    event = CalendarEvent("visit", "Lunch with " + PRIVATE, NOW, NOW)
    desk.seed.contents["calendar.ics"] = desk.calendar.render((event,))
    run = await desk.dream(
        [call, tool(2, "create_folder", path="Notes")], f"Contact {PRIVATE}.", errand="Cancel lunch."
    )
    refused, accepted = desk.fleet.replies["past"]
    assert refused.kind == "tool"
    assert not refused.ok
    assert refused.text == REFUSAL
    assert accepted.kind == "tool"
    assert accepted.ok
    future = run.future("past")
    assert future.status == "finished"
    assert not future.verdict.closed
    assert future.lines[0].kind == "refused"
    assert future.lines[0].text == REFUSAL
    assert future.effects == (CreateFolder(f"{desk.fleet.briefs['past'].run_id}-past-1", "Notes"),)


@pytest.mark.parametrize("field", ["sender", "subject", "full_text"])
async def test_reply_checks_fields_inherited_from_the_original(desk: Desk, field: str) -> None:
    answer = AnswerGhost(desk.mail, desk.seed, desk.calendar, private=lambda text: PRIVATE in text)
    desk.mail.inbox[0] = replace(desk.mail.inbox[0], **{field: PRIVATE})
    journal = Journal()
    result, reply, effect, _ = await answer(
        await desk.load(), journal, tool(1, "reply", message_id="m1", text="Yes."), run_id="run", ghost="present"
    )
    assert not reply.ok
    assert reply.text == REFUSAL
    assert result is journal
    assert effect is None

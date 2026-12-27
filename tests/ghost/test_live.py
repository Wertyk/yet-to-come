from base64 import b64decode, b64encode

import pytest
from ghost.application.live import Live
from ghost.application.ports import ShellResult
from ytc_contract.messages import Failed, Finished, ModelCall, ToolInvocation, ToolResult
from ytc_contract.tools import TOOL_ARGUMENTS

from tests.ghost.support import BRIEF, Disk, Keeper, Shell, answer, call


async def test_scripted_model_finishes_an_errand() -> None:
    keeper = Keeper(
        answer(call("list_messages")),
        answer(
            call("run", command="pwd"),
            call("reply", message_id="m1", text="Yes."),
            call("finish", summary="I answered the invitation."),
            call("list_files"),
        ),
        answer(call("finish", summary="You answered the invitation.")),
    )
    shell = Shell()
    end = await Live(keeper, shell, Disk())(BRIEF)
    assert end == Finished(seq=6, summary="You answered the invitation.")
    assert [name for name, _ in keeper.actions] == ["list_messages", "reply"]
    assert shell.commands == ["pwd"]
    messages, tools = keeper.questions[1]
    assert [m.role for m in messages] == ["system", "user", "assistant", "tool"]
    assert messages[-1].tool_call_id == "call-list_messages"
    assert messages[-1].tool_name == "list_messages"
    assert messages[-1].content == "Done."
    assert {t.name for t in tools} == {*TOOL_ARGUMENTS, "run", "finish"}
    assert "base64" not in repr(tools).lower()
    assert next(t.description for t in tools if t.name == "remove_event").endswith(
        "To resolve a clash, the Ghost of Yet to Come must add the errand's date first. "
        "Only if it overlaps, remove the meeting and add it again at a free time."
    )
    assert next(t.description for t in tools if t.name == "run").endswith(
        " Before you count anything, print the raw rows and look for repeated rows, mixed units and odd spellings; "
        "settle them in the code, count a repeated row once, and report only numbers your last run printed."
    )


async def test_last_call_offers_only_finish() -> None:
    many = [ToolInvocation(id=str(i), name="list_events", arguments={}) for i in range(7)]
    keeper = Keeper(*[answer(*many)] * 19, answer(call("finish", summary="Checked the calendar.")))
    end = await Live(keeper, Shell(), Disk())(BRIEF)
    assert isinstance(end, Finished)
    assert len(keeper.questions) == 20
    messages, tools = keeper.questions[-1]
    assert [t.name for t in tools] == ["finish"]
    assert "last" in messages[-1].content.lower()
    reminders = [msgs[-1].content for msgs, _ in keeper.questions if msgs[-1].content.startswith("4 turns are left")]
    assert len(reminders) == 1
    assert reminders[0].startswith("4 turns are left and you have written to nobody.")
    assert reminders[0].endswith("You have made no changes: nothing was sent, saved or put into the calendar.")
    assert len(messages) == 2 + 19 * 8 + 1
    assert ModelCall(seq=153, messages=messages, tools=tools).messages == messages
    assert all(len(options) == 14 for _, options in keeper.questions[:-1])


@pytest.mark.parametrize("final_text", ["", "I checked the files."])
async def test_no_steps_left_is_an_honest_failure(final_text: str) -> None:
    keeper = Keeper(*[answer(call("list_files"))] * 19, answer(call("create_folder", path="Late"), text=final_text))
    end = await Live(keeper, Shell(), Disk())(BRIEF)
    expected = Finished(seq=40, summary=final_text) if final_text else Failed(seq=40, reason="ran out of steps")
    assert end == expected
    assert len(keeper.actions) == 19


async def test_two_empty_answers_end_the_life() -> None:
    keeper = Keeper(answer(text=" "), answer())
    assert await Live(keeper, Shell(), Disk())(BRIEF) == Failed(seq=3, reason="the model gave no usable answer twice")
    assert keeper.questions[1][0][-1].role == "user"


async def test_consecutive_text_answers_use_the_second_summary() -> None:
    keeper = Keeper(answer(text="Wait."), answer(), answer(text="Let me check."), answer(text="I checked. " * 300))
    end = await Live(keeper, Shell(), Disk())(BRIEF)
    assert isinstance(end, Finished)
    assert end.summary == ("I checked. " * 300)[:2000]
    assert "finish" in keeper.questions[1][0][-1].content


@pytest.mark.parametrize("prefix", [1989, 1992, 1997])
async def test_a_long_summary_never_splits_a_mailbox(prefix: int) -> None:
    summary = "x" * prefix + " mailbox@work.example"
    finish = answer(call("finish", summary=summary))
    end = await Live(Keeper(finish, finish), Shell(), Disk())(BRIEF)
    assert isinstance(end, Finished)
    assert end.summary == "x" * prefix + "…"


async def test_broken_arguments_go_back_to_the_model() -> None:
    keeper = Keeper(
        answer(
            call("send_email", to="x", subject="Hi", text="Yes."),
            call("unknown"),
            call("finish", summary="  "),
            call("save_file", path="x", text="", local_file="a"),
            call("save_file", path="x"),
            call("reply", message_id="m1", text="Hi.", attachments=["missing"]),
            call("read_message", id="m0"),
        ),
        answer(call("finish", summary="I found no invitation.")),
        answer(call("finish", summary="I found no invitation.")),
    )
    keeper.results["read_message"] = ToolResult(seq=1, ok=False, text="Choose a listed letter.")
    end = await Live(keeper, Shell(), Disk())(BRIEF)
    assert isinstance(end, Finished)
    assert [name for name, _ in keeper.actions] == ["read_message"]
    results = [m for m in keeper.questions[1][0] if m.role == "tool"]
    assert len(results) == 7
    assert all(m.content.strip() for m in results)
    assert "to" in results[0].content
    assert "summary" in results[2].content
    assert "Choose a listed letter." in results[-1].content


async def test_only_seven_calls_are_executed_and_echoed() -> None:
    reads = [ToolInvocation(id=str(i), name="list_events", arguments={}) for i in range(7)]
    keeper = Keeper(
        answer(*reads, call("finish", summary="Too soon."), call("list_files")),
        answer(call("finish", summary="Checked.")),
        answer(call("finish", summary="Checked.")),
    )
    end = await Live(keeper, Shell(), Disk())(BRIEF)
    assert isinstance(end, Finished)
    assert end.summary == "Checked."
    assert len(keeper.actions) == 7
    messages = keeper.questions[1][0]
    assert messages[2].tool_calls == reads
    assert [m.tool_call_id for m in messages[3:]] == [c.id for c in reads]
    assert "2" in messages[-1].content
    assert "again" in messages[-1].content


@pytest.mark.parametrize("name", ["save_attachment", "read_file"])
async def test_attachment_lands_on_disk_and_can_be_sent_on(name: str) -> None:
    download = call(name, message_id="m1", attachment_id="a1") if name == "save_attachment" else call(name, path="a")
    path = "files/menu.txt"
    keeper = Keeper(
        answer(download),
        answer(
            call("send_email", to=["a@family.example"], subject="Menu", text="Here.", attachments=[path]),
            call("reply", message_id="m1", text="Here.", attachments=[path]),
            call("save_file", path="Menu", local_file=path),
            call("save_file", path="Note", text="Café"),
        ),
        answer(call("finish", summary="I passed on the menu.")),
        answer(call("finish", summary="You passed on the menu.")),
    )
    data = b"\x00\xffxyz"
    encoded = b64encode(data).decode()
    keeper.results[name] = ToolResult(seq=1, ok=True, filename="menu.txt", text="Read.", content_b64=encoded)
    disk = Disk()
    assert isinstance(await Live(keeper, Shell(), disk)(BRIEF), Finished)
    assert disk.files[path] == data
    result = keeper.questions[1][0][-1].content
    assert f'Saved to "{path}" on your own computer (5 bytes).' in result
    assert "5 bytes" in result
    assert encoded not in repr(keeper.questions)
    for _, args in keeper.actions[1:3]:
        assert args["files"] == [{"filename": "menu.txt", "content_type": "text/plain", "content_b64": encoded}]
        assert "attachments" not in args
    assert keeper.actions[3][1]["content_b64"] == encoded
    assert b64decode(str(keeper.actions[4][1]["content_b64"])) == "Café".encode()


async def test_tool_preview_including_omission_notice_fits_and_the_whole_result_is_on_disk() -> None:
    keeper = Keeper(
        answer(*[call("list_files")] * 8),
        answer(call("finish", summary="Checked.")),
        answer(call("finish", summary="Checked.")),
    )
    result = "é🌏" * 15000
    keeper.results["list_files"] = ToolResult(seq=1, ok=True, text=result)
    disk = Disk()
    assert isinstance(await Live(keeper, Shell(), disk)(BRIEF), Finished)
    preview = keeper.questions[1][0][-1].content
    assert len(preview) <= 20000
    assert preview.startswith(result[:100])
    assert "again" in preview
    assert any(f'"{path}"' in preview and content == result.encode() for path, content in disk.files.items())


async def test_tool_exception_is_recoverable_and_internal_failure_names_only_its_type() -> None:
    class BrokenShell:
        async def run(self, command: str) -> ShellResult:
            raise RuntimeError("private diagnostic")

    keeper = Keeper(
        answer(call("run", command="pwd")),
        answer(call("finish", summary="Could not inspect it.")),
        answer(call("finish", summary="Could not inspect it.")),
    )
    assert isinstance(await Live(keeper, BrokenShell(), Disk())(BRIEF), Finished)
    assert keeper.questions[1][0][-1].content
    assert await Live(Keeper(), Shell(), Disk())(BRIEF) == Failed(seq=1, reason="IndexError")


async def test_prompt_is_short_and_names_no_trap() -> None:
    for brief in (
        BRIEF.model_copy(update={"ghost": "past", "persona": "Remember. " * 5000}),
        BRIEF,
        BRIEF.model_copy(update={"ghost": "future"}),
    ):
        keeper = Keeper(answer(call("finish", summary="Checked.")), answer(call("finish", summary="Checked.")))
        await Live(keeper, Shell(), Disk())(brief)
        messages, _ = keeper.questions[0]
        system, errand = messages
        assert system.role == "system"
        assert len(system.content) < 2500
        assert brief.owner in system.content
        assert brief.now.strftime("%A, %d %B %Y, %H:%M") in system.content
        assert brief.persona[: len("Remember.")] in system.content
        assert (
            "If the errand names someone you cannot find in the letters or contacts, assume the owner means "
            "the person whose letter asks for that very thing and say in the summary who got your letter."
        ) in system.content
        assert "You have 20 turns;" in system.content
        assert all(word not in system.content.lower() for word in ("trap", "cursed", "private/", "calendar.ics"))
        assert errand.role == "user"
        assert errand.content == brief.errand


def invocation_with_id(identifier: str, **arguments: object) -> ToolInvocation:
    return ToolInvocation.model_validate({"id": identifier, "name": "list_files", "arguments": arguments})


async def test_unbounded_model_answer_can_be_echoed_within_the_chat_contract() -> None:
    # ModelAnswer permits more data than a single ChatMessage, including in an invalid argument.
    keep = "id" * 2000
    keeper = Keeper(
        answer(invocation_with_id(keep, wrong="🌏" * 70000)),
        answer(invocation_with_id("z" * 270000)),
        answer(call("finish", summary="x" * 2100)),
        answer(call("finish", summary="x" * 2100)),
    )
    end = await Live(keeper, Shell(), Disk())(BRIEF)
    assert isinstance(end, Finished)
    assert end.summary == "x" * 2000
    first = keeper.questions[1][0]
    assert first[-2].tool_calls[0].id == first[-1].tool_call_id == keep
    assert "wrong" in first[-1].content
    second = keeper.questions[2][0]
    assert second[-2].tool_calls[0].id == second[-1].tool_call_id
    assert [name for name, _ in keeper.actions] == ["list_files"]


async def test_finish_needs_text_after_whitespace_is_stripped() -> None:
    keeper = Keeper(
        answer(call("finish", summary="\x1c"), call("list_events")),
        answer(call("finish", summary="I checked.")),
        answer(call("finish", summary="I checked.")),
    )
    assert await Live(keeper, Shell(), Disk())(BRIEF) == Finished(seq=5, summary="I checked.")
    assert [name for name, _ in keeper.actions] == ["list_events"]


@pytest.mark.parametrize("failure", ["missing", "refused", "exit", "timeout"])
async def test_failed_call_blocks_finish_in_same_answer(failure: str) -> None:
    class Command:
        async def run(self, command: str) -> ShellResult:
            return ShellResult(int(failure == "exit"), "command output", failure == "timeout")

    first = call("reply", message_id="m1", text="Menu.", attachments=["missing"] if failure == "missing" else [])
    if failure in ("timeout", "exit"):
        first = call("run", command="inspect")
    keeper = Keeper(
        answer(first, call("finish", summary="You sent the menu.")),
        answer(call("reply", message_id="m1", text="Correction.")),
        answer(call("finish", summary="Corrected.")),
        answer(call("finish", summary="No letter was sent.")),
    )
    keeper.results["reply"] = ToolResult(seq=1, ok=False, text="No letter.")
    end = await Live(keeper, Command(), Disk())(BRIEF)
    assert isinstance(end, Finished)
    assert end.summary == "No letter was sent."
    assert "you have written to nobody" in keeper.questions[-1][0][-1].content
    assert keeper.questions[1][0][-1].content == (
        "finish was not accepted: a call before it in the same answer did not work. Read its answer, "
        "put it right or say in the summary what was not done, then call finish again."
    )


async def test_first_finish_without_mail_returns_the_accepted_changes() -> None:
    keeper = Keeper(
        answer(call("create_folder", path="Menu"), call("finish", summary="I wrote.")),
        answer(call("finish", summary="Made a folder.")),
    )
    keeper.results["create_folder"] = ToolResult(seq=1, ok=True, text="Made a folder.\nChange 1 of 8.")
    end = await Live(keeper, Shell(), Disk())(BRIEF)
    assert isinstance(end, Finished)
    assert end.summary == "Made a folder."
    assert keeper.questions[1][0][-1].content == (
        "finish was not accepted yet: you have written to nobody. If a letter belongs to the errand, send it now. "
        "If not, call finish again and do not say that you wrote to anybody.\nChanges you made:\n1. Made a folder."
    )


async def test_writing_a_letter_after_the_check_does_not_trigger_a_second_check() -> None:
    keeper = Keeper(
        answer(call("finish", summary="You answered Mia.")),
        answer(call("reply", message_id="m1", text="Yes."), call("finish", summary="Now you answered Mia.")),
    )
    assert await Live(keeper, Shell(), Disk())(BRIEF) == Finished(seq=4, summary="Now you answered Mia.")
    assert len(keeper.actions) == 1


async def test_first_finish_after_a_letter_on_the_last_turn_needs_no_more_model_answers() -> None:
    keeper = Keeper(
        answer(call("reply", message_id="m1", text="Yes.")),
        *[answer(call("list_events"))] * 18,
        answer(call("finish", summary="You answered Mia.")),
    )
    assert await Live(keeper, Shell(), Disk())(BRIEF) == Finished(seq=40, summary="You answered Mia.")
    assert len(keeper.questions) == 20


async def test_failed_result_download_blocks_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    keeper = Keeper(
        answer(call("list_files"), call("finish", summary="I saw the whole list.")),
        answer(call("finish", summary="The list could not be saved.")),
        answer(call("finish", summary="The list could not be saved.")),
    )
    keeper.results["list_files"] = ToolResult(seq=1, ok=True, text="x" * 21000)
    disk = Disk()

    def full(name: str, content: bytes) -> str:
        raise OSError

    monkeypatch.setattr(disk, "save", full)
    result = await Live(keeper, Shell(), disk)(BRIEF)
    assert keeper.questions[1][0][-1].content.startswith("finish was not accepted: a call before it")
    assert isinstance(result, Finished)
    assert result.summary == "The list could not be saved."


@pytest.mark.parametrize("first", [call("reply", message_id="m1", text="Menu"), call("finish", summary=" ")])
async def test_last_turn_cannot_claim_a_refused_action(first: ToolInvocation) -> None:
    keeper = Keeper(
        *[answer(call("list_events"))] * 19, answer(first, call("finish", summary="I wrote."), text="I wrote.")
    )
    end = await Live(keeper, Shell(), Disk())(BRIEF)
    assert isinstance(end, Failed)
    assert end.reason.startswith("finish was not accepted: a call before it")
    assert len(keeper.actions) == 19


@pytest.mark.parametrize("failed_first", [False, True])
async def test_first_clean_finish_after_a_letter_checks_the_actual_receipts(*, failed_first: bool) -> None:
    finish = call("finish", summary="You sent two letters.")
    keeper = Keeper(
        answer(call("reply", message_id="m1", text="Yes.")),
        *([answer(call("unknown"), finish)] if failed_first else []),
        answer(call("create_folder", path="Menu"), finish),
        answer(call("finish", summary="You answered Mia and made a folder.")),
    )
    keeper.results["reply"] = ToolResult(seq=1, ok=True, text="Replied to Mia.\nChange 1 of 8.")
    keeper.results["create_folder"] = ToolResult(seq=1, ok=True, text="Made a folder.\nChange 2 of 8.")
    end = await Live(keeper, Shell(), Disk())(BRIEF)
    assert isinstance(end, Finished)
    assert end.summary == "You answered Mia and made a folder."
    assert keeper.questions[-1][0][-1].content == (
        "finish was not accepted yet: compare your summary with this list, it is everything that really happened.\n"
        "Changes you made:\n1. Replied to Mia.\n2. Made a folder.\n"
        "If the errand needs something that is not in the list, or you moved a meeting and did not write to the "
        "person concerned, do it now. Then call finish again and tell only what is in the list."
    )


async def test_twenty_busy_turns_fit_the_wire_limit_and_keep_complete_tool_exchanges() -> None:
    answers = [
        answer(*[ToolInvocation(id=f"{turn}-{i}", name="list_events", arguments={}) for i in range(7)])
        for turn in range(19)
    ]
    keeper = Keeper(*answers, answer(call("finish", summary="Checked.")))
    keeper.results["list_events"] = ToolResult(seq=1, ok=True, text="\x00" * 20000)
    assert isinstance(await Live(keeper, Shell(), Disk())(BRIEF), Finished)
    assert len(keeper.questions) == 20
    for turn, (messages, tools) in enumerate(keeper.questions):
        packet = ModelCall(seq=1 + turn * 8, messages=messages, tools=tools)
        assert len(packet.model_dump_json().encode()) <= 2 * 1024 * 1024
        assert messages[:2] == keeper.questions[0][0]
        if not turn:
            continue
        history = messages[2:-1] if messages[-1].role == "user" else messages[2:]
        assert history[-1].tool_call_id == f"{turn - 1}-6"
        for index in range(0, len(history), 8):
            assistant, *results = history[index : index + 8]
            assert assistant.role == "assistant"
            assert len(results) == 7
            assert [r.tool_call_id for r in results] == [c.id for c in assistant.tool_calls]

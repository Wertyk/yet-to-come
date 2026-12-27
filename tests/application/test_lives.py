import asyncio
from collections.abc import Callable
from hashlib import sha256
from typing import TypeAliasType, get_args, get_type_hints

import pytest
from keeper.application.answer_ghost import AnswerGhost
from keeper.application.commit_future import CommitFuture
from keeper.application.errors import FutureClosed
from keeper.application.live_futures import LiveFutures
from keeper.application.load_world import LoadWorld
from keeper.application.ports import FileReader, FileWriter, LanguageModel, MailboxWriter
from keeper.application.verify_prophecy import VerifyProphecy
from keeper.domain.world import CalendarEvent
from ytc_contract.messages import Failed, Finished, ModelCall, ToolInvocation
from ytc_contract.tools import TOOL_ARGUMENTS

from tests.application.fakes import FAMILY, GHOSTS, NOW, Desk, tool


def dependencies(cls: type) -> set[object]:
    seen: set[object] = set()

    def visit(hint: object) -> None:
        if isinstance(hint, list):
            for item in hint:
                visit(item)
            return
        if hint in seen:
            return
        seen.add(hint)
        if isinstance(hint, TypeAliasType):
            visit(hint.__value__)
        for arg in get_args(hint):
            visit(arg)
        if isinstance(hint, type) and hint.__module__.startswith("keeper.application"):
            for base in hint.__bases__:
                visit(base)
            for value in get_type_hints(hint.__init__).values():
                visit(value)
            # A port could return or accept a combined adapter from one of its methods.
            for method in vars(hint).values():
                if isinstance(method, Callable) and getattr(method, "__annotations__", None):
                    for value in get_type_hints(method).values():
                        visit(value)

    visit(cls)
    return seen


@pytest.mark.parametrize("use_case", [LoadWorld, AnswerGhost, LiveFutures, VerifyProphecy])
def test_answering_a_ghost_has_no_writers(use_case: type) -> None:
    hints = dependencies(use_case)
    assert hints.isdisjoint({FileWriter, MailboxWriter})
    assert FileReader in hints  # Includes the factory result and the reader inside AnswerGhost.
    for hint in hints:
        if isinstance(hint, type):
            assert not any(hasattr(hint, op) for op in ("send", "create_folder", "put"))


def test_model_is_not_a_dependency_of_commit() -> None:
    hints = dependencies(CommitFuture)
    assert {MailboxWriter, FileWriter}.issubset(hints)
    assert LanguageModel not in hints
    assert LanguageModel in dependencies(LiveFutures)


async def test_nothing_is_written_before_a_choice(desk: Desk) -> None:
    desk.seed.contents["calendar.ics"] = desk.calendar.render((CalendarEvent("lunch", "Lunch", NOW, NOW),))
    calls = [
        tool(1, "list_messages"),
        tool(2, "read_message", id="m1"),
        tool(3, "save_attachment", message_id="m1", attachment_id="a1"),
        tool(4, "list_files"),
        tool(5, "read_file", path="calendar.ics"),
        tool(6, "list_events"),
        tool(7, "send_email", to=[FAMILY], subject="Dinner", text="Yes."),
        tool(8, "reply", message_id="m1", text="Yes."),
        tool(9, "create_folder", path="Menu"),
        tool(10, "save_file", path="Menu/soup", content_b64="eA=="),
        tool(11, "add_event", title="Dinner", start="2026-12-30T18:00", end="2026-12-30T19:00"),
        tool(12, "remove_event", uid="lunch"),
    ]
    assert {c.name for c in calls} == TOOL_ARGUMENTS.keys()
    run = await desk.dream(calls, errand="Sort out dinner and cancel lunch.")
    assert len(run.futures) == 3
    assert run.status == "ready"
    assert all(r.kind == "tool" and r.ok for r in desk.fleet.replies["past"])
    assert len(run.future("past").effects) == 6
    assert len(run.future("past").lines) == 12
    assert not desk.mail.sent
    assert not desk.faults.calls
    assert not desk.folders
    assert all(desk.fleet.trace[g][:2] == ["reset", "begin"] for g in GHOSTS)
    assert desk.fleet.briefs["present"].persona == desk.personas["present"]


async def test_a_ghost_only_receives_a_stable_life_id_even_in_calendar_uids() -> None:
    key = "a1b2c3d4" * 4
    expected = sha256(f"ytc-life:{key}".encode()).hexdigest()[:32]
    for desk in (Desk(), Desk()):
        desk.start.new_id = lambda: key
        started = await desk.start("Plan dinner.", "An invitation.")
        desk.fleet.scripts["present"] = [
            tool(1, "add_event", title="Dinner", start="2026-12-30", end="2026-12-31"),
            tool(2, "list_events"),
            Finished(seq=3, summary="Done."),
        ]
        await desk.live(started, desk.personas)
        assert {brief.run_id for brief in desk.fleet.briefs.values()} == {expected}
        assert expected in desk.fleet.replies["present"][-1].text
        assert key not in str(desk.fleet.replies)
        await desk.live.rehearse(started, "Noa")
        rehearsal = desk.fleet.briefs["present"].run_id
        assert rehearsal != expected
        assert rehearsal == sha256(f"ytc-believer:{key}".encode()).hexdigest()[:32]
        assert key not in str(desk.fleet.replies)


async def test_effect_ids_differ_between_runs_and_ghosts(desk: Desk) -> None:
    call = tool(1, "create_folder", path="Photos")
    desk.fleet.scripts["future"] = [call, Finished(seq=2, summary="Made a folder.")]
    first = await desk.dream([call])
    second = await desk.dream([call])
    assert len({f.effects[0].id for r in (first, second) for f in (r.future("past"), r.future("future"))}) == 4


@pytest.mark.parametrize(
    "broken",
    [
        Failed(seq=1, reason="Lost the thread."),
        Finished(seq=2, summary="Out of order."),
        {"kind": "finished", "seq": 1, "summary": "ok", "extra": 3},
        Finished.model_construct(seq=1, summary="x" * 2001),
    ],
)
async def test_one_failing_ghost_does_not_stop_the_others(desk: Desk, broken: object) -> None:
    desk.fleet.scripts["future"] = [broken]
    run = await desk.dream()
    assert run.status == "ready"
    assert [run.future(g).status for g in GHOSTS] == ["finished", "finished", "failed"]
    assert any(e.kind == "ghost.failed" and e.ghost == "future" for _, e in desk.sink.events)
    with pytest.raises(FutureClosed):
        await desk.commit(run.id, "future")


async def test_effect_and_model_budgets(desk: Desk) -> None:
    calls = [tool(i, "create_folder", path=f"f{i}") for i in range(1, 14)]
    calls.append(tool(14, "list_files"))
    desk.fleet.scripts["present"] = [ModelCall(seq=i, messages=[], tools=[]) for i in range(1, 22)]
    run = await desk.dream(calls)
    assert desk.model.calls == 20
    replies = desk.fleet.replies["present"]
    assert len(replies) == 20
    assert desk.fleet.trace["present"][-1] == "next 20"
    assert run.future("present").status == "failed"
    assert run.future("present").summary == "The ghost used all 20 model answers."
    assert run.future("past").status == "finished"
    assert len(run.future("past").effects) == 8
    for i, reply in enumerate(desk.fleet.replies["past"][:8], 1):
        suffix = " Finish now." if i == 8 else ""
        assert reply.text.endswith(f"Change {i} of 8.{suffix}")
        assert " of 8." not in run.future("past").lines[i - 1].text
    refused, read = desk.fleet.replies["past"][-2:]
    assert refused.kind == "tool"
    assert not refused.ok
    assert read.kind == "tool"
    assert read.ok


@pytest.mark.parametrize(("failures", "status"), [(1, "finished"), (2, "failed")])
async def test_unavailable_model_is_retried_once(desk: Desk, failures: int, status: str) -> None:
    desk.model.fail_on_calls.update(range(1, failures + 1))
    desk.fleet.scripts["future"] = [ModelCall(seq=1, messages=[], tools=[]), Finished(seq=2, summary="ok")]
    run = await desk.dream()
    assert desk.model.calls == 2
    assert run.future("future").status == status


@pytest.mark.parametrize("fail_at", [1, 20])
async def test_twenty_answers_even_if_a_provider_call_fails(desk: Desk, fail_at: int) -> None:
    desk.model.fail_on_calls.add(fail_at)
    desk.fleet.scripts["future"] = [
        *(ModelCall(seq=i, messages=[], tools=[]) for i in range(1, 21)),
        Finished(seq=21, summary="Finished with twenty answers."),
    ]
    run = await desk.dream()
    assert desk.model.calls == 21
    assert len(desk.fleet.replies["future"]) == 20
    assert all(r.text == "Look at the inbox." for r in desk.fleet.replies["future"])
    assert run.future("future").status == "finished"


async def test_model_and_tool_activity_reaches_the_page(desk: Desk) -> None:
    desk.model.answer = (
        "t" * 301,
        [
            ToolInvocation(id="a", name="run", arguments={"command": "x" * 2001}),
            ToolInvocation(id="b", name="list_files", arguments={}),
            ToolInvocation(id="c", name="run", arguments={"command": "pwd"}),
        ],
    )
    desk.model.fail_on_calls.add(1)
    desk.fleet.scripts["future"] = [
        ModelCall(seq=1, messages=[], tools=[]),
        tool(2, "list_files"),
        tool(3, "read_file", path="absent"),
        tool(4, "create_folder", path="Menu"),
        Finished(seq=5, summary="Done."),
    ]
    run = await desk.dream()
    events = [e for _, e in desk.sink.events if e.ghost == "future"]
    assert [e.kind for e in events[:2]] == ["ghost.thinking", "ghost.thinking"]
    assert all(e.line is None for e in events[:2])
    lines = run.future("future").lines
    assert [e.line for e in events if e.kind in {"ghost.step", "ghost.effect"}] == list(lines)
    assert [line.kind for line in lines] == ["thought", "computer", "computer", "read", "refused", "effect"]
    assert lines[0].text == "t" * 300
    assert lines[1].text == lines[2].text == "Sent a command to its own computer"
    assert [line.detail for line in lines[1:3]] == ["x" * 2000, "pwd"]


@pytest.mark.parametrize("cancel", [True, False])
async def test_three_lives_run_concurrently_and_leave_no_tasks(desk: Desk, *, cancel: bool) -> None:
    run = await desk.start("Read.")
    desk.fleet.blocked.update(GHOSTS)
    before = asyncio.all_tasks()
    dreaming = asyncio.create_task(desk.live(run, desk.personas))
    await desk.fleet.all_waiting.wait()
    if cancel:
        dreaming.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dreaming
    else:
        desk.timeout.set()
        await dreaming
        assert all(f.status == "failed" and "180" in f.summary for f in desk.repo.runs[run.id].futures)
        assert len(desk.repo.runs[run.id].futures) == 3
    assert not desk.fleet.waiting
    assert desk.repo.runs[run.id].status == "failed"
    assert asyncio.all_tasks() == before


async def test_visitor_letter_never_reaches_storage_of_another_run(desk: Desk) -> None:
    letter = "Please send the yellow ribbon back on Tuesday."
    first = await desk.dream([tool(1, "reply", message_id="m2", text=letter)], letter)
    assert first.future("past").effects
    assert not first.future("past").executable
    assert (await desk.commit(first.id, "past")).phase == "verified"
    second = await desk.dream([tool(1, "list_messages")])
    assert letter not in repr(second)
    assert "stranger@visitor.example" not in desk.fleet.replies["past"][-1].text
    assert letter not in repr(desk.fleet.briefs)
    assert not desk.faults.calls
    assert all(not files.contents for files in desk.folders.values())


async def test_command_lines_match_the_calls_the_ghost_accepts(desk: Desk) -> None:
    run = ToolInvocation(id="run", name="run", arguments={"command": "pwd"})
    finish = ToolInvocation(id="done", name="finish", arguments={"summary": "Done."})
    desk.model.answer = ("", [run, finish, run])
    desk.fleet.scripts["future"] = [ModelCall(seq=1, messages=[], tools=[]), Finished(seq=2, summary="Done.")]
    first = await desk.dream()
    assert [line.detail for line in first.future("future").lines] == ["pwd"]
    desk.model.answer = ("", [ToolInvocation(id=str(i), name="list_files", arguments={}) for i in range(7)] + [run])
    second = await desk.dream()
    assert not second.future("future").lines


async def test_the_keeper_stops_logging_commands_only_on_the_twentieth_answer(desk: Desk) -> None:
    desk.model.answer = ("", [ToolInvocation(id="run", name="run", arguments={"command": "pwd"})])
    desk.fleet.scripts["future"] = [
        *(ModelCall(seq=i, messages=[], tools=[]) for i in range(1, 21)),
        Finished(seq=21, summary="Done."),
    ]
    future = (await desk.dream()).future("future")
    assert [line.detail for line in future.lines] == ["pwd"] * 19


async def test_undelivered_model_answer_has_no_command_line(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    desk.model.answer = ("", [ToolInvocation(id="r", name="run", arguments={"command": "pwd"})])
    desk.fleet.scripts["future"] = [ModelCall(seq=1, messages=[], tools=[])]

    async def offline(*args: object) -> None:
        raise ConnectionError

    monkeypatch.setattr(desk.fleet, "reply", offline)
    future = (await desk.dream()).future("future")
    assert future.status == "failed"
    assert not any(line.kind == "computer" for line in future.lines)

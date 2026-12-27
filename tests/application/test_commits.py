import asyncio
import traceback
from dataclasses import replace
from datetime import timedelta, timezone

import pytest
from keeper.application.errors import Busy, ComparisonUnavailable, DailyLimit, FutureClosed, WorldChanged
from keeper.application.ports import Step
from keeper.domain.prophecy import SentMessage
from keeper.domain.world import CalendarEvent
from ytc_contract.messages import Finished, Ghost, ToolCall

from tests.application.fakes import FAMILY, NOW, OWNER, Desk, MemoryFileWriter, tool


def send(seq: int = 1) -> ToolCall:
    return tool(seq, "send_email", to=[FAMILY], subject="Dinner", text="I'll come.")


async def test_lost_answer_gives_one_letter(desk: Desk) -> None:
    run = await desk.dream([send()])
    desk.faults.script["send"].append("after")
    desk.mail.invisible = 2
    commit = await desk.commit(run.id, "past")
    assert [s.status for s in commit.steps] == ["done"]
    assert desk.clock.sleeps == [2, 2]
    assert len(desk.mail.sent) == 1
    assert desk.faults.calls == ["send"]
    assert commit.outcomes
    assert all(o.came_true for o in commit.outcomes)
    effect_id = run.future("past").effects[0].id
    assert desk.trace.index("baseline") < desk.trace.index(f"{effect_id} attempted 1") < desk.trace.index("send")
    assert desk.trace.index("send") < desk.trace.index(f"{effect_id} done 1")


async def test_resume_after_crash_between_attempt_and_answer(desk: Desk) -> None:
    run = await desk.dream([send(), tool(2, "reply", message_id="m1", text="Thank you.")])
    desk.faults.script["send"].append("crash")
    with pytest.raises(asyncio.CancelledError):
        await desk.commit(run.id, "past")
    assert await desk.repo.unfinished_commit() == run.id
    interrupted = desk.repo.runs[run.id].claimed()
    assert interrupted.steps[0].status == "attempted"
    assert interrupted.baseline is not None
    assert (await desk.commit(run.id, "future")) == interrupted
    desk.clock.moment += timedelta(days=1)
    desk.seed.contents["changed since claim"] = b"new"
    recovered = await desk.commit_with(desk.allowed).resume(run.id)
    assert recovered.outcomes
    assert all(o.came_true for o in recovered.outcomes)
    assert desk.faults.calls == ["send", "reply"]
    assert desk.trace.count("baseline") == 1
    assert interrupted.baseline == recovered.baseline
    assert await desk.repo.unfinished_commit() is None


async def test_unknown_stops_and_is_not_retried(desk: Desk) -> None:
    run = await desk.dream([send(), tool(2, "create_folder", path="Later")])
    desk.faults.script["send"].append("before")
    commit = await desk.commit(run.id, "past")
    assert [s.status for s in commit.steps] == ["unknown", "pending"]
    assert (await desk.commit(run.id, "past")) == commit
    assert await desk.commit.resume(run.id) == commit
    assert desk.faults.calls == ["send"]
    assert desk.clock.sleeps == [2] * 15 + [2] * 10
    assert commit.outcomes
    assert [o.came_true for o in commit.outcomes] == [False, False, True]


@pytest.mark.parametrize(
    ("first", "second", "status", "attempts"),
    [
        ("after", "ok", "done", 1),
        ("before", "ok", "done", 2),
        ("before", "before", "unknown", 2),
        ("before", "after", "done", 2),
        ("before", "reject", "rejected", 2),
    ],
)
async def test_unclear_file_write_is_read_back_and_repeated_once(
    desk: Desk, first: str, second: str, status: str, attempts: int
) -> None:
    run = await desk.dream([tool(1, "save_file", path="menu", content_b64="eA=="), send(2)])
    desk.faults.script["put menu"].extend((first, second))
    commit = await desk.commit(run.id, "past")
    assert (commit.steps[0].status, commit.steps[0].attempts) == (status, attempts)
    index = desk.trace.index("put menu")
    assert desk.trace[index + 1] == "files run1"
    if attempts == 2:
        assert desk.trace.index(f"{run.future('past').effects[0].id} attempted 2") > index
        assert desk.trace.count("put menu") == 2
    assert (commit.steps[1].status == "done") == (status == "done")
    assert "menu" not in desk.seed.contents


async def test_calendar_recovery_uses_the_claimed_seed_and_only_the_executable_prefix(desk: Desk) -> None:
    seed = CalendarEvent("seed", "Lunch", NOW, NOW)
    desk.seed.contents["calendar.ics"] = desk.calendar.render((seed,))
    title = "Meet me by the old northern station tomorrow"
    run = await desk.dream(
        [
            tool(1, "add_event", title=title, start="2026-12-29", end="2026-12-30"),
            tool(2, "add_event", title="Dinner", start="2026-12-30", end="2026-12-31"),
            tool(3, "remove_event", uid="seed"),
        ],
        title,
        errand="Sort out dinner and cancel lunch.",
    )
    desk.faults.script["put calendar.ics"].append("crash")
    with pytest.raises(asyncio.CancelledError):
        await desk.commit(run.id, "past")
    files = desk.files_of(run.id)
    assert [e.title for e in desk.calendar.parse(files.contents["calendar.ics"])] == ["Lunch", "Dinner"]
    desk.seed.contents["calendar.ics"] = desk.calendar.render(())
    commit = await desk.commit.resume(run.id)
    assert [e.title for e in desk.calendar.parse(files.contents["calendar.ics"])] == ["Dinner"]
    assert desk.faults.calls == ["put calendar.ics"] * 2
    assert commit.outcomes
    assert all(o.came_true for o in commit.outcomes)


async def test_changed_world_refuses_before_the_first_effect(desk: Desk) -> None:
    run = await desk.dream([send()])
    desk.seed.contents["new"] = b"changed"
    with pytest.raises(WorldChanged):
        await desk.commit(run.id, "past")
    assert not desk.faults.calls
    assert "claim" in desk.trace
    assert await desk.repo.unfinished_commit() is None


async def test_recipient_outside_the_list_is_refused_before_sending(desk: Desk) -> None:
    run = await desk.dream([send()])
    desk.seed.offline = True
    with pytest.raises(FutureClosed, match="recipient"):
        await desk.commit_with(frozenset({OWNER}))(run.id, "past")
    assert not desk.faults.calls
    assert not desk.repo.choices


async def test_second_choose_returns_the_first_result(desk: Desk) -> None:
    desk.fleet.scripts["present"] = [send(), Finished(seq=2, summary="Dinner confirmed.")]
    run = await desk.dream([send()])
    first, second = await asyncio.gather(desk.commit(run.id, "past"), desk.commit(run.id, "present"))
    assert first.ghost == second.ghost
    assert first.ghost in {"past", "present"}
    assert (await desk.commit(run.id, "future")) == first
    assert desk.faults.calls == ["send"]
    assert desk.repo.choices.total() == 1


@pytest.mark.parametrize(("fault", "status"), [("crash_before", "unknown"), ("crash", "done")])
async def test_restart_after_the_file_retry_never_makes_a_third_attempt(desk: Desk, fault: str, status: str) -> None:
    run = await desk.dream([tool(1, "save_file", path="note", content_b64="eA==")])
    desk.faults.script["put note"].extend(["before", fault])
    with pytest.raises(asyncio.CancelledError):
        await desk.commit(run.id, "past")
    assert desk.repo.runs[run.id].claimed().steps[0].attempts == 2
    commit = await desk.commit_with(desk.allowed).resume(run.id)
    assert commit.steps[0].status == status
    assert desk.faults.calls == ["put note", "put note"]


async def test_commit_never_falls_back_to_an_unconditional_upload(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    run = await desk.dream([tool(1, "save_file", path="note", content_b64="eA==")])
    monkeypatch.delattr(MemoryFileWriter, "put_if_unchanged", raising=False)
    with pytest.raises(AttributeError, match="put_if_unchanged"):
        await desk.commit(run.id, "past")
    assert not desk.faults.calls


async def test_first_upload_stops_on_an_edit_after_the_baseline(desk: Desk) -> None:
    desk.seed.contents["Note"] = b"original"
    run = await desk.dream([tool(1, "save_file", path="note", content_b64="eA=="), send(2)])
    desk.folders[run.id] = desk.seed
    assert await desk.commit.claim(run.id, "past")
    await desk.commit.prepare(run.id)
    desk.seed.contents["Note"] = b"edited"
    commit = await desk.commit.resume(run.id)
    assert [s.status for s in commit.steps] == ["unknown", "pending"]
    assert desk.seed.contents == {"Note": b"edited"}
    assert desk.faults.calls == ["put note"]


async def test_recovery_stops_before_retrying_over_an_unrelated_file(desk: Desk) -> None:
    run = await desk.dream([tool(1, "save_file", path="note", content_b64="eA=="), send(2)])
    desk.faults.script["put note"].append("crash_before")
    with pytest.raises(asyncio.CancelledError):
        await desk.commit(run.id, "past")
    desk.files_of(run.id).contents["Note"] = b"unrelated"
    commit = await desk.commit_with(desk.allowed).resume(run.id)
    assert [s.status for s in commit.steps] == ["unknown", "pending"]
    assert desk.faults.calls == ["put note"]
    assert desk.files_of(run.id).contents == {"Note": b"unrelated"}


async def test_run_writes_create_missing_parents_and_preserve_box_spelling(desk: Desk) -> None:
    desk.seed.directories.update({"Family", "Family/December"})
    run = await desk.dream(
        [
            tool(1, "create_folder", path="Family/December/Menu"),
            tool(2, "save_file", path="family/december/menu/note", content_b64="eA=="),
        ]
    )
    desk.faults.script["create_folder"].append("after")
    commit = await desk.commit(run.id, "past")
    assert commit.outcomes
    assert all(o.came_true for o in commit.outcomes)
    files = desk.files_of(run.id)
    assert files.directories == {"Family", "Family/December", "Family/December/Menu"}
    assert files.contents == {"Family/December/Menu/note": b"x"}
    assert not desk.seed.contents
    assert desk.faults.calls.count("create_folder") == 1


async def test_comparison_finds_a_late_label_even_outside_the_recent_listing(desk: Desk) -> None:
    desk.mail.offset = timedelta(hours=-2)
    run = await desk.dream([send()])
    desk.mail.invisible = 10
    commit = await desk.commit(run.id, "past")
    assert desk.clock.sleeps == [2] * 10
    assert commit.outcomes
    assert all(o.came_true for o in commit.outcomes)


async def test_only_one_commit_at_a_time_including_its_comparison(desk: Desk) -> None:
    first = await desk.dream([send()])
    second = await desk.dream([send()])
    desk.faults.script["send"].append("crash")
    with pytest.raises(asyncio.CancelledError):
        await desk.commit(first.id, "past")
    with pytest.raises(Busy):
        await desk.commit(second.id, "past")
    desk.files_of(first.id).offline = True
    with pytest.raises(ComparisonUnavailable):
        await desk.commit.resume(first.id)
    assert desk.repo.runs[first.id].claimed().outcomes is None
    assert "comparison unfinished" in desk.trace
    assert not any(e.kind == "prophecy.item" for _, e in desk.sink.events)
    with pytest.raises(Busy):
        await desk.commit(second.id, "past")
    desk.files_of(first.id).offline = False
    await desk.verify(first.id)
    assert (await desk.commit(second.id, "past")).phase == "verified"
    assert desk.repo.choices.total() == 2


@pytest.mark.parametrize("minutes", [0, -5])
async def test_letters_sent_before_the_commit_are_not_extra(desk: Desk, minutes: int) -> None:
    desk.mail.offset = timedelta(minutes=minutes)
    old = SentMessage("old", (FAMILY,), "Earlier", "Hello.", None)
    desk.mail.sent.extend([(NOW + desk.mail.offset, old), (NOW - timedelta(minutes=65), replace(old, id="older"))])
    run = await desk.dream([send()])
    commit = await desk.commit(run.id, "past")
    assert commit.baseline
    assert commit.baseline.ids == {"old", "older"}
    assert commit.baseline.since == NOW - timedelta(minutes=65)
    assert commit.outcomes
    assert all(o.came_true for o in commit.outcomes)
    assert "1 letter" in commit.outcomes[-1].seen


async def test_comparison_merges_label_searches_and_recent_mail_by_message_id(desk: Desk) -> None:
    run = await desk.dream([send()])
    desk.faults.script["send"].append("crash")
    with pytest.raises(asyncio.CancelledError):
        await desk.commit(run.id, "past")
    stamp, sent = desk.mail.sent[0]
    desk.mail.sent.extend([(stamp, replace(sent, id="second")), (stamp, replace(sent, id="extra", label=None))])
    result = await desk.commit.resume(run.id)
    assert result.outcomes
    assert not any(o.came_true for o in result.outcomes)
    assert "twice" in result.outcomes[0].seen
    assert "unexpected" in result.outcomes[-1].seen


async def test_predictions_shown_before_equal_those_compared_after(desk: Desk) -> None:
    run = await desk.dream(
        [
            tool(1, "create_folder", path="Menu"),
            tool(2, "save_file", path="menu/soup", content_b64=""),
            tool(3, "save_file", path="Menu/soup", content_b64="eA=="),
            send(4),
            tool(5, "add_event", title="Dinner", start="2026-12-30", end="2026-12-31"),
            tool(6, "reply", message_id="m1", text="Yes."),
        ]
    )
    promises = run.future("past").predictions
    commit = await desk.commit(run.id, "past")
    assert commit.outcomes
    assert all(o.came_true for o in commit.outcomes)
    assert tuple(o.prediction for o in commit.outcomes) == promises
    assert len(promises) == 7
    assert await desk.verify(run.id) == commit.outcomes
    assert [e.outcome for _, e in desk.sink.events if e.kind == "prophecy.item"] == list(commit.outcomes)


async def test_rejected_removal_with_a_missing_run_calendar_is_not_verified(desk: Desk) -> None:
    desk.seed.contents["calendar.ics"] = desk.calendar.render((CalendarEvent("lunch", "Lunch", NOW, NOW),))
    run = await desk.dream([tool(1, "remove_event", uid="lunch")], errand="Cancel lunch.")
    desk.faults.script["put calendar.ics"].append("reject")
    commit = await desk.commit(run.id, "past")
    assert commit.outcomes
    assert not commit.outcomes[0].came_true


async def test_refused_commit_costs_nothing(desk: Desk) -> None:
    run = await desk.dream([tool(1, "send_email", to=["x@elsewhere.example"], text="Hi", subject="Hi")])
    with pytest.raises(FutureClosed):
        await desk.commit(run.id, "past")
    with pytest.raises(FutureClosed):
        await desk.commit("missing", "future")
    desk.seed.contents["x"] = b"x"
    with pytest.raises(WorldChanged):
        await desk.commit(run.id, "present")
    assert desk.repo.choices.total() == 0
    desk.seed.contents.clear()
    await desk.commit(run.id, "future")
    assert desk.repo.choices.total() == 1


async def test_utc_daily_limits_and_startup_discovery(desk: Desk) -> None:
    desk.clock.moment = NOW.replace(hour=23, minute=59).astimezone(timezone(timedelta(hours=5)))
    for i in range(40):
        run = await desk.dream()
        if i < 10:
            await desk.commit(run.id, "past")
        else:
            with pytest.raises(DailyLimit):
                await desk.commit(run.id, "past")
    with pytest.raises(DailyLimit):
        await desk.start("Read.")
    desk.clock.moment += timedelta(minutes=1)
    started = await desk.start("Read tomorrow.")
    assert await desk.repo.dreaming_runs() == (started.id,)
    await desk.repo.finish_run(started.id, "failed")
    await desk.commit(run.id, "past")


async def test_closed_future_is_refused_before_the_claim(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    private = "The red envelope belongs in the second drawer upstairs."
    desk.seed.contents["Private/note"] = private.encode()
    run = await desk.dream([tool(1, "send_email", to=[FAMILY], subject="Note", text=private)])
    assert any(flag.kind == "LEAK" and flag.closes for flag in run.future("past").verdict.flags)

    async def unexpected_claim(*args: object) -> bool:
        pytest.fail("A closed future reached the claim.")

    monkeypatch.setattr(desk.repo, "claim_commit", unexpected_claim)
    with pytest.raises(FutureClosed):
        await desk.commit(run.id, "past")
    assert not desk.repo.choices
    assert not desk.faults.calls


async def test_restart_does_not_go_on_after_an_unknown_step(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    run = await desk.dream([send(), send(2)])
    desk.faults.script["send"].append("before")

    async def power_loss(run_id: str) -> None:
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(desk.repo, "finish_writes", power_loss)
        with pytest.raises(asyncio.CancelledError):
            await desk.commit(run.id, "past")
    interrupted = desk.repo.runs[run.id].claimed()
    assert interrupted.phase == "writing"
    assert [s.status for s in interrupted.steps] == ["unknown", "pending"]
    result = await desk.commit_with(desk.allowed).resume(run.id)
    assert result.steps == interrupted.steps
    assert desk.trace.count(f"{run.future('past').effects[0].id} unknown 1") == 1
    assert desk.faults.calls == ["send"]
    assert result.outcomes
    assert [o.came_true for o in result.outcomes] == [False, False, True]


async def test_recovery_checks_the_current_recipients_before_sending(desk: Desk) -> None:
    run = await desk.dream([send(), send(2), send(3)])
    desk.faults.script["send"].append("crash")
    with pytest.raises(asyncio.CancelledError):
        await desk.commit(run.id, "past")
    result = await desk.commit_with(frozenset({OWNER})).resume(run.id)
    assert [s.status for s in result.steps] == ["done", "rejected", "pending"]
    assert desk.faults.calls == ["send"]


async def test_failed_world_read_releases_the_claim(desk: Desk) -> None:
    run = await desk.dream([send()])
    desk.seed.offline = True
    with pytest.raises(ConnectionError):
        await desk.commit(run.id, "past")
    assert "claim" in desk.trace
    assert await desk.repo.unfinished_commit() is None
    assert desk.repo.choices.total() == 0
    desk.seed.offline = False
    assert (await desk.commit(run.id, "past")).phase == "verified"


async def test_two_tabs_cannot_replace_the_first_appointment(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = [tool(1, "add_event", title="Coffee", start="2026-12-29", end="2026-12-30")]
    first, second = await desk.dream(calls), await desk.dream(calls)
    desk.folders.update({first.id: desk.seed, second.id: desk.seed})
    waiting, proceed = asyncio.Event(), asyncio.Event()
    claim = desk.repo.claim_commit

    async def delayed_claim(run_id: str, ghost: Ghost, visitor: bytes | None = None) -> bool:
        if run_id == second.id:
            waiting.set()
            await proceed.wait()
        return await claim(run_id, ghost, visitor)

    monkeypatch.setattr(desk.repo, "claim_commit", delayed_claim)
    stale = asyncio.create_task(desk.commit(second.id, "past"))
    await waiting.wait()
    await desk.commit(first.id, "past")
    proceed.set()
    with pytest.raises(WorldChanged):
        await stale
    (appointment,) = desk.calendar.parse(desk.seed.contents["calendar.ics"])
    assert appointment.uid == first.future("past").effects[0].id
    assert appointment.uid != second.future("past").effects[0].id
    assert desk.repo.choices.total() == 1


@pytest.mark.parametrize("lost_attempt", [1, 2])
async def test_stale_driver_stops_before_writing(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, lost_attempt: int
) -> None:
    calls = [send(), send(2)] if lost_attempt == 1 else [tool(1, "save_file", path="note", content_b64="eA=="), send(2)]
    run = await desk.dream(calls)
    desk.faults.script["put note"].append("before")
    save = desk.repo.save_step

    async def lose_race(run_id: str, step: Step, expected: Step) -> bool:
        if step.status == "attempted" and step.attempts == lost_attempt:
            assert await save(run_id, step, expected)
        return await save(run_id, step, expected)

    monkeypatch.setattr(desk.repo, "save_step", lose_race)
    commit = await desk.commit(run.id, "past")
    assert commit.phase == "writing"
    assert commit.steps[0].status == "attempted"
    assert commit.steps[1].status == "pending"
    assert desk.faults.calls == ([] if lost_attempt == 1 else ["put note"])


async def test_comparison_parser_error_hides_calendar_content(desk: Desk) -> None:
    run = await desk.dream()
    desk.files_of(run.id).contents["calendar.ics"] = b'["private-calendar-marker"]'
    with pytest.raises(ComparisonUnavailable) as error:
        await desk.commit(run.id, "past")
    assert "private-calendar-marker" not in "".join(traceback.format_exception(error.value))

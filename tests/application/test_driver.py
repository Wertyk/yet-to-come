import asyncio
import logging
from datetime import timedelta

import pytest
from keeper.application.driver import Driver
from keeper.application.errors import Busy, run_reference
from keeper.domain.world import StoredFile

from tests.application.fakes import Desk, tool
from tests.timing import HANG_TIMEOUT


def driver(desk: Desk) -> Driver:
    return Driver(desk.start, desk.live, desk.commit, desk.repo, desk.repo, "Noa", (), learn=False)


@pytest.mark.parametrize("permanent", [False, True])
async def test_driver_retries_without_another_choice(desk: Desk, *, permanent: bool) -> None:
    run = await desk.dream([tool(1, "reply", message_id="m1", text="Yes.")])
    began = desk.clock.now()
    pauses = []

    async def tick(seconds: float) -> None:
        pauses.append(seconds)
        await desk.clock.sleep(seconds)
        if not permanent and desk.clock.now() - began >= timedelta(minutes=3):
            desk.files_of(run.id).offline = False

    desk.commit.sleep = tick
    desk.files_of(run.id).offline = True
    async with driver(desk) as service:
        await asyncio.gather(service.choose(run.id, "past"), service.choose(run.id, "past"))
        result = (await service.wait(run.id)).claimed()
        assert len(desk.mail.sent) == 1
        assert pauses[:5] == [5, 15, 30, 60, 300]
        if permanent:
            assert result.phase == "unreadable"
            assert result.outcomes is None
            assert desk.clock.now() - began == timedelta(minutes=10)
            assert await desk.repo.unfinished_commit() is None
            later = await desk.dream([tool(1, "reply", message_id="m1", text="Later.")])
            await service.choose(later.id, "past")
            await service.wait(later.id)
            desk.files_of(run.id).offline = False
            await service.look_again(run.id)
            completed = (await service.wait(run.id)).claimed()
            assert completed.phase == "verified"
            assert completed.outcomes
            assert all(o.came_true for o in completed.outcomes)
        else:
            assert result.phase == "verified"


@pytest.mark.parametrize("phase", ["claimed", "writing", "verifying", "verified"])
async def test_restart_in_each_phase(desk: Desk, phase: str) -> None:
    run = await desk.dream()
    await desk.commit.claim(run.id, "past")
    if phase != "claimed":
        await desk.commit.prepare(run.id)
    if phase in ("verifying", "verified"):
        await desk.repo.finish_writes(run.id)
    if phase == "verified":
        await desk.verify(run.id)
    dreaming = await desk.start("Read.")
    async with driver(desk) as service:
        assert (await service.wait(run.id)).claimed().phase == "verified"
        assert (await service.wait(dreaming.id)).status == "failed"


async def test_two_choices_at_once(desk: Desk) -> None:
    first, second = await desk.dream(), await desk.dream()
    async with driver(desk) as service:
        results = await asyncio.gather(
            service.choose(first.id, "past"), service.choose(second.id, "past"), return_exceptions=True
        )
        assert sum(isinstance(r, Busy) for r in results) == 1
        await service.wait(first.id)


async def test_driver_retries_interrupted_preflight(desk: Desk, caplog: pytest.LogCaptureFixture) -> None:
    run = await desk.dream([tool(1, "reply", message_id="m1", text="Yes.")])
    desk.seed.offline = True

    async def recover(seconds: float) -> None:
        await desk.clock.sleep(seconds)
        if sum(desk.clock.sleeps) >= 180:
            desk.seed.offline = False

    desk.commit.sleep = recover
    async with driver(desk) as service:
        await service.choose(run.id, "past")
        result = await service.wait(run.id)
        assert result.claimed().phase == "verified"
        assert desk.clock.sleeps == [5, 15, 30, 60, 300]
        assert len(desk.mail.sent) == 1
        assert desk.repo.choices.total() == 1
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == len(desk.clock.sleeps)
        assert all(
            all(field in warning for field in (run_reference(run.id), "prepare", "ConnectionError"))
            for warning in warnings
        )


@pytest.mark.parametrize("learn", [False, True])
async def test_new_choices_reach_past_only_with_learning_enabled(desk: Desk, *, learn: bool) -> None:
    service = Driver(desk.start, desk.live, desk.commit, desk.repo, desk.repo, "Noa", (), learn=learn)
    async with service:
        first = await desk.dream([tool(1, "reply", message_id="m1", text="Unique visitor words.")])
        await service.choose(first.id, "past")
        await service.wait(first.id)
        assert len(await desk.repo.recent_choices()) == 1
        await service.wait(await service.start("Read the invitation."))
        prompt = desk.fleet.briefs["past"].persona
        assert ("one letter each time" in prompt) == learn
        assert "Unique visitor words" not in prompt


@pytest.mark.parametrize("elapsed", [0, 605])
async def test_unstarted_choice_released_after_full_execution_budget(desk: Desk, elapsed: int) -> None:
    run = await desk.dream()
    await desk.commit.claim(run.id, "past")
    desk.clock.moment += timedelta(seconds=elapsed)
    desk.seed.offline = True
    async with driver(desk) as service:
        result = await service.wait(run.id)
        assert result.commit is None
        assert result.choice_notice == "Nothing was done: the world could not be read. Choose again."
        assert not desk.mail.sent
        assert desk.repo.choices.total() == 0
        assert sum(desk.clock.sleeps) == 600
        desk.seed.offline = False
        await service.choose(run.id, "present")
        assert (await service.wait(run.id)).choice_notice is None


async def test_shutdown_cancels_stalled_execution(desk: Desk) -> None:
    run = await desk.dream()
    desk.seed.offline = True
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def hang(seconds: float) -> None:
        started.set()
        try:
            await asyncio.Future[None]()
        finally:
            cancelled.set()

    desk.commit.sleep = hang
    async with driver(desk) as service:
        await service.choose(run.id, "past")
        await started.wait()
    assert cancelled.is_set()


async def test_shared_preflight_reports_changed_world_to_both(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    from keeper.application.errors import WorldChanged

    run = await desk.dream()
    desk.seed.contents["changed"] = b"changed"
    entered, proceed = asyncio.Event(), asyncio.Event()
    original = desk.commit.prepare

    async def paused(run_id: str) -> None:
        entered.set()
        await proceed.wait()
        await original(run_id)

    monkeypatch.setattr(desk.commit, "prepare", paused)
    async with driver(desk) as service:
        first = asyncio.create_task(service.choose(run.id, "past"))
        await entered.wait()
        second = asyncio.create_task(service.choose(run.id, "future"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        proceed.set()
        results = await asyncio.gather(first, second, return_exceptions=True)
        assert all(isinstance(item, WorldChanged) for item in results)
        assert desk.trace.count("claim") == 1


async def test_disconnect_during_reservation_hands_run_to_worker(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    entered, proceed = asyncio.Event(), asyncio.Event()
    create = desk.repo.create_run

    async def reserved(run_id: str, errand: str, letter: str | None = None, visitor: bytes | None = None) -> None:
        await create(run_id, errand, letter, visitor)
        entered.set()
        await proceed.wait()

    monkeypatch.setattr(desk.repo, "create_run", reserved)
    async with driver(desk) as service:
        caller = asyncio.create_task(service.start("Dinner"))
        await entered.wait()
        caller.cancel()
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert (await service.wait("run1")).status == "ready"


@pytest.mark.parametrize("minutes", [11, 540])
@pytest.mark.parametrize("step_state", ["pending", "arrived", "missing"])
async def test_restart_finishes_pending_and_reconciles_attempted_letters(
    desk: Desk, minutes: int, step_state: str
) -> None:
    from dataclasses import replace

    from keeper.domain.effects import ReplyEmail
    from keeper.domain.prophecy import label_of

    run = await desk.dream([tool(1, "reply", message_id="m1", text="Yes.")])
    await desk.commit.claim(run.id, "past")
    await desk.commit.prepare(run.id)
    step = desk.repo.runs[run.id].claimed().steps[0]
    if step_state != "pending":
        await desk.repo.save_step(run.id, replace(step, status="attempted", attempts=1), step)
    if step_state == "arrived":
        letter = run.future("past").effects[0]
        assert isinstance(letter, ReplyEmail)
        await desk.commit.post.reply(letter, label_of(letter.id))
    desk.clock.moment += timedelta(minutes=minutes)
    async with driver(desk) as service:
        result = (await service.wait(run.id)).claimed()
        assert result.phase == "verified"
        assert result.steps[0].status == ("unknown" if step_state == "missing" else "done")
        assert len(desk.mail.sent) == int(step_state != "missing")
        assert result.outcomes
        assert all(o.came_true for o in result.outcomes) == (step_state != "missing")


async def test_look_again_reserves_before_finishing_pending_writes(desk: Desk) -> None:
    run = await desk.dream([tool(1, "reply", message_id="m1", text="Yes.")])
    await desk.commit.claim(run.id, "past")
    await desk.commit.prepare(run.id)
    await desk.repo.mark_unreadable(run.id)
    async with driver(desk) as service:
        other = await desk.dream()
        await desk.commit.claim(other.id, "present")
        with pytest.raises(Busy):
            await service.look_again(run.id)
        assert not desk.mail.sent
        await desk.commit.prepare(other.id)
        await desk.commit.resume(other.id)
        await service.look_again(run.id)
        result = (await service.wait(run.id)).claimed()
        assert len(desk.mail.sent) == 1
        assert result.outcomes
        assert all(o.came_true for o in result.outcomes)


async def test_look_again_leaves_a_running_comparison_to_its_worker(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await desk.dream()
    entered, proceed = asyncio.Event(), asyncio.Event()
    reads = 0

    async def files() -> tuple[StoredFile, ...]:
        nonlocal reads
        reads += 1
        entered.set()
        await proceed.wait()
        return ()

    monkeypatch.setattr(desk.files_of(run.id), "files", files)
    async with driver(desk) as service:
        await service.choose(run.id, "past")
        await entered.wait()
        assert (await service.look_again(run.id)).phase == "verifying"
        proceed.set()
        assert (await service.wait(run.id)).claimed().phase == "verified"
        assert reads == 1


@pytest.mark.parametrize("minutes", [11, 540])
async def test_suspension_during_backoff_allows_a_full_attempt(desk: Desk, minutes: int) -> None:
    run = await desk.dream([tool(1, "reply", message_id="m1", text="Yes.")])
    desk.seed.offline = True

    async def wake(seconds: float) -> None:
        desk.clock.moment += timedelta(minutes=minutes)
        desk.seed.offline = False

    desk.commit.sleep = wake
    async with driver(desk) as service:
        await service.choose(run.id, "past")
        assert (await service.wait(run.id)).claimed().phase == "verified"
        assert len(desk.mail.sent) == 1


async def test_failed_comparison_after_waking_gets_no_further_attempt(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await desk.dream()
    reads = 0

    async def files() -> tuple[StoredFile, ...]:
        nonlocal reads
        reads += 1
        if reads <= 2:
            desk.clock.moment += timedelta(hours=9) if reads == 1 else timedelta(seconds=2)
            raise ConnectionError
        return ()

    monkeypatch.setattr(desk.files_of(run.id), "files", files)
    async with driver(desk) as service:
        await service.choose(run.id, "past")
        assert (await service.wait(run.id)).claimed().phase == "unreadable"
        assert reads == 2


async def test_restart_reopens_an_old_comparison_with_untried_steps(desk: Desk) -> None:
    run = await desk.dream([tool(1, "reply", message_id="m1", text="Yes.")])
    await desk.commit.claim(run.id, "past")
    await desk.commit.prepare(run.id)
    await desk.repo.finish_writes(run.id)
    async with driver(desk) as service:
        result = (await service.wait(run.id)).claimed()
        assert result.outcomes
        assert all(o.came_true for o in result.outcomes)
        assert len(desk.mail.sent) == 1


async def test_disconnect_while_reopening_an_unreadable_commit_finishes_the_writes(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await desk.dream([tool(1, "reply", message_id="m1", text="Yes.")])
    await desk.commit.claim(run.id, "past")
    await desk.commit.prepare(run.id)
    await desk.repo.mark_unreadable(run.id)
    entered, go = asyncio.Event(), asyncio.Event()
    reopen = desk.repo.reopen_comparison

    async def hold(run_id: str) -> None:
        await reopen(run_id)
        entered.set()
        await go.wait()

    monkeypatch.setattr(desk.repo, "reopen_comparison", hold)
    async with driver(desk) as service:
        caller = asyncio.create_task(service.look_again(run.id))
        await entered.wait()
        caller.cancel()
        go.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert (await service.wait(run.id)).claimed().phase == "verified"
        assert len(desk.mail.sent) == 1


async def test_rehearsal_finishes_the_run_again_without_creating_predictions(desk: Desk) -> None:
    from ytc_contract.messages import Finished

    async with driver(desk) as service:
        run = await service.wait(await service.start("Dinner", "Please reply."))
        desk.sink.events.clear()
        desk.fleet.scripts["present"] = [tool(1, "reply", message_id="m1", text="Yes."), Finished(seq=2, summary="OK")]
        await service.believe(run.id)
        extra = (await service.wait(run.id)).believer
        assert extra
        assert extra.effects
        assert not extra.executable
        assert not extra.predictions
        events = [event.kind for key, event in desk.sink.events if key == run.id]
        assert events == ["run.updated", "ghost.effect", "run.finished"]


async def test_timed_out_believer_releases_the_original_choice(desk: Desk) -> None:
    async with driver(desk) as service:
        run = await service.wait(await service.start("Dinner", "Please reply."))
        desk.fleet.blocked.add("present")
        await service.believe(run.id)
        async with asyncio.timeout(HANG_TIMEOUT):
            await desk.fleet.all_waiting.wait()
            desk.timeout.set()
            assert (await service.wait(run.id)).believer_status == "failed"
        assert not desk.fleet.waiting
        await service.choose(run.id, "past")
        assert (await service.wait(run.id)).claimed().phase == "verified"


async def test_interrupted_believer_releases_slot_without_losing_the_three_futures(desk: Desk) -> None:
    from keeper.application.errors import FutureClosed

    original = await desk.dream(letter="Read me.")
    await desk.repo.reserve_believer(original.id)
    async with driver(desk) as service:
        restored = await service.state(original.id)
        assert restored.futures == original.futures
        assert restored.status == "ready"
        assert restored.believer_status == "failed"
        await desk.repo.finish_believer(original.id, original.future("present"))
        assert await service.state(original.id) == restored
        with pytest.raises(FutureClosed):
            await service.believe(original.id)
        await service.choose(original.id, "past")
        assert (await service.wait(original.id)).claimed().phase == "verified"
        assert (await service.wait(await service.start("Read."))).status == "ready"

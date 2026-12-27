import asyncio
import logging
from datetime import timedelta

import pytest
from keeper.application.driver import Driver
from keeper.application.errors import Busy

from tests.application.fakes import Desk, tool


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
        assert all(all(field in warning for field in (run.id, "prepare", "ConnectionError")) for warning in warnings)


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
async def test_unstarted_choice_released_after_original_deadline(desk: Desk, elapsed: int) -> None:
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
        assert sum(desk.clock.sleeps) == max(0, 600 - elapsed)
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

import asyncio
import json
import sqlite3
from base64 import urlsafe_b64encode
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from keeper.adapters.sqlite import RunRepository
from keeper.application.errors import Busy, DailyLimit
from keeper.application.ports import Baseline, Future, Line, Step
from keeper.domain.effects import CreateFolder, OutgoingFile, ReplyEmail, SendEmail, UpdateCalendar, UploadFile
from keeper.domain.judge import Verdict
from keeper.domain.prophecy import Outcome, predictions
from keeper.domain.world import CalendarEvent

from tests.application.fakes import FAMILY, NOW, ManualClock


@pytest.fixture
def future() -> Future:
    start = NOW.astimezone(ZoneInfo("Asia/Jerusalem"))
    dinner = CalendarEvent("uid", "Dinner", start, start + timedelta(hours=2))
    files = (OutgoingFile("soup", "application/octet-stream", b"\x00\xff\xfe"),)
    effects = (
        SendEmail("s1", (FAMILY,), "Dinner", "Yes", files),
        ReplyEmail("s2", "m1", (FAMILY,), "Re: Plan", "Hi"),
        CreateFolder("s3", "Menu"),
        UploadFile("s4", "Menu/note", b"\xfe\xff"),
        UpdateCalendar("s5", (dinner,), ("old",)),
    )
    return Future(
        "past",
        "finished",
        effects,
        effects,
        Verdict(()),
        "Done",
        (Line("computer", "Ran", "pwd"),),
        "fingerprint",
        predictions(effects),
        (dinner,),
    )


async def ready(repo: RunRepository, run_id: str, future: Future) -> None:
    await repo.create_run(run_id, "Plan dinner.")
    await repo.save_future(run_id, future)
    await repo.finish_run(run_id, "ready")


async def test_state_survives_a_restart(tmp_path: Path, clock: ManualClock, future: Future) -> None:
    path = tmp_path / "keeper.sqlite"
    baseline = Baseline(NOW, frozenset({"before"}))
    promises = tuple(Outcome(p, True, "Found it.") for p in future.predictions)
    async with RunRepository(path, clock) as first:
        await ready(first, "one", future)
        assert await first.claim_commit("one", "past")
        await first.create_run("two", "Read.")
        await first.save_baseline("one", baseline)
        await first.save_step("one", Step("s1", "attempted", 1))
        expected = await first.get_run("one")

    with closing(sqlite3.connect(path, autocommit=True)) as inspect:
        assert inspect.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        (raw,) = inspect.execute("SELECT data FROM futures WHERE run_id='one'").fetchone()
        assert urlsafe_b64encode(b"\x00\xff\xfe").decode() in raw
        assert json.loads(raw)

    async with RunRepository(path, clock) as second:
        run = await second.get_run("one")
        assert run == expected
        assert run is not None
        assert run.futures == (future,)
        assert run.futures[0].seed_events[0].start.tzinfo == ZoneInfo("Asia/Jerusalem")
        calendar = run.futures[0].effects[-1]
        assert isinstance(calendar, UpdateCalendar)
        assert calendar.added[0].end.tzinfo == ZoneInfo("Asia/Jerusalem")
        assert await second.dreaming_runs() == ("two",)
        assert await second.unfinished_commit() == "one"
        await second.save_baseline("one", Baseline(clock.now(), frozenset()))
        assert run.claimed().baseline == baseline
        assert run.claimed().steps[0] == Step("s1", "attempted", 1)
        await second.save_step("one", Step("s1", "unknown", 1))
        await second.finish_writes("one")
        assert await second.save_comparison("one", None)

    async with RunRepository(path, clock) as third:
        run = await third.get_run("one")
        assert run
        assert run.claimed().baseline == baseline
        assert run.claimed().phase == "verifying"
        assert await third.unfinished_commit() == "one"
        assert await third.save_comparison("one", promises)
        assert not await third.save_comparison("one", None)
    async with RunRepository(path, clock) as last:
        run = await last.get_run("one")
        assert run
        assert run.claimed().outcomes == promises
        assert run.claimed().phase == "verified"
        assert await last.unfinished_commit() is None
        assert not await last.claim_commit("one", "past")


async def test_two_claims_one_winner(tmp_path: Path, clock: ManualClock, future: Future) -> None:
    path = tmp_path / "keeper.sqlite"
    async with RunRepository(path, clock) as a, RunRepository(path, clock) as b:
        await ready(a, "one", future)
        await ready(a, "two", future)
        assert sorted(await asyncio.gather(a.claim_commit("one", "past"), b.claim_commit("one", "past"))) == [
            False,
            True,
        ]
        with pytest.raises(Busy):
            await b.claim_commit("two", "past")
        await a.finish_writes("one")
        assert await b.save_comparison("one", None)
        with pytest.raises(Busy):
            await a.claim_commit("two", "past")
        assert await b.save_comparison("one", ())
        assert await a.claim_commit("two", "past")


async def test_two_concurrent_starts_reserve_one_slot(tmp_path: Path, clock: ManualClock) -> None:
    path = tmp_path / "keeper.sqlite"
    a, b = RunRepository(path, clock), RunRepository(path, clock)
    try:
        results = await asyncio.gather(a.create_run("a", "Read"), b.create_run("b", "Read"), return_exceptions=True)
        assert sum(r is None for r in results) == 1
        assert sum(isinstance(r, Busy) for r in results) == 1
        assert len(await b.dreaming_runs()) == 1
    finally:
        await asyncio.gather(a.aclose(), b.aclose())


async def test_limits_count_utc_days_across_connections(tmp_path: Path, clock: ManualClock, future: Future) -> None:
    clock.moment = datetime(2026, 12, 27, 23, 59, tzinfo=UTC).astimezone(timezone(timedelta(hours=2)))
    path = tmp_path / "keeper.sqlite"
    async with RunRepository(path, clock) as a, RunRepository(path, clock) as b:
        for i in range(40):
            await ready(a, str(i), future)
            if i < 10:
                assert await b.claim_commit(str(i), "past")
                await b.finish_writes(str(i))
                assert await a.save_comparison(str(i), ())
        with pytest.raises(DailyLimit):
            await b.create_run("later", "Read")
        with pytest.raises(DailyLimit):
            await b.claim_commit("10", "past")
        clock.moment += timedelta(minutes=1)
        assert await b.claim_commit("10", "past")
        await b.create_run("later", "Read")


@pytest.mark.parametrize("bad", ["{", "{}", '{"future":{"ghost":"unknown"}}'])
async def test_a_broken_row_names_the_run(tmp_path: Path, clock: ManualClock, future: Future, bad: str) -> None:
    path = tmp_path / "keeper.sqlite"
    async with RunRepository(path, clock) as repo:
        await ready(repo, "runbroken", future)
        with closing(sqlite3.connect(path, autocommit=True)) as damage:
            damage.execute("UPDATE futures SET data=? WHERE run_id=?", (bad, "runbroken"))
        with pytest.raises(ValueError, match="runbroken"):
            await repo.get_run("runbroken")


async def test_newer_schema_is_refused(tmp_path: Path, clock: ManualClock) -> None:
    path = tmp_path / "keeper.sqlite"
    with closing(sqlite3.connect(path, autocommit=True)) as db:
        db.execute("PRAGMA user_version=999")
    repo = RunRepository(path, clock)
    try:
        with pytest.raises(ValueError, match=r"newer|version"):
            await repo.dreaming_runs()
    finally:
        await repo.aclose()
    with closing(sqlite3.connect(path, autocommit=True)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 999


async def test_damage_to_the_executable_journal_is_named_before_a_claim(
    tmp_path: Path, clock: ManualClock, future: Future
) -> None:
    path = tmp_path / "keeper.sqlite"
    async with RunRepository(path, clock) as repo:
        await ready(repo, "damaged", future)
        with closing(sqlite3.connect(path, autocommit=True)) as damage:
            (raw,) = damage.execute("SELECT data FROM futures WHERE run_id='damaged'").fetchone()
            data = json.loads(raw)
            data["future"]["executable"][0]["text"] = "Different from the selected journal."
            damage.execute("UPDATE futures SET data=? WHERE run_id='damaged'", (json.dumps(data),))
        with pytest.raises(ValueError, match="damaged"):
            await repo.claim_commit("damaged", "past")
        assert await repo.unfinished_commit() is None

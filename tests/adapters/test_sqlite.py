import asyncio
import json
import sqlite3
import sys
from base64 import urlsafe_b64encode
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from keeper.adapters.sqlite import RunRepository
from keeper.adapters.web.views import Views
from keeper.application.errors import Busy, DailyLimit, FutureClosed, run_reference
from keeper.application.ports import Baseline, Chapter, Future, Line, Step
from keeper.application.write_book import documents
from keeper.domain.effects import CreateFolder, OutgoingFile, ReplyEmail, SendEmail, UpdateCalendar, UploadFile
from keeper.domain.judge import Flag, FlagKind, Verdict
from keeper.domain.prophecy import Observation, Outcome, compare, predictions
from keeper.domain.world import CalendarEvent

from tests.application.fakes import FAMILY, NOW, OWNER, ManualClock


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


async def test_mail_labels_survive_restart_and_replace_the_old_observation_end(
    tmp_path: Path, clock: ManualClock, future: Future
) -> None:
    path = tmp_path / "runs.sqlite"
    async with RunRepository(path, clock) as repo:
        await ready(repo, "one", future)
        await repo.claim_commit("one", "past")
        await repo.save_baseline("one", Baseline(None, frozenset()))
        await repo.mark_unreadable("one")
    with closing(sqlite3.connect(path, autocommit=True)) as db:
        db.execute("PRAGMA user_version=6")
        db.execute(
            "UPDATE runs SET commit_json=json_set(commit_json,'$.observation_end',"
            "json_extract(commit_json,'$.baseline'))"
        )
    async with RunRepository(path, clock) as repo:
        run = await repo.get_run("one")
        assert run
        assert run.claimed().phase == "unreadable"
        assert not await repo.other_mail_labels("one")
        assert await repo.other_mail_labels("two") == {"ytc-s1", "ytc-s2"}


async def test_state_survives_a_restart(tmp_path: Path, clock: ManualClock, future: Future) -> None:
    path = tmp_path / "keeper.sqlite"
    baseline = Baseline(NOW, frozenset({"before"}))
    promises = tuple(Outcome(p, True, "Found it.") for p in future.predictions)
    async with RunRepository(path, clock) as first:
        await ready(first, "one", future)
        assert await first.claim_commit("one", "past")
        await first.create_run("two", "Read.")
        await first.save_baseline("one", baseline)
        await first.save_step("one", Step("s1", "attempted", 1), Step("s1"))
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
        await second.save_step("one", Step("s1", "unknown", 1), Step("s1", "attempted", 1))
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


@pytest.mark.parametrize("rehearse_first", [True, False])
async def test_rehearsal_and_choice_exclude_each_other_in_the_reservation(
    clock: ManualClock, future: Future, *, rehearse_first: bool
) -> None:
    async with RunRepository(":memory:", clock) as repo:
        await repo.create_run("one", "Read.", "Please answer.")
        await repo.save_future("one", future)
        await repo.finish_run("one", "ready")
        if rehearse_first:
            await repo.reserve_believer("one")
            with pytest.raises(FutureClosed, match="The believer is still out"):
                await repo.claim_commit("one", "past")
            assert await repo.choices_left() == repo.daily_choices
            await repo.finish_believer("one", None)
        assert await repo.claim_commit("one", "past")
        starts = await repo.starts_left()
        with pytest.raises(FutureClosed):
            await repo.reserve_believer("one")
        assert await repo.starts_left() == starts


async def test_two_claims_one_winner(tmp_path: Path, clock: ManualClock, future: Future) -> None:
    path = tmp_path / "keeper.sqlite"
    async with RunRepository(path, clock) as repo:
        await ready(repo, "one", future)
        await ready(repo, "two", future)
        assert sorted(await asyncio.gather(repo.claim_commit("one", "past"), repo.claim_commit("one", "past"))) == [
            False,
            True,
        ]
        with pytest.raises(Busy):
            await repo.claim_commit("two", "past")
        await repo.save_baseline("one", Baseline(None, frozenset()))
        await repo.finish_writes("one")
        assert await repo.save_comparison("one", None)
        with pytest.raises(Busy):
            await repo.claim_commit("two", "past")
        assert await repo.save_comparison("one", ())
        assert await repo.claim_commit("two", "past")


async def test_reopening_waits_for_the_other_commit_to_finish(clock: ManualClock, future: Future) -> None:
    async with RunRepository(":memory:", clock) as repo:
        await ready(repo, "one", future)
        await ready(repo, "two", future)
        await repo.claim_commit("one", "past")
        await repo.save_baseline("one", Baseline(None, frozenset()))
        await repo.mark_unreadable("one")
        await repo.claim_commit("two", "past")
        with pytest.raises(Busy):
            await repo.reopen_comparison("one")
        assert await repo.unfinished_commit() == "two"
        await repo.release_claim("two")
        await repo.reopen_comparison("one")
        assert await repo.unfinished_commit() == "one"


async def test_two_concurrent_starts_reserve_one_slot(tmp_path: Path, clock: ManualClock) -> None:
    path = tmp_path / "keeper.sqlite"
    async with RunRepository(path, clock) as repo:
        results = await asyncio.gather(
            repo.create_run("a", "Read"), repo.create_run("b", "Read"), return_exceptions=True
        )
        assert sum(r is None for r in results) == 1
        assert sum(isinstance(r, Busy) for r in results) == 1
        assert len(await repo.dreaming_runs()) == 1


async def test_limits_count_utc_days_across_connections(tmp_path: Path, clock: ManualClock, future: Future) -> None:
    clock.moment = datetime(2026, 12, 27, 23, 59, tzinfo=UTC).astimezone(timezone(timedelta(hours=2)))
    path = tmp_path / "keeper.sqlite"
    async with RunRepository(path, clock) as repo:
        for i in range(40):
            await ready(repo, str(i), future)
            if i < 10:
                assert await repo.claim_commit(str(i), "past")
                await repo.save_baseline(str(i), Baseline(None, frozenset()))
                await repo.finish_writes(str(i))
                assert await repo.save_comparison(str(i), ())
    async with RunRepository(path, clock) as repo:
        with pytest.raises(DailyLimit):
            await repo.create_run("later", "Read")
        with pytest.raises(DailyLimit):
            await repo.claim_commit("10", "past")
        clock.moment += timedelta(minutes=1)
        assert await repo.claim_commit("10", "past")
        await repo.create_run("later", "Read")


@pytest.mark.parametrize("bad", ["{", "{}", '{"future":{"ghost":"unknown"}}'])
async def test_a_broken_row_names_the_run(tmp_path: Path, clock: ManualClock, future: Future, bad: str) -> None:
    path = tmp_path / "keeper.sqlite"
    async with RunRepository(path, clock) as repo:
        await ready(repo, "runbroken", future)
        with closing(sqlite3.connect(path, autocommit=True)) as damage:
            damage.execute("UPDATE futures SET data=? WHERE run_id=?", (bad, "runbroken"))
        with pytest.raises(ValueError, match=run_reference("runbroken")):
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
        with pytest.raises(ValueError, match=run_reference("damaged")):
            await repo.claim_commit("damaged", "past")
        assert await repo.unfinished_commit() is None


async def test_database_has_one_keeper(tmp_path: Path, clock: ManualClock) -> None:
    path = tmp_path / "runs.db"
    async with RunRepository(path, clock):
        with pytest.raises(Busy, match="keeper"):
            async with RunRepository(path, clock):
                pass


async def test_attempts_compare_the_previous_step_inside_the_transaction(
    tmp_path: Path, clock: ManualClock, future: Future
) -> None:
    async with RunRepository(tmp_path / "runs.db", clock) as repo:
        await ready(repo, "run", future)
        await repo.claim_commit("run", "past")
        await repo.save_baseline("run", Baseline(None, frozenset()))
        previous = Step("s4")
        for count in (1, 2):
            attempted = Step("s4", "attempted", count)
            results = await asyncio.gather(*(repo.save_step("run", attempted, previous) for _ in range(2)))
            assert sorted(results) == [False, True]
            previous = attempted


async def test_startup_preserves_a_preflight_claim(tmp_path: Path, clock: ManualClock, future: Future) -> None:
    path = tmp_path / "runs.db"
    async with RunRepository(path, clock) as repo:
        await ready(repo, "run", future)
        await repo.claim_commit("run", "past")
        run = await repo.get_run("run")
        assert run
        assert run.claimed().phase == "claimed"
    async with RunRepository(path, clock) as repo:
        assert await repo.unfinished_commit() == "run"
        assert not await repo.claim_commit("run", "past")


async def test_dead_keeper_releases_the_database_lock(tmp_path: Path, clock: ManualClock) -> None:
    path = tmp_path / "runs.db"
    script = """
import asyncio
import sys
from keeper.adapters.sqlite import RunRepository
from tests.application.fakes import ManualClock

async def hold():
    async with RunRepository(sys.argv[1], ManualClock()):
        print("locked", flush=True)
        await asyncio.Event().wait()

asyncio.run(hold())
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, str(path), stdout=asyncio.subprocess.PIPE
    )
    try:
        assert process.stdout
        assert await asyncio.wait_for(process.stdout.readline(), 10) == b"locked\n"
        with pytest.raises(Busy, match="keeper"):
            async with RunRepository(path, clock):
                pass
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()
    async with RunRepository(path, clock) as repo:
        await repo.create_run("after", "Read.")


async def test_claim_itself_refuses_a_closed_future(tmp_path: Path, clock: ManualClock, future: Future) -> None:
    async with RunRepository(tmp_path / "runs.db", clock) as repo:
        verdict = Verdict((Flag(FlagKind.LEAK, "private note", "s1", True),))
        await ready(repo, "run", replace(future, verdict=verdict))
        with pytest.raises(FutureClosed):
            await repo.claim_commit("run", "past")
        assert await repo.unfinished_commit() is None


async def test_previous_schema_preserves_choices_and_their_futures(
    tmp_path: Path, clock: ManualClock, future: Future
) -> None:
    path = tmp_path / "runs.db"
    async with RunRepository(path, clock) as repo:
        await ready(repo, "run", future)
        await repo.claim_commit("run", "past")
        await repo.save_baseline("run", Baseline(NOW, frozenset({"old"})))
        await repo.save_step("run", Step("s1", "attempted", 1), Step("s1"))
        original = await repo.get_run("run")
    with closing(sqlite3.connect(path, autocommit=True)) as db:
        db.execute("ALTER TABLE runs DROP COLUMN choice_notice")
        db.execute("ALTER TABLE runs DROP COLUMN calendar_source")
        db.execute("PRAGMA user_version=1")
    async with RunRepository(path, clock) as migrated:
        assert await migrated.get_run("run") == original
        assert await migrated.unfinished_commit() == "run"
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


async def test_calendar_comparison_saved_before_the_chapter_reader(
    tmp_path: Path, clock: ManualClock, future: Future
) -> None:
    path = tmp_path / "runs.db"
    outcomes = compare(future.executable, Observation((), (), (), future.seed_events))
    async with RunRepository(path, clock) as repo:
        await ready(repo, "run", future)
        await repo.claim_commit("run", "past")
        await repo.save_baseline("run", Baseline(NOW, frozenset()))
        await repo.finish_writes("run")
        await repo.save_comparison("run", outcomes)
    with closing(sqlite3.connect(path, autocommit=True)) as db:
        commit = json.loads(db.execute("SELECT commit_json FROM runs").fetchone()[0])
        for item in commit["outcomes"]:
            del item["observed_calendar"]
        db.execute("UPDATE runs SET commit_json=?", (json.dumps(commit),))
    async with RunRepository(path, clock) as repo:
        run = await repo.get_run("run")
        assert run
        addresses = {"owner": OWNER, "family": FAMILY, "work": "sam@work.example"}
        items = Views(addresses).run(run, {})["commit"]["items"]
        dinner = next(item for item in items if "Dinner" in item["title"] and "Add" in item["title"])
        stored = run.claimed().outcomes
        assert stored
        assert "2026-12-28 11:00:00+02:00" in stored[-2].prediction.says
        assert "2026-12-28 11:00:00+02:00" in stored[-2].seen
        local = "28 December 2026 11:00 to 28 December 2026 13:00 IST"
        assert local in dinner["promise"]
        assert local in dinner["seen"]
        assert documents(run, addresses)["prophecy.md"].count(local) == 2


async def test_released_claim_does_not_count_as_a_choice_of_the_day(clock: ManualClock, future: Future) -> None:
    async with RunRepository(":memory:", clock, daily_choices=1) as repo:
        await ready(repo, "a", future)
        await ready(repo, "b", future)
        await repo.claim_commit("a", "past")
        await repo.release_claim("a")
        released = await repo.get_run("a")
        assert released
        assert released.choice_notice
        assert await repo.claim_commit("b", "past")
        assert not await repo.recent_choices()


async def test_database_keeps_demo_choices_out_of_a_connected_world(tmp_path: Path, clock: ManualClock) -> None:
    path = tmp_path / "runs.sqlite"
    async with RunRepository(path, clock) as demo:
        await demo.bind_world("demo")
    async with RunRepository(path, clock) as connected:
        with pytest.raises(ValueError, match="another world"):
            await connected.bind_world("connected")


async def test_choice_notice_survives_restart_and_clears_on_new_claim(
    tmp_path: Path, clock: ManualClock, future: Future
) -> None:
    path = tmp_path / "runs.db"
    async with RunRepository(path, clock, daily_choices=1) as repo:
        await ready(repo, "run", future)
        await repo.claim_commit("run", "past")
        await repo.release_claim("run", "Choose again.")
    async with RunRepository(path, clock, daily_choices=1) as repo:
        run = await repo.get_run("run")
        assert run
        assert run.choice_notice == "Choose again."
        assert run.commit is None
        await repo.claim_commit("run", "past")
        run = await repo.get_run("run")
        assert run
        assert run.choice_notice is None


@pytest.mark.parametrize(("version", "phase"), [(3, "unreadable"), (2, "writing"), (1, "writing")])
async def test_old_choice_without_a_baseline_is_released_with_a_notice(
    tmp_path: Path, clock: ManualClock, future: Future, version: int, phase: str
) -> None:
    path = tmp_path / "runs.sqlite"
    async with RunRepository(path, clock, daily_choices=1) as repo:
        await ready(repo, "run", future)
        await repo.claim_commit("run", "past")
    with closing(sqlite3.connect(path, autocommit=True)) as db:
        db.execute("ALTER TABLE runs DROP COLUMN choice_notice")
        if version == 1:
            db.execute("ALTER TABLE runs DROP COLUMN calendar_source")
        db.execute("UPDATE runs SET phase=?,commit_json=json_set(commit_json,'$.phase',?)", (phase, phase))
        if version == 3:
            db.execute("INSERT INTO choices VALUES('run','{}')")
        db.execute(f"PRAGMA user_version={version}")
    async with RunRepository(path, clock, daily_choices=1) as repo:
        run = await repo.get_run("run")
        assert run
        assert run.choice_notice == "Nothing was done: the world could not be read. Choose again."
        assert run.commit is None
        assert await repo.recent_choices() == ()
        assert await repo.claim_commit("run", "past")


async def test_rehearsal_uses_the_same_slot_and_daily_budget_and_stays_out_of_choices(
    tmp_path: Path, clock: ManualClock, future: Future, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    path = tmp_path / "house.sqlite"
    letter = "Once upon a private winter morning."
    caplog.set_level(logging.DEBUG, logger="aiosqlite")
    async with RunRepository(path, clock, daily_runs=2) as repo:
        await repo.create_run("one", "Read.", letter)
        await repo.save_future("one", replace(future, summary=letter))
        await repo.finish_run("one", "ready")
        replies = await asyncio.gather(
            repo.reserve_believer("one"), repo.reserve_believer("one"), return_exceptions=True
        )
        assert sum(isinstance(r, FutureClosed) for r in replies) == 1
        assert await repo.dreaming_runs() == ("one",)
        with pytest.raises(Busy):
            await repo.create_run("two", "Read.")
        ghost = replace(future, ghost="present", executable=(), predictions=(), summary=letter)
        await repo.finish_believer("one", ghost)
        await repo.finish_believer("one", replace(ghost, summary="Late replacement."))
        await repo.finish_believer("one", None)
        assert not await repo.dreaming_runs()
    async with RunRepository(path, clock, daily_runs=2) as repo:
        run = await repo.get_run("one")
        assert run
        assert run.letter == letter
        assert run.believer == ghost
        assert run.believer_status == "finished"
        with pytest.raises(FutureClosed):
            await repo.claim_commit("one", "present")
        with pytest.raises(DailyLimit):
            await repo.create_run("two", "Read.")
        clock.moment += timedelta(days=1)
        with pytest.raises(FutureClosed):
            await repo.reserve_believer("one")
        await repo.create_run("two", "Read.")
        other = await repo.get_run("two")
        assert other
        assert other.letter is None
        assert other.believer is None
    assert letter not in caplog.text


async def test_late_rehearsal_cannot_reopen_a_failure(tmp_path: Path, clock: ManualClock, future: Future) -> None:
    async with RunRepository(tmp_path / "runs.db", clock) as repo:
        await repo.create_run("one", "Read.", "Please answer.")
        await repo.save_future("one", future)
        await repo.finish_run("one", "ready")
        await repo.reserve_believer("one")
        await repo.finish_believer("one", None)
        await repo.finish_believer("one", replace(future, ghost="present", executable=(), predictions=()))
        run = await repo.get_run("one")
        assert run
        assert run.believer_status == "failed"
        assert run.believer is None


async def test_daily_visitor_table_is_bounded_and_refunds_claims(clock: ManualClock, future: Future) -> None:
    async with RunRepository(":memory:", clock, daily_runs=2, choices_per_visitor=1) as repo:
        for i in range(5):
            for name in ("a", "b"):
                key = f"{name}{i}"
                await repo.create_run(key, "Dinner", visitor=name.encode())
                await repo.save_future(key, future)
                await repo.finish_run(key, "ready")
            for _ in range(10):
                assert await repo.claim_commit(f"a{i}", "past", b"one")
                await repo.release_claim(f"a{i}")
            for j in range(30):
                with pytest.raises(DailyLimit):
                    await repo.create_run(f"unused{j}", "Dinner", visitor=str(j).encode())
            db = await repo._connection()
            assert next(iter(await db.execute_fetchall("SELECT count(*) FROM visits")))[0] == 2
            clock.moment += timedelta(days=1)


async def test_a_late_release_cannot_refund_a_visitor_after_the_baseline(clock: ManualClock, future: Future) -> None:
    async with RunRepository(":memory:", clock, choices_per_visitor=1) as repo:
        await ready(repo, "one", future)
        await ready(repo, "two", future)
        assert await repo.claim_commit("one", "past", b"guest")
        await repo.save_baseline("one", Baseline(None, frozenset()))
        await repo.release_claim("one")
        await repo.finish_writes("one")
        await repo.save_comparison("one", ())
        with pytest.raises(DailyLimit) as exhausted:
            await repo.claim_commit("two", "past", b"guest")
        assert exhausted.value.personal
        assert await repo.claim_commit("two", "past", b"another")


async def test_only_the_current_chapter_revision_can_be_finished(clock: ManualClock, future: Future) -> None:
    async with RunRepository(":memory:", clock) as repo:
        await ready(repo, "one", future)
        await repo.claim_commit("one", "past")
        await repo.save_baseline("one", Baseline(None, frozenset()))
        await repo.mark_unreadable("one")
        first = await repo.get_run("one")
        assert first
        assert first.chapter == Chapter("2026-12-28", 1, "pending")
        clock.moment += timedelta(days=1)
        await repo.reopen_comparison("one")
        assert await repo.pending_books() == ()
        await repo.finish_writes("one")
        assert await repo.save_comparison("one", ())
        for written in (True, False):
            await repo.finish_book("one", 1, written=written)
            revised = await repo.get_run("one")
            assert revised
            assert revised.chapter == Chapter("2026-12-28", 2, "pending")
        await repo.finish_book("one", 2, written=True)
        final = await repo.get_run("one")
        assert final
        assert final.chapter == Chapter("2026-12-28", 2, "written")


async def test_restart_selects_pending_and_failed_chapters_only(
    tmp_path: Path, clock: ManualClock, future: Future
) -> None:
    path = tmp_path / "keeper.sqlite"
    async with RunRepository(path, clock) as repo:
        for key in ("pending", "failed", "written"):
            await ready(repo, key, future)
            await repo.claim_commit(key, "past")
            await repo.save_baseline(key, Baseline(None, frozenset()))
            await repo.finish_writes(key)
            await repo.save_comparison(key, ())
            if key != "pending":
                await repo.finish_book(key, 1, written=key == "written")
    async with RunRepository(path, clock) as restarted:
        assert sorted(await restarted.pending_books()) == ["failed", "pending"]

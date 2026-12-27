import asyncio
import inspect
import json
import logging
import sqlite3
from base64 import b64decode
from contextlib import closing
from pathlib import Path

import httpx
import pytest
from keeper.adapters import agentmail, box, gateway, ics, ollama, sqlite
from keeper.application.answer_ghost import AnswerGhost
from keeper.application.commit_future import CommitFuture
from keeper.application.driver import Driver
from keeper.application.errors import run_reference
from keeper.application.live_futures import LiveFutures
from keeper.application.load_world import LoadWorld
from keeper.application.ports import Future
from keeper.application.start_run import StartRun
from keeper.application.verify_prophecy import VerifyProphecy
from keeper.domain.effects import CreateFolder, Journal, OutgoingFile, SendEmail, UpdateCalendar, UploadFile
from keeper.domain.judge import judge
from keeper.domain.prophecy import predictions
from keeper.domain.world import CalendarEvent
from ytc_contract.messages import Finished

from tests.adapters.box_service import BoxService
from tests.adapters.mail_service import FAMILY, INCOMING, MESSAGES, OWNER, MailService
from tests.adapters.support import Connect, body, route
from tests.application.fakes import NOW, Desk, ManualClock, MemorySink, tool


def test_no_adapter_takes_a_key() -> None:
    for adapter in (
        gateway.Gateway,
        agentmail.MailboxReader,
        agentmail.MailboxWriter,
        box.FileReader,
        box.FileWriter,
        ollama.LanguageModel,
        sqlite.RunRepository,
        ics.CalendarCodec,
    ):
        parameters = inspect.signature(adapter).parameters
        assert all(not any(word in p.casefold() for word in ("key", "token", "secret", "password")) for p in parameters)


def box_commit(desk: Desk, storage: gateway.Gateway, repo: sqlite.RunRepository | None = None) -> CommitFuture:
    runs = repo or desk.repo

    def files(run_id: str) -> box.FileReader:
        return box.FileReader(storage, "")

    def writer(run_id: str) -> box.FileWriter:
        return box.FileWriter(storage, "")

    verify = VerifyProphecy(desk.mail, files, desk.calendar, runs, runs, desk.sink, desk.clock, desk.clock.sleep)
    return CommitFuture(
        runs,
        runs,
        desk.load,
        desk.mail,
        desk.post,
        files,
        writer,
        desk.calendar,
        verify,
        desk.sink,
        desk.clock,
        desk.clock.sleep,
        desk.allowed,
    )


async def test_a_late_calendar_upload_loses_after_two_more_versions(connect: Connect) -> None:
    desk = Desk()
    call = CalendarEvent("call", "Year-end call with Sam", NOW, NOW)
    desk.seed.contents["calendar.ics"] = desk.calendar.render((call,))
    run = await desk.dream(
        [
            tool(1, "add_event", title="Dinner", start="2026-12-30T19:00", end="2026-12-30T20:00"),
            tool(2, "remove_event", uid=call.uid),
            tool(3, "add_event", title=call.title, start="2026-12-29T15:00", end="2026-12-29T16:00"),
        ],
        errand="Move the call with Sam to Tuesday.",
    )
    drive = BoxService()
    versions = []

    def delayed(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and route(request) != "/upload/files/content":
            versions.append(request)
            if len(versions) == 1:
                raise httpx.ReadTimeout("Still pending")
        return drive(request)

    result = await box_commit(desk, connect(delayed))(run.id, "past")
    assert result.outcomes
    assert all(o.came_true for o in result.outcomes)
    (verified,) = drive.contents.values()
    assert [e.title for e in desk.calendar.parse(verified)] == ["Dinner", call.title]
    assert drive(versions[0]).status_code == 412
    assert [r.headers.get("If-Match") for r in versions] == ["0", "0", "1"]
    assert list(drive.contents.values()) == [verified]


@pytest.mark.parametrize("delay", ["lost_receipt", "pending_creation", "after_verification"])
async def test_lost_or_delayed_creation_cannot_add_a_second_version(connect: Connect, delay: str) -> None:
    desk = Desk()
    run = await desk.dream([tool(1, "save_file", path="Plan.txt", content_b64="SGVsbG8=")])
    drive = BoxService()
    uploads = []
    stale = False

    def delayed(request: httpx.Request) -> httpx.Response:
        nonlocal stale
        if request.method == "POST":
            uploads.append(request)
            if len(uploads) == 1:
                if delay == "lost_receipt":
                    assert drive(request).status_code == 201
                    stale = True
                raise httpx.ReadTimeout("No receipt")
            if delay == "pending_creation" and len(uploads) == 2:
                # The original creation wins just before the retry reaches Box.
                assert drive(uploads[0]).status_code == 201
        if stale:
            stale = False
            return BoxService()(request)
        return drive(request)

    result = await box_commit(desk, connect(delayed))(run.id, "past")
    assert result.steps[0].status == "done"
    assert result.outcomes
    assert all(o.came_true for o in result.outcomes)
    assert [route(r) for r in uploads] == ["/upload/files/content"] * (1 if delay == "lost_receipt" else 2)
    if delay == "after_verification":
        assert drive(uploads[0]).status_code == 409
    assert list(drive.contents.values()) == [b"Hello"]
    assert [item["etag"] for item in drive.nodes.values()] == ["0"]


@pytest.mark.parametrize(
    ("concurrent", "expected", "conditions"),
    [(b"new", "done", ["0"]), (b"old", "done", ["0", "1"]), (b"foreign", "unknown", ["0"])],
)
async def test_precondition_failure_rechecks_the_last_completed_upload(
    connect: Connect, concurrent: bytes, expected: str, conditions: list[str]
) -> None:
    desk = Desk()
    run = await desk.dream(
        [
            tool(1, "save_file", path="Plan", content_b64="b2xk"),
            tool(2, "save_file", path="PLAN", content_b64="bmV3"),
            tool(3, "create_folder", path="Later"),
        ]
    )
    drive = BoxService()
    attempts = []

    def race(request: httpx.Request) -> httpx.Response:
        if (
            request.method == "POST"
            and route(request).startswith("/upload/files/")
            and route(request) != "/upload/files/content"
        ):
            attempts.append(request.headers.get("If-Match"))
            if len(attempts) == 1:
                drive.version(route(request).split("/")[3], concurrent)
        return drive(request)

    result = await box_commit(desk, connect(race))(run.id, "past")
    assert result.steps[1].status == expected
    assert (result.steps[2].status == "done") == (expected == "done")
    assert attempts == conditions
    assert next(iter(drive.contents.values())) == (b"new" if expected == "done" else concurrent)


@pytest.mark.parametrize("hide_until_conflict", [True, False])
async def test_a_foreign_write_between_reconciliation_and_retry_is_never_replaced(
    connect: Connect, *, hide_until_conflict: bool
) -> None:
    desk = Desk()
    run = await desk.dream([tool(1, "save_file", path="Plan", content_b64="bmV3")])
    drive = BoxService()
    lost = False

    def race(request: httpx.Request) -> httpx.Response:
        nonlocal lost
        if not lost and request.method == "POST":
            lost = True
            raise httpx.ReadTimeout("Lost the first upload")
        if lost and not drive.nodes:
            empty = drive(request)
            drive.add("0", "file", "Plan", b"foreign")
            return empty
        if hide_until_conflict and request.method == "GET" and not any(m == "POST" for m, _ in drive.requests):
            return BoxService()(request)
        return drive(request)

    result = await box_commit(desk, connect(race))(run.id, "past")
    assert result.steps[0].status == "unknown"
    assert list(drive.contents.values()) == [b"foreign"]
    assert not any(m == "POST" and p != "/upload/files/content" for m, p in drive.requests)


@pytest.mark.parametrize("concurrent", [b"baseline", b"foreign"])
async def test_box_restart_between_timeout_and_retry_preserves_the_baseline(
    connect: Connect, tmp_path: Path, concurrent: bytes
) -> None:
    desk = Desk()
    desk.seed.contents["Plan.txt"] = b"baseline"
    run = await desk.dream([tool(1, "save_file", path="plan.txt", content_b64="bmV3")])
    drive = BoxService()
    identifier = drive.add("0", "file", "Plan.txt", b"baseline")
    delayed = []

    def disconnect(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            delayed.append(request)
            raise httpx.ReadTimeout("Still pending")
        if delayed:
            raise asyncio.CancelledError
        return drive(request)

    path = tmp_path / "runs.sqlite"
    async with sqlite.RunRepository(path, desk.clock) as repo:
        await repo.create_run(run.id, run.errand)
        await repo.save_future(run.id, run.future("past"))
        await repo.finish_run(run.id, "ready")
        with pytest.raises(asyncio.CancelledError):
            await box_commit(desk, connect(disconnect), repo)(run.id, "past")
    drive.version(identifier, concurrent)
    desk.seed.contents["Plan.txt"] = concurrent
    async with sqlite.RunRepository(path, desk.clock) as restarted:
        result = await box_commit(desk, connect(drive), restarted).resume(run.id)
    assert drive(delayed[0]).status_code == 412
    if concurrent == b"baseline":
        assert result.steps[0].status == "done"
        assert drive.contents[identifier] == b"new"
        assert drive.nodes[identifier]["etag"] == "2"
    else:
        assert result.steps[0].status == "unknown"
        assert drive.contents[identifier] == concurrent
        assert drive.nodes[identifier]["etag"] == "1"


async def test_restart_waits_out_a_minute_of_401s_on_step_two_without_repeating_step_one(
    connect: Connect, clock: ManualClock, tmp_path: Path
) -> None:
    desk = Desk()
    run = await desk.dream(
        [
            tool(1, "reply", message_id="m1", text="Yes."),
            tool(2, "save_file", path="Plan.txt", content_b64="SGVsbG8="),
        ]
    )
    drive = BoxService()

    def interrupted(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            raise asyncio.CancelledError
        return drive(request)

    def recovering(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and sum(clock.sleeps) < 62:
            return httpx.Response(401, json={"message": "Private provider detail"})
        return drive(request)

    path = tmp_path / "runs.sqlite"
    async with sqlite.RunRepository(path, clock) as repo:
        await repo.create_run(run.id, run.errand)
        await repo.save_future(run.id, run.future("past"))
        await repo.finish_run(run.id, "ready")
        with pytest.raises(asyncio.CancelledError):
            await box_commit(desk, connect(interrupted), repo)(run.id, "past")
        assert len(desk.mail.sent) == 1
        assert not drive.contents

    async with sqlite.RunRepository(path, clock) as restarted:
        commit = box_commit(desk, connect(recovering, renewal=90), restarted)
        commit.clock = clock
        async with Driver(desk.start, desk.live, commit, restarted, restarted, "Noa", (), learn=False) as service:
            saved = await service.wait(run.id)
            result = saved.claimed()
            assert result.phase == "verified"
            assert result.outcomes
            assert len(result.outcomes) == 3
            assert all(item.came_true for item in result.outcomes)
            assert [step.attempts for step in result.steps] == [1, 2]
            assert "Private provider detail" not in repr(saved)
    assert sum(clock.sleeps) == 74
    assert len(desk.mail.sent) == 1
    assert drive.requests.count(("POST", "/upload/files/content")) == 1


async def test_box_can_recover_at_the_deadline_before_the_lives_and_during_look_again(
    connect: Connect, clock: ManualClock
) -> None:
    desk = Desk()
    drive = BoxService()
    available = 90

    def intermittent(request: httpx.Request) -> httpx.Response:
        if sum(clock.sleeps) < available:
            if available == 90:
                assert not desk.fleet.briefs
            return httpx.Response(401)
        return drive(request)

    storage = connect(intermittent, renewal=90)
    desk.load.files = box.FileReader(storage, "")
    commit = box_commit(desk, storage)
    commit.clock = clock
    async with Driver(desk.start, desk.live, commit, desk.repo, desk.repo, "Noa", (), learn=False) as service:
        run = await service.wait(await service.start("Read."))
        assert run.status == "ready"
        assert sum(clock.sleeps) == 90
        assert await commit.claim(run.id, "past")
        await commit.prepare(run.id)
        await desk.repo.finish_writes(run.id)
        await desk.repo.mark_unreadable(run.id)
        available += 90
        await service.look_again(run.id)
        checked = (await service.wait(run.id)).claimed()
        assert checked.phase == "verified"
        assert checked.outcomes
        assert all(o.came_true for o in checked.outcomes)
    assert sum(clock.sleeps) == 180
    assert all(method == "GET" for method, _ in drive.requests)


async def test_commit_and_verify_after_losing_the_first_send_answer(
    connect: Connect, clock: ManualClock, tmp_path: Path
) -> None:
    inbox = MailService()
    drive = BoxService()
    cal = ics.CalendarCodec("Asia/Jerusalem")
    world_id = drive.add("0", "folder", "World")
    drive.add(world_id, "file", "calendar.ics", cal.render((CalendarEvent("tea", "Tea", NOW, NOW),)))

    def mail(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.url.path.endswith(MESSAGES + "/send")
            payload = json.loads(request.content)
            # Derive the delivered letter from get_sent_reply. No lost-answer exchange was recorded.
            letter = body("agentmail/get_sent_reply")
            letter.update(
                message_id=f"<sent-{len(inbox.letters)}@mail.example>",
                labels=["sent", *payload["labels"]],
                to=payload["to"],
                subject=payload["subject"],
                timestamp=clock.now().isoformat(),
                text=payload["text"] + "\n\n--\nSent via AgentMail",
                attachments=[
                    {
                        "filename": a["filename"],
                        "content_type": a["content_type"],
                        "attachment_id": f"a{i}",
                        "size": len(b64decode(a["content"])),
                    }
                    for i, a in enumerate(payload["attachments"])
                ],
            )
            inbox.letters.append(letter)
            raise httpx.ReadTimeout("Lost the first send response")
        return inbox(request)

    mail_gateway, box_gateway = connect(mail), connect(drive)
    reader = agentmail.MailboxReader(mail_gateway, OWNER, {INCOMING: NOW})
    post = agentmail.MailboxWriter(mail_gateway, OWNER)
    world_files = box.FileReader(box_gateway, "World")
    load = LoadWorld(reader, world_files, cal, OWNER, NOW)
    world = await load()
    effects = (
        SendEmail("s1", (FAMILY,), "Dinner", "I'll bring soup.", (OutgoingFile("menu", "text/plain", b"soup"),)),
        CreateFolder("s2", "Menu"),
        UploadFile("s3", "Menu/soup", b"onions"),
        UpdateCalendar("s4", (CalendarEvent("meal", "Dinner", NOW, NOW),), ("tea",)),
    )
    allowed = frozenset({OWNER, FAMILY})
    future = Future(
        "present",
        "finished",
        effects,
        effects,
        judge(world, Journal(effects), allowed),
        "Dinner arranged.",
        (),
        world.fingerprint(),
        predictions(effects),
        world.events,
    )
    sink = MemorySink()

    def files(run_id: str) -> box.FileReader:
        return box.FileReader(box_gateway, f"Runs/{run_id}")

    def writer(run_id: str) -> box.FileWriter:
        return box.FileWriter(box_gateway, f"Runs/{run_id}")

    async with sqlite.RunRepository(tmp_path / "runs.sqlite", clock) as repo:
        await repo.create_run("r1", "Plan dinner.")
        await repo.save_future("r1", future)
        await repo.finish_run("r1", "ready")
        verify = VerifyProphecy(reader, files, cal, repo, repo, sink, clock, clock.sleep)
        choose = CommitFuture(
            repo, repo, load, reader, post, files, writer, cal, verify, sink, clock, clock.sleep, allowed
        )
        result = await choose("r1", "present")
        assert result.steps[0].attempts == 1
        assert result.phase == "verified"
        assert result.outcomes
        assert [o.came_true for o in result.outcomes] == [True] * 5
        assert await verify("r1") == result.outcomes
        assert await choose("r1", "past") == result
        assert len([m for m in inbox.letters if "sent" in m["labels"]]) == 2
        assert any("after" in r.url.params for r in inbox.requests)
        assert (await load()).fingerprint() == world.fingerprint()


async def test_addresses_stay_inside_mail_across_a_complete_run(
    connect: Connect, clock: ManualClock, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    service = MailService()
    original = service.letters[0]
    service.letters = [original]
    real = "holiday-family-482@agentmail.to"
    logical = "family@home.example"
    owner = "owner@home.example"
    book = {real: logical, OWNER: owner}
    original.update(
        {
            "from": f"Mia <{real}>",
            "subject": f"Plans for {real.upper()}",
            "text": f"Ask {OWNER.upper()} first.\n\nOn Monday {real} wrote:\n> Dinner?",
            "extracted_text": f"Ask {OWNER.upper()} first.",
        }
    )

    def mail(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            payload = json.loads(request.content)
            assert payload["to"] == [real]
            quoted = "\n".join("> " + line for line in original["text"].split("\n"))
            row = body("agentmail/get_sent_reply")
            row.update(
                to=payload["to"],
                subject="Re: " + original["subject"],
                labels=["sent", *payload["labels"]],
                text=f"{payload['text']}\nOn Monday {real} wrote:\n{quoted}",
            )
            service.letters.append(row)
            return httpx.Response(200, json={"message_id": row["message_id"]})
        return service(request)

    caplog.set_level(logging.DEBUG)
    gateway = connect(mail)
    reader = agentmail.MailboxReader(gateway, OWNER, {INCOMING: NOW}, book)
    writer = agentmail.MailboxWriter(gateway, OWNER, book)
    desk = Desk()
    load = LoadWorld(reader, desk.seed, desk.calendar, owner, NOW)
    allowed = frozenset(book.values())
    path = tmp_path / "runs.db"
    async with sqlite.RunRepository(path, clock) as repo:
        run = await StartRun(repo, load, lambda: "r1")("Plan dinner.")
        desk.fleet.scripts["past"] = [
            tool(1, "list_messages"),
            tool(2, "read_message", id="m1"),
            tool(3, "reply", message_id="m1", text="Yes."),
            Finished(seq=4, summary="Replied."),
        ]
        lives = LiveFutures(
            desk.fleet,
            desk.model,
            AnswerGhost(reader, desk.seed, desk.calendar),
            repo,
            desk.sink,
            allowed,
            desk.deadline,
        )
        await lives(run, desk.personas)
        verify = VerifyProphecy(reader, desk.files_of, desk.calendar, repo, repo, desk.sink, clock, clock.sleep)
        choose = CommitFuture(
            repo,
            repo,
            load,
            reader,
            writer,
            desk.files_of,
            desk.writer_of,
            desk.calendar,
            verify,
            desk.sink,
            clock,
            clock.sleep,
            allowed,
        )
        result = await choose("r1", "past")
        assert result.outcomes
        assert len(result.steps) == 1
        assert all(o.came_true for o in result.outcomes)
    with closing(sqlite3.connect(path)) as db:
        rows = list(db.iterdump())
    for output in (run.world, desk.fleet.briefs, desk.fleet.replies, desk.sink.events, rows, result, caplog.text):
        for address in book:
            assert address not in repr(output).casefold()
    assert logical in repr(desk.fleet.replies)
    assert logical in repr(rows)


async def test_calendar_recovery_preserves_the_original_document_in_place(tmp_path: Path) -> None:
    desk = Desk()
    calendar = ics.CalendarCodec("UTC")
    desk.load.calendar = desk.answer.calendar = calendar
    appointment = CalendarEvent("seed", "Visit", NOW, NOW)
    raw = calendar.render((appointment,)).replace(b"SUMMARY:Visit", b"SUMMARY:Visit\r\nX-KEEP:original details")
    desk.seed.contents["calendar.ics"] = raw
    run = await desk.dream([tool(1, "add_event", title="Coffee", start="2026-12-29", end="2026-12-30")])
    desk.folders[run.id] = desk.seed
    path = tmp_path / "runs.db"

    def driver(repo: sqlite.RunRepository) -> CommitFuture:
        verify = VerifyProphecy(desk.mail, desk.files_of, calendar, repo, repo, desk.sink, desk.clock, desk.clock.sleep)
        return CommitFuture(
            repo,
            repo,
            desk.load,
            desk.mail,
            desk.post,
            desk.files_of,
            desk.writer_of,
            calendar,
            verify,
            desk.sink,
            desk.clock,
            desk.clock.sleep,
            desk.allowed,
        )

    async with sqlite.RunRepository(path, desk.clock) as repo:
        await repo.create_run(run.id, run.errand)
        await repo.save_future(run.id, run.future("past"))
        await repo.finish_run(run.id, "ready")
        desk.faults.script["put calendar.ics"].append("crash")
        with pytest.raises(asyncio.CancelledError):
            await driver(repo)(run.id, "past")
    written = desk.seed.contents["calendar.ics"]
    async with sqlite.RunRepository(path, desk.clock) as restarted:
        result = await driver(restarted).resume(run.id)
    assert result.outcomes
    assert all(o.came_true for o in result.outcomes)
    assert b"X-KEEP:original details" in written
    assert written == desk.seed.contents["calendar.ics"]
    assert desk.faults.calls == ["put calendar.ics"]


async def test_failed_comparison_logs_only_safe_read_diagnostics(
    connect: Connect, caplog: pytest.LogCaptureFixture
) -> None:
    desk = Desk()
    run = await desk.dream()
    inbox = MailService()
    attempts = 0

    def mail(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            return httpx.Response(400, json={"message": "Private provider detail for visitor@inbox.example"})
        return inbox(request)

    desk.verify.mail = agentmail.MailboxReader(connect(mail), OWNER)
    async with Driver(desk.start, desk.live, desk.commit, desk.repo, desk.repo, "Noa", (), learn=False) as service:
        await service.choose(run.id, "past")
        assert (await service.wait(run.id)).claimed().phase == "verified"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    for warning in warnings:
        assert all(
            field in warning for field in (run_reference(run.id), "resume", "ReadFailure", "list letters", "400")
        )
    assert "Private provider detail" not in caplog.text
    assert "visitor@inbox.example" not in caplog.text

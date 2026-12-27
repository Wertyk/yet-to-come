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
from tests.adapters.support import Connect, body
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

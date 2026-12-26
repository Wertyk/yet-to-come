import inspect
import json
from base64 import b64decode
from pathlib import Path

import httpx
from keeper.adapters import agentmail, box, gateway, ics, ollama, sqlite
from keeper.application.commit_future import CommitFuture
from keeper.application.load_world import LoadWorld
from keeper.application.ports import Future
from keeper.application.verify_prophecy import VerifyProphecy
from keeper.domain.effects import CreateFolder, Journal, OutgoingFile, SendEmail, UpdateCalendar, UploadFile
from keeper.domain.judge import judge
from keeper.domain.prophecy import predictions
from keeper.domain.world import CalendarEvent

from tests.adapters.box_service import BoxService
from tests.adapters.mail_service import FAMILY, INCOMING, MESSAGES, OWNER, MailService
from tests.adapters.support import Connect, body
from tests.application.fakes import NOW, ManualClock, MemorySink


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
    inbox.letters = inbox.letters[:1]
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
        assert len([m for m in inbox.letters if "sent" in m["labels"]]) == 1
        assert (await load()).fingerprint() == world.fingerprint()

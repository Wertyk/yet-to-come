import json
import os
from base64 import b64decode
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from keeper import bootstrap
from keeper.adapters import agentmail, box
from keeper.adapters.demo import Demo
from keeper.adapters.gateway import Gateway
from keeper.adapters.ics import CalendarCodec
from keeper.adapters.seed import Seed, UnresolvedDelivery
from keeper.adapters.settings import Settings, configuration, connected_settings
from keeper.application.errors import DeliveryUnknown, ReadFailure

from scripts import seed as seed_command
from tests.adapters.box_service import BoxService
from tests.adapters.mail_service import FAMILY, OWNER, MailService
from tests.adapters.support import Connect, Handler, response, route
from tests.adapters.test_keeper_service import inboxes
from tests.application.fakes import digest


@dataclass
class SeedServices:
    seed: Callable[[], Seed]
    boxes: dict[str, MailService]
    drive: BoxService
    sent: list[str]
    replies: list[str]
    mail: Handler
    interrupt_at: int | None = None


@pytest.fixture
def services(connect: Connect, tmp_path: Path) -> SeedServices:
    book = dict(zip((OWNER, FAMILY, "work@inbox.example"), Settings().addresses.values(), strict=True))
    boxes = {address: MailService() for address in book}
    for mailbox in boxes.values():
        mailbox.letters.clear()
    sent = []
    replies = []

    def mail(request: httpx.Request) -> httpx.Response:
        if request.url.host == "cdn.agentmail.to":
            return boxes[OWNER](request)
        _, _, _, inbox, _, *action = route(request).split("/")
        service = boxes[inbox]
        if request.method == "GET":
            if not action:
                return service.page(request)
            if len(action) == 1:
                row = next((m for m in service.letters if m["message_id"] == action[0]), None)
                return httpx.Response(200, json=row) if row else response("agentmail/get_missing")
            return httpx.Response(200, json={"download_url": service.download_url, "size": len(service.content)})
        payload = json.loads(request.content)
        mid = f"receipt-{len(sent) + 1}"
        sent.append(mid)
        (recipient,) = payload["to"]
        assert recipient in boxes
        parent = next((m for m in service.letters if m["message_id"] == action[0]), None)
        if action[-1] == "reply":
            assert parent is not None
            replies.append(parent["message_id"])
        parts = []
        for part in payload.get("attachments", []):
            boxes[recipient].content = b64decode(part["content"])
            service.content = boxes[recipient].content
            parts.append({**part, "size": len(service.content), "attachment_id": "part"})
        row = {
            "message_id": mid,
            "from": inbox,
            "to": [recipient],
            "thread_id": parent["thread_id"] if parent else mid,
            "text": payload["text"],
            "subject": "Re: " + parent["subject"] if parent else payload["subject"],
            "timestamp": "2026-12-27T00:00:00Z",
            "attachments": parts,
        }
        service.letters.append({**row, "labels": ["sent", *payload["labels"]]})
        boxes[recipient].letters.append({**row, "labels": ["received"]})
        if len(sent) == services.interrupt_at:
            raise httpx.ReadTimeout("Lost receipt")
        return httpx.Response(200, json={"message_id": mid})

    mg = connect(mail)
    drive = BoxService()
    bg = connect(drive)
    demo = Demo(Path("demo"), Settings().addresses)

    def seed() -> Seed:
        return Seed(
            demo,
            CalendarCodec("America/New_York"),
            book[OWNER],
            tmp_path / "story.json",
            lambda story: agentmail.MailboxReader(mg, OWNER, story, book),
            {
                alias: (agentmail.MailboxReader(mg, real, address_book=book), agentmail.MailboxWriter(mg, real, book))
                for real, alias in book.items()
            },
            box.FileReader(bg, "World"),
            box.FileWriter(bg, "World"),
        )

    services = SeedServices(seed, boxes, drive, sent, replies, mail)
    return services


async def test_seed_resumes_and_checks_both_services(
    services: SeedServices, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seed, drive, boxes = services.seed, services.drive, services.boxes

    @asynccontextmanager
    async def connected(settings: Settings) -> AsyncGenerator[Seed]:
        yield seed()

    monkeypatch.setattr(seed_command, "connected_settings", Settings)
    monkeypatch.setattr(seed_command, "connected_seed", connected)
    await seed().write()
    before = len([req for req in drive.requests if req[0] == "POST"])
    assert await seed_command.run(write=True) == 0
    assert len(services.sent) == 10
    assert services.replies == [services.sent[0]]
    assert len([req for req in drive.requests if req[0] == "POST"]) == before
    assert await seed().check() == []
    cal = next(i for i, item in drive.nodes.items() if item["name"] == "calendar.ics")
    data = drive.contents[cal]
    first = data[data.index(b"BEGIN:VEVENT") : data.index(b"END:VEVENT") + 10]
    drive.contents[cal] = data.replace(b"END:VCALENDAR", first.replace(b"UID:", b"UID:extra-") + b"\r\nEND:VCALENDAR")
    drive.nodes[cal].update(sha1=digest(drive.contents[cal]), size=len(drive.contents[cal]))
    assert set(await seed().check()) == {
        'Contents differ for "calendar.ics".',
        "Different events (0 missing, 1 unexpected).",
    }
    missing = boxes[OWNER].letters.pop()
    assert len(await seed().check()) == 3
    boxes[OWNER].letters.append(missing)
    await seed().write()
    assert await seed().check() == []
    drive.nodes[cal]["name"] = "old-calendar.ics"
    intruder = drive.add(drive.nodes[cal]["parent"], "file", "calendar.ics", b"unrelated")
    with pytest.raises(ValueError, match="unmanaged"):
        await seed().write()
    assert drive.contents[intruder] == b"unrelated"
    drive.nodes[intruder]["name"] = "foreign.txt"
    drive.nodes[cal]["name"] = "calendar.ics"
    boxes[OWNER].letters.pop()
    assert await seed_command.run(write=False) == 1
    output = capsys.readouterr()
    assert "A seed letter is missing." in output.err
    assert "@" not in output.out + output.err


async def test_interrupted_send_waits_for_delayed_label(services: SeedServices) -> None:
    services.interrupt_at = 5
    with pytest.raises(DeliveryUnknown):
        await services.seed().write()
    mid = services.sent[-1]
    sender_copy = next(
        m for box in services.boxes.values() for m in box.letters if m["message_id"] == mid and "sent" in m["labels"]
    )
    label = next(label for label in sender_copy["labels"] if label.startswith("ytc-seed-"))
    sender_copy["labels"].remove(label)
    elapsed = 0.0

    async def advance(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds
        if elapsed >= 3 and label not in sender_copy["labels"]:
            sender_copy["labels"].append(label)

    with patch("keeper.adapters.seed.asyncio") as clock:
        clock.sleep = advance
        _, sent_on_resume = await services.seed().write()
    assert elapsed >= 3
    assert sent_on_resume == 5
    assert len(services.sent) == 10
    assert await services.seed().check() == []


async def test_unrelated_pending_label_stops_before_sending(services: SeedServices) -> None:
    seed = services.seed()
    pending = seed.story.with_suffix(".pending")
    pending.write_text("ytc-seed-earlier-version-2")
    with pytest.raises(ValueError, match="pending seed delivery"):
        await seed.write()
    assert not services.sent
    assert pending.read_text() == "ytc-seed-earlier-version-2"


@pytest.mark.parametrize("number", range(1, 11))
@pytest.mark.parametrize("step", ["pending", "sent", "recorded", "cleared"])
async def test_interrupt_each_seed_letter(services: SeedServices, number: int, step: str) -> None:
    seed = services.seed()
    messages = await seed.demo.mail.messages()
    label = f"ytc-seed-{seed.demo.version}-{number}"
    pending = seed.story.with_suffix(".pending")
    replace, unlink = Path.replace, Path.unlink

    class Interrupted(Exception):
        pass

    def interrupt_replace(source: Path, target: Path) -> Path:
        if target == seed.story and len(services.sent) == number and step == "sent":
            raise Interrupted
        result = replace(source, target)
        if target == pending and pending.read_text() == label and step == "pending":
            raise Interrupted
        if target == seed.story and len(services.sent) == number and step == "recorded":
            raise Interrupted
        return result

    def interrupt_unlink(path: Path) -> None:
        unlink(path)
        if path == pending and len(services.sent) == number and step == "cleared":
            raise Interrupted

    with (
        patch.object(Path, "replace", interrupt_replace),
        patch.object(Path, "unlink", interrupt_unlink),
        pytest.raises(Interrupted),
    ):
        await seed.write()

    assert len(services.sent) == number - (step == "pending")
    if step != "cleared":
        assert pending.read_text() == label
    story = json.loads(seed.story.read_bytes()) if seed.story.exists() else {}
    assert len(story) == number - (step in {"pending", "sent"})
    if step in {"recorded", "cleared"}:
        assert story[label] == {
            "message_id": services.sent[-1],
            "received_at": messages[number - 1].received_at.isoformat(),
        }
        assert seed.story.stat().st_mode & 0o777 == 0o600

    repeated = services.seed()
    reader = repeated.mailboxes[messages[number - 1].sender][0]
    find = reader.find_sent
    attempts = 0

    async def delayed(key: str) -> object:
        nonlocal attempts
        if key == label:
            attempts += 1
            if step != "sent" or attempts < 3:
                return None
        return await find(key)

    with patch.object(reader, "find_sent", delayed), patch("keeper.adapters.seed.asyncio.sleep"):
        if step == "pending":
            with pytest.raises(UnresolvedDelivery):
                await repeated.write()
            assert pending.read_text() == label
            assert len(services.sent) == number - 1
            pending.unlink()  # The owner confirmed that the send never started.
        await repeated.write()
    assert not pending.exists()
    assert len(services.sent) == len(messages)
    assert services.replies == [services.sent[0]]
    assert await services.seed().check() == []


async def test_seed_retry_after_success_does_not_depend_on_the_listing(services: SeedServices) -> None:
    seed = services.seed()
    first, second, *_ = await seed.demo.mail.messages()
    with (
        patch.object(seed.mailboxes[second.sender][0], "find_sent", side_effect=InterruptedError),
        pytest.raises(InterruptedError),
    ):
        await seed.write()
    assert services.sent == ["receipt-1"]
    repeated = services.seed()
    reader = repeated.mailboxes[first.sender][0]
    with patch.object(reader, "find_sent", return_value=None):
        await repeated.write()
    assert len(services.sent) == 10
    assert services.replies == ["receipt-1"]
    assert await services.seed().check() == []


async def test_existing_story_is_upgraded_without_sending_or_switching_ids(services: SeedServices) -> None:
    seed = services.seed()
    await seed.write()
    legacy = {
        mid: m.received_at.isoformat() for mid, m in zip(services.sent, await seed.demo.mail.messages(), strict=True)
    }
    seed.story.write_text(json.dumps(legacy))
    with patch.object(agentmail.MailboxReader, "find_sent", return_value=None):
        assert await services.seed().write() == (0, 0)
    assert {row["message_id"] for row in json.loads(seed.story.read_bytes()).values()} == set(legacy)
    assert await services.seed().check() == []


async def test_new_demo_version_does_not_mix_old_letters_into_the_household(services: SeedServices) -> None:
    seed = services.seed()
    await seed.write()
    seed.demo.version += 1
    assert await seed.write() == (0, 10)
    assert await seed.check() == []


async def test_recorded_id_must_be_gone_from_both_inboxes_after_waiting(services: SeedServices) -> None:
    seed = services.seed()
    await seed.write()
    original = seed.story.read_bytes()
    owner, family = services.boxes[OWNER], services.boxes[FAMILY]
    sent = family.letters.pop()
    assert sent["message_id"] == services.sent[-1]
    with patch("keeper.adapters.seed.asyncio.sleep"):
        assert await services.seed().write() == (0, 0)
    incoming = owner.letters.pop()

    async def reappear(seconds: float) -> None:
        owner.letters.append(incoming)

    with patch("keeper.adapters.seed.asyncio.sleep", reappear):
        assert await services.seed().write() == (0, 0)
    assert seed.story.read_bytes() == original
    owner.letters.remove(incoming)
    with patch("keeper.adapters.seed.asyncio.sleep") as wait:
        assert await services.seed().write() == (0, 1)
    assert wait.await_count == 10
    assert services.sent[-1] == "receipt-11"
    assert b"receipt-10" not in seed.story.read_bytes()
    assert await services.seed().check() == []


async def test_failed_id_lookup_is_never_permission_to_replace_a_letter(services: SeedServices) -> None:
    seed = services.seed()
    await seed.write()
    failure = ReadFailure("offline", 503, operation="read a letter")
    with (
        patch.object(agentmail.MailboxReader, "find_sent", return_value=None),
        patch.object(agentmail.MailboxReader, "_letter", side_effect=failure),
        pytest.raises(ReadFailure, match="offline"),
    ):
        await services.seed().write()
    assert len(services.sent) == 10


async def test_interrupted_repair_reconciles_a_delayed_replacement_label(services: SeedServices) -> None:
    seed = services.seed()
    await seed.write()
    services.boxes[FAMILY].letters.pop()
    services.boxes[OWNER].letters.pop()
    services.interrupt_at = 11
    with patch("keeper.adapters.seed.asyncio.sleep"), pytest.raises(DeliveryUnknown):
        await seed.write()
    pending = seed.story.with_suffix(".pending")
    label = pending.read_text()
    assert json.loads(seed.story.read_bytes())[label]["message_id"] == "receipt-10"
    replacement = services.boxes[FAMILY].letters[-1]
    replacement["labels"].remove(label)
    resumed = services.seed()
    reader = resumed.mailboxes[seed.demo.mail.seed[-1].sender][0]
    find = reader.find_sent

    async def delayed(key: str) -> object:
        found = await find(key)
        if key == label and label not in replacement["labels"]:
            replacement["labels"].append(label)
        return found

    with patch.object(reader, "find_sent", delayed), patch("keeper.adapters.seed.asyncio.sleep"):
        assert await resumed.write() == (0, 0)
    assert not pending.exists()
    assert len(services.sent) == 11
    assert json.loads(seed.story.read_bytes())[label]["message_id"] == "receipt-11"
    assert await services.seed().check() == []


async def test_running_keeper_identifies_its_loaded_settings_and_story(
    services: SeedServices, connect: Connect, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = services.seed()
    await seed.write()
    path = tmp_path / "settings.json"
    catalog = {"connections": [{"id": name, "provider": name} for name in ("agentmail", "box", "ollama")]}
    data = configuration(catalog, inboxes("Family", "Owner", "Work"), Path("demo"), tmp_path)
    path.write_text(json.dumps({**json.loads(data), "world_folder": "World"}))
    invitation = tmp_path / "invitation"
    invitation.write_text("house-" * 4 + "\n")
    settings = connected_settings(path)
    pid = os.getpid()

    def gateway(url: str, *, retry: bool = True, renewal: float = 0) -> Gateway:
        return connect(services.mail if "/agentmail/" in url else services.drive, retry=retry, renewal=renewal)

    @asynccontextmanager
    async def running() -> AsyncGenerator[httpx.AsyncClient]:
        app = bootstrap.service_app(settings)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client,
        ):
            client.cookies.set("ytc_invitation", settings.invitation)
            yield client

    monkeypatch.setattr(bootstrap, "Gateway", gateway)
    monkeypatch.setattr(seed_command, "connected_settings", lambda: connected_settings(path))
    async with running() as client:
        assert len((await client.get("/api/world")).json()["letters"]) == 10
        assert await seed_command.run(write=False, loaded=pid) == 0
        assert await seed_command.run(write=False, loaded=pid + 1) == 1
        invitation.write_text("snow-" * 5 + "\n")
        assert await seed_command.run(write=False, loaded=pid) == 1
        invitation.write_text(settings.invitation + "\n")
        assert await seed_command.run(write=False, loaded=pid) == 0
        with monkeypatch.context() as env:
            env.setenv("YTC_CHOICES_PER_DAY", "101")
            assert await seed_command.run(write=False, loaded=pid) == 1
        for mailbox in services.boxes.values():
            mailbox.letters[:] = [m for m in mailbox.letters if m["message_id"] != "receipt-10"]
        with patch("keeper.adapters.seed.asyncio.sleep"):
            assert await seed.write() == (0, 1)
        assert await seed.check() == []
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/api/world")).status_code == 200  # The old page is still cached.
        assert await seed_command.run(write=False, loaded=pid) == 1
    async with running() as client:
        assert await seed_command.run(write=False, loaded=pid) == 0
        assert len((await client.get("/api/world")).json()["letters"]) == 10


@pytest.mark.parametrize("field", ["text", "time", "attachment", "filename", "content_type"])
async def test_check_names_the_changed_seed_letter(services: SeedServices, field: str) -> None:
    await services.seed().write()
    owner = services.boxes[OWNER]
    letter = next(m for m in owner.letters if m["attachments"])
    subject = letter["subject"]
    if field == "text":
        letter["text"] = "Changed text"
    elif field == "time":
        path = services.seed().story
        story = json.loads(path.read_bytes())
        row = next(row for row in story.values() if row["message_id"] == letter["message_id"])
        row["received_at"] = "2026-12-27T00:00:00Z"
        path.write_text(json.dumps(story))
    elif field in {"filename", "content_type"}:
        letter["attachments"][0][field] = "changed"
    else:
        owner.content = bytes(b ^ 1 for b in owner.content)
    issues = await services.seed().check()
    assert len(issues) == 1
    assert subject in issues[0]
    assert "@" not in issues[0]


async def test_check_counts_extra_files(services: SeedServices) -> None:
    await services.seed().write()
    cal = next(n for n in services.drive.nodes.values() if n["name"] == "calendar.ics")
    services.drive.add(cal["parent"], "file", "foreign@inbox.example")
    assert await services.seed().check() == ["Unexpected files (1)."]


async def test_unresolved_delivery_keeps_intent_and_never_resends(services: SeedServices) -> None:
    services.interrupt_at = 5
    seed = services.seed()
    with pytest.raises(DeliveryUnknown):
        await seed.write()
    pending = seed.story.with_suffix(".pending")
    label = pending.read_text()
    row = next(m for box in services.boxes.values() for m in box.letters if label in m["labels"])
    row["labels"].remove(label)
    with patch("keeper.adapters.seed.asyncio.sleep"), pytest.raises(ValueError, match="unresolved") as err:
        await services.seed().write()
    assert str(err.value) == (
        f"The delivery of seed letter 5 is still unresolved. Look into the inbox, then delete "
        f"{pending} to send it again, or run this again later."
    )
    assert len(services.sent) == 5
    assert pending.read_text() == label


async def test_check_counts_each_delivery_including_spam(services: SeedServices) -> None:
    seed = services.seed()
    await seed.write()
    label = f"ytc-seed-{seed.demo.version}-5"
    box, letter = next((b, m) for b in services.boxes.values() for m in b.letters if label in m["labels"])
    box.letters.insert(0, {**letter, "message_id": "other", "labels": ["spam", "sent", label]})
    original = seed.story.read_bytes()
    assert await services.seed().write() == (0, 0)
    assert seed.story.read_bytes() == original
    (issue,) = await services.seed().check()
    assert label in issue
    assert "other" in issue
    assert "Keep receipt-5" in issue
    assert "@" not in issue
    box.letters.pop(0)
    assert await services.seed().check() == []


async def test_duplicate_report_uses_one_listing_and_keeps_address_shaped_ids_private(services: SeedServices) -> None:
    seed = services.seed()
    await seed.write()
    label = f"ytc-seed-{seed.demo.version}-10"
    sender = services.boxes[FAMILY]
    copy = "<other@family.example>"
    sender.letters.append({**sender.letters[-1], "message_id": copy})
    with patch.object(agentmail.MailboxReader, "find_sent", return_value=None):
        (issue,) = await seed.check()
    assert label in issue
    assert "sha256-" in issue
    assert "Keep receipt-10" in issue
    assert "@" not in issue


async def test_check_detects_split_threads(services: SeedServices) -> None:
    await services.seed().write()
    next(m for m in services.boxes[OWNER].letters if m["subject"].startswith("Re:"))["thread_id"] = "different"
    assert any("thread" in issue for issue in await services.seed().check())


async def test_seed_attachment_size_is_compared_even_with_a_matching_digest(services: SeedServices) -> None:
    from dataclasses import replace

    seed = services.seed()
    await seed.write()
    letters = seed.demo.mail.seed
    i, letter = next((i, m) for i, m in enumerate(letters) if m.attachments)
    (part,) = letter.attachments
    letters[i] = replace(letter, attachments=(replace(part, size=part.size + 1),))
    assert await seed.check() == [f'Seed letter {i + 1} "{letter.subject}" differs.']

import json
from base64 import b64decode
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from keeper.adapters import agentmail, box
from keeper.adapters.demo import Demo
from keeper.adapters.ics import CalendarCodec
from keeper.adapters.seed import Seed
from keeper.adapters.settings import Settings
from keeper.application.errors import DeliveryUnknown

from scripts import seed as seed_command
from tests.adapters.box_service import BoxService
from tests.adapters.mail_service import FAMILY, OWNER, MailService
from tests.adapters.support import Connect, route
from tests.application.fakes import digest


@dataclass
class SeedServices:
    seed: Callable[[], Seed]
    boxes: dict[str, MailService]
    drive: BoxService
    sent: list[str]
    replies: list[str]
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
                return httpx.Response(200, json=next(m for m in service.letters if m["message_id"] == action[0]))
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

    services = SeedServices(seed, boxes, drive, sent, replies)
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
        story[letter["message_id"]] = "2026-12-27T00:00:00Z"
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
    box.letters.append({**letter, "message_id": "late", "labels": ["spam", "sent", label]})
    assert await services.seed().check() == ["Seed letter 5 was delivered 2 times."]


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

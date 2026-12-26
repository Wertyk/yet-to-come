import asyncio
import json
import logging
from datetime import timedelta
from urllib.parse import quote

import httpx
import pytest
from keeper.adapters.agentmail import MailboxReader, MailboxWriter
from keeper.application.errors import ComparisonUnavailable, ToolRefused
from keeper.domain.effects import OutgoingFile, ReplyEmail, SendEmail

from tests.adapters.mail_service import FAMILY, INCOMING, MESSAGES, OWNER, REPLY, MailService
from tests.adapters.support import Connect, body, response, route
from tests.application.fakes import NOW, digest


async def test_letters_outside_the_story_are_ignored(connect: Connect) -> None:
    service = MailService()
    service.page_size = 1
    service.letters.append({**service.letters[1], "message_id": "<later>", "timestamp": NOW.isoformat()})
    story = {INCOMING: NOW, REPLY: NOW - timedelta(hours=2)}
    reader = MailboxReader(connect(service), OWNER, story)
    messages = await reader.messages()
    assert [m.id for m in messages] == [REPLY, INCOMING]
    assert [m.received_at for m in messages] == [story[REPLY], NOW]
    assert messages[1].sender == FAMILY
    assert messages[0].sender == OWNER
    assert messages[1].text == "Hi!\n\nCan you come at 19:00?\n\nMia"
    (attachment,) = messages[1].attachments
    assert (attachment.filename, attachment.content_type, attachment.size, attachment.sha1) == (
        "menu.pdf",
        "application/pdf",
        25,
        digest(service.content),
    )
    requests = list(service.requests)
    assert len(requests) == 6  # Two pages, two letters, one metadata lookup, one signed download.
    assert requests[0].url.params["ascending"] == "true"
    assert await reader.attachment(INCOMING, attachment.id) == service.content
    assert await reader.messages() == messages
    assert [route(r) for r in service.requests[len(requests) :]] == [MESSAGES, MESSAGES]


async def test_missing_letter_of_the_story_is_an_error(connect: Connect) -> None:
    service = MailService()
    service.page_size = 1
    reader = MailboxReader(connect(service), OWNER, {INCOMING: NOW, "<missing>": NOW})
    with pytest.raises(ComparisonUnavailable, match="story"):
        await reader.messages()
    assert service.requests[-1].url.params.get("page_token")


async def test_html_only_letter_has_text(connect: Connect) -> None:
    service = MailService()
    letter = service.letters[0]
    letter.update(text="", extracted_text=None, html="<p>Dinner &amp; soup<br>at seven.</p><script>hidden</script>")
    reader = MailboxReader(connect(service), OWNER, {INCOMING: NOW})
    (message,) = await reader.messages()
    assert message.text.split() == ["Dinner", "&", "soup", "at", "seven."]


async def test_bad_sender_is_skipped_without_logging_the_address(
    connect: Connect, caplog: pytest.LogCaptureFixture
) -> None:
    service = MailService()
    service.letters[0]["from"] = "Broken <marker@@inbox.example>"
    with caplog.at_level(logging.WARNING):
        messages = await MailboxReader(connect(service), OWNER).messages()
    assert [m.id for m in messages] == [REPLY]
    assert "sender" in caplog.text
    assert "marker" not in caplog.text


async def test_all_pages_are_read(connect: Connect) -> None:
    service = MailService()
    service.page_size = 1
    service.letters.append(
        {**service.letters[1], "message_id": "<duplicate>", "attachments": service.letters[0]["attachments"]}
    )
    service.letters[0]["labels"].append("ytc-probe-2")
    reader = MailboxReader(connect(service), OWNER)
    messages = await reader.messages()
    assert messages[0].id == INCOMING
    assert {m.id for m in messages[1:]} == {REPLY, "<duplicate>"}
    assert messages[1].text == "Yes, see you at 19:00."
    assert await reader.find_sent("unused") is None
    found = await reader.find_sent("ytc-probe-2")
    assert found
    assert found.id == REPLY
    assert found.text == body("agentmail/get_sent_reply")["text"]
    assert found.label == "ytc-probe-2"
    since = NOW - timedelta(days=3)
    recent = await reader.sent_since(since)
    assert {m.id for m in recent} == {REPLY, "<duplicate>"}
    assert next(m.files for m in recent if m.id == "<duplicate>") == (("menu.pdf", 25),)
    assert any(r.url.params.get("after") == since.isoformat() for r in service.requests)
    assert not await reader.sent_since(NOW)


async def test_only_the_fifty_newest_letters_load_with_five_requests_in_flight(connect: Connect) -> None:
    service = MailService()
    template = service.letters[1]
    service.letters = [
        {**template, "message_id": f"<{i}>", "timestamp": (NOW + timedelta(minutes=i)).isoformat()} for i in range(70)
    ]
    service.page_size = 7
    active = peak = 0

    async def delayed(request: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0)
        active -= 1
        return service(request)

    messages = await MailboxReader(connect(delayed), OWNER).messages()
    assert [m.id for m in messages] == [f"<{i}>" for i in range(20, 70)]
    assert peak == 5


@pytest.mark.parametrize("redirect", [False, True])
@pytest.mark.parametrize("bad", ["https://agentmail.to.foreign.example/f", "http://cdn.agentmail.to/f", "/relative"])
async def test_download_from_a_foreign_host_is_refused(connect: Connect, bad: str, *, redirect: bool) -> None:
    service = MailService()
    if redirect:
        service.redirect = "https://foreign.example/f" if bad == "/relative" else bad
    else:
        service.download_url = bad
    reader = MailboxReader(connect(service), OWNER)
    with pytest.raises(ComparisonUnavailable, match=r"host|HTTPS"):
        await reader.attachment(INCOMING, service.letters[0]["attachments"][0]["attachment_id"])
    assert all(
        r.url.host in {"gateway.example", "cdn.agentmail.to"} and r.url.scheme == "https"
        for r in service.requests
        if r.url.host != "gateway.example"
    )


@pytest.mark.parametrize("advertised", [True, False])
async def test_oversized_attachments_keep_a_stable_identity(connect: Connect, *, advertised: bool) -> None:
    service = MailService()
    service.content = bytes(256 * 1024 + 1)
    item = service.letters[0]["attachments"][0]
    if advertised:
        item["size"] = len(service.content)
    item2 = {**item, "attachment_id": "second"}
    service.letters[0]["attachments"].append(item2)
    reader = MailboxReader(connect(service), OWNER, {INCOMING: NOW})
    (msg,) = await reader.messages()
    assert all(a.sha1 for a in msg.attachments)
    assert msg.attachments[0].sha1 != msg.attachments[1].sha1
    assert await reader.messages() == (msg,)
    with pytest.raises((ComparisonUnavailable, ToolRefused), match="256"):
        await reader.attachment(INCOMING, item["attachment_id"])


async def test_attachment_cache_keeps_at_most_twenty_mib(connect: Connect) -> None:
    service = MailService()
    service.content = bytes(256 * 1024)
    letter = service.letters[0]
    letter["attachments"] = [
        {**letter["attachments"][0], "attachment_id": f"a{i}", "size": len(service.content)} for i in range(81)
    ]
    reader = MailboxReader(connect(service), OWNER, {INCOMING: NOW})
    await reader.messages()
    service.requests.clear()
    await reader.messages()
    assert [route(r) for r in service.requests] == [MESSAGES]
    await reader.attachment(INCOMING, "a80")
    assert len(service.requests) == 1
    await reader.attachment(INCOMING, "a0")
    assert len(service.requests) == 3


@pytest.mark.parametrize("reply", [False, True])
async def test_sends_plain_text_with_explicit_recipients_and_encoded_ids(connect: Connect, *, reply: bool) -> None:
    def post(request: httpx.Request) -> httpx.Response:
        suffix = f"/{quote(INCOMING, safe='')}/reply" if reply else "/send"
        assert request.url.raw_path.endswith(f"/inboxes/{quote(OWNER, safe='')}/messages{suffix}".encode())
        expected = {
            "to": [FAMILY, OWNER],
            "text": "Hi",
            "labels": ["ytc-x"],
            "attachments": [{"filename": "note", "content_type": "text/plain", "content": "/w=="}],
        }
        if not reply:
            expected["subject"] = "Menu"
        assert json.loads(request.content) == expected
        return response("agentmail/reply_with_label" if reply else "agentmail/send_with_label")

    writer = MailboxWriter(connect(post), OWNER)
    files = (OutgoingFile("note", "text/plain", b"\xff"),)
    if reply:
        assert await writer.reply(ReplyEmail("x", INCOMING, (FAMILY, OWNER), "Re: Menu", "Hi", files), "ytc-x") == REPLY
    else:
        assert await writer.send(SendEmail("x", (FAMILY, OWNER), "Menu", "Hi", files), "ytc-x") == INCOMING


async def test_html_only_recorded_letter_loses_its_branded_footer(connect: Connect) -> None:
    service = MailService()
    del service.letters[0]["text"], service.letters[0]["extracted_text"]
    reader = MailboxReader(connect(service), OWNER, {INCOMING: NOW})
    (message,) = await reader.messages()
    assert message.text.split() == ["Hi!", "Can", "you", "come", "at", "19:00?", "Mia"]


async def test_recorded_sent_search_and_page_token(connect: Connect) -> None:
    rows = [body("agentmail/list_page")["messages"][0], body("agentmail/find_by_label")["messages"][0]]

    def get(request: httpx.Request) -> httpx.Response:
        path = route(request)
        params = request.url.params
        if path.endswith("/messages"):
            if params.get("labels") == "sent":
                if "page_token" not in params:
                    return response("agentmail/list_page")
                assert params["page_token"] == body("agentmail/list_page")["next_page_token"]
                return response("agentmail/find_by_label")
            if params.get("labels") == "ytc-probe-1":
                return response("agentmail/find_by_label")
            return response("agentmail/find_by_label_none" if "labels" in params else "agentmail/list_empty")
        row = next(r for r in rows if path.endswith(r["message_id"]))
        # The probe saved only the listing of these two sent letters. Their previews contain the whole text.
        return httpx.Response(200, json={**row, "text": row["preview"]})

    reader = MailboxReader(connect(get), FAMILY)
    assert not await reader.messages()
    assert await reader.find_sent("absent") is None
    recent = await reader.sent_since(NOW - timedelta(days=3))
    assert [m.id for m in recent] == [r["message_id"] for r in rows]
    assert await reader.find_sent("ytc-probe-1") == recent[1]
    assert recent[1].files == (("menu.pdf", 25),)
    assert recent[1].text == rows[1]["preview"]

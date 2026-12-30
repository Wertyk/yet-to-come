import asyncio
import json
import logging
import traceback
from collections.abc import AsyncIterator
from datetime import timedelta

import httpx
import pytest
from keeper.application.errors import ComparisonUnavailable, DeliveryRejected, DeliveryUnknown, ReadFailure

from tests.adapters.support import Connect, body, response, route
from tests.application.fakes import ManualClock
from tests.timing import HANG_TIMEOUT


def message_id(content: bytes) -> str:
    value: object = json.loads(content)["message_id"]
    if not isinstance(value, str):
        raise ValueError("Invalid id.")
    return value


async def test_timeout_after_the_request_is_unknown(connect: Connect) -> None:
    calls = []

    def lost(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise httpx.ReadTimeout("Lost the answer")

    with pytest.raises(DeliveryUnknown, match="send a letter"):
        await connect(lost).write_json("send a letter", "/send", message_id, json={"text": "Hi"})
    assert len(calls) == 1
    assert calls[0].extensions["timeout"]["connect"] == 10
    assert calls[0].extensions["timeout"]["read"] == 60


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
async def test_refused_connection_is_rejected(connect: Connect, failure: type[httpx.TransportError]) -> None:
    calls = []

    def refused(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise failure("No connection")

    with pytest.raises(DeliveryRejected, match="send a letter"):
        await connect(refused).write_json("send a letter", "/send", message_id)
    assert len(calls) == 3


@pytest.mark.parametrize("status", [500, 503])
async def test_server_error_on_send_is_unknown_and_not_retried(connect: Connect, status: int) -> None:
    calls = []

    def broken(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(status, json={"message": "Service is down"})

    with pytest.raises(DeliveryUnknown, match=rf"send a letter.*{status}.*Service is down"):
        await connect(broken).write_json("send a letter", "/send", message_id)
    assert len(calls) == 1


@pytest.mark.parametrize("recovers", [True, False])
async def test_too_many_requests_is_retried(connect: Connect, clock: ManualClock, *, recovers: bool) -> None:
    calls = []

    def limited(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if recovers and len(calls) == 3:
            return response("agentmail/send_with_label")
        return httpx.Response(429, headers={"Retry-After": "45" if len(calls) == 1 else "3"})

    send = connect(limited).write_json("send a letter", "/send", message_id)
    if recovers:
        assert await send == body("agentmail/send_with_label")["message_id"]
    else:
        with pytest.raises(DeliveryRejected, match="429"):
            await send
    assert len(calls) == 3
    assert clock.sleeps == [10, 3]


@pytest.mark.parametrize("write", [True, False])
async def test_renewal_ends_with_one_last_attempt_at_the_deadline(
    connect: Connect, clock: ManualClock, caplog: pytest.LogCaptureFixture, *, write: bool
) -> None:
    calls = []

    def denied(request: httpx.Request) -> httpx.Response:
        calls.append(clock.now())
        assert len(calls) <= 10
        return httpx.Response(401, json={"message": "Private provider detail"})

    gateway = connect(denied, renewal=90)
    request = gateway.write_json("upload", "/files", bytes) if write else gateway.read_json("list", "/files", bytes)
    with pytest.raises(DeliveryRejected if write else ReadFailure, match="401"):
        await request
    assert clock.sleeps == [2, 4, 8, 15, 15, 15, 15, 15, 1]
    assert len(calls) == 10
    assert calls[-1] - calls[0] == timedelta(seconds=90)
    assert caplog.text.count("HTTP status=401") == 1
    assert "Private provider detail" not in caplog.text


async def test_rate_limits_and_request_time_count_against_the_same_renewal_deadline(
    connect: Connect, clock: ManualClock
) -> None:
    statuses = iter([401, 429, 401, 429, 401, 200])

    def limited(request: httpx.Request) -> httpx.Response:
        clock.moment += timedelta(seconds=1)
        return httpx.Response(next(statuses), headers={"Retry-After": "3"}, content=b"ok")

    gateway = connect(limited, renewal=18)
    assert await gateway.read_json("list", "/files", bytes) == b"ok"
    assert clock.sleeps == [2, 3, 4, 3, 2]


async def test_renewal_does_not_restore_spent_retries(connect: Connect, clock: ManualClock) -> None:
    statuses = iter([503, 401, 429, 401, 503, 200])

    def busy(request: httpx.Request) -> httpx.Response:
        return httpx.Response(next(statuses), headers={"Retry-After": "1"})

    with pytest.raises(ReadFailure, match="503"):
        await connect(busy, renewal=90).read_json("list", "/files", bytes)
    assert clock.sleeps == [2, 1, 4]


async def test_no_wait_for_agentmail_or_when_retries_are_disabled(connect: Connect, clock: ManualClock) -> None:
    calls = []

    def denied(request: httpx.Request) -> httpx.Response:
        calls.append(route(request))
        return httpx.Response(401)

    with pytest.raises(DeliveryRejected, match="401"):
        await connect(denied).write_json("send a letter", "/send", message_id)
    with pytest.raises(ReadFailure, match="401"):
        await connect(denied, retry=False, renewal=90).read_json("list", "/files", bytes)
    assert calls == ["/send", "/files"]
    assert clock.sleeps == []


async def test_only_the_connector_can_renew_a_download(connect: Connect, clock: ManualClock) -> None:
    seen = []

    def download(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if len(seen) == 2:
            return httpx.Response(302, headers={"Location": "https://files.box.example/item"})
        return httpx.Response(401)

    gateway = connect(download, renewal=90)
    with pytest.raises(ReadFailure, match="401"):
        await gateway.download("read a file", "/content", 100)
    with pytest.raises(ReadFailure, match="401"):
        await gateway.download("read a file", "https://files.box.example/other", 100)
    assert seen == ["gateway.example", "gateway.example", "files.box.example", "files.box.example"]
    assert clock.sleeps == [2]


async def test_concurrent_requests_probe_once_per_pause_and_keep_their_own_answers(
    connect: Connect, clock: ManualClock
) -> None:
    calls = []

    def service(request: httpx.Request) -> httpx.Response:
        calls.append(route(request))
        if sum(clock.sleeps) < 14:
            return httpx.Response(401)
        return httpx.Response(200, content=route(request).encode())

    gateway = connect(service, renewal=90)
    results = await asyncio.gather(*(gateway.read_json("read", f"/{i}", bytes) for i in range(6)))
    assert results == [f"/{i}".encode() for i in range(6)]
    assert clock.sleeps == [2, 4, 8]
    assert len(calls) <= 6 + 2 + 6  # Initial requests, two unsuccessful probes, six successes.


async def test_cancelling_the_first_request_releases_other_waiters(
    connect: Connect, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    available = False

    async def pause(seconds: float) -> None:
        await asyncio.Future[None]()

    def service(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200 if available else 401, content=route(request).encode())

    monkeypatch.setattr(clock, "sleep", pause)
    gateway = connect(service, renewal=90)
    async with asyncio.timeout(HANG_TIMEOUT):
        first = asyncio.create_task(gateway.read_json("read", "/first", bytes), eager_start=True)
        next_read = asyncio.create_task(gateway.read_json("read", "/next", bytes), eager_start=True)
        available = True
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert await next_read == b"/next"


async def test_waiters_resume_as_soon_as_the_connector_redirects_a_slow_download(
    connect: Connect, clock: ManualClock
) -> None:
    release = asyncio.Event()
    attempts: set[str] = set()

    async def download(request: httpx.Request) -> httpx.Response:
        if request.url.host == "files.box.example":
            await release.wait()
            return httpx.Response(200, content=b"file")
        path = route(request)
        if path not in attempts:
            attempts.add(path)
            return httpx.Response(401)
        if path == "/content":
            return httpx.Response(302, headers={"Location": "https://files.box.example/item"})
        return httpx.Response(200, content=b"folder")

    gateway = connect(download, renewal=90)
    async with asyncio.timeout(HANG_TIMEOUT):
        slow = asyncio.create_task(gateway.download("read", "/content", 100), eager_start=True)
        try:
            assert await gateway.read_json("list", "/folder", bytes) == b"folder"
        finally:
            release.set()
        assert await slow == b"file"
    assert clock.sleeps == [2]


@pytest.mark.parametrize("payload", [b"incomplete", b"{}", b"x" * (5 * 1024**2 + 1)], ids=["json", "shape", "limit"])
async def test_unreadable_success_is_unknown(connect: Connect, payload: bytes) -> None:
    calls = []

    def bad_answer(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, content=payload)

    with pytest.raises(DeliveryUnknown, match=r"send a letter.*200"):
        await connect(bad_answer).write_json("send a letter", "/send", message_id)
    assert len(calls) == 1


async def test_reads_retry_server_failure_and_broken_body(connect: Connect) -> None:
    calls = []

    def flaky(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503)
        if len(calls) == 2:
            return httpx.Response(200, content=b"{")
        return response("agentmail/send_with_label")

    assert (
        await connect(flaky).read_json("read a letter", "/letter", message_id)
        == body("agentmail/send_with_label")["message_id"]
    )
    assert len(calls) == 3


async def test_safe_service_error_and_no_undirected_redirect(connect: Connect) -> None:
    seen = []

    def service(request: httpx.Request) -> httpx.Response:
        seen.append(route(request))
        if seen[-1] == "/send":
            return response("agentmail/send_bad_recipient")
        if seen[-1] == "/missing":
            return response("agentmail/get_missing")
        return httpx.Response(307, headers={"Location": "https://foreign.example"})

    gateway = connect(service)
    with pytest.raises(DeliveryRejected, match=r"send a letter.*400.*Request validation failed") as info:
        await gateway.write_json("send a letter", "/send", message_id)
    assert "errors" not in str(info.value)
    with pytest.raises(ComparisonUnavailable, match=r"read a letter.*404.*Message not found"):
        await gateway.read_json("read a letter", "/missing", message_id)
    with pytest.raises(DeliveryUnknown, match="307"):
        await gateway.write_json("send a letter", "/moved", message_id)
    assert seen == ["/send", "/missing", "/moved"]


class Chunks(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.count = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(10):
            self.count += 1
            yield bytes(65536)


async def test_limits_are_applied_while_streaming(connect: Connect) -> None:
    streams = []

    def download(request: httpx.Request) -> httpx.Response:
        streams.append(Chunks())
        return httpx.Response(200, stream=streams[-1])

    with pytest.raises(ComparisonUnavailable, match="256"):
        await connect(download).download("read a file", "/content", 256 * 1024)
    assert all(stream.count < 10 for stream in streams)


async def test_signed_urls_never_reach_the_log_or_an_error(connect: Connect, caplog: pytest.LogCaptureFixture) -> None:
    signed = body("agentmail/get_attachment")["download_url"]
    caplog.set_level(logging.DEBUG, logger="keeper")
    caplog.set_level(logging.INFO, logger="httpx")

    def denied(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == signed
        return httpx.Response(403, json={"message": f"Expired {signed}", "body": "private text"})

    with pytest.raises(ComparisonUnavailable, match=r"read an attachment.*403") as error:
        await connect(denied).download("read an attachment", signed, 256, host="agentmail.to")
    rendered = caplog.text + "".join(traceback.format_exception(error.value))
    assert all(value not in rendered for value in (signed, "Signature=", "cdn.agentmail.to", "private text"))


async def test_an_error_is_at_most_300_characters(connect: Connect) -> None:
    def invalid(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"message": "Too long " * 100})

    with pytest.raises(DeliveryRejected, match=r"422.*Too long") as info:
        await connect(invalid).write_json("send a letter", "/send", message_id)
    assert len(str(info.value)) <= 300


async def test_box_download_can_follow_a_relative_gateway_redirect(connect: Connect) -> None:
    paths = []

    def download(request: httpx.Request) -> httpx.Response:
        paths.append(route(request))
        if paths[-1] == "/content":
            return httpx.Response(302, headers={"Location": "file?signature=removed"})
        return httpx.Response(200, content=b"ok")

    assert await connect(download).download("read a file", "/content", 100) == b"ok"
    assert paths == ["/content", "/file"]


async def test_status_survives_a_broken_error_body(connect: Connect) -> None:
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"{"
            raise httpx.ReadError("Body interrupted")

    def invalid(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, stream=Broken())

    with pytest.raises(DeliveryRejected, match=r"send a letter.*400"):
        await connect(invalid).write_json("send a letter", "/send", message_id)


@pytest.mark.parametrize(
    "error",
    [
        "Expired https://cdn.agentmail.to/f?q=hidden",
        "Expired Authorization: Bearer hidden",
        "Expired signature=hidden",
        'Expired {"text":"hidden"}',
    ],
)
async def test_only_safe_service_words_reach_the_error(connect: Connect, error: str) -> None:
    def rejected(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": error}, headers={"X-Private": "hidden"})

    with pytest.raises(DeliveryRejected, match=r"send a letter.*403.*Expired") as info:
        await connect(rejected).write_json("send a letter", "/send?q=hidden", message_id)
    assert "hidden" not in str(info.value)

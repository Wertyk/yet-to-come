import asyncio
import json
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from pathlib import Path

import httpx
import pytest
from ghost.bootstrap import create_app
from keeper.adapters.ghosts import GhostFleet
from keeper.application.live_futures import LiveFutures
from ytc_contract.messages import ChatMessage, Ghost, ToolInvocation, ToolSpec

from tests.application.fakes import GHOSTS, Desk
from tests.timing import HANG_TIMEOUT


class LoseResponse(httpx.AsyncBaseTransport):
    def __init__(self, app: httpx.ASGITransport, *, interrupt: bool) -> None:
        self.app = app
        self.lost = {"next", "reply"} if interrupt else set()
        self.requests: Counter[tuple[str, bytes]] = Counter()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        packet = await self.app.handle_async_request(request)
        self.requests[str(request.url), request.content] += 1
        verb = request.url.path.rsplit("/", 1)[-1]
        # Lose the first model question and the acknowledgement of the model answer that asks to send a reply.
        if verb in self.lost and (
            request.url.params.get("after") == "0" or (verb == "reply" and json.loads(request.content)["seq"] == 3)
        ):
            self.lost.remove(verb)
            await packet.aclose()
            raise httpx.ReadError("The response was lost.", request=request)
        return packet


class Model:
    def __init__(self) -> None:
        self.calls: Counter[str] = Counter()

    async def chat(self, messages: list[ChatMessage], tools: list[ToolSpec]) -> tuple[str, list[ToolInvocation]]:
        self.calls[messages[0].content] += 1
        if messages[-1].role == "user":
            return "", [ToolInvocation(id="list", name="list_messages", arguments={})]
        if messages[-1].tool_name == "finish":
            assert "compare your summary" in messages[-1].content
            return "", [ToolInvocation(id="final", name="finish", arguments={"summary": "I answered the invitation."})]
        assert "Dinner?" in messages[-1].content
        return "", [
            ToolInvocation(id="answer", name="reply", arguments={"message_id": "m1", "text": "See you there."}),
            ToolInvocation(id="done", name="finish", arguments={"summary": "I answered the invitation."}),
        ]


async def test_three_ghost_apps_rehearse_through_lost_connections(
    desk: Desk,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GHOST_SHELL_WRAPPER", '["false"]')
    stopped: list[Ghost] = []

    async def stop(ghost: Ghost) -> None:
        stopped.append(ghost)

    urls = {ghost: f"http://{ghost}.example" for ghost in GHOSTS}
    transports = {}
    async with AsyncExitStack() as stack, asyncio.timeout(HANG_TIMEOUT):
        for ghost in GHOSTS:
            app = create_app(tmp_path / ghost)
            await stack.enter_async_context(app.router.lifespan_context(app))
            transports[urls[ghost]] = LoseResponse(httpx.ASGITransport(app=app), interrupt=ghost == "present")
        client = await stack.enter_async_context(httpx.AsyncClient(mounts=transports, trust_env=False))
        fleet = GhostFleet(client, urls, stop)
        model = Model()
        live = LiveFutures(fleet, model, desk.answer, desk.repo, desk.sink, desk.allowed, desk.deadline)
        run = await desk.start("Answer the invitation.")
        before = run.world.fingerprint()
        futures = await live(run, desk.personas)
        assert [f.ghost for f in futures] == list(GHOSTS)
        assert all(f.status == "finished" and f.summary == "I answered the invitation." for f in futures)
        assert all(len(f.effects) == 1 for f in futures)
        assert all([line.kind for line in f.lines] == ["read", "effect"] for f in futures)
        assert sorted(model.calls.values()) == [3, 3, 3]
        assert sorted(stopped) == sorted(GHOSTS)
        interrupted = transports[urls["present"]]
        assert not interrupted.lost
        assert sorted(count for count in interrupted.requests.values() if count > 1) == [2, 2]
        assert desk.repo.runs[run.id].status == "ready"
        assert not desk.mail.sent
        assert not desk.folders
        assert not desk.faults.calls
        assert (await desk.load()).fingerprint() == before


@pytest.mark.parametrize("recovers", [True, False])
async def test_reset_waits_for_health_after_one_stop(*, recovers: bool) -> None:
    trace: list[str] = []

    async def stop(ghost: Ghost) -> None:
        trace.append("stop " + ghost)

    async def health(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/health"
        trace.append("health")
        if len(trace) == 2:
            raise httpx.ConnectError("Waking up.")
        if not recovers:
            await asyncio.Event().wait()
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(health)) as client:
        fleet = GhostFleet(
            client,
            {"past": "http://past.example"},
            stop,
            health_timeout=HANG_TIMEOUT if recovers else 1,
            health_interval=0,
        )
        if recovers:
            await fleet.reset("past")
        else:
            with pytest.raises(TimeoutError):
                await fleet.reset("past")
    assert trace == ["stop past", "health", "health"]


async def test_fleet_checks_the_size_of_an_untrusted_packet_before_decoding() -> None:
    async def oversized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Length": str(1 << 30)}, json={"kind": "finished", "seq": 1, "summary": "Done."}
        )

    async def stop(ghost: Ghost) -> None:
        pytest.fail("A poll should never stop the ghost.")

    async with httpx.AsyncClient(transport=httpx.MockTransport(oversized)) as client:
        fleet = GhostFleet(client, {"past": "http://past.example"}, stop)
        with pytest.raises(ValueError, match="size"):
            await fleet.next("past", "life1", 0)


async def test_fleet_rejects_an_oversize_stream_without_a_length() -> None:
    async def content() -> AsyncIterator[bytes]:
        yield b" " * (2 * 1024 * 1024)
        yield b" "
        pytest.fail("The fleet read beyond its limit.")

    async def packet(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=content())

    async def stop(ghost: Ghost) -> None:
        pytest.fail("Polling does not stop a ghost.")

    async with httpx.AsyncClient(transport=httpx.MockTransport(packet)) as client:
        fleet = GhostFleet(client, {"past": "http://past.example"}, stop)
        with pytest.raises(ValueError, match="size limit"):
            await fleet.next("past", "one", 0)


async def test_encoded_ghost_packet_is_refused_before_reading() -> None:
    async def unread() -> AsyncIterator[bytes]:
        pytest.fail("Encoded body was read.")
        yield b""

    async def packet(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, headers={"content-encoding": "gzip"}, content=unread())

    async def stop(ghost: Ghost) -> None:
        pytest.fail("Polling does not stop a ghost.")

    async with httpx.AsyncClient(transport=httpx.MockTransport(packet)) as client:
        fleet = GhostFleet(client, {"past": "http://past.example"}, stop)
        with pytest.raises(ValueError, match="encoding"):
            await fleet.next("past", "one", 0)

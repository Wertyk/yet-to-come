import asyncio
import json
from typing import Any

import httpx
import pytest
from keeper.adapters.web import app as web
from keeper.adapters.web.app import create_app
from keeper.adapters.web.events import Events
from keeper.adapters.web.views import Views
from keeper.application.driver import Driver
from keeper.application.ports import Event, Line
from keeper.domain.prophecy import Outcome
from starlette.types import Message

from tests.application.fakes import FAMILY, OWNER, Desk


async def test_slow_stream_coalesces_and_disconnect_releases_its_place(monkeypatch: pytest.MonkeyPatch) -> None:
    desk = Desk()
    events = Events()
    desk.live.events = events
    driver = Driver(desk.start, desk.live, desk.commit, desk.repo, desk.repo, "Noa", (), learn=False)
    app = create_app(events, Views({"owner": OWNER, "family": FAMILY, "work": "desk@test.example"}))
    app.state.driver = driver
    desk.fleet.blocked.add("past")
    async with driver:
        run_id = await driver.start("Dinner")
        await desk.fleet.all_waiting.wait()
        path = f"/api/runs/{run_id}/events"
        scope: dict[str, Any] = {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": [],
            "query_string": b"",
            "http_version": "1.1",
            "asgi": {"spec_version": "2.3"},
        }
        held = [events.subscribe(run_id) for _ in range(19)]
        disconnect, release, snapshot, latest, ping = (asyncio.Event() for _ in range(5))
        monkeypatch.setattr(web, "HEARTBEAT", 0.05)
        bodies = []

        async def receive() -> Message:
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(msg: Message) -> None:
            if msg["type"] == "http.response.start":
                headers = dict(msg["headers"])
                assert headers[b"content-type"].startswith(b"text/event-stream")
                assert headers[b"cache-control"] == b"no-store"
                assert b"content-security-policy" in headers
                return
            body = msg["body"].decode()
            assert FAMILY not in body
            bodies.append(body)
            if "event: snapshot" in body:
                snapshot.set()
                await release.wait()
            if "Letter 99 from Family" in body:
                latest.set()
            if ": still here" in body:
                ping.set()

        async with asyncio.timeout(3), asyncio.TaskGroup() as group:
            group.create_task(app(scope, receive, send))
            await snapshot.wait()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
                assert (await client.get(path)).status_code == 429
            for i in range(100):
                await events.publish(run_id, Event("ghost.step", "past", Line("read", f"Letter {i} from {FAMILY}")))
            release.set()
            await latest.wait()
            # The first update after a slow write includes the whole newest log in one ghost event.
            frames = (frame for body in bodies[1:] for frame in body.split("\n\n"))
            payload = next(frame.partition("data: ")[2] for frame in frames if "Letter 99" in frame)
            assert len(json.loads(payload)["lines"]) == 100
            await ping.wait()
            disconnect.set()
        assert len(events.readers[run_id]) == 19
        for signal in held:
            assert signal
            events.unsubscribe(run_id, signal)
        assert run_id not in events.readers
        desk.fleet.release.set()
        assert (await driver.wait(run_id)).status == "ready"
        assert run_id not in events.progress


async def test_open_stream_sees_another_visitors_choice_through_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    desk = Desk()
    events = Events()
    desk.commit.events = events
    driver = Driver(desk.start, desk.live, desk.commit, desk.repo, desk.repo, "Noa", (), learn=False)
    views = Views({"owner": OWNER, "family": FAMILY, "work": "desk@test.example"})
    app = create_app(events, views)
    app.state.driver = driver
    run = await desk.dream()
    snapshot, claimed, verifying, verified = (asyncio.Event() for _ in range(4))
    prepare = desk.commit.prepare
    save = desk.repo.save_comparison

    async def hold_preflight(run_id: str) -> None:
        await claimed.wait()
        await prepare(run_id)

    async def hold_outcome(run_id: str, outcomes: tuple[Outcome, ...] | None) -> bool:
        await verifying.wait()
        return await save(run_id, outcomes)

    monkeypatch.setattr(desk.commit, "prepare", hold_preflight)
    monkeypatch.setattr(desk.repo, "save_comparison", hold_outcome)
    path = f"/api/runs/{run.id}/events"
    scope: dict[str, Any] = {
        "type": "http",
        "method": "GET",
        "path": path,
        "headers": [],
        "query_string": b"",
        "http_version": "1.1",
        "asgi": {"spec_version": "2.3"},
    }

    async def receive() -> Message:
        await verified.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        for frame in message.get("body", b"").decode().split("\n\n"):
            if "event: snapshot" in frame:
                snapshot.set()
            if "event: run" in frame:
                phase = json.loads(frame.partition("data: ")[2])["commit"]["phase"]
                if phase in states:
                    states[phase].set()

    states = {"claimed": claimed, "verifying": verifying, "verified": verified}
    async with driver, asyncio.timeout(2), asyncio.TaskGroup() as group:
        group.create_task(app(scope, receive, send))
        await snapshot.wait()
        await driver.choose(run.id, "past")
        await verified.wait()

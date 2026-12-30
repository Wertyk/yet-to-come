import asyncio
import json
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from keeper.adapters.web import app as web
from keeper.adapters.web.app import create_app
from keeper.adapters.web.events import Events
from keeper.adapters.web.views import Views
from keeper.application.driver import Driver
from keeper.application.ports import Chapter, Commit, Event, Line
from keeper.domain.prophecy import Outcome
from starlette.types import Message

from scripts.dev import scripted_app
from tests.application.fakes import FAMILY, OWNER, Desk
from tests.timing import HANG_TIMEOUT


@pytest.mark.parametrize("scene", ["", "failed"])
async def test_idle_stream_sends_one_final_snapshot_and_stops_reading_sqlite(
    scene: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = scripted_app(scene, pace=0)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client,
    ):
        driver = app.state.driver
        assert isinstance(driver, Driver)
        run = await driver.wait(await driver.start("Dinner"))
        url = f"/api/runs/{run.id}"
        snapshot = (await client.get(url)).json()
        assert snapshot["status"] == ("failed" if scene else "ready")
        reads = AsyncMock(wraps=driver.runs.get_run)
        monkeypatch.setattr(driver.runs, "get_run", reads)
        monkeypatch.setattr(web, "HEARTBEAT", 0.01)
        async with asyncio.timeout(HANG_TIMEOUT):
            response = await client.get(url + "/events")
        assert response.text.count("event: ") == 1
        assert "event: snapshot" in response.text
        assert ": still here" not in response.text
        final = json.loads(response.text.partition("data: ")[2])
        assert final == snapshot
        assert final["running"] is False
        assert final["choices_left"] == snapshot["choices_left"]
        assert isinstance(driver.live.events, Events)
        assert not driver.live.events.readers
        reads.assert_awaited_once_with(run.id)


def test_reader_ceiling_applies_across_runs_and_frees_a_place() -> None:
    events = Events()
    for index in range(60):
        assert events.subscribe(str(index))
    assert events.subscribe("extra") is None
    assert "extra" not in events.readers
    events.unsubscribe("0", next(iter(events.readers["0"])))
    assert events.subscribe("extra")
    assert events.subscribe("one more") is None


async def test_last_frame_of_each_live_stage_includes_the_current_choice_allowance() -> None:
    app = scripted_app("", pace=0.005)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client,
        asyncio.timeout(HANG_TIMEOUT),
    ):
        start = await client.post("/api/runs", json={"errand": "Dinner", "letter": "Please reply."})
        url = "/api/runs/" + start.json()["run_id"]

        async def watch() -> dict[str, Any]:
            response = await client.get(url + "/events")
            stages = [
                json.loads(frame.partition("data: ")[2])
                for frame in response.text.split("\n\n")
                if "event: snapshot" in frame or "event: run" in frame
            ]
            assert all(stage["running"] for stage in stages[:-1])
            assert stages[-1]["running"] is False
            assert stages[-1]["choices_left"] == (await client.get(url)).json()["choices_left"]
            return stages[-1]

        ready = await watch()
        assert ready["can_believe"]
        assert (await client.post(url + "/believe", json={})).status_code == 202
        rehearsal = await watch()
        assert rehearsal["believer"]["status"] == "finished"
        assert rehearsal["choices_left"] == ready["choices_left"]
        assert (await client.post(url + "/choose", json={"ghost": "past"})).status_code == 202
        final = await watch()
        assert final["commit"]["phase"] == "verified"
        assert final["choices_left"] == ready["choices_left"] - 1


async def test_only_dreams_rehearsals_and_active_choices_keep_a_stream_running() -> None:
    desk = Desk()
    views = Views({"owner": OWNER, "family": FAMILY, "work": "desk@test.example"})
    run = await desk.dream()
    assert views.run(replace(run, status="dreaming"), {})["running"]
    for phase in ("claimed", "writing", "verifying", "verified", "unreadable"):
        state = replace(run, commit=Commit("past", (), phase=phase), chapter=Chapter("2026-12-28", 1, "pending"))
        assert views.run(state, {})["running"] is (phase in {"claimed", "writing", "verifying"})
        assert views.run(replace(state, believer_status="working"), {})["running"]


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

        async with asyncio.timeout(HANG_TIMEOUT), asyncio.TaskGroup() as group:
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


async def test_stream_opened_during_a_claim_ends_after_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    desk = Desk()
    events = Events()
    desk.commit.events = events
    driver = Driver(desk.start, desk.live, desk.commit, desk.repo, desk.repo, "Noa", (), learn=False)
    views = Views({"owner": OWNER, "family": FAMILY, "work": "desk@test.example"})
    app = create_app(events, views)
    app.state.driver = driver
    run = await desk.dream()
    preparing, claimed, verifying, verified = (asyncio.Event() for _ in range(4))
    prepare = desk.commit.prepare
    save = desk.repo.save_comparison

    async def hold_preflight(run_id: str) -> None:
        preparing.set()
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
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        for frame in message.get("body", b"").decode().split("\n\n"):
            if "event: snapshot" in frame or "event: run" in frame:
                data = json.loads(frame.partition("data: ")[2])
                phase = data["commit"]["phase"]
                assert data["running"] is (phase != "verified")
                if phase in states:
                    states[phase].set()

    states = {"claimed": claimed, "verifying": verifying, "verified": verified}
    async with driver, asyncio.timeout(HANG_TIMEOUT), asyncio.TaskGroup() as group:
        group.create_task(driver.choose(run.id, "past"))
        await preparing.wait()
        group.create_task(app(scope, receive, send))
        await verified.wait()
    assert not events.readers

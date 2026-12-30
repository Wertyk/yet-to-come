import asyncio
import logging
import secrets
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from struct import unpack

import httpx
import pytest
from keeper import bootstrap
from keeper.adapters.settings import Settings
from keeper.adapters.sqlite import RunRepository
from keeper.application.driver import Driver
from keeper.bootstrap import Clock, service_app

from scripts.dev import ScriptedGhosts, ScriptedModel
from tests.timing import HANG_TIMEOUT

HEADER = "X-Visitor"
FIRST = {HEADER: "192.0.2.17"}
SECOND = {HEADER: "192.0.2.18"}


@asynccontextmanager
async def house(settings: Settings) -> AsyncGenerator[tuple[httpx.AsyncClient, Driver]]:
    app = service_app(settings, fleet=ScriptedGhosts(0), model=ScriptedModel())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client,
    ):
        yield client, app.state.driver


async def test_one_visitor_cannot_use_up_the_day() -> None:
    settings = Settings(database=":memory:", client_address_header=HEADER)
    async with house(settings) as (client, driver):
        for index in range(8):
            response = await client.post("/api/runs", headers=FIRST, json={"errand": "Dinner"})
            assert response.status_code == 201
            run = await driver.wait(response.json()["run_id"])
            choose = f"/api/runs/{run.id}/choose"
            result = await client.post(choose, headers=FIRST, json={"ghost": "past"})
            if index < 4:
                assert result.status_code == 202
                await driver.wait(run.id)
                assert (await client.post(choose, headers=FIRST, json={"ghost": "past"})).status_code == 202
            else:
                assert result.status_code == 429
                assert "4" in result.json()["detail"]
        assert (await client.post(choose, headers=SECOND, json={"ghost": "past"})).status_code == 202
        await driver.wait(run.id)
        response = await client.post("/api/runs", headers=FIRST, json={"errand": "Read."})
        assert response.status_code == 429
        assert response.json()["detail"] == "You have sent the ghosts out 8 times today."
        assert (await client.get("/api/world")).json()["starts_left"] == 32
        assert (await client.post("/api/runs", headers=SECOND, json={"errand": "Read."})).status_code == 201


async def test_believer_counts_and_visitor_day_rolls_at_midnight(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
    monkeypatch.setattr(Clock, "now", lambda self: now)
    settings = Settings(database=":memory:", client_address_header=HEADER, starts_per_day=3, starts_per_visitor=2)
    async with house(settings) as (client, driver):

        async def send(address: str) -> httpx.Response:
            return await client.post("/api/runs", headers={HEADER: address}, json={"errand": "Dinner", "letter": "Hi"})

        run = await driver.wait((await send("2001:db8:0:1::1")).json()["run_id"])
        assert (
            await client.post(f"/api/runs/{run.id}/believe", headers={HEADER: "2001:db8:0:1::2"}, json={})
        ).status_code == 202
        await driver.wait(run.id)
        assert (await send("2001:db8:0:1::33")).status_code == 429
        another = await driver.wait((await send("2001:db8:0:2::1")).json()["run_id"])
        response = await client.post(f"/api/runs/{another.id}/believe", headers=SECOND, json={})
        assert response.status_code == 429
        assert response.json()["detail"] == "Today's 3 errands are done. The ghosts start again at midnight UTC."
        assert (await client.get("/api/world")).json()["starts_left"] == 0
        now += timedelta(minutes=1)
        assert (await client.get("/api/world")).json()["starts_left"] == 3
        assert (await send("2001:db8:0:1::1")).status_code == 201


async def test_missing_and_invalid_share_one_allowance() -> None:
    async with house(Settings(database=":memory:", client_address_header=HEADER, starts_per_visitor=1)) as (
        client,
        driver,
    ):
        await driver.wait((await client.post("/api/runs", json={"errand": "Read."})).json()["run_id"])
        for value in ("not an address", "123", "192.0.2.1, 192.0.2.2", "::1%eth0"):
            assert (
                await client.post("/api/runs", headers={HEADER: value}, json={"errand": "Read."})
            ).status_code == 429
        repeated = [(HEADER, FIRST[HEADER]), (HEADER, SECOND[HEADER])]
        assert (await client.post("/api/runs", headers=repeated, json={"errand": "Read."})).status_code == 429
        assert (await client.post("/api/runs", headers=FIRST, json={"errand": "Read."})).status_code == 201


async def test_mapped_ipv4_clients_share_only_their_native_allowance() -> None:
    settings = Settings(database=":memory:", client_address_header=HEADER, starts_per_visitor=1)
    async with house(settings) as (client, driver):
        for address in ("::ffff:192.0.2.17", "::ffff:198.51.100.29"):
            result = await client.post("/api/runs", headers={HEADER: address}, json={"errand": "Read."})
            assert result.status_code == 201
            await driver.wait(result.json()["run_id"])
        for address in ("192.0.2.17", "198.51.100.29", "::ffff:c000:211"):
            assert (
                await client.post("/api/runs", headers={HEADER: address}, json={"errand": "Read."})
            ).status_code == 429


async def test_reservation_waiting_for_sqlite_uses_the_new_days_visitor_key(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
    monkeypatch.setattr(Clock, "now", lambda self: now)
    settings = Settings(database=":memory:", client_address_header=HEADER, starts_per_visitor=1)
    async with house(settings) as (client, driver), asyncio.timeout(HANG_TIMEOUT):
        repo = driver.runs
        assert isinstance(repo, RunRepository)

        async def send() -> httpx.Response:
            return await client.post("/api/runs", headers=FIRST, json={"errand": "Read."})

        entered = asyncio.Event()
        create = repo.create_run

        async def reserve(run_id: str, errand: str, letter: str | None, visitor: bytes | None) -> None:
            entered.set()
            await create(run_id, errand, letter, visitor)

        monkeypatch.setattr(repo, "create_run", reserve)
        async with repo._lock:
            queued = asyncio.create_task(send())
            await entered.wait()
            now += timedelta(seconds=1)
        first = await queued
        assert first.status_code == 201
        await driver.wait(first.json()["run_id"])
        assert await repo.starts_left() == settings.starts_per_day - 1
        assert (await send()).status_code == 429


@pytest.mark.parametrize("operation", ["believe", "choose"])
async def test_midnight_rehearsals_and_choices_are_charged_once_on_the_reservation_day(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    from keeper.adapters.web.visitors import Visitors
    from starlette.requests import Request

    now = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
    monkeypatch.setattr(Clock, "now", lambda self: now)
    settings = Settings(database=":memory:", client_address_header=HEADER, starts_per_visitor=1, choices_per_visitor=1)
    async with house(settings) as (client, driver):
        runs = [await driver.wait(await driver.start("Dinner", "Please reply.")) for _ in range(2)]
        identify = Visitors.__call__

        def cross_midnight(self: Visitors, request: Request) -> bytes | None:
            nonlocal now
            visitor = identify(self, request)
            now += timedelta(seconds=1)
            return visitor

        monkeypatch.setattr(Visitors, "__call__", cross_midnight)
        body = {"ghost": "past"} if operation == "choose" else {}
        for run, status in zip(runs, (202, 429), strict=True):
            res = await client.post(f"/api/runs/{run.id}/{operation}", headers=FIRST, json=body)
            assert res.status_code == status
            await driver.wait(run.id)


async def test_spoofed_header_without_the_setting_changes_nothing() -> None:
    async with house(Settings(database=":memory:", starts_per_day=2, starts_per_visitor=1)) as (client, driver):
        for _ in range(2):
            await driver.wait(
                (await client.post("/api/runs", headers=FIRST, json={"errand": "Read."})).json()["run_id"]
            )
        assert (await client.post("/api/runs", headers=SECOND, json={"errand": "Read."})).status_code == 429


async def test_visitor_address_is_stored_nowhere(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    settings = Settings(database=str(tmp_path / "house.db"), client_address_header=HEADER)
    caplog.set_level(logging.DEBUG)
    async with house(settings) as (client, driver):
        await driver.wait((await client.post("/api/runs", headers=FIRST, json={"errand": "Read."})).json()["run_id"])
        for path in await asyncio.to_thread(lambda: list(tmp_path.iterdir())):
            assert FIRST[HEADER].encode() not in path.read_bytes()
    assert FIRST[HEADER] not in caplog.text


async def test_run_id_cannot_be_guessed(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    original = secrets.token_hex
    sizes: dict[str, int] = {}

    def record(size: int) -> str:
        value = original(size)
        sizes[value] = size
        return value

    monkeypatch.setattr(secrets, "token_hex", record)
    async with house(Settings(database=":memory:")) as (client, driver):
        other = await driver.wait(await driver.start("Dinner", "Visitor's private note."))
        assert sizes[other.id] >= 16
        caplog.clear()
        own = await driver.wait(await driver.start("Read."))
        assert own.id != other.id
        for path in (
            "/",
            "/health",
            "/r/missing",
            "/r/" + own.id,
            "/api/world",
            "/api/runs",
            "/api/runs/" + own.id,
            "/api/runs/missing",
            "/api/runs/missing/events",
            "/api/runs/missing/book",
            "/api/replay",
        ):
            response = await client.get(path)
            assert other.id not in response.text + str(response.headers)
        for action in ("choose", "believe", "look-again"):
            response = await client.post("/api/runs/missing/" + action, json={})
            assert other.id not in response.text + str(response.headers)
        assert other.id not in caplog.text


async def test_public_page_cards_and_head() -> None:
    async with house(Settings(database=":memory:", public_url="https://house.example/")) as (client, driver):
        run = await driver.wait(await driver.start("Hi"))
        for path in ("/", "/r/" + run.id, "/r/unknown", "/static/card.png", "/static/app.js", "/static/index.html"):
            response = await client.get(path)
            head = await client.head(path)
            assert head.status_code == response.status_code
            assert head.content == b""
            assert head.headers["content-length"] == str(len(response.content))
            if path.endswith(".png"):
                assert unpack(">II", response.content[16:24]) == (1200, 630)
            elif response.headers["content-type"].startswith("text/html"):
                assert 'property="og:url" content="https://house.example/"' in response.text
                assert 'property="og:image" content="https://house.example/static/card.png"' in response.text
                assert 'name="twitter:card" content="summary_large_image"' in response.text
                assert run.id not in response.text
    async with house(Settings(database=":memory:")) as (client, _):
        markup = (await client.get("/")).text
        assert not any(tag in markup for tag in ("og:url", "og:image", "twitter:card"))


async def test_failed_run_link_never_enters_operator_logs(caplog: pytest.LogCaptureFixture) -> None:
    from keeper.application.errors import ReadFailure, warn_attempt

    caplog.set_level(logging.DEBUG)
    async with house(Settings(database=":memory:")) as (_, driver):
        other = await driver.wait(await driver.start("Dinner"))
        await driver.choose(other.id, "future")
        await driver.wait(other.id)
        await driver.wait_book(other.id)
        warn_attempt(other.id, "read", ReadFailure(other.id, 503, operation="list letters"))
        assert "list letters" in caplog.text
        assert other.id not in caplog.text


async def test_an_earlier_calendar_uid_does_not_name_another_run() -> None:
    async with house(Settings(database=":memory:")) as (client, driver):
        other = await driver.wait(await driver.start("Dinner"))
        uid = other.id + "-future-1"
        own = await driver.wait(await driver.start("Dinner about " + uid))
        await driver.choose(own.id, "past")
        await driver.wait(own.id)
        await driver.wait_book(own.id)
        for suffix in ("", "/book"):
            response = await client.get(f"/api/runs/{own.id}" + suffix)
            assert response.status_code == 200
            assert other.id not in response.text


def test_address_hash_changes_with_the_salt_and_utc_day() -> None:
    from keeper.adapters.web.visitors import Visitors
    from starlette.requests import Request

    from tests.application.fakes import ManualClock

    clock = ManualClock()
    visitors = Visitors(HEADER, clock)
    request = Request({"type": "http", "headers": [(HEADER.lower().encode(), b"192.0.2.17")]})
    initial = visitors(request)
    assert initial
    assert visitors(request) == initial
    assert Visitors(HEADER, clock)(request) != initial
    clock.moment += timedelta(days=1)
    assert visitors(request) != initial


def test_no_image_tag_if_card_is_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from keeper.adapters.web import app as web

    (tmp_path / "index.html").write_text("<html><head></head><body></body></html>")
    monkeypatch.setattr(web, "STATIC", tmp_path)
    source = web.page_source("https://house.example")
    assert "og:url" in source
    assert "og:image" not in source
    assert "card.png" not in source


async def test_global_choice_limit_gives_the_configured_count() -> None:
    settings = Settings(database=":memory:", client_address_header=HEADER, choices_per_day=1)
    async with house(settings) as (client, driver):
        for headers in (FIRST, SECOND):
            run = await driver.wait(await driver.start("Dinner"))
            response = await client.post(f"/api/runs/{run.id}/choose", headers=headers, json={"ghost": "present"})
            if headers == FIRST:
                assert response.status_code == 202
                await driver.wait(run.id)
            else:
                assert response.status_code == 429
                assert response.json()["detail"] == (
                    "Today's 1 choice is made. The ghosts still dream, "
                    "but nothing will be carried out before midnight UTC."
                )


async def test_world_and_idle_run_show_remaining_choices_outside_the_inbox_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
    monkeypatch.setattr(Clock, "now", lambda self: now)
    async with house(Settings(database=":memory:", choices_per_day=1, starts_per_day=3)) as (client, driver):
        first = (await client.get("/api/world")).json()
        assert first["choices_left"] == first["choices_per_day"] == 1
        run = await driver.wait(await driver.start("Dinner"))
        url = f"/api/runs/{run.id}"
        assert (await client.post(url + "/choose", json={"ghost": "present"})).status_code == 202
        await driver.wait(run.id)
        await driver.wait_book(run.id)
        world = (await client.get("/api/world")).json()
        assert world["choices_left"] == 0
        assert world["starts_left"] == 2
        assert (await client.get(url)).json()["choices_left"] == 0
        started = await client.post("/api/runs", json={"errand": "Read."})
        assert started.status_code == 201
        ready = await driver.wait(started.json()["run_id"])
        url = f"/api/runs/{ready.id}"
        state = (await client.get(url)).json()
        assert state["status"] == "ready"
        assert state["choices_left"] == 0
        assert state["choices_per_day"] == 1
        assert (await client.post(url + "/choose", json={"ghost": "past"})).status_code == 429
        now += timedelta(seconds=1)
        assert (
            (await client.get(url)).json()["choices_left"]
            == (await client.get("/api/world")).json()["choices_left"]
            == 1
        )


async def test_even_an_old_household_has_todays_allowances(monkeypatch: pytest.MonkeyPatch) -> None:
    age = 0
    monkeypatch.setattr(bootstrap, "create_app", partial(bootstrap.create_app, monotonic=lambda: age))
    async with house(Settings(database=":memory:", choices_per_day=3, starts_per_day=4)) as (client, driver):
        first = (await client.get("/api/world")).json()
        run = await driver.wait(await driver.start("Dinner"))
        await driver.choose(run.id, "past")
        await driver.wait(run.id)
        age += 30 * 86400

        async def offline() -> None:
            raise ConnectionError("Private provider detail")

        monkeypatch.setattr(driver.start_run.load.files, "files", offline)
        for _ in range(2):
            response = await client.get("/api/world")
            assert response.status_code == 200
            assert response.json() == {**first, "starts_left": 3, "choices_left": 2}
        assert (await client.post("/api/runs", json={"errand": "Read."})).status_code == 503

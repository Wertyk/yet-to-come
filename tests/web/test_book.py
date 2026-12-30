import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import httpx
import pytest
from keeper.adapters import demo
from keeper.adapters.settings import Settings
from keeper.application.driver import Driver
from keeper.bootstrap import Clock, keeper
from keeper.domain.world import StoredFile

from scripts.dev import ScriptedGhosts, ScriptedModel, scripted_app
from tests.timing import HANG_TIMEOUT


@pytest.mark.parametrize(("scene", "phases"), [("", ("verified",)), ("unreadable", ("unreadable", "verified"))])
async def test_the_page_says_why_there_is_no_chapter(scene: str, phases: tuple[str, ...]) -> None:
    app = scripted_app(scene, pace=0)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client,
    ):
        driver = cast(Driver, app.state.driver)
        run = await driver.wait(await driver.start("Dinner", "Please do not share my bank details."))
        url = f"/api/runs/{run.id}"
        assert (await client.get(url)).json()["book"] is None
        await driver.choose(run.id, "future")
        for phase in phases:
            await driver.wait(run.id)
            await driver.wait_book(run.id)
            assert (await driver.state(run.id)).chapter is None
            state = (await client.get(url)).json()
            assert state["commit"]["phase"] == phase
            assert state["book"] == "private"
            assert (await client.get(url + "/book")).status_code == 404
            if phase == "unreadable":
                await driver.look_again(run.id)


@pytest.mark.parametrize("status", ["pending", "failed", "written"])
async def test_a_queued_chapter_with_a_letter_is_dropped_after_a_restart(tmp_path: Path, status: str) -> None:
    settings = Settings(database=str(tmp_path / "house.sqlite"))
    async with keeper(settings, fleet=ScriptedGhosts(0), model=ScriptedModel()) as driver:
        run = await driver.wait(await driver.start("Dinner", "A note from Edmund Quill."))
        await driver.commit(run.id, "past")
    with closing(sqlite3.connect(settings.database, autocommit=True)) as db:
        db.execute("INSERT INTO chapters VALUES(?, '2026-12-30', 1, ?)", (run.id, status))

    async with keeper(settings) as restarted:
        await restarted.wait_book(run.id)
        restored = await restarted.state(run.id)
        assert restored.letter == run.letter
        assert restored.claimed().phase == "verified"
        assert restored.chapter is None
    with closing(sqlite3.connect(settings.database)) as db:
        assert db.execute("SELECT run_id FROM chapters").fetchall() == []
        assert db.execute("SELECT path FROM demo_items WHERE run_id LIKE 'Book of Futures/%'").fetchall() == []


async def test_book_is_read_back_from_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    app = scripted_app("", pace=0)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client,
    ):
        driver = cast(Driver, app.state.driver)
        run = await driver.wait(await driver.start("Sort out dinner on the 30th."))
        url = f"/api/runs/{run.id}/book"
        assert (await client.get(url)).status_code == 404
        await driver.choose(run.id, "future")
        await driver.wait(run.id)
        await driver.wait_book(run.id)
        reads = []
        read = demo.FileReader.read

        async def changed(self: demo.FileReader, path: str) -> bytes:
            reads.append(path)
            return await read(self, path) + b"Changed in Box <script>"

        monkeypatch.setattr(demo.FileReader, "read", changed)
        fresh = await client.get(url)
        result = fresh.json()
        assert set(reads) == set(result)
        assert all(text.endswith("Changed in Box <script>") for text in result.values())
        assert fresh.headers["content-type"] == "application/json"
        assert list(result) == ["past.md", "present.md", "yet-to-come.md", "prophecy.md"]
        assert "7 of 7" in result["prophecy.md"]
        assert "Bring the honey cake." in result["yet-to-come.md"]
        assert "Sam has the new Tuesday time" in result["yet-to-come.md"]
        assert "Year-end call with Sam" in result["prophecy.md"]
        for unwanted in (run.id, "demo-call", "@home", "@work"):
            assert unwanted not in repr(result)
        assert (await client.get(url)).json() == result
        assert len(reads) == 4


async def test_restart_writes_the_chapter_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    when = datetime(2027, 1, 2, 23, 59, tzinfo=UTC)
    monkeypatch.setattr(Clock, "now", lambda self: when)
    settings = Settings(database=str(tmp_path / "house.sqlite"))
    entered = asyncio.Event()
    writes = []
    put = demo.FileWriter.put

    async def hold(self: demo.FileWriter, path: str, content: bytes) -> StoredFile:
        if not entered.is_set():
            entered.set()
            await asyncio.Event().wait()
        if self.db:  # Restoring the in-memory service on startup is a read.
            writes.append((self.run_id, path))
        return await put(self, path, content)

    monkeypatch.setattr(demo.FileWriter, "put", hold)
    async with (
        asyncio.timeout(HANG_TIMEOUT),
        keeper(settings, fleet=ScriptedGhosts(0), model=ScriptedModel()) as driver,
    ):
        run = await driver.wait(await driver.start("Dinner"))
        await driver.choose(run.id, "past")
        await entered.wait()
    when = when.replace(day=3)
    for _ in range(2):
        async with keeper(settings) as restarted:
            await restarted.wait_book(run.id)
            chapter = (await restarted.state(run.id)).chapter
            assert chapter
            assert chapter.status == "written"
    assert len(writes) == 4
    assert {root for root, name in writes} == {"Book of Futures/2027-01-02 " + run.id[:6]}


async def test_two_runs_cannot_share_a_chapter_folder_or_pay_for_an_id_collision() -> None:
    candidates = iter(("abcdef" + "0" * 26, "abcdef" + "1" * 26, "feedbe" + "2" * 26))
    async with keeper(
        Settings(database=":memory:", starts_per_day=2), fleet=ScriptedGhosts(0), model=ScriptedModel()
    ) as driver:
        driver.start_run.new_id = lambda: next(candidates)
        for text in ("Dinner", "Send the December hours"):
            run = await driver.wait(await driver.start(text))
            await driver.choose(run.id, "past")
            await driver.wait(run.id)
            await driver.wait_book(run.id)
        first = await driver.state("abcdef" + "0" * 26)
        assert driver.book
        assert first.chapter
        assert (await driver.book.read(first))["past.md"].startswith("# Past\n\nChosen.\n\n## The errand\n\nDinner\n")
        assert await driver.runs.starts_left() == 0


async def test_scripted_chapter_as_read_in_the_dialog() -> None:
    app = scripted_app("", pace=0)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client,
    ):
        driver = cast(Driver, app.state.driver)
        run = await driver.wait(await driver.start("Sort out dinner on the 30th."))
        await driver.choose(run.id, "future")
        await driver.wait(run.id)
        await driver.wait_book(run.id)
        files = (await client.get(f"/api/runs/{run.id}/book")).json()
        root = Path("tests/fixtures/book")
        assert files == {
            name: (root / name).read_text() for name in ("past.md", "present.md", "yet-to-come.md", "prophecy.md")
        }

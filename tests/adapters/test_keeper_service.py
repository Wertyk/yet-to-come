import json
import re
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from keeper import bootstrap
from keeper.adapters.seed import save_private
from keeper.adapters.settings import Settings, configuration, connected_settings, connectors
from keeper.bootstrap import service_app
from pydantic import ValidationError

from scripts import configure_keeper
from tests.timing import HANG_TIMEOUT


async def test_health_after_startup_recovery(tmp_path: Path) -> None:
    from keeper.adapters.sqlite import RunRepository
    from keeper.bootstrap import Clock

    settings = Settings(database=str(tmp_path / "demo.sqlite"))
    async with RunRepository(settings.database, Clock()) as repo:
        await repo.create_run("interrupted", "Read.")
    app = service_app(settings)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            assert (await client.get("/health")).status_code == 200
        from keeper.adapters.sqlite import DatabaseOwned

        with pytest.raises(DatabaseOwned):
            async with RunRepository(settings.database, Clock()):
                pass
    async with RunRepository(settings.database, Clock()) as repo:
        run = await repo.get_run("interrupted")
        assert run
        assert run.status == "failed"


@pytest.fixture
def catalog() -> dict[str, list[dict[str, str]]]:
    return {"connections": [{"id": name + "-id", "provider": name} for name in ("agentmail", "box", "ollama")]}


def inboxes(*names: str) -> list[dict[str, str]]:
    return [{"display_name": name, "inbox_id": name.lower() + "@inbox.example"} for name in names]


def test_invitation_settings_never_print_the_invitation() -> None:
    defaults = Settings()
    assert defaults.invitation == defaults.film_url == ""
    assert not defaults.open_to_all
    valid = "Aa_9-" * 5
    assert valid not in repr(Settings(invitation=valid))
    for bad in (valid[:21], valid + "=", valid + "\n", valid + "/", valid + "é"):
        with pytest.raises(ValidationError, match="invitation") as error:
            Settings(invitation=bad)
        assert valid[:21] not in str(error.value)


def test_configure_keeper_writes_one_private_line_only_once(
    tmp_path: Path, catalog: dict[str, list[dict[str, str]]], capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "invitation"
    with (
        patch.object(bootstrap, "STATE", tmp_path),
        patch("subprocess.check_output", return_value=json.dumps(catalog).encode()),
        patch.object(bootstrap.Gateway, "read_json", return_value={"inboxes": inboxes("Family", "Owner", "Work")}),
    ):
        configure_keeper.main()
        line = path.read_text()
        assert re.fullmatch(r"[a-zA-Z0-9_-]{22}\n", line)
        assert path.stat().st_mode & 0o777 == 0o600
        original = path.stat()
        configure_keeper.main()
        assert path.read_text() == line
        assert path.stat().st_ino == original.st_ino
        assert path.stat().st_mtime_ns == original.st_mtime_ns
        settings = tmp_path / "settings.json"
        assert connected_settings(settings).invitation == line.strip()
        assert line.strip() not in settings.read_text()
        with (
            patch.object(Path, "read_bytes", side_effect=PermissionError),
            pytest.raises(SystemExit, match="invitation"),
        ):
            configure_keeper.main()
        assert path.read_text() == line
        path.unlink()
        configure_keeper.main()
        assert connected_settings(settings).invitation != line.strip()
        assert capsys.readouterr() == ("changed\ncurrent\nchanged\n", "")
        for bad in (b"", b"short", line.encode() * 2, b"\xff", (line.strip() + " ").encode()):
            path.write_bytes(bad)
            with pytest.raises(SystemExit, match="invitation") as failure:
                configure_keeper.main()
            assert line.strip() not in str(failure.value)
            assert path.read_bytes() == bad
            with pytest.raises(ValueError, match="invitation"):
                connected_settings(settings)
        path.unlink()
        path.mkdir()
        with pytest.raises(SystemExit, match="invitation"):
            configure_keeper.main()
        assert path.is_dir()
        assert capsys.readouterr() == ("", "")


def test_connected_keeper_requires_an_invitation_unless_explicitly_open(
    tmp_path: Path, catalog: dict[str, list[dict[str, str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "settings.json"
    path.write_bytes(configuration(catalog, inboxes("Family", "Owner", "Work"), Path("demo"), tmp_path))
    monkeypatch.setenv("YTC_INVITATION", "unused" * 4)
    with pytest.raises(ValueError, match="invitation"):
        connected_settings(path)
    monkeypatch.setenv("YTC_OPEN_TO_ALL", "true")
    settings = connected_settings(path)
    assert settings.open_to_all
    assert not settings.invitation


def test_address_book_is_read_only_on_keeper(tmp_path: Path, catalog: dict[str, list[dict[str, str]]]) -> None:
    path = tmp_path / "settings.json"
    data = configuration(catalog, inboxes("Family", "Owner", "Work"), Path("demo"), tmp_path)
    assert save_private(path, data)
    assert not save_private(path, data)
    assert path.stat().st_mode & 0o777 == 0o600
    (tmp_path / "invitation").write_text("door" * 6 + "\n")
    settings = connected_settings(path)
    assert settings.family_inbox == "family@inbox.example"
    assert settings.owner_inbox == "owner@inbox.example"
    assert settings.past_url == "http://ghost--ytc-ghost-past.sprite.internal"


def test_refuses_duplicate_connectors(catalog: dict[str, list[dict[str, str]]]) -> None:
    catalog["connections"].append({"provider": "box", "id": "second-box"})
    with pytest.raises(ValueError, match="one connected box"):
        connectors(catalog)


@pytest.mark.parametrize(
    "names", [("Family", "Work"), ("Family", "Work", "Owner", "Other"), ("Family", "Work", "Owner", "Owner")]
)
def test_refuses_wrong_number_of_inboxes(
    names: tuple[str, ...], catalog: dict[str, list[dict[str, str]]], tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="three inboxes"):
        configuration(catalog, inboxes(*names), Path("demo"), tmp_path)


@pytest.mark.parametrize("missing", ["Family", "Work"])
def test_requires_both_named_inboxes(missing: str, catalog: dict[str, list[dict[str, str]]], tmp_path: Path) -> None:
    boxes = inboxes("Family", "Owner", "Work")
    next(b for b in boxes if b["display_name"] == missing)["display_name"] = "Other"
    with pytest.raises(ValueError, match="Family, Work and the owner"):
        configuration(catalog, boxes, Path("demo"), tmp_path)


def test_restores_permissions_on_identical_settings(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    data = b'{"world": "demo"}'
    path.write_bytes(data)
    path.chmod(0o644)
    save_private(path, data)
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.read_bytes() == data


async def test_operator_fault_loses_only_the_first_successful_delivery() -> None:
    from keeper.adapters.demo import Demo
    from keeper.application.errors import DeliveryUnknown
    from keeper.domain.effects import ReplyEmail, SendEmail

    from scripts.run_once import DropFirstAnswer

    demo = Demo(Path("demo"), Settings().addresses)
    writer = DropFirstAnswer(demo.post)
    parent = demo.mail.seed[0]
    with pytest.raises(DeliveryUnknown):
        await writer.reply(ReplyEmail("r", parent.id, (parent.sender,), "Re: Plan", "Thanks"), "reply")
    assert await demo.mail.find_sent("reply")
    mid = await writer.send(SendEmail("s", (parent.sender,), "Plan", "Yes"), "send")
    assert mid == demo.mail.sent[-1][1].id
    assert len(demo.mail.sent) == 2


@pytest.mark.parametrize("interrupted", [False, True])
async def test_operator_look_again_finishes_untried_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *, interrupted: bool
) -> None:
    from keeper.adapters.sqlite import RunRepository
    from keeper.application.ports import Baseline
    from keeper.bootstrap import Clock

    from scripts import run_once
    from tests.application.fakes import Desk, tool

    desk = Desk()
    run = await desk.dream([tool(1, "create_folder", path="Menu")])
    settings = Settings(database=str(tmp_path / "demo.sqlite"))
    async with RunRepository(settings.database, Clock()) as repo:
        await repo.create_run(run.id, run.errand)
        await repo.save_future(run.id, run.future("past"))
        await repo.finish_run(run.id, "ready")
        await repo.claim_commit(run.id, "past")
        await repo.save_baseline(run.id, Baseline(None, frozenset()), None)
        await repo.mark_unreadable(run.id)
        if interrupted:
            await repo.reopen_comparison(run.id)
        await repo.create_run("other", "Read.")

    monkeypatch.setattr(run_once, "connected_settings", lambda: settings)
    await run_once.run(run_once.parse_args(["--look-again", run.id]))
    output = capsys.readouterr().out
    assert "Comparison for past (verified)" in output
    assert "Menu" in output
    async with RunRepository(settings.database, Clock()) as repo:
        assert await repo.dreaming_runs() == ("other",)
        stored = await repo.get_run(run.id)
        assert stored is not None
        commit = stored.claimed()
        assert commit.steps[0].attempts == 1
        assert commit.outcomes
        assert commit.outcomes[0].came_true


def test_operator_directs_errands_to_the_running_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from keeper.adapters.sqlite import RunRepository
    from keeper.bootstrap import Clock

    from scripts import run_once

    settings = Settings(database=str(tmp_path / "demo.sqlite"))
    monkeypatch.setattr(run_once, "connected_settings", lambda: settings)

    async def try_operator() -> None:
        async with RunRepository(settings.database, Clock()):
            with pytest.raises(SystemExit, match="The keeper service owns the database, so use POST /api/runs"):
                await asyncio.to_thread(run_once.main, ["Read the letter."])

    asyncio.run(try_operator())


async def test_health_and_run_page_while_comparison_is_still_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from keeper.adapters.sqlite import RunRepository
    from keeper.application.ports import Baseline
    from keeper.application.verify_prophecy import VerifyProphecy
    from keeper.bootstrap import Clock
    from keeper.domain.prophecy import Outcome

    from tests.application.fakes import Desk

    settings = Settings(database=str(tmp_path / "demo.sqlite"))
    run = await Desk().dream()
    async with RunRepository(settings.database, Clock()) as repo:
        await repo.create_run(run.id, run.errand)
        await repo.save_future(run.id, run.future("past"))
        await repo.finish_run(run.id, "ready")
        await repo.claim_commit(run.id, "past")
        await repo.save_baseline(run.id, Baseline(None, frozenset()))
        await repo.finish_writes(run.id)

    reading, resume = asyncio.Event(), asyncio.Event()
    verify = VerifyProphecy.__call__

    async def hold(self: VerifyProphecy, run_id: str) -> tuple[Outcome, ...]:
        reading.set()
        await resume.wait()
        return await verify(self, run_id)

    monkeypatch.setattr(VerifyProphecy, "__call__", hold)
    app = service_app(settings)
    async with asyncio.timeout(HANG_TIMEOUT), app.router.lifespan_context(app):
        await reading.wait()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            assert (await client.get("/health")).status_code == 200
            assert (await client.get("/r/" + run.id)).status_code == 200
            state = (await client.get("/api/runs/" + run.id)).json()
            assert state["commit"]["phase"] == "verifying"
        resume.set()
        assert (await app.state.driver.wait(run.id)).claimed().phase == "verified"


@pytest.mark.parametrize("shutdown", [False, True])
async def test_sqlite_reservation_survives_disconnect_or_shutdown(tmp_path: Path, *, shutdown: bool) -> None:
    import asyncio
    import threading

    from keeper.adapters.sqlite import RunRepository

    from tests.application.fakes import Desk
    from tests.application.test_driver import driver

    desk = Desk()
    path = tmp_path / "reservation.sqlite"
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    async with RunRepository(path, desk.clock) as repo:
        svc = driver(desk)
        svc.start_run.repository = svc.live.repository = svc.runs = svc.repository = repo
        db = await repo._connection()

        def trace(sql: str) -> None:
            if sql == "COMMIT":
                loop.call_soon_threadsafe(entered.set)
                release.wait()

        async with svc:
            await db.set_trace_callback(trace)
            start = asyncio.create_task(svc.start("Dinner"))
            try:
                await asyncio.wait_for(entered.wait(), HANG_TIMEOUT)
                start.cancel()
                if not shutdown:
                    release.set()
                    with pytest.raises(asyncio.CancelledError):
                        await start
                    assert (await svc.wait("run1")).status == "ready"
            finally:
                release.set()
        await asyncio.gather(start, return_exceptions=True)
    async with RunRepository(path, desk.clock) as repo:
        svc = driver(desk)
        svc.runs = svc.repository = repo
        async with svc:
            assert not await repo.dreaming_runs()


def test_settings_in_the_keeper_environment(
    tmp_path: Path, catalog: dict[str, list[dict[str, str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "local.json"
    target.write_bytes(configuration(catalog, inboxes("Family", "Owner", "Work"), Path("demo"), tmp_path))
    (tmp_path / "invitation").write_text("door" * 6 + "\n")
    for name, value in (
        ("STARTS_PER_DAY", "22"),
        ("CHOICES_PER_DAY", "7"),
        ("STARTS_PER_VISITOR", "6"),
        ("CHOICES_PER_VISITOR", "2"),
        ("CLIENT_ADDRESS_HEADER", "Client-IP"),
        ("PUBLIC_URL", "https://house.example"),
        ("FILM_URL", "https://film.example"),
    ):
        monkeypatch.setenv("YTC_" + name, value)
    settings = connected_settings(target)
    assert (settings.starts_per_day, settings.choices_per_day) == (22, 7)
    assert (settings.starts_per_visitor, settings.choices_per_visitor) == (6, 2)
    assert settings.client_address_header == "Client-IP"
    assert settings.public_url == "https://house.example"
    assert settings.film_url == "https://film.example"

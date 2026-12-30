import asyncio
import json
import logging
import re
from functools import partial
from pathlib import Path

import httpx
import pytest
from keeper.adapters.settings import Settings
from keeper.adapters.web.app import STATIC, create_app
from keeper.adapters.web.events import Events
from keeper.adapters.web.recording import Playback, Recording, RecordingError, load_recording
from keeper.adapters.web.views import Views
from keeper.bootstrap import keeper, service_app

from scripts import run_once
from scripts.dev import ScriptedGhosts, ScriptedModel, scripted_app
from tests.timing import HANG_TIMEOUT

FIXTURE = Path("tests/fixtures/replay.json")


def test_scripted_replay_adds_dinner_before_moving_the_call() -> None:
    frames = json.loads(FIXTURE.read_bytes())["events"]
    future = next(
        data
        for _, kind, data in frames
        if kind == "ghost" and data["ghost"] == "future" and data["status"] == "finished"
    )
    changes = [line["text"] for line in future["lines"] if line["kind"] == "effect"]
    assert changes[:3] == [
        "Added “Dinner” to the calendar.",
        "Removed “Year-end call with Sam” from the calendar.",
        "Added “Year-end call with Sam” to the calendar.",
    ]


async def test_recording_has_no_real_address(tmp_path: Path) -> None:
    fake = "unpublished@real.example"
    settings = Settings(database=":memory:", family_inbox=fake)
    events = Events()
    target = tmp_path / "replay.json"
    async with keeper(settings, events=events, fleet=ScriptedGhosts(0.005), model=ScriptedModel()) as driver:
        recording = Recording("scripted")
        run_id = await driver.start("Dinner")
        await run_once.record_local(driver, run_id, "future", events, Views(settings.addresses), recording)
        recording.save(target, settings)
        data = json.loads(target.read_bytes())
        assert data["model"] == "scripted"
        assert data["events"][0][1] == "snapshot"
        assert data["events"][-1][2]["commit"]["phase"] == "verified"
        assert set(item[1] for item in data["events"]) == {"snapshot", "ghost", "run"}
        assert run_id not in target.read_text()
        assert "@home.example" not in target.read_text()
        assert fake not in target.read_text()
        assert "Family" in target.read_text()
        for event in recording.events:
            if event[1] == "ghost":
                event[2]["summary"] = "send to " + fake.upper()
                break
        with pytest.raises(RecordingError, match="address") as failure:
            recording.save(target, settings)
        assert fake not in str(failure.value).casefold()
        assert json.loads(target.read_bytes()) == data


def test_recording_with_a_visitor_letter_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "private.json"
    with pytest.raises(SystemExit):
        run_once.parse_args(["Dinner", "--choose", "past", "--record", str(target), "--letter", "Hi"])
    with pytest.raises(SystemExit):
        run_once.parse_args(["Dinner", "--record", str(target)])
    recording = Recording("scripted")
    with pytest.raises(RecordingError, match="visitor"):
        recording.add("snapshot", {"run_id": "test", "letter": {"text": "Private"}})
    with pytest.raises(RecordingError, match="comparison"):
        Recording("scripted").save(target, Settings())
    assert not target.exists()


def test_unknown_version_is_refused_at_startup(tmp_path: Path) -> None:
    (tmp_path / "replay.json").write_text('{"version":42}')
    with pytest.raises(RecordingError, match="version 42"):
        service_app(Settings(demo_root=tmp_path))


@pytest.mark.parametrize("version", [True, 1.0])
def test_recording_version_must_be_an_integer(tmp_path: Path, version: object) -> None:
    data = json.loads(FIXTURE.read_bytes())
    data["version"] = version
    target = tmp_path / "replay.json"
    target.write_text(json.dumps(data))
    with pytest.raises(RecordingError, match="Unsupported recording version unknown"):
        load_recording(target, Settings())


@pytest.mark.parametrize(
    ("private", "reason"),
    [
        ("Unpublished@Real.Example", "inbox address"),
        ("%55npublished%40Real%2eExample", "inbox address"),
        ("a1b2c3d4" * 4, "run link"),
        ("A1B2C3D4" * 4, "run link"),
    ],
)
def test_loading_refuses_private_text_even_inside_a_frame(tmp_path: Path, private: str, reason: str) -> None:
    data = json.loads(FIXTURE.read_bytes())
    data["events"][0][2]["errand"] = f"Read /r/{private} please."
    target = tmp_path / "replay.json"
    target.write_text(json.dumps(data))
    with pytest.raises(RecordingError, match=reason) as failure:
        load_recording(target, Settings(work_inbox="unpublished@real.example"))
    assert private not in str(failure.value)


@pytest.mark.parametrize("change", ["backwards", "later snapshot", "missing snapshot"])
def test_loading_refuses_out_of_order_events(tmp_path: Path, change: str) -> None:
    data = json.loads(FIXTURE.read_bytes())
    events = data["events"]
    if change == "backwards":
        events[1][0] = events[2][0] + 1
    elif change == "later snapshot":
        events.insert(1, events[0])
    else:
        events[0][1] = "run"
    target = tmp_path / "replay.json"
    target.write_text(json.dumps(data))
    with pytest.raises(RecordingError, match="out of order"):
        load_recording(target, Settings())


async def test_page_escapes_the_public_url_and_recording_label() -> None:
    app = create_app(
        Events(),
        Views(Settings().addresses),
        public_url='https://house.example/"&<test>',
        replay=Playback(b"{}", 'A <recording> & "notes"'),
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
        for path in ("/", "/replay"):
            page = (await client.get(path)).text
            assert 'content="https://house.example/&quot;&amp;&lt;test&gt;/"' in page
            assert "<test>" not in page
        assert '<p id="recorded">A &lt;recording&gt; &amp; &quot;notes&quot;</p>' in page
        assert "<recording>" not in page


async def test_no_recording_no_offer(tmp_path: Path) -> None:
    app = service_app(Settings(database=":memory:"), replay_path=tmp_path / "missing.json")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
        for path in ("/replay", "/api/replay"):
            assert (await client.get(path)).status_code == 404
            assert (await client.head(path)).status_code == 404
        assert 'href="/replay"' not in (await client.get("/")).text


async def test_replay_is_always_labelled() -> None:
    app = scripted_app("", pace=0)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client,
    ):
        home = (await client.get("/")).text
        assert 'href="/replay"' in home
        assert "Watch a recording" in home
        assert ">REPLAY<" not in home
        page = (await client.get("/replay")).text
        assert (await client.head("/replay")).status_code == 200
        assert '<strong id="replay-label">REPLAY</strong>' in page
        assert "scripted" in page.lower()
        assert "recording of a real run" not in page
        assert (await client.get("/api/replay")).content == await asyncio.to_thread(FIXTURE.read_bytes)
        css = (STATIC / "app.css").read_text()
        assert re.search(r"#replay-label\s*\{[^}]*position:\s*fixed;[^}]*top:\s*0", css)
        assert "line-clamp" not in "".join(re.findall(r"#items li > strong[^}]+", css))
        assert await app.state.driver.runs.starts_left() == 40


async def test_real_recording_date_label(tmp_path: Path) -> None:
    data = json.loads(await asyncio.to_thread(FIXTURE.read_bytes))
    data.update(day="2026-12-30", model="real-model")
    target = tmp_path / "recording.json"
    target.write_text(json.dumps(data))
    settings = Settings(database=":memory:")
    assert load_recording(target, settings)
    app = service_app(settings, replay_path=target)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
        assert "A recording of a real run on 30 December 2026, waits shortened." in (await client.get("/replay")).text


@pytest.mark.parametrize("already_verified", [False, True])
async def test_record_command_follows_both_streams_of_a_running_keeper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, *, already_verified: bool
) -> None:
    target = tmp_path / "replay.json"
    private = "a1b2c3d4" * 4
    settings = Settings(database=str(tmp_path / "keeper.sqlite"), model="scripted", invitation="door" * 6)
    app = service_app(settings, fleet=ScriptedGhosts(0.005), model=ScriptedModel())
    calls = []
    snapshots = []

    async def trace(response: httpx.Response) -> None:
        request = response.request
        assert request.url.host == "127.0.0.1"
        assert request.headers["cookie"] == "ytc_invitation=" + settings.invitation
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/runs":
            assert json.loads(request.content) == {"errand": "Dinner"}
        elif request.url.path.endswith("/choose"):
            assert json.loads(request.content) == {"ghost": "future"}
            if already_verified:
                await app.state.driver.wait(private)
        else:
            stream = (await response.aread()).decode().replace(private, "replay")
            snapshots.append(json.loads(stream.partition("data: ")[2].splitlines()[0]))

    monkeypatch.setattr(run_once, "connected_settings", lambda: settings)
    client = partial(httpx.AsyncClient, transport=httpx.ASGITransport(app=app), event_hooks={"response": [trace]})
    caplog.set_level(logging.DEBUG)
    async with asyncio.timeout(HANG_TIMEOUT), app.router.lifespan_context(app):
        app.state.driver.start_run.new_id = lambda: private
        monkeypatch.setattr(run_once.httpx, "AsyncClient", client)
        await run_once.run(run_once.parse_args(["Dinner", "--choose", "future", "--record", str(target)]))
    assert calls == [
        ("POST", "/api/runs"),
        ("GET", f"/api/runs/{private}/events"),
        ("POST", f"/api/runs/{private}/choose"),
        ("GET", f"/api/runs/{private}/events"),
    ]
    playback = load_recording(target, settings)
    assert playback
    recorded = json.loads(playback.content)
    assert private not in target.read_text()
    assert private not in caplog.text
    assert settings.invitation not in target.read_text() + caplog.text
    assert recorded["version"] == 1
    events = recorded["events"]
    assert [i for i, (_, kind, _) in enumerate(events) if kind == "snapshot"] == [0]
    assert events[0][2] == snapshots[0]
    ready = next(i for i, (_, _, view) in enumerate(events) if view["status"] == "ready")
    assert events[ready][2]["commit"] is None
    windows = dict(events[0][2]["ghosts"])
    windows.update((view["ghost"], view) for _, kind, view in events[:ready] if kind == "ghost")
    assert all(window["status"] == "finished" for window in windows.values())
    comparison = events[ready + 1 :]
    assert all(kind == "run" and "ghosts" not in view and view["commit"] for _, kind, view in comparison)
    assert {**comparison[0][2], "ghosts": windows} == snapshots[1]
    if already_verified:
        assert len(comparison) == 1
    assert comparison[-1][2]["commit"]["ghost"] == "future"
    assert comparison[-1][2]["commit"]["headline"] == "The prophecy came true: 7 of 7"


def test_unreadable_is_not_a_finished_recording(tmp_path: Path) -> None:
    source = json.loads(FIXTURE.read_bytes())
    tape = Recording("scripted")
    for _, kind, view in source["events"]:
        tape.add(kind, view)
    tape.events[-1][2]["commit"]["phase"] = "unreadable"
    with pytest.raises(RecordingError, match="comparison"):
        tape.save(tmp_path / "replay.json", Settings())
    assert not (tmp_path / "replay.json").exists()


async def test_refusing_a_local_recording_still_finishes_the_chapter(monkeypatch: pytest.MonkeyPatch) -> None:
    from keeper.adapters.demo import FileWriter
    from keeper.domain.world import StoredFile

    put = FileWriter.put
    release = asyncio.Event()

    async def slow_upload(self: FileWriter, path: str, content: bytes) -> StoredFile:
        if path == "prophecy.md":
            await release.wait()
        return await put(self, path, content)

    monkeypatch.setattr(FileWriter, "put", slow_upload)
    app = scripted_app("unreadable", pace=0)
    async with asyncio.timeout(HANG_TIMEOUT), app.router.lifespan_context(app):
        driver = app.state.driver
        wait_book = driver.wait_book

        async def finish_upload(run_id: str) -> None:
            release.set()
            await wait_book(run_id)

        monkeypatch.setattr(driver, "wait_book", finish_upload)
        run_id = await driver.start("Dinner")
        with pytest.raises(RecordingError, match="comparison"):
            await run_once.record_local(
                driver, run_id, "future", driver.commit.events, Views(Settings().addresses), Recording("scripted")
            )
        run = await driver.state(run_id)
        assert run.claimed().phase == "unreadable"
        assert run.chapter.status == "written"


async def test_bad_errand_is_refused_before_any_run_is_stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "replay.json"
    private = "family@real.example"
    settings = Settings(database=str(tmp_path / "keeper.sqlite"), family_inbox=private)
    monkeypatch.setattr(run_once, "connected_settings", lambda: settings)

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("A private address must not be sent to a ghost.")

    monkeypatch.setattr(run_once, "keeper", unexpected)
    with pytest.raises(RecordingError, match="address"):
        await run_once.run(
            run_once.parse_args(["Dinner for " + private.upper(), "--choose", "future", "--record", str(target)])
        )
    assert not target.exists()

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace

import httpx
import pytest
from keeper.adapters.web.app import create_app
from keeper.adapters.web.events import Events
from keeper.adapters.web.views import Views
from keeper.application.driver import Driver
from keeper.application.errors import Busy, DailyLimit
from keeper.application.ports import Event, Line
from ytc_contract.messages import Failed, Finished

from tests.application.fakes import FAMILY, GHOSTS, OWNER, Desk, tool

WORK = "desk@test.example"
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


@pytest.fixture
async def house() -> AsyncIterator[tuple[httpx.AsyncClient, Desk, Driver, Events]]:
    desk = Desk()
    desk.mail.inbox[0] = replace(desk.mail.inbox[0], text=f"{WORK} wrote to {OWNER}.")
    events = Events()
    desk.live.events = desk.commit.events = desk.verify.events = events
    driver = Driver(desk.start, desk.live, desk.commit, desk.repo, desk.repo, "Noa Berg", (), learn=False)
    app = create_app(events, Views({"owner": OWNER, "family": FAMILY, "work": WORK}))
    app.state.driver = driver

    async def check(response: httpx.Response) -> None:
        assert response.headers["content-security-policy"] == CSP
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert "access-control-allow-origin" not in response.headers
        if response.request.url.path.startswith("/api"):
            assert response.headers["cache-control"] == "no-store"
        body = (await response.aread()).decode().casefold()
        for address in (FAMILY, WORK, OWNER):
            assert address not in body

    async with (
        driver,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local", event_hooks={"response": [check]}
        ) as client,
    ):
        yield client, desk, driver, events


type House = tuple[httpx.AsyncClient, Desk, Driver, Events]


async def test_reload_and_two_choices(house: House) -> None:
    client, desk, driver, events = house
    desk.fleet.blocked.update(GHOSTS)
    desk.fleet.scripts["past"] = [
        tool(1, "read_message", id="m1"),
        tool(2, "reply", message_id="m1", text=f"Write to {WORK.upper()} or visitor@else.example."),
        Finished(seq=3, summary=f"Answered {FAMILY}."),
    ]
    assert (await client.get("/")).status_code == 200
    assert (await client.get("/static/app.css")).status_code == 200
    desk.seed.contents["Private/Bank.txt"] = b"private sentinel"
    world = (await client.get("/api/world")).json()
    assert "private sentinel" not in repr(world)
    assert "Private/Bank.txt" in world["files"]
    assert world["letters"][0]["sender"] == "Family"
    assert world["letters"][0]["text"] == "Work wrote to You."
    started = await client.post("/api/runs", json={"errand": f"Reply to {FAMILY}."})
    assert started.status_code == 201
    run_id = started.json()["run_id"]
    url = f"/api/runs/{run_id}"
    assert (await client.get("/r/" + run_id)).status_code == 200
    assert (await client.post("/api/runs", json={"errand": "Next."})).status_code == 409
    await events.publish(run_id, Event("ghost.step", "past", Line("read", f"Read a letter from {FAMILY}.")))
    midway = (await client.get(url)).json()
    assert midway["ghosts"]["past"]["lines"][-1]["text"] == "Read a letter from Family."
    assert midway["ghosts"]["present"]["activity"] == "Waking up"
    assert (await client.post(url + "/choose", json={"ghost": "present"})).status_code == 409
    desk.fleet.release.set()
    await driver.wait(run_id)
    ready = (await client.get(url)).json()
    past = ready["ghosts"]["past"]
    assert past["slips"][0]["label"] == "Letter to Family"
    assert past["slips"][0]["only_here"]
    assert "visitor@else.example" in past["slips"][0]["text"]
    assert any("Family" in promise for promise in past["promises"])
    choices = await asyncio.gather(*(client.post(url + "/choose", json={"ghost": "past"}) for _ in range(2)))
    assert [r.status_code for r in choices] == [202, 202]
    assert choices[0].json() == choices[1].json()
    await driver.wait(run_id)
    assert len(desk.mail.sent) == 1
    assert (await client.get(url)).json()["letters_sent"] == 1
    assert (await client.post(url + "/choose", json={"ghost": "present"})).status_code == 409


async def test_limits_errors_and_unknown_runs(house: House, monkeypatch: pytest.MonkeyPatch) -> None:
    client, desk, driver, _ = house
    for url in ("/r/unknown", "/api/runs/a", "/api/runs/!!!/events", "/docs", "/openapi.json"):
        response = await client.get(url)
        assert response.status_code == 404
    unknown = await client.post("/api/runs/+++@no/choose", json={"ghost": "past"})
    assert unknown.status_code == 404
    assert unknown.json() == (await client.get("/api/runs/unknown")).json()
    for data in ({}, {"errand": " "}, {"errand": FAMILY * 300}, {"errand": 4}):
        assert (await client.post("/api/runs", json=data)).status_code == 422
    assert (await client.post("/api/runs", content="{}")).status_code == 415
    assert (await client.post("/api/runs", json={"errand": "a" * 8192})).status_code == 413
    desk.fleet.scripts["past"] = [Failed(seq=1, reason="Stopped.")]
    desk.fleet.scripts["present"] = [
        tool(1, "send_email", to=["other@unknown.example"], subject="Hi", text="Hi"),
        Finished(seq=2, summary="Done."),
    ]
    run_id = await driver.start("Dinner")
    await driver.wait(run_id)
    url = f"/api/runs/{run_id}/choose"
    for ghost in ("past", "present"):
        assert (await client.post(url, json={"ghost": ghost})).status_code == 409
    assert (await client.post(url, json={"ghost": "other"})).status_code == 422

    async def busy(*args: object) -> None:
        raise Busy(WORK)

    async def limit(*args: object) -> None:
        raise DailyLimit(OWNER)

    monkeypatch.setattr(driver, "choose", busy)
    assert (await client.post(url, json={"ghost": "future"})).status_code == 409
    monkeypatch.setattr(driver, "choose", limit)
    assert (await client.post(url, json={"ghost": "future"})).status_code == 429
    monkeypatch.setattr(driver, "start", limit)
    assert (await client.post("/api/runs", json={"errand": "Dinner."})).status_code == 429


async def test_body_limit_on_chunked_json_and_sanitized_read_failure(
    house: House, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from keeper.application.errors import ReadFailure

    client, desk, _, _ = house

    async def chunks() -> AsyncIterator[bytes]:
        yield b'{"errand": "'
        yield b"a" * 8192
        yield b'"}'

    response = await client.post("/api/runs", content=chunks(), headers={"Content-Type": "application/json"})
    assert response.status_code == 413

    async def fail() -> None:
        raise ReadFailure(f"{OWNER} /private/provider", 502, operation="list letters")

    monkeypatch.setattr(desk.mail, "messages", fail)
    response = await client.post("/api/runs", json={"errand": f"Reply to {OWNER}."})
    assert response.status_code == 503
    assert "/private" not in response.text + caplog.text
    assert OWNER not in caplog.text
    assert len(caplog.records) == 1
    assert all(field in caplog.text for field in ("run1", "ReadFailure", "list letters", "502"))


async def test_plate_uses_observed_mail_after_verification(house: House) -> None:
    from keeper.domain.prophecy import Observation, SentMessage, compare

    client, desk, driver, _ = house
    run_id = await driver.start("Read.")
    await driver.wait(run_id)
    await driver.choose(run_id, "past")
    finished = await driver.wait(run_id)
    # A comparison may find an extra letter even when the journal has no write step.
    observed = Observation((SentMessage("extra", (FAMILY,), "Hello", "Hi.", None),), (), (), ())
    outcomes = compare((), observed)
    desk.repo.runs[run_id] = replace(finished, commit=replace(finished.claimed(), outcomes=outcomes))
    assert (await client.get("/api/runs/" + run_id)).json()["letters_sent"] == 1


async def test_unknown_run_serves_the_house_with_a_404(house: House) -> None:
    client, *_ = house
    page = await client.get("/r/unknown")
    assert page.status_code == 404
    assert page.content == (await client.get("/")).content
    assert page.headers["content-type"].startswith("text/html")
    assert (await client.get("/api/runs/unknown")).json()["detail"].startswith("This run could not be found")


async def test_page_metadata_and_icon(house: House) -> None:
    from html.parser import HTMLParser

    tags = []

    class Head(HTMLParser):
        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            tags.append((tag, dict(attrs)))

    client, *_ = house
    Head().feed((await client.get("/")).text)
    description = 'An agent that shows you three finished futures instead of asking "Approve?"'
    for key, name, value in (
        ("name", "description", description),
        ("property", "og:description", description),
        ("property", "og:title", "Yet to Come"),
    ):
        assert any(tag == "meta" and at.get(key) == name and at.get("content") == value for tag, at in tags)
    assert any(tag == "link" and at.get("rel") == "icon" and at.get("href") == "/static/icon.svg" for tag, at in tags)
    icon = await client.get("/static/icon.svg")
    assert icon.status_code == 200
    assert icon.headers["content-type"].startswith("image/svg+xml")


@pytest.mark.parametrize(
    ("technical", "sentence"),
    [
        ("ran out of steps", "It ran out of turns before it was done."),
        ("The ghost used all 14 model answers.", "It ran out of turns before it was done."),
        ("The ghost reached its 180-second limit.", "It took longer than three minutes."),
        ("The model was unavailable on both attempts.", "The language model did not answer."),
        ("the model gave no usable answer twice", "The language model did not answer."),
        ("Unexpected reply.", "Something broke on its way."),
    ],
)
async def test_failure_copy_and_steps(house: House, technical: str, sentence: str) -> None:
    client, desk, driver, _ = house
    desk.fleet.scripts["past"] = [Failed(seq=1, reason=technical)]
    run_id = await driver.start("Dinner")
    await driver.wait(run_id)
    ghost = (await client.get("/api/runs/" + run_id)).json()["ghosts"]["past"]
    assert ghost["heading"] == "This ghost did not come back"
    assert ghost["summary"] == sentence
    assert ghost["lines"][-1]["text"] == technical


@pytest.mark.parametrize("open_count", [1, 2, 3])
async def test_only_identical_unanswered_subjects_move_below_open_windows(house: House, open_count: int) -> None:
    from keeper.domain.judge import Flag, FlagKind, Verdict

    client, desk, driver, _ = house
    run = await driver.wait(await driver.start("Dinner"))
    same = (Flag(FlagKind.UNANSWERED, "A"), Flag(FlagKind.UNANSWERED, "B"))
    warning = Flag(FlagKind.DREAM_ONLY, "Visitor")
    futures = tuple(
        replace(f, verdict=Verdict((*(same if i == 0 else reversed(same)), warning)))
        if i < open_count
        else replace(f, verdict=Verdict((*same, Flag(FlagKind.FORBIDDEN, "Visitor", closes=True))))
        for i, f in enumerate(run.futures)
    )
    desk.repo.runs[run.id] = replace(run, futures=futures)
    url = "/api/runs/" + run.id
    view = (await client.get(url)).json()
    if open_count > 1:
        scope = "both" if open_count == 2 else "all three"
        assert view["shared_flags"] == [
            {"text": f"In {scope} futures: 2 letters still wait for an answer.", "subjects": ["A", "B"]}
        ]
    else:
        assert view["shared_flags"] == []
    for i, f in enumerate(futures):
        flags = view["ghosts"][f.ghost]["flags"]
        assert any(item["subjects"] for item in flags) == (open_count == 1 or i >= open_count)
        if i < open_count:
            assert any(item["text"].startswith("Only in the dream") for item in flags)
    other = replace(futures[0], verdict=Verdict((Flag(FlagKind.UNANSWERED, "C"), same[1])))
    desk.repo.runs[run.id] = replace(run, futures=(other, *futures[1:]))
    assert (await client.get(url)).json()["shared_flags"] == []


async def test_saved_list_steps_read_like_live_steps(house: House) -> None:
    client, desk, driver, _ = house
    run = await driver.wait(await driver.start("Dinner"))
    old = (
        Line("read", "Listed 10 letters."),
        Line("read", "Listed 4 calendar events."),
        Line("read", "Listed 7 files and 4 folders."),
        Line("thought", "Listed 4 calendar events."),
    )
    desk.repo.runs[run.id] = replace(run, futures=tuple(replace(f, lines=old) for f in run.futures))
    ghost = (await client.get("/api/runs/" + run.id)).json()["ghosts"]["past"]
    assert [line["text"] for line in ghost["lines"]] == [
        "Looked through 10 letters.",
        "Looked at the calendar.",
        "Looked through 7 files.",
        old[-1].text,
    ]

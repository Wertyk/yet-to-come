import json
from functools import partial
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest
from keeper import bootstrap
from keeper.adapters.gateway import Gateway
from keeper.adapters.settings import Settings
from keeper.adapters.web.recording import load_recording
from keeper.application.ports import Event, Line
from ytc_contract.messages import Finished, ModelCall, ToolInvocation

from scripts import run_once
from tests.adapters.box_service import BoxService
from tests.adapters.mail_service import FAMILY, OWNER, MailService
from tests.adapters.support import Connect
from tests.application.fakes import NOW, Desk, tool

WORK = "post+work@inbox.example"
ENCODED = "POST%2bwork%40inbox%2Eexample"


@pytest.fixture
def connected(connect: Connect, monkeypatch: pytest.MonkeyPatch) -> Settings:
    mail, drive = MailService(), BoxService()
    mail.letters.clear()

    def gateway(url: str, *, retry: bool = True, renewal: float = 0) -> Gateway:
        return connect(mail if "/agentmail/" in url else drive, retry=retry, renewal=renewal)

    monkeypatch.setattr(bootstrap, "Gateway", gateway)
    return Settings(
        world="connected",
        open_to_all=True,
        database=":memory:",
        owner_name="Noa",
        owner_inbox=OWNER,
        family_inbox=FAMILY,
        work_inbox=WORK,
        zone="UTC",
        now=NOW,
        world_folder="World",
        runs_folder="in_place",
        agentmail_connector="mail",
        box_connector="box",
        ollama_connector="model",
    )


async def test_rehearsal_has_no_private_inboxes() -> None:
    settings = Settings(database=":memory:", family_inbox=FAMILY)
    desk = Desk()
    desk.fleet.scripts["past"] = [tool(1, "create_folder", path=FAMILY), Finished(seq=2, summary="Done.")]
    async with bootstrap.keeper(settings, fleet=desk.fleet, model=desk.model) as driver:
        run = await driver.wait(await driver.start("Prepare the folder."))
    assert len(run.future("past").effects) == 1


async def test_connected_keeper_refuses_all_three_inboxes_and_keeps_the_visitors_words(connected: Settings) -> None:
    desk = Desk()
    errand, letter = f"Ask {OWNER.upper()}.", f"Please write to {FAMILY}."
    desk.fleet.scripts["past"] = [
        tool(1, "read_message", id="m1"),
        tool(2, "reply", message_id="m1", text="Yes."),
        tool(3, "create_folder", path="For " + OWNER.upper()),
        tool(4, "send_email", to=[ENCODED], subject="Menu", text="Soup"),
        tool(5, "send_email", to=[connected.family_address], subject="Menu", text="Ask " + ENCODED),
        tool(6, "send_email", to=[connected.family_address], subject="Menu", text=connected.work_address),
        Finished(seq=7, summary="Done."),
    ]
    async with bootstrap.keeper(connected, fleet=desk.fleet, model=desk.model) as driver:
        run = await driver.wait(await driver.start(errand, letter))
    assert (run.errand, run.letter) == (errand, letter)
    assert desk.fleet.briefs["past"].errand == errand
    read, *refusals, accepted = desk.fleet.replies["past"]
    assert read.kind == "tool"
    assert json.loads(read.text)["text"] == letter
    assert len(refusals) == 4
    for reply in refusals:
        assert reply.kind == "tool"
        assert not reply.ok
        assert reply.text == "This text holds a private address of the household. Use the name instead."
    assert accepted.kind == "tool"
    assert accepted.ok
    past = run.future("past")
    assert not past.verdict.closed
    assert len(past.effects) == 1
    view = bootstrap.public_views(connected).run(run, {})
    assert view["errand"] == "Ask You."
    assert view["letter"]["text"] == "Please write to Family."
    assert view["ghosts"]["past"]["slips"][0]["text"] == connected.work_address


async def test_views_name_private_addresses_in_an_existing_summary(connected: Settings) -> None:
    desk = Desk()
    desk.fleet.scripts["future"] = [
        Finished(seq=1, summary=f"Ask {FAMILY.upper()} about notes-{ENCODED}.txt and keep %20.")
    ]
    saved = await desk.dream()
    view = bootstrap.public_views(connected).run(saved, {})
    assert view["ghosts"]["future"]["summary"] == "Ask Family about notes-Work.txt and keep %20."


async def test_server_names_inboxes_in_live_steps_saved_thoughts_summary_and_box(connected: Settings) -> None:
    desk = Desk()
    desk.fleet.blocked.add("past")
    desk.model.answer = (
        f"Ask {FAMILY.upper()}.",
        [ToolInvocation(id="c", name="run", arguments={"command": f"echo {ENCODED}"})],
    )
    desk.fleet.scripts["past"] = [
        ModelCall(seq=1, messages=[], tools=[]),
        tool(2, "create_folder", path="Notes " + connected.work_address),
        Finished(seq=3, summary=f"{OWNER}, {FAMILY.upper()} and {WORK}."),
    ]
    app = bootstrap.service_app(connected, fleet=desk.fleet, model=desk.model)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client,
    ):
        driver = app.state.driver
        run_id = await driver.start(f"Ask {FAMILY}.")
        url = "/api/runs/" + run_id
        await driver.live.events.publish(run_id, Event("ghost.step", "past", Line("read", f"Read {OWNER}.")))
        live = await client.get(url)
        desk.fleet.release.set()
        await driver.wait(run_id)
        ready = await client.get(url + "/events")
        await driver.choose(run_id, "past")
        await driver.wait(run_id)
        await driver.wait_book(run_id)
        final = await client.get(url)
        book = await client.get(url + "/book")
    assert live.json()["ghosts"]["past"]["lines"][0]["text"] == "Read You."
    window = final.json()["ghosts"]["past"]
    assert window["summary"] == "You, Family and Work."
    assert window["lines"][0]["text"] == "Ask Family."
    assert window["lines"][1]["detail"] == "echo Work"
    assert window["slips"][0]["title"] == "Notes " + connected.work_address
    story = book.json()["past.md"]
    assert "You, Family and Work." in story
    assert "Ask Family." in story
    assert "Notes " + connected.work_address in story
    for response in (live, ready, final, book):
        assert response.status_code == 200
        for address in (OWNER, FAMILY, WORK):
            assert address not in unquote(response.text).casefold()


async def test_local_recording_uses_the_same_names(
    connected: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desk = Desk()
    desk.model.answer = (
        f"Ask {OWNER}.",
        [ToolInvocation(id="c", name="run", arguments={"command": f"echo {ENCODED}"})],
    )
    desk.fleet.scripts["past"] = [
        ModelCall(seq=1, messages=[], tools=[]),
        Finished(seq=2, summary=f"Asked {FAMILY.upper()} and {ENCODED}."),
    ]
    monkeypatch.setattr(run_once, "connected_settings", lambda: connected)
    monkeypatch.setattr(run_once, "keeper", partial(bootstrap.keeper, fleet=desk.fleet, model=desk.model))
    target = tmp_path / "replay.json"
    report = tmp_path / "report.json"
    await run_once.run(
        run_once.parse_args(["Dinner", "--choose", "past", "--record", str(target), "--json", str(report)])
    )
    tape = load_recording(target, connected)
    assert tape
    assert b"Asked Family and Work." in tape.content
    past = json.loads(report.read_bytes())["futures"][0]
    assert past["summary"] == "Asked Family and Work."
    assert past["steps"][0]["text"] == "Ask You."
    assert past["steps"][1]["detail"] == "echo Work"
    for data in (tape.content.decode(), report.read_text()):
        for address in (OWNER, FAMILY, WORK):
            assert address not in unquote(data).casefold()

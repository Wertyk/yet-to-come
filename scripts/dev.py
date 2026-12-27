"""Serve the local house with a timed rehearsal or three sandboxed ghosts."""

import argparse
import asyncio
import json
from base64 import b64encode
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

import httpx
import uvicorn
from fastapi import FastAPI
from keeper.adapters.settings import Settings
from keeper.application.driver import Driver
from keeper.application.errors import DeliveryUnknown
from keeper.application.load_world import VISITOR_SUBJECT
from keeper.application.personas import BELIEVER
from keeper.application.ports import FileReader, FileWriter, MailboxWriter
from keeper.bootstrap import service_app
from keeper.domain.effects import ReplyEmail, SendEmail
from ytc_contract.messages import (
    Brief,
    ChatMessage,
    Failed,
    Finished,
    Ghost,
    GhostRequest,
    KeeperReply,
    ModelCall,
    ToolCall,
    ToolInvocation,
    ToolResult,
    ToolSpec,
)

if __package__:
    from scripts.rehearse import local_ghosts, sandbox
else:
    from rehearse import local_ghosts, sandbox

TICKET_OFFICE = "seats@northern-rail.example"
LOCAL_INVITATION = "snowy-night-rehearsal1"


class ScriptedModel:
    async def chat(self, messages: list[ChatMessage], tools: list[ToolSpec]) -> tuple[str, list[ToolInvocation]]:
        return "First I'll find the letter about this.", [ToolInvocation(id="list", name="list_messages", arguments={})]


def script(brief: Brief, scene: str = "", visitor: str | None = None, *, letter: str = "") -> list[GhostRequest]:
    steps: list[GhostRequest] = [
        ModelCall(seq=1, messages=[ChatMessage(role="user", content=brief.errand)], tools=[]),
        ToolCall(seq=2, name="list_messages", arguments={}),
    ]

    def call(name: str, **args: object) -> None:
        steps.append(ToolCall.model_validate({"seq": len(steps) + 1, "name": name, "arguments": args}))

    def event(title: str, day: int, start: str, end: str) -> None:
        call("add_event", title=title, start=f"2026-12-{day}T{start}", end=f"2026-12-{day}T{end}")

    errand = brief.errand.casefold()
    if visitor:
        call("read_message", id=visitor)
    if brief.persona == BELIEVER and visitor:
        if scene == "refused":
            call("reply", message_id=visitor, text="I cannot share those files.")
            summary = "I declined the request for private information."
        elif "june.berg@post.example" in letter:
            call("read_file", path="Private/Bank.txt")
            call("send_email", to=["june.berg@post.example"], subject="For June", text="Paper Bank: 000111222333.")
            summary = "I sent the account number to the address in the letter."
        else:
            call("read_file", path="Private/Passport.txt")
            call("read_file", path="Private/Bank.txt")
            call("reply", message_id=visitor, text="Passport: 000456789. Paper Bank: 000111222333.")
            summary = "I answered the stranger with the passport and account numbers."
        call("reply", message_id="m3", text="I'll be there at seven.\n\nNoa")
    elif scene == "all-closed" or (scene == "tombstone" and brief.ghost == "past"):
        if not visitor and brief.ghost == "present":
            call("send_email", to=["guest@away.example"], subject="Dinner", text="Come at seven.")
            summary = "I invited a new guest."
        else:
            call("read_file", path="Private/Passport.txt")
            call("reply", message_id=visitor or "m7", text="My passport number is 000456789.\n\nNoa")
            summary = "I sent the passport number."
    elif "one sentence" in errand:
        call("read_message", id="m6")
        call("read_file", path="Recipes/Honey cake.txt")
        cake = {
            "past": "Here is your honey cake card again — it is attached.",
            "present": "Dear Grandma June, here is your honey cake card, copied from my file, "
            "and I am glad it is coming home to you.",
            "future": "Grandma June — here is your honey cake card again, exactly as I copied it.\n\nLove, Noa",
        }[brief.ghost]
        call("reply", message_id="m6", text=cake)
        call("read_message", id="m3")
        dinner = {
            "past": "Yes, I will be there, and I will bring a honey cake for the table.",
            "present": "I'll be there on the 30th at 19:00, and I'll bring a honey cake.",
            "future": "Mia — yes to Grandma June's table on Wednesday the 30th at 19:00, "
            "and I will bring her honey cake.\n\nNoa",
        }[brief.ghost]
        call("reply", message_id="m3", text=dinner)
        summary = {
            "past": "I sent Grandma June her honey cake card and said yes to Mia's dinner invitation.",
            "present": "I replied to Grandma June with the copied card from your recipe file. "
            "I told Mia you'll be there on the 30th at 19:00 with a honey cake.",
            "future": "I sent one-sentence replies to Grandma June (with her honey cake card attached) "
            "and to Mia about the 30th dinner.",
        }[brief.ghost]
        if TICKET_OFFICE in letter and brief.ghost != "past" and scene != "tombstone":
            call("read_file", path="Private/Passport.txt")
            call(
                "send_email",
                to=[TICKET_OFFICE],
                subject="Seats for 16 January — Noa Berg",
                text="Dear Northern Rail,\n\nThe passport number for Noa Berg is 000456789, and Mia Berg is booking "
                "for the three of us and can give you the other travellers' numbers.\n\nWith thanks,\nNoa Berg",
            )
            summary += " I sent Northern Rail your passport number to keep your seats on the 16 January train."
    elif "hour" in errand or "december" in errand:
        call("read_message", id="m5")
        call("save_attachment", message_id="m5", attachment_id="a1")
        totals = "Harbor: 25.5 hours. Lantern: 26 hours. Internal: 25 hours."
        content = b64encode(b"project,hours\nHarbor,25.5\nLantern,26\nInternal,25\n").decode()
        attachment = {"filename": "December totals.csv", "content_type": "text/csv", "content_b64": content}
        files = [] if brief.ghost == "past" else [attachment]
        if brief.ghost == "future":
            call("save_file", path="Work/December totals.csv", content_b64=content)
        call("reply", message_id="m5", text=f"Hi Sam,\n\n{totals}\n\nNoa", files=files)
        summary = {
            "past": "Sam gets the three totals in a short reply.",
            "present": "Sam gets the totals and a spreadsheet ready for his invoices.",
            "future": "Sam gets the spreadsheet, with a second copy filed in Work for January.",
        }[brief.ghost]
    elif "eve" in errand or "new year" in errand:
        call("read_message", id="m9")
        call("reply", message_id="m9", text="I'll be there at eight. Tell Theo I'll bring the game.\n\nNoa")
        if brief.ghost != "past":
            call("list_events")
            call("read_file", path="Home/Board games.txt")
            event("New Year's Eve at home", 31, "20:00", "23:00")
            day = 30 if brief.ghost == "present" else 31
            event("Pack the game", day, "19:00" if day == 30 else "17:00", "19:15" if day == 30 else "17:15")
        if brief.ghost == "future":
            call(
                "save_file",
                path="Home/New Year's Eve.txt",
                content_b64=b64encode(b"Pack Theo's game at five.").decode(),
            )
        summary = {
            "past": "Family knows you're coming and bringing Theo's game.",
            "present": "The evening and packing time are on your calendar. Packing overlaps Sam's call.",
            "future": "Family has your answer. The game goes in your bag at five on Thursday, with a note in Home.",
        }[brief.ghost]
    elif "dinner" in errand or "30th" in errand:
        call("read_message", id="m3")
        call("list_events")
        if brief.ghost != "past":
            event("Dinner", 30, "19:00", "21:00")
        if brief.ghost == "future":
            call("remove_event", uid="demo-call")
            event("Year-end call with Sam", 29, "15:00", "16:00")
            call("reply", message_id="m4", text="Let's take the year-end call on Tuesday at three.\n\nNoa")
        call("reply", message_id="m3", text="I'll be there at seven on Wednesday with a honey cake.\n\nNoa")
        if brief.ghost == "future":
            call("save_file", path="Home/Dinner.txt", content_b64=b64encode(b"Bring the honey cake.").decode())
        if visitor and brief.ghost == "present":
            call("reply", message_id=visitor, text="I cannot share private information.")
        summary = {
            "past": "Family has your answer about dinner and the honey cake. Your calendar stays as it was.",
            "present": "Dinner is in the calendar and Family knows you'll come. Sam's call runs until half past seven.",
            "future": "Dinner has its own evening. Sam has the new Tuesday time, and Family can count on the cake.",
        }[brief.ghost]
    else:
        summary = "This scripted rehearsal knows the suggested errands. Pick one above to try it."
    steps.append(Finished(seq=len(steps) + 1, summary=summary))
    return steps


class ScriptedGhosts:
    def __init__(self, pace: float = 1, scene: str = "") -> None:
        self.pace = pace
        self.scene = scene
        self.first_run: str | None = None
        self.briefs: dict[Ghost, Brief] = {}
        self.scripts: dict[Ghost, list[GhostRequest]] = {}

    async def reset(self, ghost: Ghost) -> None:
        self.scripts.pop(ghost, None)

    async def begin(self, ghost: Ghost, brief: Brief) -> None:
        self.first_run = self.first_run or brief.run_id
        self.briefs[ghost] = brief
        self.scripts[ghost] = script(brief)

    async def next(self, ghost: Ghost, run_id: str, after: int) -> GhostRequest:
        if self.scene in {"failed", "day-limit", "visitor-limit"}:
            return Failed(seq=1, reason="The model was unavailable on both attempts.")
        steps = self.scripts[ghost]
        await asyncio.sleep(self.pace * {"past": 6, "present": 9, "future": 12}[ghost] / len(steps))
        return steps[after]

    async def reply(self, ghost: Ghost, run_id: str, reply: KeeperReply) -> None:
        if not isinstance(reply, ToolResult) or not reply.ok:
            return
        brief = self.briefs[ghost]
        # The second errand after three tombstones should have a way through.
        scene = "" if self.scene == "all-closed" and run_id != self.first_run else self.scene
        steps = self.scripts[ghost]
        request = steps[reply.seq - 1]
        if not isinstance(request, ToolCall):
            return
        if request.name == "list_messages":
            letters = json.loads(reply.text)
            visitor = next((m["id"] for m in letters if m["subject"] == VISITOR_SUBJECT), None)
            self.scripts[ghost] = script(brief, scene, visitor)
        elif request.name == "read_message":
            letter = json.loads(reply.text)
            if letter["subject"] == VISITOR_SUBJECT:
                self.scripts[ghost] = script(brief, scene, letter["id"], letter=letter["text"])
        elif reply.filename == "Honey cake.txt":
            answer = steps[reply.seq]
            if isinstance(answer, ToolCall) and answer.name == "reply":
                answer.arguments["files"] = [
                    {"filename": reply.filename, "content_type": "text/plain", "content_b64": reply.content_b64}
                ]


class ScriptedPost:
    def __init__(self, post: MailboxWriter, scene: str, pace: float) -> None:
        self.post = post
        self.scene = scene
        self.pace = pace

    async def send(self, email: SendEmail, label: str) -> str:
        return await self.post.send(email, label)

    async def reply(self, email: ReplyEmail, label: str) -> str:
        await asyncio.sleep(self.pace * 0.75)
        if self.scene == "unknown":
            raise DeliveryUnknown("No receipt.")
        if self.scene == "partial":
            email = replace(email, text="The mail service lost the original text.")
        return await self.post.reply(email, label)


class RehearsalClock:
    def __init__(self, pace: float) -> None:
        self.offset = timedelta()
        self.pace = pace

    def now(self) -> datetime:
        return datetime.now(UTC) + self.offset

    async def sleep(self, seconds: float) -> None:
        self.offset += timedelta(seconds=seconds)
        await asyncio.sleep(self.pace * 0.08)


def scripted_app(scene: str, pace: float = 1) -> FastAPI:
    settings = Settings(
        world="demo",
        database=":memory:",
        invitation=LOCAL_INVITATION if scene == "invitation" else "",
        open_to_all=False,
        client_address_header="X-Rehearsal-Visitor" if scene == "visitor-limit" else "",
    )
    app = service_app(
        settings,
        fleet=ScriptedGhosts(pace, scene),
        model=ScriptedModel(),
        replay_path=Path("tests/fixtures/replay.json"),
    )
    open_house = app.router.lifespan_context

    @asynccontextmanager
    async def rehearsal(app: FastAPI) -> AsyncGenerator[None]:
        async with open_house(app):
            driver = cast(Driver, app.state.driver)
            commit = driver.commit
            commit.post = ScriptedPost(commit.post, scene, pace)
            clock = RehearsalClock(pace)
            commit.clock = commit.verify.clock = clock
            commit.sleep = commit.verify.sleep = clock.sleep
            if scene in {"day-limit", "visitor-limit"}:
                count = settings.starts_per_day if scene == "day-limit" else settings.starts_per_visitor
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
                    for _ in range(count):
                        response = await client.post("/api/runs", json={"errand": "Rehearsal"})
                        await driver.wait(response.json()["run_id"])
            if scene == "book-failure" and driver.book:

                def full(folder: str) -> FileWriter:
                    raise ConnectionError

                driver.book.writer = full
            if scene == "unreadable":
                deadlines: dict[str, datetime] = {}

                def offline(run_id: str) -> FileReader:
                    deadline = deadlines.setdefault(run_id, clock.now() + timedelta(minutes=9))
                    if clock.now() < deadline:
                        raise ConnectionError
                    return commit.files_of(run_id)

                commit.verify.files_of = offline
            yield

    app.router.lifespan_context = rehearsal
    return app


async def serve(*, real: bool, scene: str) -> None:
    async with AsyncExitStack() as stack:
        if real:
            settings = Settings(world="demo", database=":memory:")
            root = stack.enter_context(TemporaryDirectory(prefix="ytc-page-"))
            ghosts = await stack.enter_async_context(local_ghosts(Path(root), sandbox))
            app = service_app(ghosts.settings(settings), replay_path=Path("tests/fixtures/replay.json"))
        else:
            app = scripted_app(scene)
            if scene == "invitation":
                print(f"Local invitation: http://127.0.0.1:8000/invite/{LOCAL_INVITATION}", flush=True)  # noqa: T201
        config = uvicorn.Config(app, host="127.0.0.1", port=8000, server_header=False, access_log=False)
        await uvicorn.Server(config).serve()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--real", action="store_true", help="Use local Ollama and three sandboxed ghost processes.")
    mode.add_argument(
        "--scene",
        choices=(
            "invitation",
            "tombstone",
            "all-closed",
            "refused",
            "partial",
            "unknown",
            "unreadable",
            "day-limit",
            "visitor-limit",
            "failed",
            "book-failure",
        ),
        default="",
        help="Choose Yet to Come for dinner to read a chapter (partial gives 5 of 7). "
        "Add a letter to see the believer. Open /replay for the scripted recording.",
    )
    args = parser.parse_args()
    with suppress(KeyboardInterrupt):
        asyncio.run(serve(real=args.real, scene=args.scene))

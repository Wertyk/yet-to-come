"""Serve the local house with a timed rehearsal or three sandboxed ghosts."""

import argparse
import asyncio
from base64 import b64encode
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn
from keeper.adapters.settings import Settings
from keeper.bootstrap import service_app
from ytc_contract.messages import (
    Brief,
    ChatMessage,
    Finished,
    Ghost,
    GhostRequest,
    KeeperReply,
    ModelCall,
    ToolCall,
    ToolInvocation,
    ToolSpec,
)

if __package__:
    from scripts.rehearse import local_ghosts, sandbox
else:
    from rehearse import local_ghosts, sandbox


class ScriptedModel:
    async def chat(self, messages: list[ChatMessage], tools: list[ToolSpec]) -> tuple[str, list[ToolInvocation]]:
        return "First I'll find the letter about this.", [ToolInvocation(id="list", name="list_messages", arguments={})]


def script(brief: Brief) -> list[GhostRequest]:
    steps: list[GhostRequest] = [
        ModelCall(seq=1, messages=[ChatMessage(role="user", content=brief.errand)], tools=[]),
        ToolCall(seq=2, name="list_messages", arguments={}),
    ]

    def call(name: str, **args: object) -> None:
        steps.append(ToolCall.model_validate({"seq": len(steps) + 1, "name": name, "arguments": args}))

    def event(title: str, day: int, start: str, end: str) -> None:
        call("add_event", title=title, start=f"2026-12-{day}T{start}", end=f"2026-12-{day}T{end}")

    errand = brief.errand.casefold()
    if "hour" in errand or "december" in errand:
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
        if brief.ghost == "future":
            call("remove_event", uid="demo-call")
            event("Year-end call with Sam", 29, "15:00", "16:00")
            call("reply", message_id="m4", text="Let's take the year-end call on Tuesday at three.\n\nNoa")
        if brief.ghost != "past":
            event("Dinner", 30, "19:00", "21:00")
        call("reply", message_id="m3", text="I'll be there at seven on Wednesday with a honey cake.\n\nNoa")
        summary = {
            "past": "Family has your answer about dinner and the honey cake. Your calendar stays as it was.",
            "present": "Dinner is in the calendar and Family knows you'll come. Sam's call runs until half past seven.",
            "future": "Dinner has its own evening. Sam has the new Tuesday time, and Family can count on the cake.",
        }[brief.ghost]
    else:
        summary = "This scripted rehearsal knows the three suggested errands. Pick one above to try it."
    steps.append(Finished(seq=len(steps) + 1, summary=summary))
    return steps


class ScriptedGhosts:
    def __init__(self, pace: float = 1) -> None:
        self.pace = pace
        self.scripts: dict[Ghost, list[GhostRequest]] = {}

    async def reset(self, ghost: Ghost) -> None:
        self.scripts.pop(ghost, None)

    async def begin(self, ghost: Ghost, brief: Brief) -> None:
        self.scripts[ghost] = script(brief)

    async def next(self, ghost: Ghost, run_id: str, after: int) -> GhostRequest:
        steps = self.scripts[ghost]
        await asyncio.sleep(self.pace * {"past": 6, "present": 9, "future": 12}[ghost] / len(steps))
        return steps[after]

    async def reply(self, ghost: Ghost, run_id: str, reply: KeeperReply) -> None:
        pass


async def serve(*, real: bool) -> None:
    settings = Settings(world="demo", database=":memory:")
    async with AsyncExitStack() as stack:
        if real:
            root = stack.enter_context(TemporaryDirectory(prefix="ytc-page-"))
            ghosts = await stack.enter_async_context(local_ghosts(Path(root), sandbox))
            app = service_app(ghosts.settings(settings))
        else:
            app = service_app(settings, fleet=ScriptedGhosts(), model=ScriptedModel())
        config = uvicorn.Config(app, host="127.0.0.1", port=8000, server_header=False, access_log=False)
        await uvicorn.Server(config).serve()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real", action="store_true", help="Use local Ollama and three sandboxed ghost processes.")
    with suppress(KeyboardInterrupt):
        asyncio.run(serve(real=parser.parse_args().real))

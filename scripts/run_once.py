"""Run one errand on the keeper with its connected services and sealed ghosts."""

import argparse
import asyncio
import json
import logging
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Literal

import httpx
from keeper.adapters.settings import connected_settings
from keeper.adapters.sqlite import DatabaseOwned
from keeper.adapters.web.app import frames
from keeper.adapters.web.events import Events
from keeper.adapters.web.recording import INCOMPLETE, Recording, RecordingError, check_addresses
from keeper.adapters.web.views import View, Views
from keeper.application.driver import Driver
from keeper.application.errors import DeliveryUnknown, current_run
from keeper.application.ports import MailboxWriter
from keeper.bootstrap import keeper, public_views
from keeper.domain.effects import ReplyEmail, SendEmail
from ytc_contract.messages import Ghost

if __package__:
    from scripts.rehearse import run_errand, show_result
else:
    from rehearse import run_errand, show_result


class DropFirstAnswer:
    def __init__(self, post: MailboxWriter) -> None:
        self.post = post
        self.dropped = False

    def receipt(self, mid: str) -> str:
        if not self.dropped:
            self.dropped = True
            raise DeliveryUnknown("The first delivery receipt was lost.")
        return mid

    async def send(self, email: SendEmail, label: str) -> str:
        return self.receipt(await self.post.send(email, label))

    async def reply(self, email: ReplyEmail, label: str) -> str:
        return self.receipt(await self.post.reply(email, label))


type Stage = Literal["ready", "verified"]


async def capture(lines: AsyncIterator[str], recording: Recording, *, until: Stage) -> None:
    kind = ""
    async for line in lines:
        if line.startswith("event: "):
            kind = line[7:]
        if not line.startswith("data: "):
            continue
        data = json.loads(line[6:])
        if kind == "snapshot" and until == "verified":
            # The three windows are final at ready. Only the run changes after a choice.
            del data["ghosts"]
            kind = "run"
        recording.add(kind, data)
        if kind == "ghost":
            continue
        if data["status"] == "failed":
            break
        if until == "ready":
            if data["status"] == "ready" and data["commit"] is None:
                return
        elif not (commit := data["commit"]) or commit["phase"] == "unreadable":
            break
        elif commit["phase"] == "verified":
            return
    raise RecordingError(INCOMPLETE)


async def record_local(
    service: Driver, run_id: str, ghost: Ghost, events: Events, views: Views, recording: Recording
) -> None:
    signal = events.subscribe(run_id)
    if signal is None:
        raise RecordingError("No recording window is available.")

    async def read() -> View:
        return views.run(
            await service.state(run_id), events.progress.get(run_id, {}), service.start_run.load.now.tzinfo
        )

    async def lines() -> AsyncIterator[str]:
        async for part in frames(signal, read):
            for line in part.splitlines():
                yield line

    source = lines()
    try:
        await capture(source, recording, until="ready")
        await service.choose(run_id, ghost)
        await capture(source, recording, until="verified")
    finally:
        events.unsubscribe(run_id, signal)
        # This command owns the driver. Even a refused, unreadable comparison has a chapter.
        await service.wait(run_id)
        await service.wait_book(run_id)


async def record_service(errand: str, ghost: Ghost, recording: Recording, invitation: str) -> None:
    # A running keeper owns the database. Subscribe to its actual page stream over loopback.
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8080", trust_env=False, timeout=660) as client:
        if invitation:
            client.cookies.set("ytc_invitation", invitation)
        response = await client.post("/api/runs", json={"errand": errand})
        if response.status_code != 201:
            raise RecordingError("The keeper could not start the recording. Check its slot and daily limits.")
        run_id = response.json()["run_id"]
        path = "/api/runs/" + run_id

        async def watch(until: Stage) -> None:
            async with client.stream("GET", path + "/events") as stream:
                if stream.status_code != 200:
                    raise RecordingError("The keeper could not open a recording window.")
                await capture(stream.aiter_lines(), recording, until=until)

        with current_run.set(run_id):
            await watch("ready")
            response = await client.post(path + "/choose", json={"ghost": ghost})
            if response.status_code != 202:
                raise RecordingError("The keeper could not choose this future. No recording was saved.")
            await watch("verified")


async def run(args: argparse.Namespace) -> None:
    settings = connected_settings()
    if args.record:
        check_addresses(args.errand, settings)
    events = Events()
    recording = Recording(settings.model_name) if args.record else None
    try:
        async with keeper(settings, events=events, recover=args.look_again is None) as service:
            if args.look_again is not None:
                await service.look_again(args.look_again)
                show_result(await service.wait(args.look_again), args.json)
                await service.wait_book(args.look_again)
                return
            await asyncio.gather(*service.tasks.values())
            if args.drop_first_answer:
                service.commit.post = DropFirstAnswer(service.commit.post)
            if recording:
                run_id = await service.start(args.errand)
                await record_local(service, run_id, args.choose, events, public_views(settings), recording)
                recording.save(args.record, settings)
                if args.json:
                    show_result(await service.state(run_id), args.json)
            else:
                await run_errand(service, args)
    except DatabaseOwned:
        if not recording or args.json or args.drop_first_answer:
            raise
        await record_service(args.errand, args.choose, recording, settings.invitation)
        recording.save(args.record, settings)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("errand", nargs="?")
    mode.add_argument(
        "--look-again", metavar="RUN_ID", help="finish the writes that were never tried and compare again"
    )
    parser.add_argument("--letter")
    parser.add_argument("--choose", choices=("past", "present", "future"))
    parser.add_argument("--json", type=Path)
    parser.add_argument("--record", type=Path, metavar="FILE", help="Save the public events of a chosen run.")
    parser.add_argument("--drop-first-answer", action="store_true")
    args = parser.parse_args(argv)
    if args.look_again is not None and (args.letter is not None or args.choose or args.drop_first_answer):
        parser.error("--letter, --choose and --drop-first-answer require an errand")
    if args.record and (args.letter is not None or not args.choose):
        parser.error("--record needs --choose and an errand without a visitor's letter")
    return args


def main(argv: Sequence[str] | None = None) -> None:
    logging.basicConfig(level=logging.WARNING)
    args = parse_args(argv)
    try:
        asyncio.run(run(args))
    except RecordingError as error:
        raise SystemExit(str(error)) from None
    except httpx.HTTPError:
        raise SystemExit("The keeper connection was interrupted. No recording was saved.") from None
    except DatabaseOwned:
        guidance = (
            "read the comparison status with GET /api/runs/{id}"
            if args.look_again
            else "use POST /api/runs and POST /api/runs/{id}/choose"
        )
        raise SystemExit(f"The keeper service owns the database, so {guidance}.") from None


if __name__ == "__main__":
    main()

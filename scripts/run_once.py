"""Run one errand on the keeper with its connected services and sealed ghosts."""

import argparse
import asyncio
import logging
from collections.abc import Sequence
from pathlib import Path

from keeper.adapters.settings import connected_settings
from keeper.adapters.sqlite import DatabaseOwned
from keeper.application.errors import DeliveryUnknown
from keeper.application.ports import MailboxWriter
from keeper.bootstrap import keeper
from keeper.domain.effects import ReplyEmail, SendEmail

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


async def run(args: argparse.Namespace) -> None:
    async with keeper(connected_settings(), recover=args.look_again is None) as service:
        if args.look_again is not None:
            await service.look_again(args.look_again)
            show_result(await service.wait(args.look_again), args.json)
            return
        await asyncio.gather(*service.tasks.values())
        if args.drop_first_answer:
            service.commit.post = DropFirstAnswer(service.commit.post)
        await run_errand(service, args)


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
    parser.add_argument("--drop-first-answer", action="store_true")
    args = parser.parse_args(argv)
    if args.look_again is not None and (args.letter is not None or args.choose or args.drop_first_answer):
        parser.error("--letter, --choose and --drop-first-answer require an errand")
    return args


def main(argv: Sequence[str] | None = None) -> None:
    logging.basicConfig(level=logging.WARNING)
    args = parse_args(argv)
    try:
        asyncio.run(run(args))
    except DatabaseOwned:
        guidance = (
            "read the comparison status with GET /api/runs/{id}"
            if args.look_again
            else "use POST /api/runs and POST /api/runs/{id}/choose"
        )
        raise SystemExit(f"The keeper service owns the database, so {guidance}.") from None


if __name__ == "__main__":
    main()

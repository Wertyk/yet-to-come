"""Run one errand on the keeper with its connected services and sealed ghosts."""

import argparse
import asyncio
from pathlib import Path

from keeper.adapters.settings import connected_settings
from keeper.application.errors import DeliveryUnknown
from keeper.application.ports import MailboxWriter
from keeper.bootstrap import keeper
from keeper.domain.effects import ReplyEmail, SendEmail

if __package__:
    from scripts.rehearse import run_errand
else:
    from rehearse import run_errand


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
    async with keeper(connected_settings()) as service:
        await asyncio.gather(*service.tasks.values())
        if args.drop_first_answer:
            service.commit.post = DropFirstAnswer(service.commit.post)
        await run_errand(service, args)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("errand")
    parser.add_argument("--letter")
    parser.add_argument("--choose", choices=("past", "present", "future"))
    parser.add_argument("--json", type=Path)
    parser.add_argument("--drop-first-answer", action="store_true")
    asyncio.run(run(parser.parse_args()))

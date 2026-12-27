import asyncio
from collections.abc import Callable, Mapping
from datetime import tzinfo
from hashlib import sha1

from keeper.application.ports import Chapter, FileReader, FileWriter, Run
from keeper.domain.book import PAGES, Life, chapter


def documents(
    run: Run, addresses: Mapping[str, str], zone: tzinfo | None = None, *, name_inboxes: Callable[[str], str] = str
) -> dict[str, str]:
    commit = run.claimed()
    lives = tuple(
        Life(
            f.ghost, f.status == "finished", name_inboxes(f.summary), f.effects, f.verdict, f.seed_events, f.predictions
        )
        for f in run.futures
    )
    return chapter(name_inboxes(run.errand), lives, commit.ghost, commit.outcomes, addresses, zone)


class WriteBook:
    def __init__(
        self,
        writer: Callable[[str], FileWriter],
        reader: Callable[[str], FileReader],
        addresses: Mapping[str, str],
        zone: tzinfo | None = None,
        *,
        name_inboxes: Callable[[str], str] = str,
    ) -> None:
        self.writer = writer
        self.reader = reader
        self.addresses = addresses
        self.zone = zone
        self.name_inboxes = name_inboxes

    @staticmethod
    def chapter_for(run: Run) -> Chapter | None:
        if run.letter is not None or not run.commit or run.commit.phase not in {"verified", "unreadable"}:
            return None
        return run.chapter

    async def __call__(self, run: Run) -> None:
        if not (entry := self.chapter_for(run)):
            return
        folder = entry.folder(run.id)
        files = await asyncio.to_thread(documents, run, self.addresses, self.zone, name_inboxes=self.name_inboxes)
        writer = self.writer(folder)
        # A lost receipt or a shutdown after upload should not create another Box version.
        existing = {f.path: f.sha1.casefold() for f in await self.reader(folder).files()}
        for name, text in files.items():
            content = text.encode("utf-8")
            if existing.get(name) != sha1(content, usedforsecurity=False).hexdigest():
                await writer.put(name, content)

    async def read(self, run: Run) -> dict[str, str]:
        entry = self.chapter_for(run)
        if not entry or entry.status != "written":
            raise ValueError("No chapter is available.")
        reader = self.reader(entry.folder(run.id))
        await reader.files()
        contents = await asyncio.gather(*(reader.read(name) for name in PAGES))
        return {name: data.decode("utf-8") for name, data in zip(PAGES, contents, strict=True)}

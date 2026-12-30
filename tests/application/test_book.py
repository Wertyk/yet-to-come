import asyncio
from dataclasses import replace

import pytest
from keeper.adapters.web.views import Views
from keeper.application.ports import Event, FileWriter, Run
from keeper.application.write_book import WriteBook, documents
from keeper.domain.book import PAGES
from keeper.domain.judge import Flag, FlagKind, Verdict
from keeper.domain.prophecy import SentMessage
from keeper.domain.world import StoredFile

from tests.application.fakes import FAMILY, OWNER, Desk, MemoryFiles, MemoryFileWriter, tool
from tests.application.test_driver import driver
from tests.timing import HANG_TIMEOUT


@pytest.mark.parametrize("kind", list(FlagKind))
async def test_every_flag_has_a_label_in_the_book_and_window(desk: Desk, kind: FlagKind) -> None:
    addresses = {"owner": OWNER, "family": FAMILY, "work": "work@test.example"}
    run = await desk.dream()
    await desk.commit(run.id, "past")
    flag = Flag(kind, "Dinner at 2026-12-30T19:00:00-05:00")
    future = replace(run.future("past"), verdict=Verdict((flag,)))
    saved = replace(desk.repo.runs[run.id], futures=(future,))
    page = documents(saved, addresses)["past.md"]
    assert page.split("## Flags")[1].strip().startswith("- ")
    (label,) = Views(addresses).run(saved, {})["ghosts"]["past"]["flags"]
    assert label["text"].strip()


@pytest.mark.parametrize("writes_first", [True, False])
@pytest.mark.parametrize("foreign", [(), (None,), ("ytc-unknown",)])
async def test_two_unreadable_runs_keep_their_own_mail_and_chapters(
    desk: Desk, foreign: tuple[str | None, ...], *, writes_first: bool
) -> None:
    work = "sam@work.example"
    desk.allowed |= {work}
    desk.live.allowed = desk.allowed
    desk.commit = desk.commit_with(desk.allowed)
    service = driver(desk)
    service.book = WriteBook(desk.writer_of, desk.files_of, {"owner": OWNER, "family": FAMILY, "work": work})
    a = await desk.dream(
        [
            tool(1, "save_file", path="note", content_b64="eA=="),
            tool(2, "send_email", to=[work], subject="One", text="First."),
            tool(3, "send_email", to=[work], subject="Two", text="Second."),
        ]
    )
    b = await desk.dream([tool(1, "send_email", to=[FAMILY], subject="Dinner", text="Yes.")])
    desk.faults.script["put note"].append("before")
    async with service:
        for run in (a, b):
            desk.files_of(run.id).offline = True
            await service.choose(run.id, "past")
            commit = (await service.wait(run.id)).claimed()
            await service.wait_book(run.id)
            assert commit.phase == "unreadable"
            assert commit.needs_writes() == (run is a)
            desk.files_of(run.id).offline = False
        assert len(desk.mail.sent) == 1
        for label in foreign:
            desk.mail.sent.append((desk.clock.now(), SentMessage("extra", (OWNER,), "Elsewhere", "Hi", label)))
        for run in (a, b) if writes_first else (b, a):
            await service.look_again(run.id)
            await service.wait(run.id)
            await service.wait_book(run.id)
            saved = await service.state(run.id)
            outcomes = saved.claimed().outcomes
            assert outcomes
            assert all(o.came_true for o in outcomes[:-1])
            last = outcomes[-1]
            assert last.letters_observed == (2 if run is a else 1) + len(foreign)
            assert last.came_true == (not foreign)
            assert (FAMILY if run is a else work) not in last.seen
            chapter = (await service.book.read(saved))["prophecy.md"]
            assert ("Work" if run is a else "Family") in chapter
            assert ("Family" if run is a else "Work") not in chapter
            assert ("1 unexpected letter went to You." in chapter) == bool(foreign)
        assert len(desk.mail.sent) == 3 + len(foreign)


@pytest.mark.parametrize("failures", [1, 2, 3])
async def test_book_failure_changes_nothing_else(desk: Desk, caplog: pytest.LogCaptureFixture, failures: int) -> None:
    service = driver(desk)
    run = await desk.dream([tool(1, "reply", message_id="m1", text="Private message here.")])
    files = MemoryFiles("chapter", desk.trace)
    attempts = []
    notifications = []

    class Watcher:
        async def publish(self, run_id: str, event: Event) -> None:
            chapter = desk.repo.runs[run_id].chapter
            if event.kind == "run.updated" and chapter:
                notifications.append((run_id, chapter.status))

    desk.commit.events = Watcher()

    def store(folder: str) -> FileWriter:
        attempts.append(folder)
        if len(attempts) <= failures:
            raise ConnectionError("Private message here.")
        return MemoryFileWriter(files, desk.faults)

    service.book = WriteBook(store, lambda _: files, {"owner": OWNER, "family": FAMILY, "work": "work@test.example"})
    async with service:
        await service.choose(run.id, "past")
        result = await service.wait(run.id)
        await service.wait_book(run.id)
        final = await service.state(run.id)
        assert not await desk.repo.unfinished_commit()
        assert final.errand == run.errand
        assert final.futures == run.futures
        assert final.commit == result.commit
        assert final.claimed().phase == "verified"
        assert len(attempts) == min(failures + 1, 3)
        assert len(desk.clock.sleeps) == min(failures, 2)
        assert all(t > 0 for t in desk.clock.sleeps)
        assert len(desk.mail.sent) == 1
        assert len(caplog.records) == int(failures == 3)
        assert "Private message" not in caplog.text
        assert final.chapter
        assert final.chapter.status == ("failed" if failures == 3 else "written")
        assert notifications[-1] == (run.id, final.chapter.status)


async def test_book_skips_unchanged_files_and_waits_for_the_comparison(desk: Desk) -> None:
    run = await desk.dream()
    await desk.commit.claim(run.id, "past")
    await desk.commit.prepare(run.id)
    await desk.repo.mark_unreadable(run.id)
    saved = desk.repo.runs[run.id]
    assert saved.chapter
    files = desk.files_of(saved.chapter.folder(run.id))
    book = WriteBook(desk.writer_of, desk.files_of, {"owner": OWNER, "family": FAMILY, "work": "work@test.example"})
    await book(saved)
    assert set(files.contents) == set(PAGES)
    with pytest.raises(ValueError, match="No chapter"):
        await book.read(saved)
    desk.faults.calls.clear()
    del files.contents["past.md"]
    files.contents["prophecy.md"] = b"Earlier comparison"
    await book(saved)
    assert desk.faults.calls == ["put past.md", "put prophecy.md"]

    await desk.repo.reopen_comparison(run.id)
    checking = desk.repo.runs[run.id]
    assert checking.chapter
    assert checking.claimed().phase == "verifying"
    desk.trace.clear()
    await book(checking)
    assert desk.trace == []


async def test_book_never_holds_the_slot(desk: Desk) -> None:
    service = driver(desk)
    entered, release = asyncio.Event(), asyncio.Event()
    run = await desk.dream()
    later = await desk.dream()

    class Held(MemoryFileWriter):
        async def put(self, path: str, content: bytes) -> StoredFile:
            entered.set()
            await release.wait()
            return await super().put(path, content)

    files = MemoryFiles("book", desk.trace)
    service.book = WriteBook(
        lambda _: Held(files, desk.faults),
        lambda _: files,
        {"owner": OWNER, "family": FAMILY, "work": "work@test.example"},
    )
    async with asyncio.timeout(HANG_TIMEOUT), service:
        await service.choose(run.id, "past")
        await entered.wait()
        await service.choose(later.id, "present")
        assert (await service.wait(later.id)).claimed().phase == "verified"
        release.set()
        await service.wait_book(run.id)
        assert (await service.state(run.id)).futures == run.futures


@pytest.mark.parametrize("in_flight", [False, True])
async def test_unreadable_is_a_chapter_and_look_again_replaces_it(desk: Desk, *, in_flight: bool) -> None:
    service = driver(desk)
    run = await desk.dream([tool(1, "reply", message_id="m1", text="Yes.")])
    files = MemoryFiles("book", desk.trace)
    entered, release = asyncio.Event(), asyncio.Event()
    started = []
    versions = []

    class SlowChapter(WriteBook):
        async def __call__(self, run: Run) -> None:
            started.append(run.chapter)
            entered.set()
            await release.wait()
            await super().__call__(run)
            versions.append(files.contents["prophecy.md"])

    service.book = SlowChapter(
        lambda _: MemoryFileWriter(files, desk.faults),
        lambda _: files,
        {"owner": OWNER, "family": FAMILY, "work": "work@test.example"},
    )
    desk.files_of(run.id).offline = True
    async with asyncio.timeout(HANG_TIMEOUT), service:
        await service.choose(run.id, "past")
        await service.wait(run.id)
        await entered.wait()
        if not in_flight:
            release.set()
            await service.wait_book(run.id)
            assert b"could not read" in files.contents["prophecy.md"]
        desk.files_of(run.id).offline = False
        await service.look_again(run.id)
        assert (await service.wait(run.id)).claimed().phase == "verified"
        if in_flight:
            assert len(started) == 1
        release.set()
        await service.wait_book(run.id)
        assert len(versions) == 2
        assert b"could not read" in versions[0]
        assert b"Nothing else left" in versions[0]
        assert files.contents["prophecy.md"] == versions[1]
        assert b"2 of 2" in files.contents["prophecy.md"]
        assert b"could not read" not in files.contents["prophecy.md"]
        chapter = (await service.state(run.id)).chapter
        assert chapter
        assert chapter.revision == 2
        assert chapter.status == "written"

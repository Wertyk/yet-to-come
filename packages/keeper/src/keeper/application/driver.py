import asyncio
import logging
from collections.abc import Coroutine
from datetime import timedelta
from typing import Self

from ytc_contract.messages import Ghost

from keeper.application.commit_future import CommitFuture
from keeper.application.errors import UNREAD_WORLD, FutureClosed, WorldChanged, current_run, warn_attempt
from keeper.application.live_futures import LiveFutures
from keeper.application.personas import persona
from keeper.application.ports import Commit, Event, Run, RunReader, RunRepository, StartedRun
from keeper.application.start_run import StartRun
from keeper.application.write_book import WriteBook
from keeper.domain.choices import Choice


class Driver:
    def __init__(
        self,
        start: StartRun,
        live: LiveFutures,
        commit: CommitFuture,
        runs: RunReader,
        repository: RunRepository,
        owner_name: str,
        history: tuple[Choice, ...],
        *,
        learn: bool,
        recover: bool = True,
        book: WriteBook | None = None,
    ) -> None:
        self.start_run = start
        self.live = live
        self.commit = commit
        self.runs = runs
        self.repository = repository
        self.owner_name = owner_name
        self.history = history
        self.learn = learn
        self.recover = recover
        self.book = book
        self._book_updates: set[str] = set()
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.handovers: set[asyncio.Task[object]] = set()
        self.lock = asyncio.Lock()
        self.preflights: dict[str, asyncio.Future[WorldChanged | None]] = {}

    async def __aenter__(self) -> Self:
        if not self.recover:
            return self
        for run_id in await self.runs.dreaming_runs():
            if (await self.state(run_id)).believer_status == "working":
                await self.repository.finish_believer(run_id, None)
            else:
                await self.repository.finish_run(run_id, "failed")
        if self.book:
            for run_id in await self.runs.pending_books():
                self._queue_book(run_id)
        if run_id := await self.runs.unfinished_commit():
            self._spawn(run_id, self._execute(run_id))
        return self

    async def __aexit__(self, *exc: object) -> None:
        for handover in self.handovers:
            handover.cancel()
        await asyncio.gather(*self.handovers, return_exceptions=True)
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _spawn(self, run_id: str, work: Coroutine[object, object, None], *, suffix: str = "") -> None:
        key = run_id + suffix
        with current_run.set(run_id):
            task = asyncio.create_task(work)
        self.tasks[key] = task

        def ended(done: asyncio.Task[None]) -> None:
            if self.tasks.get(key) is done:
                del self.tasks[key]
            if not done.cancelled() and (error := done.exception()) is not None:
                warn_attempt(run_id, "finish run", error)

        task.add_done_callback(ended)

    async def _handover[T](self, work: Coroutine[object, object, T]) -> T:
        handover = asyncio.create_task(work)
        self.handovers.add(handover)
        handover.add_done_callback(self.handovers.discard)
        try:
            return await asyncio.shield(handover)
        except asyncio.CancelledError:
            await asyncio.shield(handover)
            raise

    async def start(self, errand: str, letter: str | None = None, visitor: bytes | None = None) -> str:
        return await self._handover(self._begin_run(errand, letter, visitor))

    async def _begin_run(self, errand: str, letter: str | None, visitor: bytes | None) -> str:
        history = self.history
        if self.learn:
            history = (*history, *await self.repository.recent_choices())[-10:]
        run = await self.start_run(errand, letter, visitor)
        ghosts: tuple[Ghost, ...] = ("past", "present", "future")
        personas = {g: persona(g, history, self.owner_name) for g in ghosts}

        async def dream() -> None:
            await self.live(run, personas, history, self.owner_name)

        self._spawn(run.id, dream())
        return run.id

    async def believe(self, run_id: str, visitor: bytes | None = None) -> None:
        await self._handover(self._begin_rehearsal(run_id, visitor))

    async def _begin_rehearsal(self, run_id: str, visitor: bytes | None) -> None:
        run = await self.repository.reserve_believer(run_id, visitor)

        async def rehearse() -> None:
            future = None
            try:
                await self.live.events.publish(run_id, Event("run.updated"))
                world = await self.start_run.load(run.letter)
                future = await self.live.rehearse(StartedRun(run.id, run.errand, world), self.owner_name)
            finally:
                await self.repository.finish_believer(run_id, future)
                await self.live.events.publish(run_id, Event("run.finished"))

        self._spawn(run_id, rehearse(), suffix=":believer")

    async def state(self, run_id: str) -> Run:
        run = await self.runs.get_run(run_id)
        if run is None:
            raise FutureClosed("Choose an existing run.")
        return run

    async def wait(self, run_id: str) -> Run:
        for key in (run_id, run_id + ":believer"):
            if task := self.tasks.get(key):
                await asyncio.shield(task)
        return await self.state(run_id)

    async def choose(
        self, run_id: str, ghost: Ghost, visitor: bytes | None = None, *, preflight_wait: float | None = None
    ) -> Commit:
        # A disconnect cannot separate the durable claim from starting its driver.
        prepared = await self._handover(self._begin_choice(run_id, ghost, visitor))
        if prepared is not None:
            # Return a durable claim to the page if preflight is slow. The same worker will publish
            # either the release notice or the transition to writing. No waiter can cancel its check.
            done, _ = await asyncio.wait((prepared,), timeout=preflight_wait)
            if done and (refusal := prepared.result()):
                raise refusal
        run = await self.state(run_id)
        if run.commit is None and run.choice_notice:
            raise WorldChanged(run.choice_notice)
        return run.claimed()

    async def _begin_choice(
        self, run_id: str, ghost: Ghost, visitor: bytes | None = None
    ) -> asyncio.Future[WorldChanged | None] | None:
        async with self.lock:
            if pending := self.preflights.get(run_id):
                return pending
            if not await self.commit.claim(run_id, ghost, visitor):
                return None
            prepared = asyncio.Future[WorldChanged | None]()
            self.preflights[run_id] = prepared
            self._spawn(run_id, self._execute(run_id, prepared))
            return prepared

    async def look_again(self, run_id: str) -> Commit:
        return await self._handover(self._begin_look_again(run_id))

    async def _begin_look_again(self, run_id: str) -> Commit:
        async with self.lock:
            state = (await self.state(run_id)).claimed()
            if state.phase == "unreadable":
                await self.repository.reopen_comparison(run_id)
                await self.commit.events.publish(run_id, Event("run.updated"))
            elif state.phase not in {"claimed", "writing", "verifying"} or run_id in self.tasks:
                return state
            self._spawn(run_id, self._execute(run_id))
            return (await self.state(run_id)).claimed()

    async def _execute(self, run_id: str, prepared: asyncio.Future[WorldChanged | None] | None = None) -> None:
        clock = self.commit.clock
        pauses = iter((5, 15, 30, 60))
        try:
            budget = timedelta(minutes=10)
            deadline = clock.now() + budget
            remaining = budget.total_seconds()
            last_attempt = False
            while remaining > 0:
                action = "prepare"
                try:
                    async with asyncio.timeout(remaining):
                        await self.commit.prepare(run_id)
                        if prepared and not prepared.done():
                            prepared.set_result(None)
                        action = "resume"
                        await self.commit.resume(run_id)
                    self._queue_book(run_id)
                    return
                except WorldChanged as error:
                    if prepared and not prepared.done():
                        prepared.set_result(error)
                    return
                except Exception as error:
                    warn_attempt(run_id, action, error)
                    if prepared and not prepared.done():
                        prepared.set_result(None)
                    remaining = (deadline - clock.now()).total_seconds()
                    if remaining > 0:
                        await self.commit.sleep(min(next(pauses, 300), remaining))
                    now = clock.now()
                    remaining = (deadline - now).total_seconds()
                    # Allow a second of timer jitter when distinguishing a suspension from a normal timeout.
                    if not last_attempt and remaining < -1:
                        last_attempt = True
                        # Hours passed while suspended. Make one full attempt after waking.
                        remaining = budget.total_seconds()
                        deadline = now
            if (await self.state(run_id)).claimed().phase == "claimed":
                await self.repository.release_claim(run_id, UNREAD_WORLD)
            else:
                await self.repository.mark_unreadable(run_id)
                self._queue_book(run_id)
        finally:
            await self.commit.events.publish(run_id, Event("run.updated"))
            self.preflights.pop(run_id, None)
            if prepared and not prepared.done():
                prepared.set_result(None)

    def _queue_book(self, run_id: str) -> None:
        if self.book is None:
            return
        self._book_updates.add(run_id)
        task = self.tasks.get(run_id + ":book")
        if not task or task.done():
            self._spawn(run_id, self._write_chapters(run_id, self.book), suffix=":book")

    async def wait_book(self, run_id: str) -> None:
        if task := self.tasks.get(run_id + ":book"):
            await asyncio.shield(task)

    async def _write_chapters(self, run_id: str, book: WriteBook) -> None:
        # Look again can finish while the older chapter is in flight. Serialize just this folder.
        while run_id in self._book_updates:
            self._book_updates.discard(run_id)
            run = await self.state(run_id)
            chapter = book.chapter_for(run)
            if not chapter or chapter.status == "written":
                continue
            written = False
            for pause in (0, 2, 5):
                if pause:
                    await self.commit.sleep(pause)
                try:
                    await book(run)
                except Exception:
                    # Only the final failure is reported. Service errors may contain private text.
                    written = False
                else:
                    written = True
                    break
            if not written:
                logging.getLogger(__name__).warning(
                    "Could not write a chapter of the Book of Futures after three attempts."
                )
            await self.repository.finish_book(run_id, chapter.revision, written=written)
            await self.commit.events.publish(run_id, Event("run.updated"))

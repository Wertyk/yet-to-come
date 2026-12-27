import asyncio
import logging
from collections.abc import Coroutine
from datetime import timedelta
from typing import Self

from ytc_contract.messages import Ghost

from keeper.application.commit_future import CommitFuture
from keeper.application.errors import FutureClosed, ReadFailure, WorldChanged
from keeper.application.live_futures import LiveFutures
from keeper.application.personas import persona
from keeper.application.ports import Commit, Run, RunReader, RunRepository
from keeper.application.start_run import StartRun
from keeper.domain.choices import Choice

_LOG = logging.getLogger(__name__)


def _warn_attempt(run_id: str, action: str, error: BaseException) -> None:
    seen: set[int] = set()
    while id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, ReadFailure):
            _LOG.warning(
                "Run %s %s failed: %s, operation=%s, HTTP status=%s",
                run_id,
                action,
                type(error).__name__,
                error.operation,
                error.status,
            )
            return
        cause = error.__cause__ or error.__context__
        if cause is None:
            break
        error = cause
    _LOG.warning("Run %s %s failed: %s", run_id, action, type(error).__name__)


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
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.lock = asyncio.Lock()
        self.preflights: dict[str, asyncio.Future[WorldChanged | None]] = {}

    async def __aenter__(self) -> Self:
        if not self.recover:
            return self
        for run_id in await self.runs.dreaming_runs():
            await self.repository.finish_run(run_id, "failed")
        if run_id := await self.runs.unfinished_commit():
            self._spawn(run_id, self._execute(run_id))
        return self

    async def __aexit__(self, *exc: object) -> None:
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _spawn(self, run_id: str, work: Coroutine[object, object, None]) -> None:
        task = asyncio.create_task(work)
        self.tasks[run_id] = task

        def ended(done: asyncio.Task[None]) -> None:
            if self.tasks.get(run_id) is done:
                del self.tasks[run_id]
            if not done.cancelled() and (error := done.exception()) is not None:
                done.get_loop().call_exception_handler({"message": "Run task failed", "exception": error})

        task.add_done_callback(ended)

    async def start(self, errand: str, letter: str | None = None) -> str:
        history = self.history
        if self.learn:
            history = (*history, *await self.repository.recent_choices())[-10:]
        run = await self.start_run(errand, letter)
        ghosts: tuple[Ghost, ...] = ("past", "present", "future")
        personas = {g: persona(g, history, self.owner_name) for g in ghosts}

        async def dream() -> None:
            await self.live(run, personas, history, self.owner_name)

        self._spawn(run.id, dream())
        return run.id

    async def state(self, run_id: str) -> Run:
        run = await self.runs.get_run(run_id)
        if run is None:
            raise FutureClosed("Choose an existing run.")
        return run

    async def wait(self, run_id: str) -> Run:
        if task := self.tasks.get(run_id):
            await asyncio.shield(task)
        return await self.state(run_id)

    async def choose(self, run_id: str, ghost: Ghost) -> Commit:
        # A disconnect cannot separate the durable claim from starting its driver.
        claim = asyncio.create_task(self._begin_choice(run_id, ghost))
        try:
            prepared = await asyncio.shield(claim)
        except asyncio.CancelledError:
            await claim
            raise
        if prepared is not None:
            refusal = await asyncio.shield(prepared)
            if refusal:
                raise refusal
        return (await self.state(run_id)).claimed()

    async def _begin_choice(self, run_id: str, ghost: Ghost) -> asyncio.Future[WorldChanged | None] | None:
        async with self.lock:
            if pending := self.preflights.get(run_id):
                return pending
            if not await self.commit.claim(run_id, ghost):
                return None
            prepared = asyncio.Future[WorldChanged | None]()
            self.preflights[run_id] = prepared
            self._spawn(run_id, self._execute(run_id, prepared))
            return prepared

    async def look_again(self, run_id: str) -> Commit:
        async with self.lock:
            state = (await self.state(run_id)).claimed()
            if state.phase == "unreadable":
                await self.repository.reopen_comparison(run_id)
            elif state.phase != "verifying" or run_id in self.tasks:
                return state
            self._spawn(run_id, self._execute(run_id))
            return (await self.state(run_id)).claimed()

    async def _execute(self, run_id: str, prepared: asyncio.Future[WorldChanged | None] | None = None) -> None:
        clock = self.commit.clock
        pauses = iter((5, 15, 30, 60))
        try:
            state = (await self.state(run_id)).claimed()
            deadline = (state.started_at or clock.now()) + timedelta(minutes=10)
            while (remaining := (deadline - clock.now()).total_seconds()) > 0:
                action = "prepare"
                try:
                    async with asyncio.timeout(remaining):
                        await self.commit.prepare(run_id)
                        if prepared and not prepared.done():
                            prepared.set_result(None)
                        action = "resume"
                        await self.commit.resume(run_id)
                    return
                except WorldChanged as error:
                    if prepared and not prepared.done():
                        prepared.set_result(error)
                    return
                except Exception as error:
                    _warn_attempt(run_id, action, error)
                    if prepared and not prepared.done():
                        prepared.set_result(None)
                    remaining = (deadline - clock.now()).total_seconds()
                    if remaining > 0:
                        await self.commit.sleep(min(next(pauses, 300), remaining))
            if (await self.state(run_id)).claimed().phase == "claimed":
                await self.repository.release_claim(
                    run_id, "Nothing was done: the world could not be read. Choose again."
                )
            else:
                await self.repository.mark_unreadable(run_id)
        finally:
            self.preflights.pop(run_id, None)
            if prepared and not prepared.done():
                prepared.set_result(None)

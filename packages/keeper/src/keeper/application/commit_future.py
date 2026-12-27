from collections.abc import Awaitable, Callable
from dataclasses import replace

from ytc_contract.messages import Ghost

from keeper.application.errors import (
    UNREAD_WORLD,
    DeliveryRejected,
    DeliveryUnknown,
    FutureClosed,
    WorldChanged,
    warn_attempt,
)
from keeper.application.load_world import CALENDAR, LoadWorld
from keeper.application.ports import (
    CalendarCodec,
    Clock,
    Commit,
    ConditionalFileWriter,
    Event,
    EventSink,
    FileReader,
    FileWriter,
    Future,
    Line,
    MailboxReader,
    MailboxWriter,
    Run,
    RunReader,
    RunRepository,
    Step,
)
from keeper.application.verify_prophecy import VerifyProphecy, find_sent_letters
from keeper.domain.effects import CreateFolder, ReplyEmail, SendEmail, UpdateCalendar, UploadFile
from keeper.domain.prophecy import label_of
from keeper.domain.world import path_key


class _StaleStep(Exception):
    """Another driver already advanced this step."""


class CommitFuture:
    def __init__(
        self,
        runs: RunReader,
        repository: RunRepository,
        load: LoadWorld,
        mail: MailboxReader,
        post: MailboxWriter,
        files_of: Callable[[str], FileReader],
        writer_of: Callable[[str], FileWriter],
        calendar: CalendarCodec,
        verify: VerifyProphecy,
        events: EventSink,
        clock: Clock,
        sleep: Callable[[float], Awaitable[None]],
        allowed: frozenset[str],
    ) -> None:
        self.runs = runs
        self.repository = repository
        self.load = load
        self.mail = mail
        self.post = post
        self.files_of = files_of
        self.writer_of = writer_of
        self.calendar = calendar
        self.verify = verify
        self.events = events
        self.clock = clock
        self.sleep = sleep
        self.allowed = frozenset(address.casefold() for address in allowed)

    async def _run(self, run_id: str) -> Run:
        run = await self.runs.get_run(run_id)
        if run is None:
            raise FutureClosed("Choose a future of an existing run.")
        return run

    async def __call__(self, run_id: str, ghost: Ghost) -> Commit:
        if not await self.claim(run_id, ghost):
            return (await self._run(run_id)).claimed()
        await self.prepare(run_id, retry_reads=False)
        return await self.resume(run_id)

    async def claim(self, run_id: str, ghost: Ghost, visitor: bytes | None = None) -> bool:
        run = await self._run(run_id)
        if run.commit is not None:
            return False
        future = run.future(ghost)
        if run.status != "ready" or future.status != "finished" or future.verdict.closed:
            raise FutureClosed("Choose a finished, open future.")
        for effect in future.executable:
            if isinstance(effect, (SendEmail, ReplyEmail)) and not self.allowed.issuperset(effect.to):
                raise FutureClosed("Choose a future with only allowed recipients.")
        claimed = await self.repository.claim_commit(run_id, ghost, visitor)
        if claimed:
            await self.events.publish(run_id, Event("commit.claimed", ghost))
        return claimed

    async def prepare(self, run_id: str, *, retry_reads: bool = True) -> None:
        run = await self._run(run_id)
        if run.claimed().phase != "claimed":
            return
        future = run.future(run.claimed().ghost)
        try:
            world = await self.load()
            if world.fingerprint() != future.fingerprint:
                raise WorldChanged(
                    "The world changed after these futures were made, so nothing was done. Ask the ghosts again."
                )
            baseline = await self.mail.snapshot()
            paths = {path_key(e.path) for e in future.executable if isinstance(e, UploadFile)}
            calendar_source = None
            if any(isinstance(effect, UpdateCalendar) for effect in future.executable):
                paths.add(CALENDAR)
                calendar_source = (
                    world.calendar_source if world.calendar_source is not None else self.calendar.render(())
                )
            digests = tuple((path_key(f.path), f.sha1.casefold()) for f in world.files if path_key(f.path) in paths)
            baseline = replace(baseline, file_digests=digests)
            await self.repository.save_baseline(run_id, baseline, calendar_source)
            await self.events.publish(run_id, Event("commit.writing", future.ghost))
        except BaseException as error:
            if isinstance(error, WorldChanged) or not retry_reads:
                await self.repository.release_claim(
                    run_id,
                    str(error) if isinstance(error, WorldChanged) else UNREAD_WORLD,
                )
            raise

    async def resume(self, run_id: str) -> Commit:
        """Continue as the claim winner, or on startup after the previous keeper has stopped."""
        run = await self._run(run_id)
        commit = run.claimed()
        if commit.phase == "claimed":
            await self.prepare(run_id)
            commit = (await self._run(run_id)).claimed()
        if commit.phase == "verifying" and commit.needs_writes():
            # A previous keeper could reopen an unreadable commit directly into verification.
            await self.repository.reopen_comparison(run_id)
            commit = (await self._run(run_id)).claimed()
        if commit.phase in {"verified", "unreadable"}:
            return commit
        if commit.phase == "writing":
            try:
                await self._write_steps(run_id, run.future(commit.ghost), commit)
            except _StaleStep:
                return (await self._run(run_id)).claimed()
            await self.repository.finish_writes(run_id)
            await self.events.publish(run_id, Event("commit.verifying", commit.ghost))
        await self.verify(run_id)
        return (await self._run(run_id)).claimed()

    async def _write_steps(self, run_id: str, future: Future, commit: Commit) -> None:
        reader = self.files_of(run_id)
        writer = self.writer_of(run_id)
        source = commit.calendar_source
        # Replay the completed prefix so a restart never treats an intervening edit as our predecessor.
        digests = dict(commit.baseline.file_digests) if commit.baseline else {}
        for effect, step in zip(future.executable, commit.steps, strict=True):
            if step.status in {"unknown", "rejected"}:
                break
            if isinstance(effect, UpdateCalendar):
                if source is None:
                    # A v1 commit predates source snapshots. Preserve the existing destination if it was written.
                    existing = next((f for f in await reader.files() if path_key(f.path) == CALENDAR), None)
                    source = await reader.read(existing.path) if existing else (await self.load()).calendar_source
                    if source is None:
                        if future.seed_events:
                            if step.status == "done":
                                continue
                            stopped = replace(step, status="unknown")
                            await self._record(run_id, future.ghost, stopped, step)
                            break
                        source = self.calendar.render(())
                source = self.calendar.apply(source, effect.removed, effect.added)
                effect = UploadFile(effect.id, CALENDAR, source)
            previous_sha1 = None
            if isinstance(effect, UploadFile):
                key = path_key(effect.path)
                previous_sha1 = digests.get(key)
                digests[key] = effect.sha1
            if step.status == "done":
                continue
            if isinstance(effect, (SendEmail, ReplyEmail)):
                result = await self._letter(run_id, future.ghost, step, effect)
            else:
                result = await self._file(run_id, future.ghost, step, reader, writer, effect, previous_sha1)
            await self._record(run_id, future.ghost, result, replace(result, status="attempted"))
            if result.status != "done":
                break

    async def _record(self, run_id: str, ghost: Ghost, step: Step, expected: Step) -> None:
        if not await self.repository.save_step(run_id, step, expected):
            raise _StaleStep
        await self.events.publish(run_id, Event("commit.step", ghost, Line("effect", step.status), step.effect_id))

    async def _attempt(self, run_id: str, ghost: Ghost, step: Step, write: Callable[[], Awaitable[object]]) -> Step:
        previous = step
        step = replace(step, status="attempted", attempts=step.attempts + 1)
        await self._record(run_id, ghost, step, previous)
        try:
            await write()
        except DeliveryUnknown as error:
            warn_attempt(run_id, "write step", error)
            return step
        except DeliveryRejected as error:
            warn_attempt(run_id, "write step", error)
            return replace(step, status="rejected")
        return replace(step, status="done")

    async def _letter(self, run_id: str, ghost: Ghost, step: Step, effect: SendEmail | ReplyEmail) -> Step:
        label = label_of(effect.id)

        async def deliver() -> str:
            if not self.allowed.issuperset(effect.to):
                raise DeliveryRejected("A recipient is no longer allowed.")
            if isinstance(effect, ReplyEmail):
                return await self.post.reply(effect, label)
            return await self.post.send(effect, label)

        if step.status == "pending":
            step = await self._attempt(run_id, ghost, step, deliver)
        if step.status == "attempted":
            found = await find_sent_letters(self.mail, {label}, 30, self.clock, self.sleep)
            return replace(step, status="done" if found else "unknown")
        return step

    async def _file(
        self,
        run_id: str,
        ghost: Ghost,
        step: Step,
        reader: FileReader,
        writer: FileWriter,
        effect: CreateFolder | UploadFile,
        previous_sha1: str | None,
    ) -> Step:
        async def write() -> None:
            if isinstance(effect, CreateFolder):
                await writer.create_folder(effect.path)
            elif isinstance(writer, ConditionalFileWriter):
                await writer.put_if_unchanged(effect.path, effect.content, previous_sha1)
            else:
                await writer.put(effect.path, effect.content)

        if step.status == "pending":
            step = await self._attempt(run_id, ghost, step, write)
        if step.status != "attempted":
            return step
        key = path_key(effect.path)
        while True:
            if isinstance(effect, CreateFolder):
                if any(path_key(folder) == key for folder in await reader.folders()):
                    return replace(step, status="done")
            else:
                found = next((f for f in await reader.files() if path_key(f.path) == key), None)
                if found is not None:
                    if found.size == len(effect.content) and found.sha1.casefold() == effect.sha1:
                        return replace(step, status="done")
                    if found.sha1.casefold() != previous_sha1:
                        return replace(step, status="unknown")
            if step.attempts >= 2:
                return replace(step, status="unknown")
            step = await self._attempt(run_id, ghost, step, write)
            if step.status == "rejected":
                return step

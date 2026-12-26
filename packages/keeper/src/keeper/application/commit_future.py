from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from ytc_contract.messages import Ghost

from keeper.application.errors import DeliveryRejected, DeliveryUnknown, FutureClosed, WorldChanged
from keeper.application.load_world import CALENDAR, LoadWorld
from keeper.application.ports import (
    Baseline,
    CalendarCodec,
    Clock,
    Commit,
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
from keeper.domain.overlay import overlay_calendar
from keeper.domain.prophecy import label_of
from keeper.domain.world import CalendarEvent, path_key


def _calendar_entries(events: tuple[CalendarEvent, ...]) -> list[tuple[str, str, datetime, datetime, bool]]:
    return sorted((e.uid, e.title, e.start.astimezone(UTC), e.end.astimezone(UTC), e.all_day) for e in events)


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
        run = await self._run(run_id)
        if run.commit is not None:
            return run.commit
        try:
            future = run.future(ghost)
            if run.status != "ready" or future.status != "finished" or future.verdict.closed:
                raise FutureClosed("Choose a finished, open future.")
            for effect in future.executable:
                if isinstance(effect, (SendEmail, ReplyEmail)) and not self.allowed.issuperset(effect.to):
                    raise FutureClosed("Choose a future with only allowed recipients.")
            world = await self.load()
            if world.fingerprint() != future.fingerprint:
                raise WorldChanged("The world changed. Start another run before choosing.")
        except Exception:
            # A different tab can win the claim and change an in-place world during these reads.
            current = await self._run(run_id)
            if current.commit is not None:
                return current.commit
            raise
        if await self.repository.claim_commit(run_id, ghost):
            return await self.resume(run_id)
        return (await self._run(run_id)).claimed()

    async def resume(self, run_id: str) -> Commit:
        """Continue as the claim winner, or on startup after the previous keeper has stopped."""
        run = await self._run(run_id)
        commit = run.claimed()
        if commit.phase == "verified":
            return commit
        if commit.phase == "writing":
            if commit.baseline is None:
                since = self.clock.now().astimezone(UTC) - timedelta(hours=1)
                sent = await self.mail.sent_since(since)
                await self.repository.save_baseline(run_id, Baseline(since, frozenset(m.id for m in sent)))
            await self._write_steps(run_id, run.future(commit.ghost), commit.steps)
            await self.repository.finish_writes(run_id)
        await self.verify(run_id)
        return (await self._run(run_id)).claimed()

    async def _write_steps(self, run_id: str, future: Future, steps: tuple[Step, ...]) -> None:
        reader = self.files_of(run_id)
        writer = self.writer_of(run_id)
        for index, (effect, step) in enumerate(zip(future.executable, steps, strict=True)):
            if step.status == "done":
                continue
            if step.status in {"unknown", "rejected"}:
                break
            if isinstance(effect, (SendEmail, ReplyEmail)):
                result = await self._letter(run_id, future.ghost, step, effect)
            else:
                events = None
                if isinstance(effect, UpdateCalendar):
                    events = overlay_calendar(future.seed_events, future.executable[: index + 1])
                    file = UploadFile(effect.id, CALENDAR, self.calendar.render(events))
                else:
                    file = effect
                result = await self._file(run_id, future.ghost, step, reader, writer, file, events)
            await self._record(run_id, future.ghost, result)
            if result.status != "done":
                break

    async def _record(self, run_id: str, ghost: Ghost, step: Step) -> None:
        await self.repository.save_step(run_id, step)
        await self.events.publish(run_id, Event("commit.step", ghost, Line("effect", step.status), step.effect_id))

    async def _attempt(self, run_id: str, ghost: Ghost, step: Step, write: Callable[[], Awaitable[object]]) -> Step:
        step = replace(step, status="attempted", attempts=step.attempts + 1)
        await self._record(run_id, ghost, step)
        try:
            await write()
        except DeliveryUnknown:
            return step
        except DeliveryRejected:
            return replace(step, status="rejected")
        return replace(step, status="done")

    async def _letter(self, run_id: str, ghost: Ghost, step: Step, effect: SendEmail | ReplyEmail) -> Step:
        label = label_of(effect.id)

        async def deliver() -> str:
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
        events: tuple[CalendarEvent, ...] | None,
    ) -> Step:
        async def write() -> None:
            if isinstance(effect, CreateFolder):
                await writer.create_folder(effect.path)
            else:
                await writer.put(effect.path, effect.content)

        if step.status == "pending":
            step = await self._attempt(run_id, ghost, step, write)
        if step.status != "attempted":
            return step
        if await self._present(reader, effect, events):
            return replace(step, status="done")
        if step.attempts < 2:
            step = await self._attempt(run_id, ghost, step, write)
            if step.status == "rejected" or (step.status == "done" and await self._present(reader, effect, events)):
                return step
        return replace(step, status="unknown")

    async def _present(
        self,
        reader: FileReader,
        effect: CreateFolder | UploadFile,
        events: tuple[CalendarEvent, ...] | None,
    ) -> bool:
        key = path_key(effect.path)
        if isinstance(effect, CreateFolder):
            return any(path_key(folder) == key for folder in await reader.folders())
        found = next((f for f in await reader.files() if path_key(f.path) == key), None)
        if found is None:
            return False
        if events is None:
            return found.size == len(effect.content) and found.sha1.casefold() == effect.sha1
        content = await reader.read(found.path)
        try:
            actual = self.calendar.parse(content)
        except ValueError:
            return False
        return _calendar_entries(actual) == _calendar_entries(events)

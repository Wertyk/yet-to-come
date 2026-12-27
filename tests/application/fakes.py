"""In-memory ports with an ordered trace, a manual clock and scripted delivery failures."""

import asyncio
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha1
from itertools import count
from typing import cast

from keeper.application.answer_ghost import AnswerGhost
from keeper.application.commit_future import CommitFuture
from keeper.application.errors import (
    UNREAD_WORLD,
    Busy,
    ChapterNameTaken,
    DailyLimit,
    DeliveryRejected,
    DeliveryUnknown,
    FutureClosed,
    ModelUnavailable,
)
from keeper.application.live_futures import LiveFutures
from keeper.application.load_world import LoadWorld
from keeper.application.ports import Baseline, Chapter, Commit, Event, Future, Run, RunResult, Step
from keeper.application.start_run import StartRun
from keeper.application.verify_prophecy import VerifyProphecy
from keeper.domain.choices import Choice, choice_from_future
from keeper.domain.effects import ReplyEmail, SendEmail
from keeper.domain.prophecy import Outcome, SentMessage, label_of
from keeper.domain.world import Attachment, CalendarEvent, Message, StoredFile, path_key
from pydantic import TypeAdapter
from ytc_contract.messages import (
    Brief,
    ChatMessage,
    Finished,
    Ghost,
    GhostRequest,
    KeeperReply,
    ToolCall,
    ToolInvocation,
    ToolSpec,
)

NOW = datetime(2026, 12, 28, 9, tzinfo=UTC)
OWNER = "noa@owner.example"
FAMILY = "mia@family.example"
GHOSTS: tuple[Ghost, ...] = ("past", "present", "future")


class ManualClock:
    def __init__(self) -> None:
        self.moment = NOW
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self.moment

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.moment += timedelta(seconds=seconds)
        await asyncio.sleep(0)


class Faults:
    def __init__(self, trace: list[str]) -> None:
        self.trace = trace
        self.calls: list[str] = []
        self.script: dict[str, deque[str]] = defaultdict(deque)

    def write[T](self, operation: str, action: Callable[[], T]) -> T:
        self.calls.append(operation)
        self.trace.append(operation)
        mode = self.script[operation].popleft() if self.script[operation] else "ok"
        if mode == "reject":
            raise DeliveryRejected
        if mode == "before":
            raise DeliveryUnknown
        if mode == "crash_before":
            raise asyncio.CancelledError
        value = action()
        if mode == "after":
            raise DeliveryUnknown
        if mode == "crash":
            raise asyncio.CancelledError
        return value


class MemoryMail:
    def __init__(self, clock: ManualClock, trace: list[str]) -> None:
        self.clock = clock
        self.trace = trace
        self.offset = timedelta()
        self.inbox: list[Message] = [
            Message(
                "<real-id>",
                "<real-thread>",
                FAMILY,
                (OWNER,),
                "Dinner?",
                "Coming?",
                NOW,
                (Attachment("<real-attachment>", "menu.txt", "text/plain", digest(b"soup"), 4),),
            ),
        ]
        self.contents = {("<real-id>", "<real-attachment>"): b"soup"}
        self.sent: list[tuple[datetime, SentMessage]] = []
        self.invisible = 0

    async def messages(self) -> Sequence[Message]:
        self.trace.append("messages")
        return tuple(self.inbox)

    async def attachment(self, message_id: str, attachment_id: str) -> bytes:
        self.trace.append("attachment")
        return self.contents[message_id, attachment_id]

    async def find_sent(
        self, label: str, exclude: frozenset[str] = frozenset(), since: datetime | None = None
    ) -> SentMessage | None:
        self.trace.append("find " + label)
        if self.invisible:
            self.invisible -= 1
            return None
        return next(
            (
                letter
                for stamp, letter in self.sent
                if letter.label == label and letter.id not in exclude and (since is None or stamp >= since)
            ),
            None,
        )

    async def snapshot(self) -> Baseline:
        page = sorted(self.sent, key=lambda pair: pair[0], reverse=True)[:50]
        return Baseline(page[-1][0] if page else None, frozenset(m.id for _, m in page))

    async def sent_since(self, moment: datetime | None, exclude: frozenset[str] = frozenset()) -> Sequence[SentMessage]:
        return tuple(
            letter for stamp, letter in self.sent if (moment is None or stamp >= moment) and letter.id not in exclude
        )


class MemoryMailWriter:
    def __init__(self, mail: MemoryMail, faults: Faults) -> None:
        self.mail = mail
        self.faults = faults

    def _deliver(self, email: SendEmail | ReplyEmail, label: str) -> str:
        identifier = f"<sent-{len(self.mail.sent) + 1}>"
        text = email.text + "\n--\nSent via AgentMail"
        if isinstance(email, ReplyEmail):
            parent = next(m for m in self.mail.inbox if m.id == email.message_id)
            text += f"\n\nOn Monday {parent.sender} wrote:\n> " + parent.quoted_text.replace("\n", "\n> ")
        letter = SentMessage(
            identifier,
            email.to,
            email.subject,
            text,
            label,
            tuple((file.filename, len(file.content)) for file in email.files),
            email.message_id if isinstance(email, ReplyEmail) else None,
        )
        self.mail.sent.append((self.mail.clock.now() + self.mail.offset, letter))
        return identifier

    async def send(self, email: SendEmail, label: str) -> str:
        return self.faults.write("send", lambda: self._deliver(email, label))

    async def reply(self, email: ReplyEmail, label: str) -> str:
        return self.faults.write("reply", lambda: self._deliver(email, label))


def digest(content: bytes) -> str:
    return sha1(content, usedforsecurity=False).hexdigest()


class MemoryFiles:
    def __init__(self, root: str, trace: list[str]) -> None:
        self.root = root
        self.trace = trace
        self.contents: dict[str, bytes] = {}
        self.directories: set[str] = set()
        self.offline = False

    async def files(self) -> Sequence[StoredFile]:
        self.trace.append("files " + self.root)
        if self.offline:
            raise ConnectionError
        return tuple(StoredFile("box-" + p, p, digest(b), len(b)) for p, b in self.contents.items())

    async def folders(self) -> Sequence[str]:
        self.trace.append("folders " + self.root)
        return tuple(sorted(self.directories))

    async def read(self, path: str) -> bytes:
        self.trace.append(f"read {self.root}/{path}")
        for name, content in self.contents.items():
            if path_key(name) == path_key(path):
                return content
        raise FileNotFoundError(path)


class MemoryFileWriter:
    def __init__(self, files: MemoryFiles, faults: Faults) -> None:
        self.files = files
        self.faults = faults

    def _folder(self, path: str) -> str:
        parent = ""
        for part in path.split("/"):
            candidate = f"{parent}/{part}" if parent else part
            key = path_key(candidate)
            if any(path_key(p) == key for p in self.files.contents):
                raise DeliveryRejected("A file occupies the folder path.")
            parent = next((p for p in self.files.directories if path_key(p) == key), candidate)
            self.files.directories.add(parent)
        return parent

    async def create_folder(self, path: str) -> None:
        self.faults.write("create_folder", lambda: self._folder(path))

    async def put(self, path: str, content: bytes) -> StoredFile:
        return self._put(path, content, lambda _: True)

    async def put_if_unchanged(self, path: str, content: bytes, previous_sha1: str | None) -> StoredFile:
        return self._put(path, content, lambda current: digest(current) == previous_sha1)

    def _put(self, path: str, content: bytes, can_replace: Callable[[bytes], bool]) -> StoredFile:
        def put() -> StoredFile:
            key = path_key(path)
            if any(path_key(p) == key for p in self.files.directories):
                raise DeliveryRejected("A folder occupies the file path.")
            parent, _, filename = path.rpartition("/")
            candidate = f"{self._folder(parent)}/{filename}" if parent else filename
            name = next((p for p in self.files.contents if path_key(p) == key), candidate)
            current = self.files.contents.get(name)
            if current is not None and current != content and not can_replace(current):
                raise DeliveryUnknown("The file changed before the upload.")
            self.files.contents[name] = content
            return StoredFile("box-" + name, name, digest(content), len(content))

        return self.faults.write("put " + path, put)


class MemoryCalendar:
    """JSON on the fake disk keeps this codec independent of the iCalendar adapter."""

    events = TypeAdapter(tuple[CalendarEvent, ...])

    def parse(self, content: bytes) -> tuple[CalendarEvent, ...]:
        return self.events.validate_json(content)

    def apply(self, source: bytes, removed: tuple[str, ...], added: tuple[CalendarEvent, ...]) -> bytes:
        replaced = set(removed) | {e.uid for e in added}
        return self.render((*[e for e in self.parse(source) if e.uid not in replaced], *added))

    def render(self, events: tuple[CalendarEvent, ...]) -> bytes:
        return self.events.dump_json(events)


class MemoryRepository:
    """Methods that claim a slot or update a record have no suspension point."""

    def __init__(self, clock: ManualClock, trace: list[str]) -> None:
        self.clock = clock
        self.trace = trace
        self.runs: dict[str, Run] = {}
        self.starts: Counter[date] = Counter()
        self.choices: Counter[date] = Counter()
        self.claim_days: dict[str, date] = {}

    async def get_run(self, run_id: str) -> Run | None:
        return self.runs.get(run_id)

    async def other_mail_labels(self, run_id: str) -> frozenset[str]:
        return frozenset(
            label_of(e.id)
            for run in self.runs.values()
            if run.id != run_id and run.commit and run.commit.baseline
            for e in run.future(run.commit.ghost).executable
            if isinstance(e, (SendEmail, ReplyEmail))
        )

    async def starts_left(self) -> int:
        return 40 - self.starts[self.clock.now().astimezone(UTC).date()]

    async def dreaming_runs(self) -> tuple[str, ...]:
        return tuple(r.id for r in self.runs.values() if r.status == "dreaming" or r.believer_status == "working")

    async def unfinished_commit(self) -> str | None:
        return next(
            (r.id for r in self.runs.values() if r.commit and r.commit.phase not in {"verified", "unreadable"}), None
        )

    async def _reserve(self) -> None:
        if await self.dreaming_runs():
            raise Busy
        day = self.clock.now().astimezone(UTC).date()
        if self.starts[day] >= 40:
            raise DailyLimit
        self.starts[day] += 1

    async def create_run(
        self, run_id: str, errand: str, letter: str | None = None, visitor: bytes | None = None
    ) -> None:
        if any(key[:6] == run_id[:6] for key in self.runs):
            raise ChapterNameTaken
        await self._reserve()
        self.runs[run_id] = Run(run_id, errand, letter=letter)

    async def reserve_believer(self, run_id: str, visitor: bytes | None = None) -> Run:
        run = self.runs[run_id]
        if not run.can_believe():
            raise FutureClosed
        await self._reserve()
        self.runs[run_id] = replace(run, believer_status="working")
        return self.runs[run_id]

    async def finish_believer(self, run_id: str, future: Future | None) -> None:
        run = self.runs[run_id]
        if run.believer_status == "working":
            self.runs[run_id] = replace(run, believer=future, believer_status=future.status if future else "failed")

    async def finish_run(self, run_id: str, status: RunResult) -> None:
        self.runs[run_id] = replace(self.runs[run_id], status=status)

    async def save_future(self, run_id: str, future: Future) -> None:
        run = self.runs[run_id]
        self.runs[run_id] = replace(run, futures=(*run.futures, future))

    async def claim_commit(self, run_id: str, ghost: Ghost, visitor: bytes | None = None) -> bool:
        run = self.runs[run_id]
        if run.commit is not None:
            return False
        if run.believer_status == "working":
            raise FutureClosed("The believer is still out. Choose when it is back.")
        if await self.unfinished_commit() is not None:
            raise Busy
        future = run.future(ghost)
        if run.status != "ready" or future.status != "finished" or future.verdict.closed:
            raise FutureClosed
        day = self.clock.now().astimezone(UTC).date()
        if self.choices[day] >= 10:
            raise DailyLimit
        self.claim_days[run_id] = day
        self.choices[day] += 1
        self.runs[run_id] = replace(
            run,
            choice_notice=None,
            commit=Commit(ghost, tuple(Step(e.id) for e in future.executable), started_at=self.clock.now()),
        )
        self.trace.append("claim")
        return True

    async def pending_books(self) -> tuple[str, ...]:
        return tuple(r.id for r in self.runs.values() if r.chapter and r.chapter.status != "written")

    async def finish_book(self, run_id: str, revision: int, *, written: bool) -> None:
        run = self.runs[run_id]
        if run.chapter and run.chapter.revision == revision:
            self.runs[run_id] = replace(run, chapter=replace(run.chapter, status="written" if written else "failed"))

    def _save(self, run_id: str, commit: Commit) -> None:
        run = self.runs[run_id]
        chapter = run.chapter
        if run.letter is None and commit.phase in ("verified", "unreadable"):
            day = self.clock.now().astimezone(UTC).date().isoformat()
            chapter = Chapter(chapter.day if chapter else day, chapter.revision + 1 if chapter else 1, "pending")
        self.runs[run_id] = replace(run, commit=commit, chapter=chapter)

    async def recent_choices(self) -> tuple[Choice, ...]:
        return tuple(
            choice_from_future(r.future(r.commit.ghost)) for r in self.runs.values() if r.commit and r.commit.baseline
        )[-10:]

    async def mark_unreadable(self, run_id: str, *, notice: str | None = None) -> None:
        self.runs[run_id] = replace(self.runs[run_id], choice_notice=notice)
        self._save(run_id, replace(self.runs[run_id].claimed(), phase="unreadable"))

    async def reopen_comparison(self, run_id: str) -> None:
        if (other := await self.unfinished_commit()) and other != run_id:
            raise Busy
        commit = self.runs[run_id].claimed()
        self.runs[run_id] = replace(self.runs[run_id], choice_notice=None)
        self._save(run_id, replace(commit, phase="writing" if commit.needs_writes() else "verifying"))

    async def release_claim(self, run_id: str, notice: str = UNREAD_WORLD) -> None:
        run = self.runs[run_id]
        if run.claimed().phase == "claimed":
            self.runs[run_id] = replace(run, commit=None, choice_notice=notice)
            self.choices[self.claim_days.pop(run_id)] -= 1

    async def save_baseline(self, run_id: str, baseline: Baseline, calendar_source: bytes | None = None) -> None:
        commit = self.runs[run_id].claimed()
        if commit.baseline is None:
            self._save(run_id, replace(commit, phase="writing", baseline=baseline, calendar_source=calendar_source))
            self.trace.append("baseline")

    async def save_step(self, run_id: str, step: Step, expected: Step) -> bool:
        commit = self.runs[run_id].claimed()
        if commit.phase != "writing" or expected not in commit.steps:
            return False
        self._save(
            run_id, replace(commit, steps=tuple(step if s.effect_id == step.effect_id else s for s in commit.steps))
        )
        self.trace.append(f"{step.effect_id} {step.status} {step.attempts}")
        return True

    async def finish_writes(self, run_id: str) -> None:
        self._save(run_id, replace(self.runs[run_id].claimed(), phase="verifying"))

    async def save_comparison(self, run_id: str, outcomes: tuple[Outcome, ...] | None) -> bool:
        commit = self.runs[run_id].claimed()
        if commit.phase == "verified":
            return False
        self._save(run_id, replace(commit, outcomes=outcomes, phase="verifying" if outcomes is None else "verified"))
        self.trace.append("comparison unfinished" if outcomes is None else "comparison stored")
        return True


class MemorySink:
    def __init__(self) -> None:
        self.events: list[tuple[str, Event]] = []

    async def publish(self, run_id: str, event: Event) -> None:
        self.events.append((run_id, event))


class ScriptedModel:
    def __init__(self) -> None:
        self.calls = 0
        self.answer = ("Look at the inbox.", [ToolInvocation(id="c1", name="list_messages", arguments={})])
        self.fail_on_calls: set[int] = set()

    async def chat(self, messages: list[ChatMessage], tools: list[ToolSpec]) -> tuple[str, list[ToolInvocation]]:
        self.calls += 1
        if self.calls in self.fail_on_calls:
            raise ModelUnavailable
        return self.answer


class ScriptedFleet:
    def __init__(self) -> None:
        self.scripts: dict[Ghost, list[object]] = {g: [Finished(seq=1, summary="Done.")] for g in GHOSTS}
        self.briefs: dict[Ghost, Brief] = {}
        self.replies: dict[Ghost, list[KeeperReply]] = defaultdict(list)
        self.trace: dict[Ghost, list[str]] = defaultdict(list)
        self.blocked: set[Ghost] = set()
        self.waiting: set[Ghost] = set()
        self.all_waiting = asyncio.Event()
        self.release = asyncio.Event()

    async def reset(self, ghost: Ghost) -> None:
        self.trace[ghost].append("reset")

    async def begin(self, ghost: Ghost, brief: Brief) -> None:
        self.trace[ghost].append("begin")
        self.briefs[ghost] = brief

    async def next(self, ghost: Ghost, run_id: str, after: int) -> GhostRequest | None:
        assert run_id == self.briefs[ghost].run_id
        self.trace[ghost].append(f"next {after}")
        if ghost in self.blocked:
            self.waiting.add(ghost)
            if self.waiting == self.blocked:
                self.all_waiting.set()
            try:
                await self.release.wait()
            finally:
                self.waiting.remove(ghost)
        # A transport can return malformed data, including an invalid model instance.
        return cast("GhostRequest | None", self.scripts[ghost][after])

    async def reply(self, ghost: Ghost, run_id: str, reply: KeeperReply) -> None:
        assert run_id == self.briefs[ghost].run_id
        self.trace[ghost].append(f"reply {reply.seq}")
        self.replies[ghost].append(reply)


def tool(seq: int, name: str, **arguments: object) -> ToolCall:
    return ToolCall.model_validate({"seq": seq, "name": name, "arguments": arguments})


class Desk:
    def __init__(self) -> None:
        self.trace: list[str] = []
        self.clock = ManualClock()
        self.faults = Faults(self.trace)
        self.mail = MemoryMail(self.clock, self.trace)
        self.post = MemoryMailWriter(self.mail, self.faults)
        self.seed = MemoryFiles("seed", self.trace)
        self.folders: dict[str, MemoryFiles] = {}
        self.calendar = MemoryCalendar()
        self.repo = MemoryRepository(self.clock, self.trace)
        self.sink = MemorySink()
        self.fleet = ScriptedFleet()
        self.model = ScriptedModel()
        self.load = LoadWorld(self.mail, self.seed, self.calendar, OWNER, NOW)
        self.answer = AnswerGhost(self.mail, self.seed, self.calendar)
        ids = count(1)
        self.start = StartRun(self.repo, self.load, lambda: f"run{next(ids)}")
        self.allowed = frozenset({OWNER, FAMILY})
        self.timeout = asyncio.Event()
        self.live = LiveFutures(self.fleet, self.model, self.answer, self.repo, self.sink, self.allowed, self.deadline)
        self.verify = VerifyProphecy(
            self.mail,
            self.files_of,
            self.calendar,
            self.repo,
            self.repo,
            self.sink,
            self.clock,
            self.clock.sleep,
        )
        self.commit = self.commit_with(self.allowed)
        self.personas: dict[Ghost, str] = {g: f"You are {g}." for g in GHOSTS}

    async def deadline(self, seconds: float) -> None:
        assert seconds == 180
        await self.timeout.wait()

    def files_of(self, run_id: str) -> MemoryFiles:
        return self.folders.setdefault(run_id, MemoryFiles(run_id, self.trace))

    def writer_of(self, run_id: str) -> MemoryFileWriter:
        return MemoryFileWriter(self.files_of(run_id), self.faults)

    def commit_with(self, allowed: frozenset[str]) -> CommitFuture:
        return CommitFuture(
            self.repo,
            self.repo,
            self.load,
            self.mail,
            self.post,
            self.files_of,
            self.writer_of,
            self.calendar,
            self.verify,
            self.sink,
            self.clock,
            self.clock.sleep,
            allowed,
        )

    async def dream(
        self, calls: Sequence[ToolCall] = (), letter: str | None = None, *, errand: str = "Sort out dinner."
    ) -> Run:
        started = await self.start(errand, letter)
        self.fleet.scripts["past"] = [*calls, Finished(seq=len(calls) + 1, summary="Dinner is settled.")]
        await self.live(started, self.personas)
        return self.repo.runs[started.id]

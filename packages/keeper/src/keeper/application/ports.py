from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

from ytc_contract.messages import (
    Brief,
    ChatMessage,
    Ghost,
    GhostRequest,
    KeeperReply,
    ToolInvocation,
    ToolSpec,
)

from keeper.application.errors import UNREAD_WORLD, FutureClosed
from keeper.domain.choices import Choice
from keeper.domain.effects import Effect, ReplyEmail, SendEmail
from keeper.domain.judge import Verdict
from keeper.domain.prophecy import Outcome, Prediction, SentMessage
from keeper.domain.world import CalendarEvent, Message, StoredFile, World


class MailboxReader(Protocol):
    async def messages(self) -> Sequence[Message]:
        """Seed letters, oldest first."""
        ...

    async def attachment(self, message_id: str, attachment_id: str) -> bytes: ...
    async def find_sent(
        self, label: str, exclude: frozenset[str] = frozenset(), since: datetime | None = None
    ) -> SentMessage | None: ...
    async def snapshot(self) -> Baseline: ...
    async def sent_since(
        self, moment: datetime | None, exclude: frozenset[str] = frozenset()
    ) -> Sequence[SentMessage]: ...


class MailboxWriter(Protocol):
    async def send(self, email: SendEmail, label: str) -> str: ...
    async def reply(self, email: ReplyEmail, label: str) -> str: ...


class FileReader(Protocol):
    async def files(self) -> Sequence[StoredFile]: ...
    async def folders(self) -> Sequence[str]: ...
    async def read(self, path: str) -> bytes: ...


class FileWriter(Protocol):
    """Writes create missing parents. Repeating a write yields the same contents."""

    async def create_folder(self, path: str) -> None: ...

    async def put_if_unchanged(self, path: str, content: bytes, previous_sha1: str | None) -> StoredFile:
        """Create or replace only the expected contents. None allows creation only.

        Identical content is already complete. Any other unexpected content raises DeliveryUnknown.
        """
        ...

    async def put(self, path: str, content: bytes) -> StoredFile:
        """Write an archive page without a commit's predecessor check."""
        ...


class CalendarCodec(Protocol):
    def parse(self, content: bytes) -> tuple[CalendarEvent, ...]: ...
    def apply(self, source: bytes, removed: tuple[str, ...], added: tuple[CalendarEvent, ...]) -> bytes: ...
    def render(self, events: tuple[CalendarEvent, ...]) -> bytes: ...


class LanguageModel(Protocol):
    async def chat(self, messages: list[ChatMessage], tools: list[ToolSpec]) -> tuple[str, list[ToolInvocation]]:
        """Return one answer or raise ModelUnavailable."""
        ...


class GhostFleet(Protocol):
    async def reset(self, ghost: Ghost) -> None: ...
    async def begin(self, ghost: Ghost, brief: Brief) -> None: ...
    async def next(self, ghost: Ghost, run_id: str, after: int) -> GhostRequest | None: ...
    async def reply(self, ghost: Ghost, run_id: str, reply: KeeperReply) -> None: ...


class Clock(Protocol):
    """Supply timezone-aware real time, independent of the seed world's date."""

    def now(self) -> datetime: ...


@dataclass(frozen=True, slots=True)
class Line:
    kind: Literal["read", "effect", "refused", "computer", "thought"]
    text: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class Event:
    kind: str
    ghost: Ghost | None = None
    line: Line | None = None
    effect_id: str | None = None
    outcome: Outcome | None = None


class EventSink(Protocol):
    async def publish(self, run_id: str, event: Event) -> None: ...


@dataclass(frozen=True, slots=True)
class StartedRun:
    """The world, including the visitor's letter, belongs to these three lives."""

    id: str
    errand: str
    world: World


type FutureStatus = Literal["finished", "failed"]


@dataclass(frozen=True, slots=True)
class Future:
    ghost: Ghost
    status: FutureStatus
    effects: tuple[Effect, ...]
    executable: tuple[Effect, ...]
    verdict: Verdict
    summary: str
    lines: tuple[Line, ...]
    fingerprint: str
    predictions: tuple[Prediction, ...]
    seed_events: tuple[CalendarEvent, ...]


type StepStatus = Literal["pending", "attempted", "done", "unknown", "rejected"]


@dataclass(frozen=True, slots=True)
class Step:
    effect_id: str
    status: StepStatus = "pending"
    attempts: int = 0


@dataclass(frozen=True, slots=True)
class Baseline:
    since: datetime | None
    ids: frozenset[str]
    file_digests: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class Commit:
    ghost: Ghost
    steps: tuple[Step, ...]
    baseline: Baseline | None = None
    phase: Literal["claimed", "writing", "verifying", "verified", "unreadable"] = "claimed"
    outcomes: tuple[Outcome, ...] | None = None
    calendar_source: bytes | None = None
    started_at: datetime | None = None

    def needs_writes(self) -> bool:
        next_status = next((step.status for step in self.steps if step.status != "done"), None)
        return next_status in {"pending", "attempted"}


type RunResult = Literal["ready", "failed"]


@dataclass(frozen=True, slots=True)
class Chapter:
    day: str
    revision: int
    status: Literal["pending", "written", "failed"]

    def folder(self, run_id: str) -> str:
        return f"{self.day} {run_id[:6]}"


@dataclass(frozen=True, slots=True)
class Run:
    id: str
    errand: str
    status: Literal["dreaming", "ready", "failed"] = "dreaming"
    futures: tuple[Future, ...] = ()
    commit: Commit | None = None
    choice_notice: str | None = None
    letter: str | None = None
    believer_status: Literal["working", "finished", "failed"] | None = None
    # A rehearsal uses Present's computer but is never among the selectable futures.
    believer: Future | None = None
    chapter: Chapter | None = None

    def can_believe(self) -> bool:
        return (
            self.status == "ready"
            and self.commit is None
            and self.letter is not None
            and self.believer_status is None
            and not any(f.verdict.closed_by_letter for f in self.futures)
        )

    def future(self, ghost: Ghost) -> Future:
        for future in self.futures:
            if future.ghost == ghost:
                return future
        raise FutureClosed("Choose a ghost that finished its life.")

    def claimed(self) -> Commit:
        if self.commit is None:
            raise FutureClosed(self.choice_notice or "Choose an open future first.")
        return self.commit


@runtime_checkable
class ChoiceAllowance(Protocol):
    """Public demo counters. Reserving a choice still checks the allowance atomically."""

    @property
    def daily_choices(self) -> int: ...
    async def choices_left(self) -> int: ...


class RunReader(Protocol):
    async def get_run(self, run_id: str) -> Run | None: ...
    async def other_mail_labels(self, run_id: str) -> frozenset[str]:
        """Labels of letters promised by other choices that reached writing."""
        ...

    async def pending_books(self) -> tuple[str, ...]: ...
    async def starts_left(self) -> int: ...
    async def dreaming_runs(self) -> tuple[str, ...]:
        """Runs to close as failed at keeper startup."""
        ...

    async def unfinished_commit(self) -> str | None:
        """The single interrupted execution or comparison to resume at startup."""
        ...


class DreamRecorder(Protocol):
    async def save_future(self, run_id: str, future: Future) -> None: ...
    async def finish_run(self, run_id: str, status: RunResult) -> None:
        """Store the terminal dream status and release the dreaming slot atomically."""
        ...


class ComparisonRecorder(Protocol):
    async def save_comparison(self, run_id: str, outcomes: tuple[Outcome, ...] | None) -> bool:
        """Store all outcomes and release the slot atomically. None keeps it unfinished.

        Return False for an already stored comparison, even on a late failed read.
        """
        ...


class RunRepository(DreamRecorder, ComparisonRecorder, Protocol):
    """Mutation port. The same storage adapter exposes its queries through RunReader."""

    async def create_run(
        self, run_id: str, errand: str, letter: str | None = None, visitor: bytes | None = None
    ) -> None:
        """Reserve a unique chapter prefix and the dreaming slot, or raise ChapterNameTaken, Busy or DailyLimit."""
        ...

    async def reserve_believer(self, run_id: str, visitor: bytes | None = None) -> Run:
        """Take the same daily allowance and slot as a run, at most once per visitor letter."""
        ...

    async def finish_believer(self, run_id: str, future: Future | None) -> None:
        """Release the slot, recording an interrupted rehearsal as failed."""
        ...

    async def claim_commit(self, run_id: str, ghost: Ghost, visitor: bytes | None = None) -> bool:
        """Return False for a prior choice of this run. Otherwise atomically claim, count and create pending steps.

        Another unfinished execution or comparison raises Busy. An exhausted allowance raises DailyLimit.
        """
        ...

    async def finish_book(self, run_id: str, revision: int, *, written: bool) -> None: ...
    async def recent_choices(self) -> tuple[Choice, ...]: ...
    async def mark_unreadable(self, run_id: str) -> None: ...
    async def reopen_comparison(self, run_id: str) -> None: ...

    async def release_claim(self, run_id: str, notice: str = UNREAD_WORLD) -> None: ...

    async def save_baseline(self, run_id: str, baseline: Baseline, calendar_source: bytes | None = None) -> None:
        """Atomically install the snapshot and calendar source and move the claim into writing."""
        ...

    async def save_step(self, run_id: str, step: Step, expected: Step) -> bool:
        """Replace the expected step atomically. A stale driver receives False and stops."""
        ...

    async def finish_writes(self, run_id: str) -> None:
        """Hand the slot to verification after completion or a stopped step."""
        ...

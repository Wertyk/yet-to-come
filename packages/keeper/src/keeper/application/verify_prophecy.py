from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

from keeper.application.errors import Busy, ComparisonUnavailable, FutureClosed
from keeper.application.load_world import CALENDAR
from keeper.application.ports import (
    Baseline,
    CalendarCodec,
    Clock,
    ComparisonRecorder,
    Event,
    EventSink,
    FileReader,
    MailboxReader,
    RunReader,
)
from keeper.domain.effects import Effect, ReplyEmail, SendEmail
from keeper.domain.prophecy import Observation, Outcome, SentMessage, compare, label_of
from keeper.domain.world import path_key

UNLISTED = "The mail service took the letter, but its list does not show it yet. The comparison is unfinished."


class VerificationRecorder(ComparisonRecorder, Protocol):
    async def mark_unreadable(self, run_id: str, *, notice: str | None = None) -> None: ...


async def find_sent_letters(
    mail: MailboxReader,
    labels: set[str],
    seconds: int,
    clock: Clock,
    sleep: Callable[[float], Awaitable[None]],
    exclude: frozenset[str] = frozenset(),
    since: datetime | None = None,
) -> dict[str, SentMessage]:
    """Poll missing labels together, with one deadline for the whole set."""
    found: dict[str, SentMessage] = {}
    deadline = clock.now().astimezone(UTC) + timedelta(seconds=seconds)
    for attempt in range(seconds // 2 + 1):
        if attempt and clock.now().astimezone(UTC) > deadline:
            break
        for label in sorted(labels - found.keys()):
            message = await mail.find_sent(label, exclude, since)
            if message is not None:
                found[label] = message
        remaining = (deadline - clock.now().astimezone(UTC)).total_seconds()
        if len(found) == len(labels) or remaining <= 0 or attempt == seconds // 2:
            break
        await sleep(min(2, remaining))
    return found


class VerifyProphecy:
    def __init__(
        self,
        mail: MailboxReader,
        files_of: Callable[[str], FileReader],
        calendar: CalendarCodec,
        runs: RunReader,
        repository: VerificationRecorder,
        events: EventSink,
        clock: Clock,
        sleep: Callable[[float], Awaitable[None]],
    ) -> None:
        self.mail = mail
        self.files_of = files_of
        self.calendar = calendar
        self.runs = runs
        self.repository = repository
        self.events = events
        self.clock = clock
        self.sleep = sleep

    async def __call__(self, run_id: str) -> tuple[Outcome, ...]:
        run = await self.runs.get_run(run_id)
        if run is None:
            raise FutureClosed("Choose a finished future first.")
        commit = run.claimed()
        if commit.outcomes is not None:
            return commit.outcomes
        if commit.phase == "writing" or commit.baseline is None:
            raise Busy("Wait for the commit to finish writing.")
        effects = run.future(commit.ghost).executable
        try:
            seen = await self._observe(run_id, effects, commit.baseline)
        except Exception:
            if await self.repository.save_comparison(run_id, None):
                # The driver can inspect __context__. Keep provider and calendar text out of public tracebacks.
                raise ComparisonUnavailable("The observation is unfinished. Retry the comparison.") from None
        else:
            done = {step.effect_id for step in commit.steps if step.status == "done"}
            confirmed = {label_of(e.id) for e in effects if e.id in done and isinstance(e, (SendEmail, ReplyEmail))}
            if confirmed.difference(m.label for m in seen.sent):
                await self.repository.mark_unreadable(run_id, notice=UNLISTED)
                return ()
            outcomes = compare(effects, seen)
            if await self.repository.save_comparison(run_id, outcomes):
                for outcome in outcomes:
                    await self.events.publish(run_id, Event("prophecy.item", commit.ghost, outcome=outcome))
                await self.events.publish(run_id, Event("prophecy.finished", commit.ghost))
                return outcomes
        # A concurrent comparison already installed its complete observation.
        stored = await self.runs.get_run(run_id)
        if stored is None or stored.commit is None or stored.commit.outcomes is None:
            raise ComparisonUnavailable("Read the stored comparison again.")
        return stored.commit.outcomes

    async def _observe(self, run_id: str, effects: tuple[Effect, ...], baseline: Baseline) -> Observation:
        labels = {label_of(e.id) for e in effects if isinstance(e, (SendEmail, ReplyEmail))}
        found = await find_sent_letters(self.mail, labels, 20, self.clock, self.sleep, baseline.ids, baseline.since)
        recent = await self.mail.sent_since(baseline.since, baseline.ids)
        by_id = {m.id: m for m in recent}
        by_id.update((m.id, m) for m in found.values())
        sent = tuple(m for mid, m in by_id.items() if mid not in baseline.ids)
        if any(m.label and m.label not in labels for m in sent):
            others = await self.runs.other_mail_labels(run_id)
            sent = tuple(m for m in sent if m.label not in others)

        reader = self.files_of(run_id)
        files = tuple(await reader.files())
        folders = tuple(await reader.folders())
        calendar = next((f for f in files if path_key(f.path) == CALENDAR), None)
        events = () if calendar is None else self.calendar.parse(await reader.read(calendar.path))
        return Observation(sent, files, folders, events, calendar_present=calendar is not None)

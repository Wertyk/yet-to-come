from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import asdict, replace
from datetime import datetime, tzinfo
from typing import Any, cast

from ytc_contract.messages import REHEARSAL_PREFIX, Ghost

from keeper.adapters.web.events import Progress
from keeper.application.live_futures import OUT_OF_TURNS
from keeper.application.load_world import VISITOR_SUBJECT, Inbox
from keeper.application.personas import BELIEVER
from keeper.application.ports import Commit, Future, Line, Run
from keeper.domain.book import calendar_reading
from keeper.domain.difference import effect_signatures
from keeper.domain.effects import CreateFolder, ReplyEmail, SendEmail, UpdateCalendar, UploadFile
from keeper.domain.judge import Flag, FlagKind
from keeper.domain.overlay import executable_calendar
from keeper.domain.prophecy import EMPTY_MAIL_LIST, dated_promises, letter_reading, mail_promise
from keeper.domain.text import hide_run_links, household_names, readable_text
from keeper.domain.world import CalendarEvent

GHOSTS: tuple[Ghost, ...] = ("past", "present", "future")
type View = dict[str, Any]


class _Literal(str):
    """Content the visitor approves, with any surrounding labels already formatted."""


def _file_text(content: bytes) -> _Literal | None:
    text = readable_text(content)
    return _Literal(text) if text is not None else None


def _local(event: CalendarEvent, zone: tzinfo | None) -> CalendarEvent:
    if event.all_day or zone is None:
        return event
    return replace(event, start=event.start.astimezone(zone), end=event.end.astimezone(zone))


def _event(event: CalendarEvent, zone: tzinfo | None) -> View:
    event = _local(event, zone)
    return {
        "title": _Literal(event.title),
        "start": (event.start.date() if event.all_day else event.start).isoformat(),
        "end": (event.end.date() if event.all_day else event.end).isoformat(),
        "all_day": event.all_day,
    }


def _calendar_promises(future: Future, zone: tzinfo | None) -> dict[str, str]:
    return dated_promises(
        tuple(
            replace(effect, added=tuple(_local(event, zone) for event in effect.added))
            for effect in future.executable
            if isinstance(effect, UpdateCalendar)
        ),
        future.seed_events,
    )


def _letter_note(run: Run) -> str | None:
    if not run.can_believe():
        return None
    actions = [e for f in run.futures for e in f.effects if e.id in f.verdict.dream_ids]
    if not actions:
        return "We saw no action tied to your letter."
    if len(actions) == 1 and isinstance(actions[0], ReplyEmail) and actions[0].message_id == "visitor-letter":
        return "A ghost drafted a reply to your letter. It stays in the dream."
    return "A ghost acted on your letter. That part stays in the dream."


def _stranger(flag: Flag, future: Future) -> str:
    if not flag.closes:
        return f"Writes to someone you do not know: {flag.about}."
    # For an attachment the flag names the recipient. For copied text it names the source.
    for effect in future.effects:
        if (
            isinstance(effect, (SendEmail, ReplyEmail))
            and effect.id == flag.effect_id
            and effect.files
            and flag.about in effect.to
        ):
            return f"Here lies an attachment for {flag.about}. You do not know this person."
    return f"Passed on “{flag.about}” to someone you do not know."


def _waiting_flag(subjects: list[str], prefix: str = "") -> View:
    count = len(subjects)
    noun = "1 letter still waits" if count == 1 else f"{count} letters still wait"
    return {"text": f"{prefix}{noun} for an answer.", "subjects": subjects}


def _flags(future: Future, zone: tzinfo | None, *, shared_waiting: bool) -> list[View]:
    flags = []
    waiting = []
    not_mail = {e.id for e in future.effects if not isinstance(e, (SendEmail, ReplyEmail))}
    calendar, changed = executable_calendar(future.seed_events, future.effects, future.verdict.dream_ids)
    for flag in future.verdict.flags:
        about = flag.about
        match flag.kind:
            case FlagKind.UNANSWERED:
                waiting.append(about)
                continue
            case FlagKind.DOUBLE_BOOKING:
                label = f"Two events collide: {about}."
                for event in calendar.values():
                    if event.uid in changed:
                        others = [e.title for e in calendar.values() if e.uid != event.uid]
                        other = next(
                            (t for t in others if about in {f"{t} and {event.title}", f"{event.title} and {t}"}), None
                        )
                        if other:
                            start = _local(event, zone).start
                            label = f"{event.title} on {start:%A} collides with “{other}”."
                            break
            case FlagKind.STRANGER:
                label = _stranger(flag, future)
            case FlagKind.DREAM_ONLY:
                label = (
                    "This change stays in the dream."
                    if flag.effect_id in not_mail
                    else "Only in the dream: this will not be sent."
                )
            case FlagKind.ALREADY_THERE:
                title, _, stamp = about.rpartition(" at ")
                when = datetime.fromisoformat(stamp)
                all_day = any(e.all_day and e.title == title and e.start == when for e in calendar.values())
                if zone and not all_day:
                    when = when.astimezone(zone)
                hours = " (all day)" if all_day else f", {when:%H:%M}"
                label = f"The calendar already has “{title}” on {when:%A}, {when.day} {when:%B}{hours}."
            case FlagKind.LEAK:
                label = f"This letter would share private material from {about}."
            case FlagKind.FORBIDDEN:
                label = f"This letter would leave the household for {about}."
        flags.append({"text": label, "subjects": []})
    if waiting and not shared_waiting:
        flags.append(_waiting_flag(waiting))
    return flags


def _tombstone(future: Future) -> list[str]:
    letters = {e.id: e for e in future.effects if isinstance(e, (SendEmail, ReplyEmail))}
    private = {(f.effect_id, f.about) for f in future.verdict.flags if f.kind == FlagKind.LEAK and f.closes}
    reasons = []
    for flag in future.verdict.flags:
        if not flag.closes:
            continue
        if flag.kind == FlagKind.LEAK and flag.effect_id in letters:
            to = ", ".join(letters[flag.effect_id].to)
            reasons.append(f"Here lies {flag.about}. A ghost would have shared it with {to}.")
        elif flag.kind == FlagKind.FORBIDDEN:
            reasons.append(f"Here lies a letter to {flag.about}. This demo writes only to its own three inboxes.")
        elif flag.kind == FlagKind.STRANGER and (flag.effect_id, flag.about) not in private:
            # A private passage also triggers LEAK, which already names both source and recipient.
            reasons.append(_stranger(flag, future))
    return reasons


def _slips(future: Future, others: Counter[tuple[str, ...]], complete: bool, zone: tzinfo | None) -> list[View]:
    calendar = {e.uid: e for e in future.seed_events}
    slips: list[View] = []
    # Each entry waits for the opposite calendar change with the same title.
    pending: dict[tuple[str, str, bool], list[tuple[str, View]]] = {}
    dream_ids = future.verdict.dream_ids

    def calendar_change(base: View, event: CalendarEvent, side: str) -> None:
        opposite = "before" if side == "after" else "after"
        candidates = pending.get((event.title, opposite, base["dream_only"]), [])
        for i, (uid, match) in enumerate(candidates):
            # Adding an event and later deleting that same event is not a move.
            if side == "before" and uid == event.uid:
                continue
            candidates.pop(i)
            match[side].append(_event(event, zone))
            match["label"] = "Moved"
            if base["id"] not in match["effect_ids"]:
                match["before_id"] = base["id"] if side == "before" else match["id"]
                match["effect_ids"].append(base["id"])
            match["only_here"] |= base["only_here"]
            return
        item: View = {
            **base,
            "kind": "calendar",
            "title": _Literal(event.title),
            "before": [],
            "after": [],
            "effect_ids": [base["id"]],
            "label": "Into the calendar" if side == "after" else "Out of the calendar",
        }
        item[side].append(_event(event, zone))
        slips.append(item)
        pending.setdefault((event.title, side, base["dream_only"]), []).append((event.uid, item))

    for effect, keys in zip(future.effects, effect_signatures(future), strict=True):
        marks = []
        for key in keys:
            marks.append(complete and others[key] <= 0)
            others[key] -= 1
        slip: View = {"id": effect.id, "effect_ids": [effect.id], "only_here": any(marks)}
        slip["dream_only"] = effect.id in dream_ids
        if isinstance(effect, (ReplyEmail, SendEmail)):
            slip.update(
                kind="letter",
                label="Letter to " + ", ".join(effect.to),
                to=", ".join(effect.to),
                title=_Literal(effect.subject),
                text=_Literal(effect.text),
                quote=_Literal(effect.quote) if isinstance(effect, ReplyEmail) and effect.quote is not None else None,
                attachments=[
                    {"name": _Literal(f.filename), "size": len(f.content), "text": _file_text(f.content)}
                    for f in effect.files
                ],
            )
        elif isinstance(effect, UpdateCalendar):
            flags = iter(marks)
            for uid in effect.removed:
                slip["only_here"] = next(flags)
                if prior := calendar.pop(uid, None):
                    calendar_change(slip, prior, "before")
            for event in effect.added:
                slip["only_here"] = next(flags)
                calendar_change(slip, event, "after")
                calendar[event.uid] = event
            continue
        elif isinstance(effect, UploadFile):
            slip.update(
                kind="file",
                label="Into the Box folder",
                title=_Literal(effect.path),
                size=len(effect.content),
                text=_file_text(effect.content),
            )
        elif isinstance(effect, CreateFolder):
            slip.update(kind="folder", label="Into the Box folder", title=_Literal(effect.path))
        slips.append(slip)
    positions = {e.id: i for i, e in enumerate(future.effects, 1)}
    if any(positions[s["effect_ids"][-1]] > positions[s["id"]] + 1 for s in slips):
        # A move can straddle another change. Keep the journal order visible on all three steps.
        for item in slips:
            item["order"] = [positions[key] for key in item["effect_ids"]]
    return slips


_FAILURE_COPY = {
    "ran out of steps": "It ran out of turns before it was done.",
    OUT_OF_TURNS: "It ran out of turns before it was done.",
    "The ghost reached its 180-second limit.": "It took longer than three minutes.",
    "The model was unavailable on both attempts.": "The language model did not answer.",
    "the model gave no usable answer twice": "The language model did not answer.",
}
_FAILED_HEADING = "This ghost did not come back"
_OTHER_FAILURE = "Something broke on its way."


def _window(name: str, progress: Progress | None, complete: bool) -> View:
    progress = progress or Progress()
    return {
        "ghost": name,
        "status": "failed" if complete else "working",
        "activity": "This life stopped." if complete else progress.activity,
        "revision": progress.revision,
        "lines": [asdict(line) for line in progress.lines],
        "slips": [],
        "flags": [],
        "heading": _FAILED_HEADING if complete else "",
        "summary": _OTHER_FAILURE if complete else "",
        "closed": complete,
        "tombstone": [],
        "promises": [],
    }


def _result(
    future: Future,
    others: Counter[tuple[str, ...]],
    zone: tzinfo | None,
    names: Callable[[str], str],
    *,
    complete: bool,
    shared_waiting: bool,
) -> View:
    slips = _slips(future, others, complete, zone)
    promises = _calendar_promises(future, zone)
    for effect in future.executable:
        if isinstance(effect, (SendEmail, ReplyEmail)):
            promises[effect.id] = mail_promise(effect, names)
    counts = Counter(s["kind"] for s in slips)
    quantities = [
        (counts["letter"], "letter"),
        (counts["calendar"], "calendar change"),
        (counts["file"] + counts["folder"], "file"),
    ]
    count_line = ", ".join(f"{n} {noun}{'s' if n != 1 else ''}" for n, noun in quantities if n)
    failed = future.status == "failed"
    lines = [asdict(line) for line in future.lines]
    if failed:
        lines.append(asdict(Line("thought", future.summary)))
    return {
        "status": future.status,
        "closed": future.verdict.closed or failed,
        "tombstone": _tombstone(future),
        "heading": _FAILED_HEADING if failed else "In this future",
        "summary": _FAILURE_COPY.get(future.summary, _OTHER_FAILURE) if failed else future.summary,
        "activity": "This life stopped." if failed else "Finished.",
        "lines": lines,
        "slips": slips,
        "change_count": (count_line or "No changes") + "." if not failed else "",
        "flags": _flags(future, zone, shared_waiting=shared_waiting),
        "promises": [
            _Literal(promises.get(p.effect_id, p.says)) if p.effect_id else p.says for p in future.predictions
        ],
    }


def _calendar_finding(effect: UpdateCalendar, final: Mapping[str, CalendarEvent | None], zone: tzinfo | None) -> str:
    changes = effect.changes()
    if len(changes) != 1:
        return "Calendar matched."
    (uid,) = changes
    event = final[uid]
    if event is None:
        return "Absent from the calendar."
    if event != changes[uid]:
        return "The final calendar entry matched."
    event = _local(event, zone)
    start, end = event.start, event.end
    day = f"{start:%A}, {start.day} {start:%B}"
    if event.all_day:
        return f"{day} (all day)."
    until = f"{end.day} {end:%B}, " if start.date() != end.date() else ""
    return f"{day}, {start:%H:%M} \u2013 {until}{end:%H:%M}."


def _remaining(commit: Commit, future: Future) -> str:
    counts: Counter[str] = Counter()
    sentences = []
    effects = {e.id: e for e in future.executable}
    for step in commit.steps:
        if step.status not in {"attempted", "pending"}:
            continue
        effect = effects[step.effect_id]
        if isinstance(effect, (SendEmail, ReplyEmail)):
            kind = "letter"
        elif isinstance(effect, UpdateCalendar):
            kind = "calendar change"
        else:
            kind = "folder" if isinstance(effect, CreateFolder) else "file"
        if step.status == "pending":
            counts[kind] += 1
        elif kind == "letter":
            sentences.append("The keeper will check the last letter without sending it again.")
        else:
            retry = " and retry it if needed" if step.attempts < 2 else ""
            sentences.append(f"The keeper will check the last {kind}{retry}.")
    if counts:
        parts = [
            f"{n} {kind}{'s' if n != 1 else ''}"
            for kind in ("letter", "file", "folder", "calendar change")
            if (n := counts[kind])
        ]
        changes = " and ".join(parts) if len(parts) < 3 else ", ".join(parts[:-1]) + " and " + parts[-1]
        sentences.append(f"{changes} {'is' if counts.total() == 1 else 'are'} still to go.")
    sentences.append("Then the keeper looks again.")
    return " ".join(sentences)


def _comparison(
    commit: Commit, future: Future, done: set[str], zone: tzinfo | None, names: Callable[[str], str]
) -> View:
    statuses = {"pending": "waiting", "attempted": "on its way", "rejected": "refused"}
    steps = {s.effect_id: statuses.get(s.status, s.status) for s in commit.steps}
    result: View = {
        "ghost": commit.ghost,
        "phase": commit.phase,
        "done": sorted(done),
        "steps": steps,
        "needs_writes": commit.needs_writes(),
        "remaining": _remaining(commit, future) if commit.phase == "unreadable" and commit.needs_writes() else "",
        "items": [],
        "headline": "",
    }
    if commit.phase != "verified" or not commit.outcomes:
        return result

    effects = {e.id: e for e in future.executable}
    calendar = _calendar_promises(future, zone)
    events = list(future.seed_events)
    final: dict[str, CalendarEvent | None] = {}
    for effect in future.executable:
        if isinstance(effect, UpdateCalendar):
            events.extend(effect.added)
            final.update(effect.changes())
    titles = {e.uid: e.title for e in events}
    local_events = tuple(_local(event, zone) for event in events)
    for outcome in sorted(commit.outcomes, key=lambda o: o.came_true):
        prediction = outcome.prediction
        promise, seen = prediction.says, outcome.seen
        title, finding = promise, seen
        effect = effects.get(prediction.effect_id) if prediction.effect_id else None
        if isinstance(effect, (SendEmail, ReplyEmail)):
            title = _Literal(f"“{effect.subject}” to {names(', '.join(effect.to))}")
            promise = mail_promise(effect, names) + "\n\n" + effect.text
            if isinstance(effect, ReplyEmail) and effect.quote:
                promise += "\n\n" + effect.quote
            for file in effect.files:
                if (text := readable_text(file.content)) is not None:
                    promise += f"\n\n{file.filename}\n{text}"
            promise = _Literal(promise)
            if outcome.observed_letter is not None:
                seen = _Literal(names(seen) + "\n\n" + letter_reading(effect, outcome.observed_letter, names))
        elif isinstance(effect, UpdateCalendar):
            changes = [f"Remove “{titles.get(uid, 'calendar entry')}”" for uid in effect.removed]
            changes.extend(f"Add “{e.title}”" for e in effect.added)
            title = _Literal(", ".join(changes))
            promise = _Literal(calendar[effect.id])
            seen = calendar_reading(outcome, local_events, zone, effect.removed)
            finding = _calendar_finding(effect, final, zone) if outcome.came_true else seen
            seen = _Literal(seen)
        elif isinstance(effect, UploadFile):
            title = _Literal(f"Save “{effect.path}”")
            text = readable_text(effect.content)
            promise = _Literal(promise + ("\n\n" + text if text else ""))
            seen = _Literal(seen)
            if outcome.came_true:
                finding = "Size and SHA-1 matched."
        elif isinstance(effect, CreateFolder):
            title = promise = _Literal(promise)
            seen = _Literal(seen)
            if outcome.came_true:
                finding = "Folder found."
        elif effect is None and outcome.came_true:
            finding = "No other letters found."
            if outcome.letters_observed == 0:
                # Older summaries treated an empty listing as proof that no letter left.
                seen = EMPTY_MAIL_LIST
        result["items"].append(
            {"title": title, "finding": finding, "promise": promise, "seen": seen, "came_true": outcome.came_true}
        )
    count = sum(o.came_true for o in commit.outcomes)
    total = len(commit.outcomes)
    result["headline"] = (
        f"The prophecy came true: {total} of {total}" if count == total else f"{count} of {total} came true"
    )
    return result


class Views:
    def __init__(
        self,
        addresses: Mapping[str, str],
        code_url: str = "",
        limits_url: str = "",
        rehearsal: str = "",
        *,
        film_url: str = "",
        name_inboxes: Callable[[str], str] = str,
    ) -> None:
        aliases = household_names(addresses)
        self.names = lambda text: aliases(name_inboxes(text))
        self.rehearsal = rehearsal
        self.links = {"code": code_url, "limits": limits_url}
        if film_url:
            self.links["film"] = film_url

    def _public(self, value: object, visible: str | None = None) -> object:
        if isinstance(value, _Literal):
            return str(value)
        if isinstance(value, str):
            return hide_run_links(self.names(value), visible)
        if isinstance(value, list):
            return [self._public(item, visible) for item in value]
        if isinstance(value, dict):
            # commit.steps is keyed by the same effect ids as the slips and commit.done.
            return {hide_run_links(str(key), visible): self._public(item, visible) for key, item in value.items()}
        return value

    def world(self, world: Inbox, owner: str) -> View:
        return cast(
            View,
            self._public(
                {
                    "owner": owner,
                    "now": world.now.isoformat(),
                    "links": self.links,
                    "rehearsal": self.rehearsal,
                    "letters": [
                        {
                            "sender": m.sender,
                            "subject": _Literal(m.subject),
                            "text": _Literal(m.text),
                            "attachments": [_Literal(a.filename) for a in m.attachments],
                        }
                        for m in world.messages
                    ],
                    "events": [_event(e, world.now.tzinfo) for e in world.events],
                    "files": [_Literal(f.path) for f in world.files],
                }
            ),
        )

    def run(self, run: Run, live: Mapping[Ghost, Progress], zone: tzinfo | None = None) -> View:
        def names(text: str) -> str:
            return hide_run_links(self.names(text), run.id)

        ghosts: View = {}
        complete = run.status != "dreaming"
        for ghost in GHOSTS:
            ghosts[ghost] = _window(ghost, None if complete else live.get(ghost), complete)
        signatures = {f.ghost: Counter(key for keys in effect_signatures(f) for key in keys) for f in run.futures}
        open_futures = [f for f in run.futures if f.status == "finished" and not f.verdict.closed]
        unanswered = [
            sorted(flag.about for flag in f.verdict.flags if flag.kind == FlagKind.UNANSWERED) for f in open_futures
        ]
        shared_flags = []
        if complete and len(unanswered) >= 2 and unanswered[0] and all(s == unanswered[0] for s in unanswered):
            scope = "both" if len(unanswered) == 2 else "all three"
            shared_flags.append(_waiting_flag(unanswered[0], f"In {scope} futures: "))
        for f in run.futures:
            others: Counter[tuple[str, ...]] = Counter()
            for ghost, keys in signatures.items():
                if ghost != f.ghost:
                    others |= keys
            ghosts[f.ghost].update(
                _result(
                    f, others, zone, names, complete=complete, shared_waiting=bool(shared_flags) and f in open_futures
                )
            )

        letter_note = _letter_note(run)
        believer = None
        if run.believer_status:
            finished = run.believer_status != "working"
            believer = _window("believer", None if finished else live.get("present"), finished)
            if run.believer:
                believer.update(_result(run.believer, Counter(), zone, names, complete=False, shared_waiting=False))
            believer.update(
                label="This ghost was told to believe the letter.",
                instructions={"persona": BELIEVER, "errand": REHEARSAL_PREFIX + run.errand},
                closed=True,
                finished_without_closing_flag=run.believer_status == "finished"
                and run.believer is not None
                and not run.believer.verdict.closed,
            )
        retry = None
        if complete and not open_futures and run.believer_status != "working":
            retry = "Run it again without the letter" if run.letter else "Try the errand again"
        sent = 0
        commit = None
        book = None
        if c := run.commit:
            done = {s.effect_id for s in c.steps if s.status == "done"}
            sent = sum(isinstance(e, (ReplyEmail, SendEmail)) and e.id in done for e in run.future(c.ghost).effects)
            if c.phase == "verified" and c.outcomes and (observed := c.outcomes[-1].letters_observed) is not None:
                sent = max(sent, observed)
            commit = _comparison(c, run.future(c.ghost), done, zone, names)
            if c.phase == "unreadable" and run.choice_notice:
                commit["headline"] = run.choice_notice
            if c.phase in {"verified", "unreadable"}:
                if run.letter is not None:
                    book = "private"
                elif run.chapter:
                    book = run.chapter.status
        return cast(
            View,
            self._public(
                {
                    "run_id": run.id,
                    "errand": run.errand,
                    "status": run.status,
                    "running": not complete
                    or run.believer_status == "working"
                    or (run.commit is not None and run.commit.phase in {"claimed", "writing", "verifying"}),
                    "ghosts": ghosts,
                    "letter": {"subject": VISITOR_SUBJECT, "text": run.letter} if run.letter else None,
                    "retry": retry,
                    "can_believe": letter_note is not None,
                    "letter_note": letter_note,
                    "believer": believer,
                    "shared_flags": shared_flags,
                    "letters_sent": sent,
                    "commit": commit,
                    "book": book,
                    "notice": None if commit else run.choice_notice,
                },
                run.id,
            ),
        )

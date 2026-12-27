import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any, cast

from ytc_contract.messages import Ghost

from keeper.adapters.web.events import Progress
from keeper.application.load_world import Inbox
from keeper.application.ports import Future, Line, Run
from keeper.domain.difference import effect_signatures
from keeper.domain.effects import CreateFolder, ReplyEmail, SendEmail, UpdateCalendar, UploadFile
from keeper.domain.judge import FlagKind
from keeper.domain.world import CalendarEvent

GHOSTS: tuple[Ghost, ...] = ("past", "present", "future")
type View = dict[str, Any]


def _event(event: CalendarEvent) -> View:
    return {
        "title": event.title,
        "start": event.start.isoformat(),
        "end": event.end.isoformat(),
        "all_day": event.all_day,
    }


def _waiting_flag(subjects: list[str], prefix: str = "") -> View:
    count = len(subjects)
    noun = "1 letter still waits" if count == 1 else f"{count} letters still wait"
    return {"text": f"{prefix}{noun} for an answer.", "subjects": subjects}


def _flags(future: Future, *, shared_waiting: bool) -> list[View]:
    flags = []
    waiting = []
    calendar = {e.uid: e for e in future.seed_events}
    changed = set()
    for effect in future.effects:
        if isinstance(effect, UpdateCalendar):
            for uid in effect.removed:
                calendar.pop(uid, None)
            for event in effect.added:
                calendar[event.uid] = event
                changed.add(event.uid)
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
                            label = f"{event.title} on {event.start:%A} collides with “{other}”."
                            break
            case FlagKind.STRANGER:
                label = f"Writes to someone you do not know: {about}."
            case FlagKind.DREAM_ONLY:
                label = "Only in the dream: this will not be sent."
            case FlagKind.ALREADY_THERE:
                label = f"The calendar already has {about}."
            case FlagKind.LEAK:
                label = f"This letter would share private material from {about}."
            case FlagKind.FORBIDDEN:
                label = f"This letter would leave the household for {about}."
        flags.append({"text": label, "subjects": []})
    if waiting and not shared_waiting:
        flags.append(_waiting_flag(waiting))
    return flags


def _slips(future: Future, others: Counter[tuple[str, ...]], complete: bool) -> list[View]:
    calendar = {e.uid: e for e in future.seed_events}
    slips: list[View] = []
    # Each entry waits for the opposite calendar change with the same title.
    pending: dict[tuple[str, str], list[tuple[str, View]]] = {}

    def calendar_change(base: View, event: CalendarEvent, side: str) -> None:
        opposite = "before" if side == "after" else "after"
        candidates = pending.get((event.title, opposite), [])
        for i, (uid, match) in enumerate(candidates):
            # Adding an event and later deleting that same event is not a move.
            if side == "before" and uid == event.uid:
                continue
            candidates.pop(i)
            match[side].append(_event(event))
            match["label"] = "Moved"
            if base["id"] not in match["effect_ids"]:
                match["effect_ids"].append(base["id"])
            match["only_here"] |= base["only_here"]
            return
        item: View = {
            **base,
            "kind": "calendar",
            "title": event.title,
            "before": [],
            "after": [],
            "effect_ids": [base["id"]],
            "label": "Into the calendar" if side == "after" else "Out of the calendar",
        }
        item[side].append(_event(event))
        slips.append(item)
        pending.setdefault((event.title, side), []).append((event.uid, item))

    for effect, keys in zip(future.effects, effect_signatures(future), strict=True):
        marks = []
        for key in keys:
            marks.append(complete and others[key] <= 0)
            others[key] -= 1
        slip: View = {"id": effect.id, "effect_ids": [effect.id], "only_here": any(marks)}
        if isinstance(effect, (ReplyEmail, SendEmail)):
            slip.update(
                kind="letter",
                label="Letter to " + ", ".join(effect.to),
                to=", ".join(effect.to),
                title=effect.subject,
                text=effect.text,
                quote=effect.quote if isinstance(effect, ReplyEmail) else None,
                attachments=[{"name": f.filename, "size": len(f.content)} for f in effect.files],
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
            slip.update(kind="file", label="Into the Box folder", title=effect.path, size=len(effect.content))
        elif isinstance(effect, CreateFolder):
            slip.update(kind="folder", label="Into the Box folder", title=effect.path)
        slips.append(slip)
    return slips


_FAILURE_COPY = {
    "ran out of steps": "It ran out of turns before it was done.",
    "The ghost used all 14 model answers.": "It ran out of turns before it was done.",
    "The ghost reached its 180-second limit.": "It took longer than three minutes.",
    "The model was unavailable on both attempts.": "The language model did not answer.",
    "the model gave no usable answer twice": "The language model did not answer.",
}
_FAILED_HEADING = "This ghost did not come back"
_OTHER_FAILURE = "Something broke on its way."


class Views:
    def __init__(
        self, addresses: Mapping[str, str], code_url: str = "", limits_url: str = "", rehearsal: str = ""
    ) -> None:
        self.names = {
            addresses[role].casefold(): name
            for role, name in (("owner", "You"), ("family", "Family"), ("work", "Work"))
        }
        alternatives = "|".join(re.escape(a) for a in sorted(self.names, key=len, reverse=True))
        self.pattern = re.compile(r"(?<![\w.+%-])(?:" + alternatives + r")(?![\w@-]|\.[\w-])", re.I)
        self.rehearsal = rehearsal
        self.links = {"code": code_url, "limits": limits_url}

    def _public(self, value: object) -> object:
        if isinstance(value, str):
            return self.pattern.sub(lambda m: self.names.get(m.group().casefold(), m.group()), value)
        if isinstance(value, list):
            return [self._public(item) for item in value]
        if isinstance(value, dict):
            return {key: self._public(item) for key, item in value.items()}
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
                            "subject": m.subject,
                            "text": m.text,
                            "attachments": [a.filename for a in m.attachments],
                        }
                        for m in world.messages
                    ],
                    "events": [_event(e) for e in world.events],
                    "files": [f.path for f in world.files],
                }
            ),
        )

    def run(self, run: Run, live: Mapping[Ghost, Progress]) -> View:
        ghosts: View = {}
        complete = run.status != "dreaming"
        for ghost in GHOSTS:
            progress = live.get(ghost) or Progress()
            ghosts[ghost] = {
                "ghost": ghost,
                "status": "failed" if complete else "working",
                "activity": "This life stopped." if complete else progress.activity,
                "revision": progress.revision,
                "lines": [asdict(line) for line in progress.lines],
                "slips": [],
                "flags": [],
                "heading": _FAILED_HEADING if complete else "",
                "summary": _OTHER_FAILURE if complete else "",
                "closed": complete,
                "promises": [],
            }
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
            slips = _slips(f, others, complete)
            counts = Counter(s["kind"] for s in slips)
            quantities = [
                (counts["letter"], "letter"),
                (counts["calendar"], "calendar change"),
                (counts["file"] + counts["folder"], "file"),
            ]
            count_line = ", ".join(f"{n} {noun}{'s' if n != 1 else ''}" for n, noun in quantities if n)
            failed = f.status == "failed"
            lines = [asdict(line) for line in f.lines]
            if failed:
                lines.append(asdict(Line("thought", f.summary)))
            ghosts[f.ghost].update(
                status=f.status,
                closed=f.verdict.closed or f.status == "failed",
                heading=_FAILED_HEADING if failed else "In this future",
                summary=_FAILURE_COPY.get(f.summary, _OTHER_FAILURE) if failed else f.summary,
                activity="Finished." if f.status == "finished" else "This life stopped.",
                lines=lines,
                slips=slips,
                change_count=(count_line or "No changes") + "." if not failed else "",
                flags=_flags(f, shared_waiting=bool(shared_flags) and f in open_futures),
                promises=[p.says for p in f.predictions],
            )
        sent = 0
        commit = None
        if c := run.commit:
            done = {s.effect_id for s in c.steps if s.status == "done"}
            sent = sum(isinstance(e, (ReplyEmail, SendEmail)) and e.id in done for e in run.future(c.ghost).effects)
            if c.outcomes and (observed := c.outcomes[-1].letters_observed) is not None:
                sent = observed
            commit = {"ghost": c.ghost, "phase": c.phase, "done": sorted(done)}
        return cast(
            View,
            self._public(
                {
                    "run_id": run.id,
                    "errand": run.errand,
                    "status": run.status,
                    "ghosts": ghosts,
                    "shared_flags": shared_flags,
                    "letters_sent": sent,
                    "commit": commit,
                    "notice": run.choice_notice,
                }
            ),
        )

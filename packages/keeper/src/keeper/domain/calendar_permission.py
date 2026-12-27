import re
from collections.abc import Iterable, Iterator
from datetime import UTC

from keeper.domain.effects import Effect, UpdateCalendar
from keeper.domain.world import CalendarEvent

_SENTENCE = re.compile(r"[^.!?]+[.!?]*")
_CONDITION = re.compile(r"\b(?:if|unless|whether)\b")
_NEGATION = re.compile(r"\b(?:not|never|no|without)\b|n't\b")
_NEXT = re.compile(r"(?:, *| )(?:and(?: then)?|then|also),? ")
_REQUEST = re.compile(
    r"(?:(?:and(?: then)?|then|also|so|but),? )?"
    r"(?:(?P<question>(?:can|could|would|will) you),? |i (?:want|need) you to |i'd like you to |let's )?"
    r"(?:please,? )?"
    r"(?:(?P<move>move|remove|reschedule|postpone|delete|cancel|shift)|"
    # A coordinated request can start with another instruction, e.g. "Tell Sam ... and cancel lunch."
    r"tell [\w-]+(?: that .+)?$|email|send|sort|confirm|write|reply|call|book|make|check)\b"
)
_KEEP = re.compile(r"\b(?:keep|leave)\b")
_FILLER = re.compile(
    r"an|the|my|our|your|please|of|start|beginning|end|years?|new|eve|nye|days?|weeks?|months?|weekend|"
    r"morning|afternoon|evening|"
    r"night|today|tomorrow|tonight|this|next|last|noon|midnight|hours?|minutes?|quarters?|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"mon|tues?|wed|thu|thurs|fri|sat|sun|january|february|march|april|may|june|july|august|september|october|"
    r"november|december|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec"
)
_BOUNDARY = re.compile(r"\b(?:to|on|at|from|for|by|until|before|after|and|then|instead)\b")


def _meeting_name(text: str) -> tuple[str, ...]:
    # A participant or a date alone does not identify a meeting.
    subject = text.casefold().partition(" with ")[0]
    return tuple(m[0] for m in re.finditer(r"\b[^\W\d_]{2,}\b", subject) if not _FILLER.fullmatch(m[0]))


def _scopes(sentence: str) -> Iterator[str]:
    start = 0
    for link in re.finditer(r"\b(?:but|so) ", sentence):
        before = sentence[start : link.start()].strip()
        # "But only if ..." qualifies the first instruction. "Anything but ..." is an exception.
        if not (_REQUEST.match(sentence, link.end()) or _KEEP.match(sentence, link.end())):
            continue
        if link[0] == "but " and not (
            before.endswith(",") or _REQUEST.match(before) or re.match(r"(?:do not|don't|never|keep|leave) ", before)
        ):
            continue
        yield before.rstrip(",")
        start = link.end()
    yield sentence[start:].strip()


def _direct_request(scope: str, name: tuple[str, ...], participant: str, *, question: bool) -> bool:
    for index, clause in enumerate(_NEXT.split(scope)):
        verb = _REQUEST.match(clause)
        if not verb or (question and index == 0 and not verb["question"]):
            return False
        if verb["move"]:
            action, comma, tail = clause[verb.end() :].partition(",")
            if comma and not re.fullmatch(r"please|not .+", tail.strip()):
                return False
            subject = _BOUNDARY.split(action, maxsplit=1)[0].strip()
            person = subject.partition(" with ")[2]
            if _meeting_name(subject) == name and (not person or person == participant):
                return True
        # Neither a comma nor a conjunction clears a preceding prohibition.
        if _NEGATION.search(clause):
            return False
    return False


def permits_removal(
    errand: str, title: str, events: Iterable[CalendarEvent] = (), contact_names: Iterable[str] = ()
) -> bool:
    name = _meeting_name(title)
    people = {word for person in contact_names for word in _meeting_name(person)}
    if not set(name).difference(people) or sum(_meeting_name(e.title) == name for e in events) > 1:
        return False
    requested = False
    text = " ".join(errand.casefold().replace("\u2019", "'").replace("\uff1f", "?").split())
    if re.search(r"""["\u201c\u201d\u2018]|(?<!\w)'""", text):
        return False
    participant = title.casefold().partition(" with ")[2]
    for sentence in _SENTENCE.finditer(text):
        for scope in _scopes(sentence[0].rstrip(".!?")):
            if not _CONDITION.search(scope) and _direct_request(scope, name, participant, question="?" in sentence[0]):
                requested = True
            if requested and (stop := _KEEP.search(scope) or _NEGATION.search(scope)):
                words = set(re.findall(r"\w+", scope[stop.end() :]))
                if "it" in words or words.issuperset(name):
                    requested = False
    return requested


def overlaps(first: CalendarEvent, second: CalendarEvent) -> bool:
    start = max(first.start.astimezone(UTC), second.start.astimezone(UTC))
    end = min(first.end.astimezone(UTC), second.end.astimezone(UTC))
    return start < end


def overlapping_additions(event: CalendarEvent, changes: Iterable[Effect]) -> tuple[str, ...]:
    additions: dict[str, CalendarEvent] = {}
    for change in changes:
        if isinstance(change, UpdateCalendar):
            for uid in change.removed:
                additions.pop(uid, None)
            additions.update((added.uid, added) for added in change.added)
    return tuple(uid for uid, added in additions.items() if uid != event.uid and overlaps(added, event))


def matching_title(title: str, events: Iterable[CalendarEvent]) -> str | None:
    proposed = "".join(title.casefold().split())
    for event in events:
        existing = "".join(event.title.casefold().split())
        if existing == proposed or (len(existing) >= 4 and existing in proposed):
            return event.title
    return None

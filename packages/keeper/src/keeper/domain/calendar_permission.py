import re
from collections.abc import Iterable, Iterator
from datetime import UTC

from keeper.domain.effects import Effect, UpdateCalendar
from keeper.domain.world import CalendarEvent

_SENTENCE = re.compile(r"[^.!?]+[.!?]*")
_TIME = re.compile(r"\b(?:after|before|once|when|until|as soon as)\b")
_CONDITION = re.compile(r"\b(?:if|unless|whether|not sure|unsure)\b")
_PRONOUN = re.compile(r"(?:i|you|we|they|he|she|it)\b")
_NEGATION = re.compile(r"\b(?:not|never|no|without)\b|n't\b")
_NEXT = re.compile(r"(?:, *| )(?:and(?: then)?|then|also),? ")
_MOVE = r"move|remove|reschedule|postpone|delete|cancel|shift"
_REQUEST = re.compile(
    r"(?:(?:hi|hello|hey|good morning|good afternoon|good evening),? )?"
    r"(?:(?:and(?: then)?|then|also|so|but),? )?"
    r"(?:(?P<question>(?:can|could|would|will) you),? |i (?:want|need) you to |i'd like you to |let's )?"
    r"(?:please,? )?"
    rf"(?:(?P<move>{_MOVE})|"
    # A coordinated request can start with another instruction, e.g. "Tell Sam ... and cancel lunch."
    r"tell [\w-]+(?: that .+)?$|email|send|sort|confirm|write|reply|call|book|make|check)\b"
)
_KEEP = re.compile(
    r"\b(?:keep|leave|forget|ignore|disregard|scratch|undo|cancel that|never ?mind|kidding|joking|wait|stop|hold on|"
    r"changed my mind|take (?:it|that) back)\b"
)
_RETRACTION = re.compile(rf"{_KEEP.pattern}|{_NEGATION.pattern}")
_UNNAMED = re.compile(
    rf"{_MOVE}|do|proceed|anything|that|one|alone|request|message|cancellation|after|all|just|now|yet|sorry|thanks"
)
_SUFFIX = {"appointment", "meeting", "visit", "event"}
_FILLER = re.compile(
    r"an|the|my|our|your|please|of|start|beginning|end|years?|new|eve|nye|days?|weeks?|months?|weekend|"
    r"morning|afternoon|evening|"
    r"night|today|tomorrow|tonight|this|next|last|noon|midnight|hours?|minutes?|quarters?|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"mon|tues?|wed|thu|thurs|fri|sat|sun|january|february|march|april|may|june|july|august|september|october|"
    r"november|december|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec"
)
_BOUNDARY = re.compile(rf"\b(?:to|on|at|from|for|by|and|then|instead|because|since)\b|{_TIME.pattern}")
_TAIL = re.compile(r"please|not .+|(?:because|since|i'm|i am|i have|i've|i can't|we're|we are) (?!not\b)[^,]+")


def _meeting_name(text: str) -> tuple[str, ...]:
    # A participant or a date alone does not identify a meeting.
    subject = text.casefold().partition(" with ")[0]
    words = tuple(m[0] for m in re.finditer(r"\b[^\W\d_]{2,}\b", subject) if not _FILLER.fullmatch(m[0]))
    return words[:-1] if words and words[-1] in _SUFFIX else words


def _conditional(scope: str) -> bool:
    if _CONDITION.search(scope):
        return True
    for link in _TIME.finditer(scope):
        reference = scope[link.end() :].partition(",")[0].strip()
        if _PRONOUN.match(reference) or re.match(r"(?:ready|\w+ed)\b", reference):
            return True
        # "After Sam and I talk" is conditional. "After lunch and tell Sam" starts another instruction.
        if (next_step := _NEXT.search(reference)) and not _REQUEST.match(reference, next_step.end()):
            return True
        # Keep the subject even when it resembles a date, as in "after June calls".
        phrase = _BOUNDARY.split(reference, maxsplit=1)[0].partition(" with ")[0]
        words = phrase.split()
        if not words or not _meeting_name(phrase):
            continue
        article = words[0] in {"a", "an", "the", "my", "our", "your", "their", "his", "her"}
        if article:
            words = words[1:]
        if len(words) <= 1:
            continue
        if len(words) == 2:
            first, second = words
            if first.endswith("'s") or first.isdigit() or second in {"appointment", "meeting", "event"}:
                continue
            # A noun phrase like "the Harbor review", unlike "the dentist agrees" or "my parents visit".
            if article and not first.endswith("s") and not second.endswith(("s", "ed")):
                continue
        return True
    return False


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
            if comma and not _TAIL.fullmatch(tail.strip()):
                return False
            subject = _BOUNDARY.split(action, maxsplit=1)[0].strip()
            person = subject.partition(" with ")[2]
            if _meeting_name(subject) == name and (not person or person == participant):
                return True
        # Neither a comma nor a conjunction clears a preceding prohibition.
        if _NEGATION.search(clause):
            return False
    return False


def _withdraws(scope: str, name: tuple[str, ...]) -> bool:
    for stop in _RETRACTION.finditer(scope):
        tail = scope[stop.end() :]
        words = set(re.findall(r"\w+", tail))
        if words.issuperset(name) or ("it" in words and tail.strip() != "make it"):
            return True
        # A retraction without another meeting as its object refers back to this request.
        target = _meeting_name(tail)
        if target[-1:] == ("that",) or _PRONOUN.match(tail.partition(" that ")[2]):
            return True
        if all(_UNNAMED.fullmatch(word) for word in target):
            return True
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
            if not _conditional(scope) and _direct_request(scope, name, participant, question="?" in sentence[0]):
                requested = True
            if requested and _withdraws(scope, name):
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

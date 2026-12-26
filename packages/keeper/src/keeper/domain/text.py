import re
import unicodedata
from collections import deque
from collections.abc import Iterable, Iterator, Sequence
from datetime import date
from itertools import islice

_WORD = re.compile(r"[^\W_]+")
_NUMBER = re.compile(r"\d++(?:[ .()\-\u2010\u2013\u1680]{1,2}\d++)*+")
_NON_DIGITS = re.compile(r"\D+")
# The lookahead lets a valid date begin inside an earlier, invalid date candidate.
_DATE = re.compile(
    r"(?<!\d)(?=(?P<stamp>(?P<first>\d{4}|\d{1,2})(?P<sep>[-./\u2010\u2013])"
    r"(?P<month>\d{1,2})(?P=sep)(?P<last>\d{4}|\d{1,2})(?!\d)"
    r"(?:[ T](?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?!\d))?))"
)


def _normalized(text: str) -> str:
    if text.isascii():
        return text
    return "".join(c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf")


def _intern[T](values: Iterable[T], ids: dict[T, int]) -> tuple[int, ...]:
    return tuple(ids.setdefault(value, len(ids)) for value in values)


def _pairs(tokens: tuple[int, ...], offset: int) -> Iterator[tuple[int, int]]:
    return zip(tokens, islice(tokens, offset, None), strict=False)


def word_runs(text: str, run: int = 8) -> frozenset[tuple[str, ...]]:
    """Index short contiguous runs exactly, for reuse across documents."""
    if run < 1:
        raise ValueError("A word run must be positive")
    words = _WORD.findall(_normalized(text).casefold())
    if len(words) < run:
        return frozenset()
    return frozenset(zip(*(islice(words, offset, None) for offset in range(run)), strict=False))


def shares_words(a: str, b: str, run: int = 8) -> bool:
    if run > 8:
        return _shares_long_run(a, b, run)
    left = word_runs(a, run)
    return bool(left) and not left.isdisjoint(word_runs(b, run))


def _shares_long_run(a: str, b: str, run: int) -> bool:
    word_ids: dict[str, int] = {}
    left = _intern(_WORD.findall(_normalized(a).casefold()), word_ids)
    if len(left) < run:
        return False
    right = _intern(_WORD.findall(_normalized(b).casefold()), word_ids)
    if len(right) < run:
        return False

    # Each id represents an exact block of span words. Double the block size
    # until a prefix and suffix together cover a run, even when they overlap.
    span = 1
    while 2 * span < run:
        block_ids: dict[tuple[int, int], int] = {}
        left = _intern(_pairs(left, span), block_ids)
        right = _intern(_pairs(right, span), block_ids)
        span *= 2
    offset = run - span
    return not set(_pairs(left, offset)).isdisjoint(_pairs(right, offset))


def _outside_dates(text: str) -> Iterator[str]:
    start = 0
    for match in _DATE.finditer(text):
        if match.start() < start:
            continue
        year, month, day = match.group("first", "month", "last")
        if len(day) == 4:
            year, day = day, year
        if len(year) != 4 or len(day) > 2:
            continue
        try:
            date(int(year), int(month), int(day))
        except ValueError:
            continue
        yield text[start : match.start()]
        start = match.end("stamp")
    yield text[start:]


def long_numbers(text: str) -> frozenset[str]:
    numbers: set[str] = set()
    for part in _outside_dates(_normalized(text)):
        for match in _NUMBER.finditer(part):
            digits = _NON_DIGITS.sub("", match[0])
            if len(digits) >= 7:
                numbers.add(digits)
    return frozenset(numbers)


def matching_number_sources(sources: Sequence[frozenset[str]], batches: Sequence[set[str]]) -> Iterator[frozenset[int]]:
    """For each batch of outgoing numbers, identify the sources it contains numbers from."""
    longest = max((len(value) for batch in batches for value in batch), default=0)
    patterns: dict[str, int] = {}
    for index, source in enumerate(sources):
        for digits in source:
            if len(digits) <= longest:
                patterns[digits] = patterns.get(digits, 0) | (1 << index)

    # A few long numbers are cheaper to search for directly than to expand into a trie.
    if len(patterns) <= 16:
        for batch in batches:
            text = "|".join(batch)
            mask = 0
            for digits, owners in patterns.items():
                if digits in text:
                    mask |= owners
            yield frozenset(i for i in range(len(sources)) if mask & (1 << i))
        return

    # Aho-Corasick shares prefixes across all files. Each terminal marks its source files,
    # including those whose numbers end at a suffix of the same match.
    edges: list[dict[str, int]] = [{}]
    matches = [0]
    for digits, owners in patterns.items():
        state = 0
        for digit in digits:
            child = edges[state].get(digit)
            if child is None:
                child = len(edges)
                edges[state][digit] = child
                edges.append({})
                matches.append(0)
            state = child
        matches[state] = owners

    suffix = [0] * len(edges)
    queue = deque(edges[0].values())
    while queue:
        state = queue.popleft()
        for digit, child in edges[state].items():
            fallback = suffix[state]
            while fallback and digit not in edges[fallback]:
                fallback = suffix[fallback]
            suffix[child] = edges[fallback].get(digit, 0)
            matches[child] |= matches[suffix[child]]
            queue.append(child)

    for batch in batches:
        mask = 0
        for digits in batch:
            state = 0
            for digit in digits:
                while state and digit not in edges[state]:
                    state = suffix[state]
                state = edges[state].get(digit, 0)
                mask |= matches[state]
        yield frozenset(i for i in range(len(sources)) if mask & (1 << i))

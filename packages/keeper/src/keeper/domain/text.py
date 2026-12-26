import re
import unicodedata
from collections.abc import Iterable, Iterator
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


def shares_words(a: str, b: str, run: int = 8) -> bool:
    if run < 1:
        raise ValueError("A word run must be positive")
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

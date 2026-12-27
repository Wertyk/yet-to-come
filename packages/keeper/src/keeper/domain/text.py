import codecs
import re
import unicodedata
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import date
from itertools import islice

_WORD = re.compile(r"[^\W_]+")
_NUMBER = re.compile(r"\d++(?:[ .()\-\u2010\u2013\u1680]{1,2}\d++)*+")
_NON_DIGITS = re.compile(r"\D+")
_BASIC_DATE = r"(?:19|20)[0-9]{6}"
_STANDALONE_DATE = re.compile(rf"\b{_BASIC_DATE}\b")
# The lookahead lets a valid date begin inside an earlier, invalid date candidate.
_DATE = re.compile(
    r"(?<!\d)(?=(?P<stamp>(?P<first>\d{4}|\d{1,2})(?P<sep>[-./\u2010\u2013])"
    r"(?P<middle>\d{1,2})(?P=sep)(?P<last>\d{4}|\d{1,2})(?!\d)"
    r"(?:[ T](?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?!\d))?"
    rf"|\b(?P<compact>{_BASIC_DATE})T(?:[01]\d|2[0-3])(?:[0-5]\d){{2}}Z?\b))",
    re.IGNORECASE,
)


def excerpt(text: str, limit: int = 80) -> str:
    """Keep complete words so the public view can still recognise every mailbox."""
    line = " ".join(text.split())
    return line if len(line) <= limit else line[:limit].rpartition(" ")[0] + "…"


def readable_text(content: bytes) -> str | None:
    """Decode plain Unicode text regardless of any claimed file format."""
    # The UTF-32 little-endian mark begins with the entire UTF-16 little-endian mark.
    if content.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        encoding = "utf-32"
    elif content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encoding = "utf-16"
    elif content.startswith(codecs.BOM_UTF8):
        encoding = "utf-8-sig"
    elif b"\x00" in content:
        return None
    else:
        encoding = "utf-8"
    try:
        return content.decode(encoding)
    except UnicodeDecodeError:
        return None


def _normalized(text: str) -> str:
    if text.isascii():
        return text
    return "".join(c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf")


def _intern[T](values: Iterable[T], ids: dict[T, int]) -> tuple[int, ...]:
    return tuple(ids.setdefault(value, len(ids)) for value in values)


def _pairs(tokens: tuple[int, ...], offset: int) -> Iterator[tuple[int, int]]:
    return zip(tokens, islice(tokens, offset, None), strict=False)


def words_in(text: str) -> list[str]:
    return [match[0] for match in _WORD.finditer(_normalized(text).casefold())]


def word_runs(text: str, run: int = 8) -> frozenset[tuple[str, ...]]:
    """Index short contiguous runs exactly, for reuse across documents."""
    if run < 1:
        raise ValueError("A word run must be positive")
    words = words_in(text)
    if len(words) < run:
        return frozenset()
    return frozenset(zip(*(islice(words, offset, None) for offset in range(run)), strict=False))


def shares_words(a: str, b: str, run: int = 8) -> bool:
    if run > 8:
        return _shares_long_run(a, b, run)
    left = word_runs(a, run)
    return bool(left) and not left.isdisjoint(word_runs(b, run))


def copies_letter(source: str, output: str, *, whole_only: bool = False) -> bool:
    """Match eight consecutive words, or a substantial letter in its entirety."""
    count = len(_WORD.findall(_normalized(source).casefold()))
    if count >= 5:
        return shares_words(source, output, count if whole_only else min(count, 8))
    # A long code or a wall of symbols may have no words to compare.
    return len("".join(source.split())) >= 40 and source.strip() in output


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


def _valid_date(year: str, month: str, day: str) -> bool:
    try:
        date(int(year), int(month), int(day))
    except ValueError:
        return False
    return True


def _valid_stamp(match: re.Match[str]) -> bool:
    if compact := match["compact"]:
        return _valid_date(compact[:4], compact[4:6], compact[6:])
    first, middle, last = match.group("first", "middle", "last")
    if len(first) == 4 and len(last) <= 2:
        return _valid_date(first, middle, last)
    if len(last) == 4 and len(first) <= 2:
        return _valid_date(last, middle, first) or _valid_date(last, first, middle)
    return False


def _outside_dates(text: str) -> Iterator[str]:
    start = 0
    for match in _DATE.finditer(text):
        if match.start() < start or not _valid_stamp(match):
            continue
        yield text[start : match.start()]
        start = match.end("stamp")
    yield text[start:]


def _compact_date(raw: str) -> bool:
    return re.fullmatch(_BASIC_DATE, raw) is not None and _valid_date(raw[:4], raw[4:6], raw[6:])


def leak_word_runs(text: str) -> frozenset[tuple[str, ...]]:
    """Eight shared words can disclose prose. A window made entirely of calendar dates cannot."""
    normalized = _normalized(text).casefold()
    dated = [m.span("stamp") for m in _DATE.finditer(normalized) if _valid_stamp(m)]
    dated.extend(m.span() for m in _STANDALONE_DATE.finditer(normalized) if _compact_date(m[0]))
    if not dated:
        return word_runs(normalized)
    spans = iter(sorted(dated))
    start, end = next(spans)
    window: deque[str] = deque(maxlen=8)
    runs = set()
    last_nondate = -8
    for index, word in enumerate(_WORD.finditer(normalized)):
        while end <= word.start():
            start, end = next(spans, (len(normalized), len(normalized)))
        if not (start <= word.start() and word.end() <= end):
            last_nondate = index
        window.append(word[0])
        if len(window) == 8 and index - last_nondate < 8:
            runs.add(tuple(window))
    return frozenset(runs)


def long_numbers(text: str) -> frozenset[str]:
    numbers: set[str] = set()
    for part in _outside_dates(_normalized(text)):
        for match in _NUMBER.finditer(part):
            raw = match[0]
            # Only a whole, ungrouped number can be a bare YYYYMMDD.
            if (
                len(raw) == 8
                and _STANDALONE_DATE.match(part, match.start())
                and _valid_date(raw[:4], raw[4:6], raw[6:])
            ):
                continue
            # Keep both interpretations when a leading group could be a list marker or a country code.
            marker = re.match(r"\d+[.)] |^\d(?=[-.(])|^\d(?= \()", raw)
            number = raw[marker.end() :] if marker else raw
            date_parts = re.split(r"[ \u2013\u2010-]+", number)
            if (len(date_parts) > 1 or marker) and all(_compact_date(part) for part in date_parts):
                continue
            digits = _NON_DIGITS.sub("", raw)
            if len(digits) >= 7:
                numbers.add(digits)
            if marker:
                suffix = _NON_DIGITS.sub("", number)
                if len(suffix) >= 7:
                    numbers.add(suffix)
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


# An in-place calendar can contain UIDs derived from previous runs.
RUN_LINK = re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])", re.I)


def hide_run_links(text: str, visible: str | None = None) -> str:
    return RUN_LINK.sub(lambda match: match[0] if match[0] == visible else "[private link]", text)


def household_names(addresses: Mapping[str, str]) -> Callable[[str], str]:
    names = {
        addresses[role].casefold(): name for role, name in (("owner", "You"), ("family", "Family"), ("work", "Work"))
    }
    alternatives = "|".join(re.escape(a) for a in sorted(names, key=len, reverse=True))
    pattern = re.compile(r"(?<![\w.+%-])(?:" + alternatives + r")(?![\w@-]|\.[\w-])", re.I)

    def substitute(text: str) -> str:
        return pattern.sub(lambda m: names.get(m.group().casefold(), m.group()), text)

    return substitute

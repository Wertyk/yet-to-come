from time import perf_counter

import pytest
from keeper.domain.text import long_numbers, shares_words


def test_shares_words_compares_normalized_contiguous_words() -> None:
    original = "Before: Straße foxes carry the lantern over quiet water. After."
    fullwidth_foxes = "\uff46\uff4f\uff58\uff45\uff53"
    eight = f"STRASSE, {fullwidth_foxes} carry\nthe_lan\u200btern—over (QUIET) water!"
    seven = eight.replace("water", "land")
    assert shares_words(original, eight)
    assert shares_words(eight, original)
    assert not shares_words(original, seven)
    assert not shares_words("foxes carry the lantern over quiet water", original)
    assert not shares_words(original, "foxes carry the lantern over quiet water")
    assert not shares_words("one two three eight four five six seven", "one two three four five six seven eight")


def test_shares_words_respects_run_length() -> None:
    assert shares_words("one two three", "two three four", run=2)
    assert not shares_words("one two three", "two three four", run=3)
    assert not shares_words("", "", run=1)
    with pytest.raises(ValueError, match="run"):
        shares_words("one", "two", run=0)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("123456", frozenset()),
        ("1234567", frozenset({"1234567"})),
        ("+972 (54) 123-45-67", frozenset({"972541234567"})),
        ("\uff11\uff12\uff13\u200b\uff14\uff15\u2013\uff16\uff17", frozenset({"1234567"})),
        ("123\u201045\u201167", frozenset({"1234567"})),
        ("123.45-67 and 1234567 and 987 65.43", frozenset({"1234567", "9876543"})),
        ("123   4567", frozenset()),
        ("123\n4567  \r\n1234\u2028567", frozenset()),
        ("123--4567", frozenset({"1234567"})),
        ("12/34:567", frozenset()),
        ("2026-12-28 or 28.12.2026 or 28-12-2026 or 2026-12-28 09:00", frozenset()),
        ("2026-12-28 4111 1111 1111 1111", frozenset({"4111111111111111"})),
        ("4111 1111 1111 1111 28.12.2026", frozenset({"4111111111111111"})),
        ("1234567 2026-12-28 09:00 7654321", frozenset({"1234567", "7654321"})),
        ("12-34-2026-12-28 7654321", frozenset({"7654321"})),
        ("2024-02-29", frozenset()),
        ("2026-02-29", frozenset({"20260229"})),
        ("1234-56-78", frozenset({"12345678"})),
        ("12345-12-28", frozenset({"123451228"})),
    ],
)
def test_long_numbers_extracts_digits_and_skips_valid_dates(text: str, expected: frozenset[str]) -> None:
    assert long_numbers(text) == expected


def test_long_numbers_handles_256_kib_of_separated_digits() -> None:
    count = 128 * 1024
    digits = "1 " * count
    start = perf_counter()
    assert long_numbers(digits) == frozenset({"1" * count})
    assert perf_counter() - start < 2


def test_shares_words_handles_256_kib_of_repeated_words() -> None:
    words = "a " * (128 * 1024)
    near_matches = ("a " * 7 + "b ") * (16 * 1024)
    start = perf_counter()
    assert not shares_words(words, near_matches)
    assert perf_counter() - start < 2


def test_large_word_runs_fit_the_same_input_budget() -> None:
    count = 64 * 1024
    words = "a " * (2 * count)
    near_matches = ("a " * (count - 1) + "b ") * 2
    start = perf_counter()
    assert not shares_words(words, near_matches, run=count)
    assert perf_counter() - start < 2

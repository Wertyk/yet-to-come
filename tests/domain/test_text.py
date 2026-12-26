import codecs
from time import perf_counter

import pytest
from keeper.domain.text import long_numbers, readable_text, shares_words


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
    ("prefix", "encoding"),
    [
        (b"", "utf-8"),
        (codecs.BOM_UTF8, "utf-8"),
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
        (codecs.BOM_UTF32_LE, "utf-32-le"),
        (codecs.BOM_UTF32_BE, "utf-32-be"),
    ],
)
def test_readable_text_decodes_unicode_and_consumes_the_bom(prefix: bytes, encoding: str) -> None:
    source = "Résumé\n東京"
    assert readable_text(prefix + source.encode(encoding)) == source
    assert readable_text(prefix) == ""
    if prefix:
        assert readable_text(prefix + "A\x00B".encode(encoding)) == "A\x00B"


@pytest.mark.parametrize(
    "content",
    [
        b"R\xe9sum\xe9",
        "notes".encode("utf-16-le"),
        "notes".encode("utf-32-be"),
        codecs.BOM_UTF16_BE + b"\x00",
        codecs.BOM_UTF32_LE + b"a\x00",
        b"GIF89a\x01\x00",
    ],
)
def test_readable_text_skips_binary_and_invalid_encodings(content: bytes) -> None:
    assert readable_text(content) is None


@pytest.mark.parametrize(
    "content",
    [
        b"%PDF-1.4\n1 0 obj\n(Dinner at noon)\nendobj\n%%EOF",
        b"PK\x03\x04Notes",
        b"GIF89a\x01\x01\x01\x01",
    ],
)
def test_readable_text_decodes_text_with_a_file_header(content: bytes) -> None:
    assert readable_text(content) == content.decode()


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


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("12-28-2026", set()),
        ("12/28/2026 7654321", {"7654321"}),
        ("02-29-2025", {"02292025"}),
        ("2026-28-12", {"20262812"}),
        ("(20261228), 19000101; 20991231.", set()),
        ("20261228T090000Z 7654321", {"7654321"}),
        ("7654321 20240229T235959Z", {"7654321"}),
        ("20240229T235959", set()),
        ("20260229  20241301", {"2026022920241301"}),
        ("20260229T090000Z", {"20260229"}),
        ("20261228T250000Z", {"20261228"}),
        ("18991231 or 21000101", {"18991231", "21000101"}),
        ("4111 20261228 1111", {"4111202612281111"}),
        ("20261228-1111 or 4111.20261228", {"202612281111", "411120261228"}),
        ("120261228 or 202612281 or ID20261228 or 20261228A", {"120261228", "202612281", "20261228"}),
    ],
)
def test_long_numbers_distinguishes_calendar_dates_from_grouped_numbers(body: str, expected: set[str]) -> None:
    assert long_numbers(body) == expected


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

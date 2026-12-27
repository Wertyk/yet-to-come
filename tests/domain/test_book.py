from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from keeper.domain.book import PAGES, Life, calendar_reading, chapter
from keeper.domain.effects import Journal, SendEmail, UpdateCalendar
from keeper.domain.judge import Flag, FlagKind, Verdict, judge
from keeper.domain.prophecy import Observation, Outcome, Prediction, compare, executable, predictions
from keeper.domain.world import CalendarEvent, World

ADDRESSES = {"owner": "noa@owner.example", "family": "family@home.example", "work": "sam@work.example"}


@pytest.mark.parametrize("chosen", ["past", "future"])
def test_withdrawn_change_is_marked_even_in_an_unchosen_chapter(world: World, chosen: str) -> None:
    call = replace(world.events[0], title="Call with Sam")
    world = replace(world, events=(call,))
    dinner = replace(call, uid="dinner", title="Dinner")
    journal = Journal(
        (
            UpdateCalendar("add", added=(dinner,)),
            UpdateCalendar("remove", removed=(call.uid,), requires_overlap=(dinner.uid,)),
            UpdateCalendar("withdraw", removed=(dinner.uid,)),
        )
    )
    past = Life("past", True, "No changes.", (), Verdict(()), world.events, predictions(()))
    future = Life(
        "future",
        True,
        "Done.",
        journal.effects,
        judge(world, journal, frozenset()),
        world.events,
        predictions(executable(world, journal)),
    )
    pages = chapter("Cancel dinner.", (past, future), chosen, None, ADDRESSES)
    assert set(pages) == set(PAGES)
    story = pages["yet-to-come.md"]
    changes, flags = story.split("## Flags")
    assert changes.count("Only in the dream, not carried out") == 1
    assert "Only in the dream, not carried out" in changes.split("### Change 2")[1].split("### Change 3")[0]
    assert "Remove “Call with Sam”" in changes
    assert "Call with Sam" in flags
    assert "Call with Sam" not in pages["prophecy.md"]


def test_the_sender_in_a_reply_header_is_a_name_but_the_letter_and_quote_are_literal() -> None:
    from keeper.domain.effects import ReplyEmail
    from keeper.domain.prophecy import SentMessage, label_of

    alias = ADDRESSES["family"]
    body = f"Contact {alias} about " + "1234567890abcdef" * 2
    quote = f"Ask {alias}, please."
    reply = ReplyEmail("reply", "original", (alias,), f"Re: {alias}", body, quote=quote)
    text = f"{body}\n\nOn Monday {alias} wrote:\n> {quote}"
    sent = SentMessage("sent", reply.to, reply.subject, text, label_of(reply.id), in_reply_to="original")
    life = Life("past", True, f"Answered {alias}.", (reply,), Verdict(()), (), predictions((reply,)))
    pages = chapter("Answer.", (life,), "past", compare((reply,), Observation((sent,), (), (), ())), ADDRESSES)
    assert "Answered Family." in pages["past.md"]
    assert "On Monday Family wrote:" in pages["prophecy.md"]
    for page in ("past.md", "prophecy.md"):
        assert body in pages[page]
        assert quote in pages[page]
        assert reply.subject in pages[page]


def test_letter_is_a_block_even_with_markdown() -> None:
    body = "Hello\r\n\r# False heading\n\n[click](https://else.example)\n<script>\n\nBye"
    change = SendEmail("internal-id", (ADDRESSES["family"],), "Plan", body)
    life = Life("past", True, "Wrote to family.", (change,), Verdict(()), (), ())
    text = chapter("Answer.", (life,), "past", (), ADDRESSES)["past.md"]
    assert "Family" in text
    assert "internal-id" not in text
    assert "> " in text
    assert "Hello" in text
    assert "Bye" in text
    assert "\n# False" not in text
    assert "[click](" not in text
    assert "<script>" not in text


def test_escaped_letter_for_the_chapter_reader() -> None:
    root = Path("tests/fixtures")
    body = (root / "hostile-letter.txt").read_text()
    change = SendEmail("letter", (ADDRESSES["family"],), "Plan", body)
    life = Life("past", True, "Wrote to family.", (change,), Verdict(()), (), ())
    text = chapter("Answer.", (life,), "past", (), ADDRESSES)["past.md"]
    assert text == (root / "hostile-letter.md").read_text()


def test_calendar_in_the_book_distinguishes_the_promise_from_the_reading() -> None:
    start = datetime(2026, 12, 30, 19, tzinfo=ZoneInfo("America/New_York"))
    dinner = CalendarEvent("d", "Dinner", start, start + timedelta(hours=2))
    midnight = start.replace(hour=0)
    holiday = CalendarEvent("h", "Holiday", midnight, midnight + timedelta(days=1), all_day=True)
    effects = (UpdateCalendar("add", (dinner, holiday)),)
    life = Life("past", True, "Done.", effects, Verdict(()), (), predictions(effects))
    actual = (
        replace(dinner, end=start + timedelta(hours=3)),
        replace(holiday, start=holiday.end, end=holiday.end + timedelta(days=1)),
    )
    outcomes = compare(effects, Observation((), (), (), actual))
    page = chapter("Plan.", (life,), "past", outcomes, ADDRESSES)["prophecy.md"]
    assert "Add “Dinner” from 30 December 2026 19:00 to 30 December 2026 21:00 EST." in page
    assert "The calendar listed “Dinner” from 30 December 2026 19:00 to 30 December 2026 22:00 EST." in page
    assert "Add “Holiday” on 30 December 2026 (all day)." in page
    assert "The calendar listed “Holiday” on 31 December 2026 (all day)." in page
    assert "2026-12-" not in page

    midnight_meeting = replace(holiday, all_day=False)
    outcomes = compare(effects, Observation((), (), (), (dinner, midnight_meeting)))
    page = chapter("Plan.", (life,), "past", outcomes, ADDRESSES)["prophecy.md"]
    assert "The calendar listed “Holiday” from 30 December 2026 00:00 to 31 December 2026 00:00 EST." in page


def test_earlier_calendar_promises_and_observations_are_readable_even_on_recovery() -> None:
    start = datetime(2026, 12, 30, 0, tzinfo=ZoneInfo("America/New_York"))
    event = CalendarEvent("h", "Holiday", start, start + timedelta(days=1), all_day=True)
    old = "“Holiday” from 2026-12-30 00:00:00-05:00 to 2026-12-31 00:00:00-05:00."
    promise = Prediction("add", "Add " + old)
    outcome = Outcome(promise, True, "The calendar listed " + old)
    life = Life("past", True, "Done.", (UpdateCalendar("add", (event,)),), Verdict(()), (), (promise,))
    for results in (None, (outcome,)):
        text = chapter("Plan.", (life,), "past", results, ADDRESSES)["prophecy.md"]
        assert text.count("“Holiday” on 30 December 2026 (all day).") == (2 if results else 1)
        assert "2026-12-" not in text


def test_identical_iso_times_can_describe_different_promises() -> None:
    start = datetime(2026, 12, 30, 0, tzinfo=ZoneInfo("America/New_York"))
    holiday = CalendarEvent("h", "Holiday", start, start + timedelta(days=1), all_day=True)
    meeting = replace(holiday, uid="m", all_day=False)
    effects = (UpdateCalendar("add", (holiday, meeting)),)
    life = Life("past", True, "Done.", effects, Verdict(()), (), predictions(effects))
    page = chapter("Plan.", (life,), "past", None, ADDRESSES)["prophecy.md"]
    assert "Add “Holiday” on 30 December 2026 (all day)." in page
    assert "Add “Holiday” from 30 December 2026 00:00 to 31 December 2026 00:00 EST." in page


def test_earlier_comparison_keeps_a_different_observed_time() -> None:
    start = datetime(2026, 12, 30, 19, tzinfo=ZoneInfo("America/New_York"))
    dinner = CalendarEvent("d", "Dinner", start, start + timedelta(hours=2))
    effects = (UpdateCalendar("add", (dinner,)),)
    life = Life("past", True, "Done.", effects, Verdict(()), (), predictions(effects))
    actual = replace(dinner, end=start + timedelta(hours=3))
    outcomes = compare(effects, Observation((), (), (), (actual,)))
    old = tuple(replace(outcome, observed_calendar=None) for outcome in outcomes)
    page = chapter("Plan.", (life,), "past", old, ADDRESSES)["prophecy.md"]
    reading = calendar_reading(old[0], (dinner,), None)
    assert reading == "The calendar listed “Dinner” from 30 December 2026 19:00 to 30 December 2026 22:00 EST."
    assert reading in page


def test_only_the_chapter_converts_changes_and_observations_to_the_world_zone() -> None:
    zone = ZoneInfo("America/New_York")
    start = datetime.fromisoformat("2026-12-29T15:00:00-05:00")
    call = CalendarEvent("call", "Call", start, start + timedelta(hours=1))
    summer = datetime.fromisoformat("2027-07-14T01:00:00+00:00")
    visit = CalendarEvent("visit", "Visit", summer, summer + timedelta(hours=1))
    effects = (UpdateCalendar("move", (call, visit), ("old",)),)
    prior = replace(call, uid="old", title="Old")
    duplicate = Flag(FlagKind.ALREADY_THERE, f"Visit at {visit.start.isoformat()}", "move")
    life = Life("future", True, "Moved.", effects, Verdict((duplicate,)), (prior,), predictions(effects))
    actual = replace(call, end=call.end + timedelta(hours=1))
    outcomes = compare(effects, Observation((), (), (), (actual, visit)))
    pages = chapter("Plan.", (life,), "future", outcomes, ADDRESSES, zone)
    story, result = pages["yet-to-come.md"], pages["prophecy.md"]
    assert "Remove “Old” from 29 December 2026 15:00 to 29 December 2026 16:00 EST" in story
    assert "Already in the calendar — Visit at 13 July 2027 21:00 EDT" in story
    for page in (story, result):
        assert "Add “Call” from 29 December 2026 15:00 to 29 December 2026 16:00 EST" in page
        assert "Add “Visit” from 13 July 2027 21:00 to 13 July 2027 22:00 EDT" in page
        assert "UTC" not in page
    assert "listed “Call” from 29 December 2026 15:00 to 29 December 2026 17:00 EST" in result
    assert "listed “Visit” from 13 July 2027 21:00 to 13 July 2027 22:00 EDT" in result
    assert "UTC-05:00" in (outcomes[0].observed_calendar or "")
    assert "15:00:00-05:00" in life.predictions[0].says

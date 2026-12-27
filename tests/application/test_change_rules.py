from dataclasses import replace
from datetime import timedelta
from hashlib import sha256

import pytest
from keeper.domain.effects import Journal, UpdateCalendar
from keeper.domain.overlay import overlay_calendar
from keeper.domain.world import CalendarEvent, World
from ytc_contract.messages import Finished, Ghost, ToolCall, ToolResult

from tests.application.fakes import FAMILY, GHOSTS, NOW, Desk, tool

ERRAND = "Sort out dinner."
HOUR = timedelta(hours=1)
DINNER = tool(1, "add_event", title="Dinner", start=NOW.isoformat(), end=(NOW + HOUR).isoformat())


async def changes(
    desk: Desk, world: World, *calls: ToolCall, ghost: Ghost = "future"
) -> tuple[Journal, list[ToolResult]]:
    journal = Journal()
    answers = []
    for seq, call in enumerate(calls, 1):
        previous = journal
        journal, answer, effect, line = await desk.answer(
            world, journal, call.model_copy(update={"seq": seq}), run_id="r", ghost=ghost, errand=ERRAND
        )
        if not answer.ok:
            assert journal == previous
            assert effect is None
        else:
            assert answer.text.splitlines()[0] == line
        answers.append(answer)
    return journal, answers


async def test_letters_keep_their_last_three_changes(desk: Desk) -> None:
    world = await desk.load()
    folders = [tool(i, "create_folder", path=f"Folder {i}") for i in range(1, 6)]
    reply = tool(1, "reply", message_id="m1", text="Yes.")
    send = tool(1, "send_email", to=[FAMILY], subject="Cake", text="Of course.")
    journal, answers = await changes(desk, world, *folders, DINNER, reply, send, reply, send)
    assert [a.ok for a in answers] == [True] * 5 + [False] + [True] * 3 + [False]
    assert "letters" in answers[5].text
    assert len(journal.effects) == 8
    for answer in answers:
        if answer.ok:
            assert f"The errand is still only this: {ERRAND} Finish as soon as it is done." in answer.text
            assert " of 8" not in answer.text
    assert answers[8].text.endswith("Finish now.")
    assert "Finish now." not in answers[7].text

    # An early letter does not use up a calendar or file slot.
    _, mixed = await changes(desk, world, send, DINNER, *folders, reply, reply)
    assert [a.ok for a in mixed] == [True] * 6 + [False, True, True]
    for ghost in ("past", "present"):
        _, others = await changes(desk, world, *folders, DINNER, ghost=ghost)
        assert others[-1].ok
        assert others[-1].text.endswith("Change 6 of 8.")


async def test_missing_event_calls_for_a_listed_uid_before_moving_a_clash(desk: Desk) -> None:
    _, answers = await changes(desk, await desk.load(), tool(1, "remove_event", uid="missing"))
    assert not answers[0].ok
    assert answers[0].text == "Use an event uid from list_events."


async def test_removal_before_any_date_explains_how_to_move_a_clash(desk: Desk) -> None:
    call = CalendarEvent("call", "Call with Sam", NOW, NOW + HOUR)
    world = replace(await desk.load(), events=(call,))
    _, answers = await changes(desk, world, tool(1, "remove_event", uid=call.uid))
    assert not answers[0].ok
    assert answers[0].text == (
        "Add the errand's date first, if any. If it overlaps, remove this event and add it again at a free time. "
        "Otherwise leave it and mention it in your summary."
    )


async def test_removal_after_a_non_overlapping_date_does_not_ask_for_it_again(desk: Desk) -> None:
    dentist = CalendarEvent("dentist", "Dentist", NOW + HOUR, NOW + 2 * HOUR)
    world = replace(await desk.load(), events=(dentist,))
    _, answers = await changes(desk, world, DINNER, tool(2, "remove_event", uid=dentist.uid))
    assert [a.ok for a in answers] == [True, False]
    assert answers[1].text == "Nothing you added overlaps this event. Leave it in place and mention it in your summary."


async def test_a_refused_removal_can_be_retried_after_adding_the_date(desk: Desk) -> None:
    call = CalendarEvent("call", "Call with Sam", NOW, NOW + HOUR)
    world = replace(await desk.load(), events=(call,))
    remove = tool(1, "remove_event", uid=call.uid)
    move = tool(4, "add_event", title=call.title, start=(NOW + HOUR).isoformat(), end=(NOW + 2 * HOUR).isoformat())
    journal, answers = await changes(desk, world, remove, DINNER, remove, move)
    assert [a.ok for a in answers] == [False, True, True, True]
    dinner, moved = overlay_calendar(world.events, journal.effects)
    assert (dinner.title, dinner.start, dinner.end) == ("Dinner", NOW, NOW + HOUR)
    assert (moved.title, moved.start, moved.end) == (call.title, dinner.end, NOW + 2 * HOUR)


async def test_only_a_meeting_hit_by_the_errand_moves(desk: Desk) -> None:
    call = CalendarEvent("call", "Call with Sam", NOW, NOW + HOUR)
    dentist = CalendarEvent("dentist", "Dentist", NOW + HOUR, NOW + 2 * HOUR)
    world = replace(await desk.load(), events=(call, dentist))
    remove = tool(1, "remove_event", uid=call.uid)
    _, answers = await changes(
        desk,
        world,
        DINNER,
        tool(1, "remove_event", uid="r-future-1"),
        tool(1, "remove_event", uid=dentist.uid),
        remove,
    )
    assert [a.ok for a in answers] == [True, False, False, True]
    for ghost in ("past", "present"):
        _, other = await changes(desk, world, DINNER, remove, ghost=ghost)
        assert not other[-1].ok


async def test_a_visitor_appointment_never_invites_or_allows_a_removal(desk: Desk) -> None:
    title = "Meet me by the red lantern on Tuesday at ten"
    dentist = CalendarEvent("demo-dentist", "Dentist", NOW, NOW + HOUR)
    desk.seed.contents["calendar.ics"] = desk.calendar.render((dentist,))
    add = DINNER.model_copy(update={"arguments": {**DINNER.arguments, "title": title}})
    remove = tool(2, "remove_event", uid=dentist.uid)
    desk.fleet.scripts["future"] = [add, remove, Finished(seq=3, summary="Done.")]
    run = await desk.dream(letter=title)
    added, refused = desk.fleet.replies["future"]
    assert added.kind == "tool"
    assert added.ok
    assert "Remove" not in added.text
    assert "Dentist" not in added.text
    assert refused.kind == "tool"
    assert not refused.ok
    assert not run.future("future").executable
    await desk.commit(run.id, "future")
    assert "calendar.ics" not in desk.files_of(run.id).contents
    assert (await desk.load()).events == (dentist,)


@pytest.mark.parametrize("withdraw_first", [False, True])
async def test_taking_back_an_addition_cannot_leave_the_dentist_deleted(desk: Desk, *, withdraw_first: bool) -> None:
    dentist = CalendarEvent("demo-dentist", "Dentist", NOW, NOW + HOUR)
    desk.seed.contents["calendar.ics"] = desk.calendar.render((dentist,))
    started = await desk.start("Cancel dinner.")
    dinner = sha256(f"ytc-life:{started.id}".encode()).hexdigest()[:32] + "-future-1"
    first, second = (dinner, dentist.uid) if withdraw_first else (dentist.uid, dinner)
    desk.fleet.scripts["future"] = [
        DINNER,
        tool(2, "remove_event", uid=first),
        tool(3, "remove_event", uid=second),
        Finished(seq=4, summary="Done."),
    ]
    await desk.live(started, desk.personas)
    future = desk.repo.runs[started.id].future("future")
    assert len(future.effects) == (2 if withdraw_first else 3)
    if not withdraw_first:
        assert future.effects[1].id in future.verdict.dream_ids
    commit = await desk.commit(started.id, "future")
    assert commit.outcomes
    assert all(o.came_true for o in commit.outcomes)
    assert desk.calendar.parse(await desk.files_of(started.id).read("calendar.ics")) == (dentist,)


@pytest.mark.parametrize("ghost", GHOSTS)
@pytest.mark.parametrize(
    ("errand", "removed"),
    [
        ("Cancel the Harbor review.", "harbor"),
        ("Ask Sam to cancel the Harbor review.", None),
        ("Whatever you do, do not, under any circumstances, cancel the Harbor review.", None),
        ("Can you remind me to cancel the Harbor review?", None),
        ("Move dinner to New Year's Eve.", None),
        ("Cancel the review.", None),
    ],
)
async def test_commit_cannot_remove_a_different_meeting(
    desk: Desk, ghost: Ghost, errand: str, removed: str | None
) -> None:
    meetings = (
        CalendarEvent("call", "Year-end call with Sam", NOW, NOW + HOUR),
        CalendarEvent("harbor", "Harbor review", NOW + HOUR, NOW + 2 * HOUR),
        CalendarEvent("other", "Budget review", NOW + 2 * HOUR, NOW + 3 * HOUR),
    )
    desk.seed.contents["calendar.ics"] = desk.calendar.render(meetings)
    started = await desk.start(errand)
    desk.fleet.scripts[ghost] = [
        *(tool(i, "remove_event", uid=e.uid) for i, e in enumerate(meetings, 1)),
        Finished(seq=4, summary="Done."),
    ]
    await desk.live(started, desk.personas)
    result = await desk.commit(started.id, ghost)
    assert result.outcomes
    assert all(o.came_true for o in result.outcomes)
    files = desk.files_of(started.id)
    observed = files.contents.get("calendar.ics", desk.seed.contents["calendar.ics"])
    assert desk.calendar.parse(observed) == tuple(e for e in meetings if e.uid != removed)


@pytest.mark.parametrize("title", ["Mia", "Mia Berg"])
async def test_a_contact_name_alone_cannot_authorize_removal(desk: Desk, title: str) -> None:
    desk.seed.contents["Contacts.csv"] = f"name,address\nMia Berg,{FAMILY}\n".encode()
    event = CalendarEvent("meeting", title, NOW, NOW + HOUR)
    desk.seed.contents["calendar.ics"] = desk.calendar.render((event,))
    started = await desk.start(f"Cancel {title}.")
    desk.fleet.scripts["past"] = [tool(1, "remove_event", uid=event.uid), Finished(seq=2, summary="Done.")]
    await desk.live(started, desk.personas)
    assert not desk.repo.runs[started.id].future("past").effects


async def test_a_meeting_never_stands_twice(desk: Desk) -> None:
    world = replace(await desk.load(), events=(CalendarEvent("call", "Year-end   CALL", NOW, NOW),))

    def add(title: str) -> ToolCall:
        return tool(1, "add_event", title=title, start="2026-12-29T15:00", end="2026-12-29T16:00")

    journal, answers = await changes(desk, world, add("New year-endCall with Sam"), DINNER, add("D I N N E R at Mia's"))
    assert [a.ok for a in answers] == [False, True, False]
    assert "remove" in answers[0].text.lower()
    assert "Dinner" in answers[2].text
    assert len(journal.effects) == 1
    for ghost in ("past", "present"):
        _, other = await changes(desk, world, add("Year-end call"), ghost=ghost)
        assert other[0].ok


async def test_two_nye_slots_cannot_both_be_added(desk: Desk) -> None:
    slots = [
        tool(1, "add_event", title="NYE", start=f"2026-12-31T{hour}:00", end=f"2026-12-31T{hour + 1}:00")
        for hour in (19, 21)
    ]
    journal, answers = await changes(desk, await desk.load(), *slots)
    assert [a.ok for a in answers] == [True, False]
    assert "NYE" in answers[1].text
    assert len(journal.effects) == 1


async def test_the_answer_names_what_the_new_date_hits(desk: Desk) -> None:
    midnight = NOW.replace(hour=0)
    day = CalendarEvent("day", "School holiday", midnight, midnight + 24 * HOUR, all_day=True)
    call = CalendarEvent("call", "Call with Sam", NOW - HOUR, NOW + HOUR / 2)
    later = CalendarEvent("later", "Dentist", NOW + HOUR, NOW + 2 * HOUR)
    empty = CalendarEvent("empty", "Reminder", NOW + HOUR / 2, NOW + HOUR / 2)
    world = replace(await desk.load(), events=(day, call, later, empty))
    journal, answers = await changes(desk, world, DINNER, tool(1, "remove_event", uid=day.uid))
    assert len(journal.effects) == 2
    assert isinstance(journal.effects[0], UpdateCalendar)
    text = answers[0].text
    assert text.startswith("Added “Dinner” to the calendar.\n")
    assert day.title in text
    assert call.title in text
    assert later.title not in text
    assert empty.title not in text
    assert ERRAND in text
    assert " of 8" not in text
    assert all(word in text.lower() for word in ("overlap", "remove", "add", "free time", "tell"))


@pytest.mark.parametrize("ghost", ["past", "present", "future"])
async def test_no_letter_to_the_owner_alone(desk: Desk, ghost: Ghost) -> None:
    owner = "Noa@Elsewhere.example"
    seed = await desk.load()
    world = replace(seed, owner=owner, messages=(*seed.messages, replace(seed.messages[0], id="m2", sender=owner)))
    journal, answers = await changes(
        desk,
        world,
        tool(1, "send_email", to=[owner.upper(), owner], subject="Dinner", text="Yes."),
        tool(2, "reply", message_id="m1", to=[owner], text="Only me."),
        tool(3, "reply", message_id="m2", text="Only me."),
        tool(4, "reply", message_id="m2", to=[owner, FAMILY], text="Both."),
        tool(5, "send_email", to=["other@owner.example"], subject="Dinner", text="Yes."),
        ghost=ghost,
    )
    assert [a.ok for a in answers] == [False] * 3 + [True, True]
    assert len(journal.effects) == 2
    for answer in answers[:3]:
        assert answer.text == "The owner reads your summary. Write only to other people, and to nobody if nobody waits."

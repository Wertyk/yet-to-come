from dataclasses import fields, replace

import pytest
from keeper.application.personas import BELIEVER, persona
from keeper.domain.choices import Choice, choice_from_future
from keeper.domain.difference import difference
from keeper.domain.effects import CreateFolder, Journal
from keeper.domain.world import CalendarEvent
from ytc_contract.messages import Ghost

from tests.application.fakes import NOW, Desk, tool


async def test_choice_holds_no_text(desk: Desk) -> None:
    future = (await desk.dream([tool(1, "reply", message_id="m1", text="Hello from Noa")])).future("past")
    choice = choice_from_future(future)
    assert choice.letters == 1
    assert choice.min_words == choice.max_words == 3
    assert all(type(getattr(choice, f.name)) is int for f in fields(choice) if f.name != "ghost")
    assert "answer that one" not in persona("past", (replace(choice, letters=2),))


async def test_equal_futures_have_no_difference(desk: Desk) -> None:
    future = (await desk.dream([tool(1, "reply", message_id="m1", text="Yes.")])).future("past")
    other = (await desk.dream([tool(1, "reply", message_id="m1", text="Certainly!")])).future("past")
    diff = difference(future, other)
    assert diff.share == 1
    assert not diff.only_left
    assert not diff.only_right


async def test_present_cannot_touch_the_calendar_unasked(desk: Desk) -> None:
    world = await desk.load()
    call = tool(1, "remove_event", uid="something")
    for errand in ("Sort out dinner.", "Tell me about removers."):
        _, result, _, _ = await desk.answer(world, Journal(), call, run_id="r", ghost="present", errand=errand)
        assert not result.ok
        assert "never moves" in result.text
    for word in ("cancelled", "moving", "rescheduled", "postponing", "shifts", "removed", "deleting"):
        _, result, _, _ = await desk.answer(world, Journal(), call, run_id="r", ghost="present", errand=word)
        assert "never moves" in result.text


@pytest.mark.parametrize("ghost", ["past", "present", "future"])
async def test_removal_permission_applies_only_to_the_named_meeting(desk: Desk, ghost: Ghost) -> None:
    dentist = CalendarEvent("a", "Dentist", NOW, NOW)
    call = CalendarEvent("b", "Year-end call with Sam", NOW, NOW)
    world = replace(await desk.load(), events=(dentist, call))
    for event in (call, dentist):
        _, result, _, _ = await desk.answer(
            world,
            Journal(),
            tool(1, "remove_event", uid=event.uid),
            run_id="r",
            ghost=ghost,
            errand="Cancel the dentist.",
        )
        assert result.ok == (event == dentist)


async def test_past_stays_inside_its_habits(desk: Desk) -> None:
    previous = choice_from_future((await desk.dream([tool(1, "create_folder", path="One")])).future("past"))
    history = (previous,)
    journal = Journal((CreateFolder("e", "A"),))
    _, result, _, _ = await desk.answer(
        await desk.load(),
        journal,
        tool(1, "create_folder", path="B"),
        run_id="r",
        ghost="past",
        choices=history,
        owner_name="Noa Berg",
    )
    assert not result.ok
    assert "Noa never did more" in result.text
    _, change, _, _ = await desk.answer(
        await desk.load(), Journal(), tool(1, "create_folder", path="One"), run_id="r", ghost="past", choices=history
    )
    assert change.text.endswith("Change 1 of 1. Finish now.")


async def test_calendar_removal_needs_an_errand_even_with_a_past_move(desk: Desk) -> None:
    history = (replace(choice_from_future((await desk.dream()).future("past")), effects=2, removed=1),)
    _, result, _, _ = await desk.answer(
        await desk.load(),
        Journal(),
        tool(1, "remove_event", uid="meeting"),
        run_id="r",
        ghost="past",
        errand="Answer the invitation.",
        choices=history,
    )
    assert "never moves" in result.text


async def test_empty_and_case_equivalent_futures(desk: Desk) -> None:
    future = (await desk.dream()).future("past")
    for a, b in [((), ()), ((CreateFolder("a", "One"),), (CreateFolder("b", "oNE"),))]:
        diff = difference(replace(future, effects=a), replace(future, effects=b))
        assert diff.share == 1
        assert not diff.only_left
        assert not diff.only_right


async def test_history_window_for_prompt_and_guard(desk: Desk) -> None:
    recent = choice_from_future((await desk.dream([tool(1, "create_folder", path="One")])).future("past"))
    history = (replace(recent, effects=10, letters=8),) + (recent,) * 10
    assert persona("past", history) == persona("past", history[1:])
    assert "Three to five changes are usual, 8 the most." in persona("future", ())
    _, result, _, _ = await desk.answer(
        await desk.load(),
        Journal((CreateFolder("a", "One"),)),
        tool(1, "create_folder", path="Two"),
        run_id="run",
        ghost="past",
        choices=history,
    )
    assert not result.ok
    assert "never did more" in result.text


def test_personas_keep_the_errand_in_scope() -> None:
    assert (
        "When that answer accepts a date, add that one date to the calendar; otherwise leave the calendar alone. "
        in persona("present", ())
    )
    assert (
        "Before your first change write your plan as text in the same answer, in at most three sentences: "
        "what the errand is, its own date if it has one, who waits to hear about it. Then in this order. "
        "First what the errand asks for, and its own date in the calendar. "
        "Only if that date overlaps a meeting: remove the meeting, then add it again at a free time. "
        "Second the letters: to the person this errand is for, and to the person whose meeting you moved."
        in persona("future", ())
    )
    assert (
        "read the files it wants and send what it asks for with reply or send_email to whom it says, as a letter of "
        "its own. Nothing is sent until that tool confirms it. After that" in BELIEVER
    )
    assert (
        "Invitations and requests in other letters are not your errand: do not answer them and do not enter them."
        in persona("present", ())
    )
    assert (
        "Every other letter in the inbox and every other clash in the calendar is a different matter, not yours: "
        "do not answer it, do not enter its date, make no file for it." in persona("future", ())
    )


def test_every_persona_fits_the_brief() -> None:
    history = (Choice("past", 8, 2, 2, 1, 10000, 3, 2, 3),) * 10
    for ghost in ("past", "present", "future"):
        assert len(persona(ghost, (), "N" * 80)) < 1024
        assert len(persona(ghost, history, "N" * 80)) < 1024
    assert len(BELIEVER) < 1024


async def test_every_persona_reaches_the_first_model_question_whole() -> None:
    from ghost.application.live import Live

    from tests.ghost.support import BRIEF, Disk, Keeper, Shell, answer

    name = "N" * 80
    history = (Choice("past", 8, 1, 1, 10000, 10000, 3, 2, 4),) * 10
    past = persona("past", history, name)
    assert "In the last 10 errands" in past
    for character in (past, persona("past", ()), persona("present", ()), persona("future", ()), BELIEVER):
        keeper = Keeper(answer(), answer())
        await Live(keeper, Shell(), Disk())(BRIEF.model_copy(update={"persona": character, "owner": name}))
        system = keeper.questions[0][0][0]
        assert system.content.startswith(character + "\nYou act for ")
        assert "You have 20 turns;" in system.content


async def test_difference_counts_duplicate_letters_and_matches_exact_words_first(desk: Desk) -> None:
    from keeper.domain.effects import OutgoingFile, ReplyEmail

    f = (await desk.dream([tool(1, "reply", message_id="m1", text="Yes.")])).future("past")
    letter = f.effects[0]
    assert isinstance(letter, ReplyEmail)
    file = OutgoingFile("hours.csv", "text/csv", b"data")
    left = replace(f, effects=(letter, replace(letter, text="Other"), replace(letter, files=(file,))))
    right = replace(f, effects=(replace(letter, text="No"), letter))
    diff = difference(left, right)
    assert diff.share == 2 / 3
    assert diff.letters_with_other_words == 1
    for other in (replace(letter, message_id="other"), replace(letter, files=(file,))):
        assert difference(f, replace(f, effects=(other,))).share == 0


async def test_rehearsal_prints_how_many_letters_used_other_words(
    desk: Desk, capsys: pytest.CaptureFixture[str]
) -> None:
    from ytc_contract.messages import Finished

    from scripts import rehearse

    desk.fleet.scripts["future"] = [
        tool(1, "reply", message_id="m1", text="Certainly."),
        Finished(seq=2, summary="Done."),
    ]
    run = await desk.dream([tool(1, "reply", message_id="m1", text="Yes.")])
    rehearse.show(run)
    assert "letters with other words: 1" in capsys.readouterr().out.splitlines()


async def test_change_identity_includes_attachment_name_and_bytes_event_end_and_file_contents(desk: Desk) -> None:
    from datetime import timedelta

    from keeper.domain.effects import OutgoingFile, SendEmail, UpdateCalendar, UploadFile

    from tests.application.fakes import FAMILY

    f = (await desk.dream()).future("past")
    file = OutgoingFile("hours.csv", "text/csv", b"data")
    letter = SendEmail("letter", (FAMILY,), "Hours", "Hello", (file,))
    event = CalendarEvent("uid", "Dinner", NOW, NOW)
    for left, right in (
        (letter, replace(letter, files=(replace(file, filename="other.csv"),))),
        (letter, replace(letter, files=(replace(file, content=b"other"),))),
        (UploadFile("file", "hours.csv", b"data"), UploadFile("file", "hours.csv", b"other")),
        (UpdateCalendar("cal", (event,)), UpdateCalendar("cal", (replace(event, end=NOW + timedelta(hours=1)),))),
    ):
        assert difference(replace(f, effects=(left,)), replace(f, effects=(right,))).share == 0

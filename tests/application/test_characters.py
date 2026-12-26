from dataclasses import fields, replace

from keeper.application.personas import persona
from keeper.domain.choices import choice_from_future
from keeper.domain.difference import difference
from keeper.domain.effects import CreateFolder, Journal

from tests.application.fakes import Desk, tool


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
        assert "event uid" in result.text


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

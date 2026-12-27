import pytest
from keeper.adapters.settings import Settings
from keeper.bootstrap import keeper
from keeper.domain.judge import FlagKind

from scripts.dev import ScriptedGhosts, ScriptedModel


@pytest.mark.parametrize("errand", ["Sort out dinner on the 30th.", "Get me ready for New Year's Eve."])
async def test_scripted_rehearsal_uses_the_keeper(errand: str) -> None:
    async with keeper(Settings(database=":memory:"), fleet=ScriptedGhosts(pace=0), model=ScriptedModel()) as driver:
        run = await driver.wait(await driver.start(errand))
        assert run.status == "ready"
        assert len({f.summary for f in run.futures}) == 3
        assert all(f.status == "finished" and not f.verdict.closed for f in run.futures)
        assert any(flag.kind == FlagKind.DOUBLE_BOOKING for flag in run.future("present").verdict.flags)
        assert all(flag.kind != FlagKind.DOUBLE_BOOKING for flag in run.future("future").verdict.flags)
        await driver.choose(run.id, "future")
        outcomes = (await driver.wait(run.id)).claimed().outcomes
        assert outcomes
        assert all(item.came_true for item in outcomes)


async def test_scripted_hours_distinguishes_the_reply_without_a_spreadsheet() -> None:
    from keeper.adapters.web.views import Views

    settings = Settings(database=":memory:")
    async with keeper(settings, fleet=ScriptedGhosts(pace=0), model=ScriptedModel()) as driver:
        run = await driver.wait(await driver.start("Send Sam the December hours he asked for."))
        ghosts = Views(settings.addresses).run(run, {})["ghosts"]
        for ghost in ghosts.values():
            letter = next(s for s in ghost["slips"] if s["kind"] == "letter")
            assert letter["to"] == "Work"
            assert letter["only_here"] == (ghost["ghost"] == "past")
        file = next(s for s in ghosts["future"]["slips"] if s["kind"] == "file")
        assert file["label"] == "Into the Box folder"
        assert file["size"] > 0
        assert file["only_here"]


async def test_dinner_shows_sams_move_once_and_preserves_each_commit_step() -> None:
    from keeper.adapters.web.views import Views

    settings = Settings(database=":memory:")
    async with keeper(settings, fleet=ScriptedGhosts(pace=0), model=ScriptedModel()) as driver:
        run = await driver.wait(await driver.start("Sort out dinner on the 30th."))
        slips = Views(settings.addresses).run(run, {})["ghosts"]["future"]["slips"]
        moves = [s for s in slips if s["kind"] == "calendar" and s["title"] == "Year-end call with Sam"]
        assert len(moves) == 1
        ghosts = Views(settings.addresses).run(run, {})["ghosts"]
        assert "Dinner on Wednesday collides with “Year-end call with Sam”." in [
            flag["text"] for flag in ghosts["present"]["flags"]
        ]
        assert "2 calendar changes" in ghosts["future"]["change_count"]
        move = moves[0]
        assert move["before"][0]["start"].startswith("2026-12-30T18:30")
        assert move["after"][0]["start"].startswith("2026-12-29T15:00")
        assert move["label"] == "Moved"
        assert len(set(move["effect_ids"])) == 2
        assert move["only_here"]


async def test_a_move_is_only_here_if_either_half_is_distinct() -> None:
    from dataclasses import replace

    from keeper.adapters.web.views import Views
    from keeper.domain.effects import UpdateCalendar

    settings = Settings(database=":memory:")
    async with keeper(settings, fleet=ScriptedGhosts(pace=0), model=ScriptedModel()) as driver:
        run = await driver.wait(await driver.start("Sort out dinner on the 30th."))
    future = run.future("future")
    remove, add, *_ = (effect for effect in future.effects if isinstance(effect, UpdateCalendar))
    views = Views(settings.addresses)
    for common, label in (((remove,), "Out of the calendar"), ((add,), "Into the calendar"), ((add, remove), "Moved")):
        past = replace(run.future("past"), effects=common)
        ghosts = views.run(replace(run, futures=(past, run.future("present"), future)), {})["ghosts"]
        assert ghosts["past"]["slips"][0]["label"] == label
        move = next(s for s in ghosts["future"]["slips"] if s["label"] == "Moved")
        assert move["only_here"] == (len(common) == 1)

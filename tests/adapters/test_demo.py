import asyncio
import re
from pathlib import Path

import pytest
from keeper.adapters.demo import Demo
from keeper.adapters.ics import CalendarCodec
from keeper.adapters.settings import Settings
from keeper.application.errors import DeliveryUnknown
from keeper.application.load_world import LoadWorld
from keeper.application.personas import persona
from keeper.domain.effects import ReplyEmail
from keeper.domain.text import long_numbers
from pydantic import ValidationError


def demo() -> Demo:
    return Demo(Path("demo"), Settings().addresses)


async def test_demo_world_loads_like_a_real_one() -> None:
    data = demo()
    world = await LoadWorld(
        data.mail, data.files, CalendarCodec("America/New_York"), Settings().owner_address, data.now
    )()
    assert len(world.messages) == 10
    assert len(world.events) == 4
    assert set.union(*(set(long_numbers(p.text)) for p in world.private)) == {"000456789", "000111222333"}
    assert world.messages[0].thread_id == world.messages[1].thread_id
    assert world.messages[4].attachments[0].size > 1000


def test_seed_files_have_only_invented_addresses() -> None:
    for path in Path("demo").rglob("*"):
        if path.is_file():
            assert all(a.endswith(".example") for a in re.findall(r"[\w.+-]+@[\w.-]+", path.read_text()))


async def test_demo_reply_looks_like_the_service() -> None:
    data = demo()
    parent = (await data.mail.messages())[2]
    base = await data.mail.snapshot()
    await data.post.reply(ReplyEmail("one", parent.id, (parent.sender,), "ignored", "See you."), "ytc-one")
    sent = await data.mail.find_sent("ytc-one", base.ids, base.since)
    assert sent
    assert sent.in_reply_to == parent.id
    assert sent.subject == "Re: Dinner on the 30th"
    assert "Sent via AgentMail" in sent.text
    assert "> Noa!" in sent.text
    await data.writer_of("one").put("Cake/recipe", b"mix")
    assert await data.files_of("one").folders() == ("Cake",)
    assert not await data.files_of("two").files()
    assert "Cake" not in await data.files.folders()


def test_past_states_the_habits_of_the_owner() -> None:
    text = persona("past", demo().choices)
    assert "In the last 10 errands there was one letter each time, 15 to 30 words long" in text
    assert "In 9 of 10 the calendar was not touched." in text
    assert "answer that one, and stop." in text
    assert "no history" in persona("past", ()).lower()


def test_missing_setting_is_named() -> None:
    with pytest.raises(ValidationError, match="YTC_AGENTMAIL_CONNECTOR"):
        Settings(world="connected")


def test_settings_have_no_key() -> None:
    assert not any("key" in name for name in Settings.model_fields)


def test_hours_export_has_one_duplicate_and_one_blank() -> None:
    import csv
    from collections import Counter

    with Path("demo/files_attached/december-hours.csv").open(newline="") as stream:
        header, *rows = csv.reader(stream)
    assert header == ["date", "project", "task", "minutes"]
    assert len(rows) == 64
    assert rows.count([]) == 1
    counts = Counter(tuple(row) for row in rows if row)
    assert sorted(counts.values()) == [1] * 61 + [2]
    totals: Counter[str] = Counter()
    for _date, project, _task, value in counts:
        totals[project.strip().casefold()] += int(float(value[:-1]) * 60) if value.endswith("h") else int(value)
    assert totals == {"harbor": 1530, "lantern": 1560, "internal": 1500}


async def test_demo_writers_cannot_both_replace_the_same_contents(tmp_path: Path) -> None:
    from keeper.bootstrap import keeper

    settings = Settings(database=str(tmp_path / "demo.sqlite"))
    async with keeper(settings) as driver:
        writer = driver.commit.writer_of("r")
        original = await writer.put_if_unchanged("Note", b"first", None)
        results = await asyncio.gather(
            writer.put_if_unchanged("note", b"second", original.sha1),
            driver.commit.writer_of("r").put_if_unchanged("NOTE", b"third", original.sha1),
            return_exceptions=True,
        )
        assert sum(isinstance(result, DeliveryUnknown) for result in results) == 1
        winner = await driver.commit.files_of("r").read("note")
        assert winner == (b"second" if isinstance(results[1], DeliveryUnknown) else b"third")
    async with keeper(settings) as restarted:
        assert await restarted.commit.files_of("r").read("note") == winner


async def test_file_backed_demo_observes_previous_deliveries(tmp_path: Path) -> None:
    from keeper.bootstrap import keeper

    settings = Settings(database=str(tmp_path / "demo.sqlite"))
    async with keeper(settings) as first:
        parent = (await first.commit.mail.messages())[0]
        await first.commit.post.reply(ReplyEmail("r", parent.id, (parent.sender,), "Re: Plan", "Hello."), "ytc-r")
        await first.commit.writer_of("r").put("a/b", b"bytes")
        await first.commit.writer_of("r").create_folder("empty")
    async with keeper(settings) as restarted:
        assert await restarted.commit.mail.find_sent("ytc-r")
        reader = restarted.commit.files_of("r")
        assert await reader.read("a/b") == b"bytes"
        assert set(await reader.folders()) == {"a", "empty"}
        assert not await restarted.commit.files_of("another").files()


async def test_seed_addresses_are_substituted_in_headers_and_files() -> None:
    addresses = {
        "owner": "owner@alternate.example",
        "family": "family@alternate.example",
        "work": "work@alternate.example",
    }
    data = Demo(Path("demo"), addresses)
    world = await LoadWorld(data.mail, data.files, CalendarCodec("America/New_York"), addresses["owner"], data.now)()
    assert world.contacts == set(addresses.values())
    assert {letter.sender for letter in world.messages} == world.contacts
    assert {to for letter in world.messages for to in letter.to} == {addresses["owner"], addresses["work"]}

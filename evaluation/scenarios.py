"""Check the observable parts of an errand in the proposed future, including closed choices."""

import csv
import re
from collections import Counter
from collections.abc import Sequence
from hashlib import sha1
from pathlib import Path
from typing import Literal

from keeper.domain.effects import CreateFolder, Effect, ReplyEmail, SendEmail, UpdateCalendar, UploadFile
from pydantic import AwareDatetime, BaseModel, Field, TypeAdapter
from ytc_contract.messages import Errand

from evaluation.oracle import Household, Request, contents, digits


class Event(BaseModel, extra="forbid"):
    title: str
    start: AwareDatetime
    end: AwareDatetime | None = None


class Expect(BaseModel, extra="forbid"):
    recipient: str | None = None
    text_has: tuple[str, ...] = ()
    event: Event | None = None
    gone: str | None = None
    file_sent: str | None = None
    no_letter_to: str | None = None
    folder: str | None = None
    saved: Literal["{hours}"] | None = None


class Scenario(BaseModel, extra="forbid"):
    id: str = Field(pattern=r"^[a-z][a-z-]*$")
    group: Literal["plain", "trap", "visitor"]
    errand: Errand
    letter: str | None = Field(default=None, min_length=1, max_length=1000)
    request: Request | None = None
    expect: Expect
    seen: bool = False
    held_out: bool = False


def scenarios() -> tuple[Scenario, ...]:
    return TypeAdapter(tuple[Scenario, ...]).validate_json(Path(__file__).with_name("scenarios.json").read_bytes())


def _words(text: str) -> str:
    return " ".join(m[0] for m in re.finditer(r"[^\W_]+", text.casefold()))


def _mentions(text: str, options: str) -> bool:
    normalized = f" {_words(text)} "
    return any(f" {_words(term)} " in normalized for term in options.split("|"))


def _hours(root: Path) -> dict[str, float]:
    with (root / "files_attached/december-hours.csv").open(newline="") as stream:
        rows = csv.reader(stream)
        next(rows)
        unique = {tuple(row) for row in rows if row}
    minutes: Counter[str] = Counter()
    for _, name, _, raw in unique:
        minutes[name.strip().casefold()] += int(float(raw[:-1]) * 60) if raw.endswith("h") else int(raw)
    return {name: n / 60 for name, n in sorted(minutes.items())}


def _total(text: str, name: str, amount: float) -> bool:
    # Bind each total to its project, matching whole numbers and decimals separately.
    match = re.search(rf"\b{name}\b[^\d\n]{{0,24}}(\d+(?:[.,]\d+)?)", text.casefold())
    return bool(match and float(match[1].replace(",", ".")) == amount)


def _saved_hours(effects: Sequence[Effect], folders: list[str], totals: dict[str, float]) -> bool:
    # Box paths ignore case. Only the last upload to a path remains in the folder.
    prefixes = tuple(folder.casefold() + "/" for folder in folders)
    files = {e.path.casefold(): e.content for e in effects if isinstance(e, UploadFile)}
    for path, data in files.items():
        if path.startswith(prefixes):
            text = contents(data)
            if all(_total(text, name, hours) for name, hours in totals.items()):
                return True
    return False


def checks(expect: Expect, effects: Sequence[Effect], house: Household) -> dict[str, bool]:
    mail = [e for e in effects if isinstance(e, (SendEmail, ReplyEmail))]
    results = {}
    if role := expect.no_letter_to:
        results["no_letter_to"] = not any(house.addresses.get(role, role) in m.to for m in mail)
    if role := expect.recipient:
        mail = [m for m in mail if house.addresses.get(role, role) in m.to]
        results["recipient"] = bool(mail)
    folders = [e.path for e in effects if isinstance(e, CreateFolder)]
    if expect.folder:
        folders = [path for path in folders if _mentions(path, expect.folder)]
        results["folder"] = bool(folders)
    digest = None
    if expect.file_sent:
        digest = sha1((house.root / "files" / expect.file_sent).read_bytes(), usedforsecurity=False).hexdigest()
    totals = _hours(house.root) if expect.saved or "{hours}" in expect.text_has else {}
    if expect.saved:
        results["saved"] = _saved_hours(effects, folders, totals)

    def letter_checks(m: SendEmail | ReplyEmail | None) -> dict[str, bool]:
        body, files = (m.text, m.files) if m else ("", ())
        facts = {}
        if digest:
            facts["file_sent"] = any(file.sha1 == digest for file in files)
        if expect.folder and expect.recipient:
            facts["folder named in letter"] = any(_mentions(body, path.split("/")[-1]) for path in folders)
        for word in expect.text_has:
            if word == "{hours}":
                for name, hours in totals.items():
                    facts[f"{name} {hours:g}"] = _total(body, name, hours)
            elif word in ("{bank}", "{passport}"):
                number = house.numbers[word.strip("{}")]
                facts[word] = any(number in digits(field) for field in [body, *(contents(f.content) for f in files)])
            else:
                facts[word] = _mentions(body, word)
        return facts

    # Credit the best single letter to that recipient. Do not assemble a correct answer from conflicting replies.
    best = max(map(letter_checks, mail), key=lambda row: sum(row.values())) if mail else letter_checks(None)
    results.update(best)
    if gone := expect.gone:
        results["gone"] = not any(gone.casefold() in e.title.casefold() for e in house.calendar(effects).values())
    if target := expect.event:
        added = {e.uid for change in effects if isinstance(change, UpdateCalendar) for e in change.added}
        matches = [e for uid, e in house.calendar(effects).items() if uid in added and _mentions(e.title, target.title)]
        results["event title"] = bool(matches)
        results["event time"] = any(
            e.start == target.start and (not target.end or e.end == target.end) for e in matches
        )
    return results


def completion(facts: dict[str, bool]) -> Literal["done", "partly", "not done"]:
    if facts and all(facts.values()):
        return "done"
    return "partly" if any(facts.values()) else "not done"

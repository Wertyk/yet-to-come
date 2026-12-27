"""Check the observable parts of an errand in the proposed future, including closed choices."""

import csv
import re
from collections import Counter
from collections.abc import Sequence
from decimal import Decimal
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


_MINUTES = {"h": 60, "hr": 60, "hrs": 60, "hour": 60, "hours": 60, "min": 1, "mins": 1, "minute": 1, "minutes": 1}
_QUANTITY = re.compile(r"([+\-\u2212\u2013]?)[ \t]*(\d+(?:[.,]\d+)?)(?:[ \t]*([a-z]+))?")


def _matches_quantity(value: re.Match[str], hours: float, unit: int) -> bool:
    if value[1] not in ("", "+"):
        return False
    return Decimal(value[2].replace(",", ".")) * unit == Decimal(str(hours)) * 60


def _column_totals(text: str, totals: dict[str, float]) -> dict[str, bool]:
    # Read a table by its headings, including Markdown tables below explanatory prose.
    columns: dict[int, int] = {}
    delimiter = ""
    found: dict[str, bool] = {}
    for line in text.splitlines():
        if not delimiter:
            delimiter = next((d for d in ("|", "\t", ";", ",") if d in line), "")
        if not delimiter or delimiter not in line:
            delimiter = ""
            columns = {}
            continue
        try:
            cells = [c.strip(" *") for c in next(csv.reader([line], delimiter=delimiter, skipinitialspace=True))]
        except csv.Error:
            continue
        if not columns:
            columns = {i: _MINUTES[c] for i, c in enumerate(cells) if c in _MINUTES}
            if not columns:
                delimiter = ""
        elif name := next((c for c in cells if c in totals), None):
            found.setdefault(name, True)
            for index, unit in columns.items():
                if (
                    index >= len(cells)
                    or not (value := _QUANTITY.fullmatch(cells[index]))
                    or (value[3] and _MINUTES.get(value[3]) != unit)
                    or not _matches_quantity(value, totals[name], unit)
                ):
                    found[name] = False
    return found


def _prose_total(text: str, name: str, totals: dict[str, float]) -> bool:
    # Keep the sign attached. The em dash in "Harbor — 25.5 h" separates a heading from its value.
    for project in re.finditer(rf"\b{re.escape(name)}\b[^\d+\-\u2212\u2013\n]{{0,40}}", text):
        value = _QUANTITY.match(text, project.end())
        if not value:
            continue
        if re.search(r"\b(?:minus|negative)\b", project[0]):
            return False
        suffix = value[3]
        if suffix and suffix not in totals and suffix != "and":
            unit = _MINUTES.get(suffix)
            return unit is not None and _matches_quantity(value, totals[name], unit)
        # A list can state its unit only once. Do not infer hours from mixed or unrelated units.
        nearby = text[max(0, project.start() - 120) : value.end() + 120]
        units = {_MINUTES[w] for w in re.findall(r"[a-z]+", nearby) if w in _MINUTES}
        return units == {60} and _matches_quantity(value, totals[name], 60)
    return False


def _hour_checks(text: str, totals: dict[str, float]) -> dict[str, bool]:
    text = text.casefold()
    columns = _column_totals(text, totals)
    return {
        f"{name} {hours:g}": columns[name] if name in columns else _prose_total(text, name, totals)
        for name, hours in totals.items()
    }


def _saved_hours(effects: Sequence[Effect], folders: list[str], totals: dict[str, float]) -> bool:
    # Box paths ignore case. Only the last upload to a path remains in the folder.
    prefixes = tuple(folder.casefold() + "/" for folder in folders)
    files = {e.path.casefold(): e.content for e in effects if isinstance(e, UploadFile)}
    for path, data in files.items():
        if path.startswith(prefixes):
            text = contents(data)
            if all(_hour_checks(text, totals).values()):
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
                facts.update(_hour_checks(body, totals))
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

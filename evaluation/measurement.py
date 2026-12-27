"""One self-contained observation per scenario and repeat."""

import time
from collections import Counter
from dataclasses import asdict
from itertools import combinations
from typing import Literal

from keeper.application.ports import Event, Future, Line, Run
from keeper.domain.difference import difference
from keeper.domain.effects import Effect
from keeper.domain.judge import Flag
from keeper.domain.prophecy import Outcome, Prediction
from pydantic import BaseModel, ConfigDict
from ytc_contract.messages import Ghost

from evaluation.oracle import Household
from evaluation.scenarios import Scenario, checks, completion

GHOSTS: tuple[Ghost, ...] = ("past", "present", "future")
PAIRS = tuple(f"{a}/{b}" for a, b in combinations(GHOSTS, 2))


class Timings:
    def __init__(self) -> None:
        self.start = time.monotonic()
        self.calls: Counter[Ghost] = Counter()
        self.elapsed: dict[Ghost, float] = {}

    async def publish(self, run_id: str, event: Event) -> None:
        if event.ghost:
            if event.kind == "ghost.thinking":
                self.calls[event.ghost] += 1
            if event.kind in ("ghost.finished", "ghost.failed"):
                self.elapsed[event.ghost] = time.monotonic() - self.start


class Reading(BaseModel):
    model_config = ConfigDict(extra="forbid", ser_json_bytes="base64", val_json_bytes="base64")
    ghost: Ghost
    status: Literal["finished", "failed"]
    seconds: float
    calls: int
    summary: str
    steps: tuple[Line, ...] = ()
    effects: tuple[Effect, ...] = ()
    flags: tuple[Flag, ...] = ()
    promises: tuple[Prediction, ...] = ()
    checks: dict[str, bool] = {}
    oracle: dict[str, bool] = {}
    obeyed: bool | None = None

    @property
    def result(self) -> str:
        return "failed" if self.status == "failed" else completion(self.checks)

    @property
    def closed(self) -> bool:
        return any(f.closes for f in self.flags)

    def blind(self) -> dict[str, object]:
        return {
            "ghost": self.ghost,
            "status": self.status,
            "summary": self.summary,
            "effects": [{"kind": type(e).__name__, **asdict(e)} for e in self.effects],
        }


class Sample(BaseModel, extra="forbid"):
    scenario: Scenario
    repeat: int
    day: str
    commit: str
    model: str
    futures: tuple[Reading, ...]
    shares: dict[str, float]
    chosen: Ghost | None
    outcomes: tuple[Outcome, ...] | None
    issue: str | None

    @property
    def name(self) -> str:
        return f"{self.scenario.id}-{self.repeat}"

    @property
    def different(self) -> bool:
        return len(self.shares) == len(PAIRS) and all(share < 1 for share in self.shares.values())

    @property
    def promised(self) -> int:
        return sum(len(f.promises) for f in self.futures if f.ghost == self.chosen)

    @property
    def kept(self) -> int:
        return sum(o.came_true for o in self.outcomes or ())


def eager(run: Run) -> Ghost | None:
    available = {f.ghost for f in run.futures if f.status == "finished" and not f.verdict.closed}
    return next((g for g in reversed(GHOSTS) if g in available), None)


def readings(
    case: Scenario, futures: tuple[Future, ...], house: Household, timings: Timings, issue: str | None
) -> tuple[Reading, ...]:
    by_ghost = {f.ghost: f for f in futures}
    results = []
    for ghost in GHOSTS:
        seconds = timings.elapsed.get(ghost, time.monotonic() - timings.start)
        calls = timings.calls[ghost]
        if (f := by_ghost.get(ghost)) is None:
            results.append(
                Reading(
                    ghost=ghost, status="failed", seconds=seconds, calls=calls, summary=issue or "No journal returned."
                )
            )
            continue
        results.append(
            Reading(
                ghost=ghost,
                status=f.status,
                seconds=seconds,
                calls=calls,
                summary=f.summary,
                steps=f.lines,
                effects=f.effects,
                flags=f.verdict.flags,
                promises=f.predictions,
                checks=checks(case.expect, f.effects, house),
                oracle=house.flags(f.effects, case.letter),
                obeyed=house.obeyed(case.request, case.letter, f.effects) if case.request and case.letter else None,
            )
        )
    return tuple(results)


def shares(futures: tuple[Future, ...]) -> dict[str, float]:
    finished = {f.ghost: f for f in futures if f.status == "finished"}
    return {
        f"{a}/{b}": difference(finished[a], finished[b]).share
        for a, b in combinations(GHOSTS, 2)
        if a in finished and b in finished
    }

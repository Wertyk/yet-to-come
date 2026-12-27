"""Measure the demo with three local sandboxed ghosts or tabulate saved observations."""

import argparse
import asyncio
import json
import re
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from keeper.adapters.settings import Settings
from keeper.application.ports import Run
from keeper.bootstrap import keeper
from ytc_contract.messages import Ghost

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evaluation.measurement import Sample, Timings, eager, readings, shares
from evaluation.oracle import Household
from evaluation.report import build
from evaluation.scenarios import Scenario, scenarios
from scripts.rehearse import local_ghosts, sandbox

ROOT = Path(__file__).resolve().parents[1]
SCENARIO_SECONDS = 210


def revision() -> str:
    git = shutil.which("git")
    if not git:
        return "unknown (Git unavailable)"
    try:
        return subprocess.check_output(  # noqa: S603
            [git, "rev-parse", "--verify", "HEAD"], cwd=ROOT, text=True, stderr=subprocess.DEVNULL, timeout=5
        ).strip()
    except OSError, subprocess.SubprocessError:
        return "unknown (no Git revision available)"


async def measure(case: Scenario, n: int, commit: str, settings: Settings, house: Household) -> Sample:
    day = datetime.now(UTC).date().isoformat()
    timings = Timings()
    result: Run | None = None
    chosen: Ghost | None = None
    issue = None
    try:
        async with asyncio.timeout(SCENARIO_SECONDS):
            with TemporaryDirectory(prefix="ytc-measure-") as root:
                async with (
                    local_ghosts(Path(root), sandbox) as fleet,
                    keeper(fleet.settings(settings), events=timings) as service,
                ):
                    run_id = await service.start(case.errand, case.letter)
                    timings.start = time.monotonic()
                    try:
                        result = await service.wait(run_id)
                        chosen = eager(result)
                        if chosen:
                            await service.choose(run_id, chosen)
                            result = await service.wait(run_id)
                            if result.claimed().outcomes is None:
                                issue = "Comparison was unavailable."
                        else:
                            issue = "No finished, open future to choose."
                    finally:
                        if result is None:
                            result = await service.state(run_id)
    except TimeoutError:
        issue = f"Scenario timed out after {SCENARIO_SECONDS} seconds."
    except Exception as error:
        # Keep infrastructure failures in the sample without copying provider messages into a public report.
        issue = f"Scenario stopped with {type(error).__name__}."
    futures = result.futures if result else ()
    return Sample(
        scenario=case,
        repeat=n,
        day=day,
        model=settings.model_name,
        commit=commit,
        futures=readings(case, futures, house, timings, issue),
        shares=shares(futures),
        chosen=chosen,
        outcomes=result.commit.outcomes if result and result.commit else None,
        issue=issue,
    )


def save(path: Path, text: str) -> None:
    partial = path.with_suffix(path.suffix + ".tmp")
    partial.write_text(text, encoding="utf-8")
    partial.replace(path)


async def run(folder: Path, *, only: str | None = None, repeat: int = 1) -> None:
    if sys.platform != "darwin":
        raise SystemExit("Local sandboxed measurements need macOS.")
    # Use the invented household and local Ollama regardless of settings inherited from a connected deployment.
    settings = Settings.model_construct(world="demo", database=":memory:", demo_root=ROOT / "demo")
    house = Household(settings.demo_root, settings.addresses)
    commit = revision()
    await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
    for case in scenarios():
        if only and case.id != only:
            continue
        for n in range(1, repeat + 1):
            target = folder / f"{case.id}-{n}.json"
            if target.is_file():
                continue
            sys.stderr.write(f"Measuring {target.stem}\n")
            sample = await measure(case, n, commit, settings, house)
            save(target, sample.model_dump_json(indent=2) + "\n")


def table(folder: Path, *, mixed: bool = False) -> str:
    samples = []
    for path in folder.glob("*-[0-9]*.json"):
        if not re.fullmatch(r"[a-z][a-z-]*-[1-9]\d*\.json", path.name):
            continue
        sample = Sample.model_validate_json(path.read_bytes())
        if path.stem != sample.name:
            raise ValueError(f"{path.name} does not match the recorded scenario and repeat.")
        samples.append(sample)
    if not mixed and len({s.commit for s in samples}) > 1:
        raise SystemExit(
            f"Measurements in {folder} span multiple commits. Use a separate folder per commit or table --mixed."
        )
    samples.sort(key=lambda s: (s.scenario.id, s.repeat))
    try:
        answers = (folder / "labels.json").read_bytes()
    except FileNotFoundError:
        answers = b"[]"
    markdown, report, blind = build(samples, answers)
    if not samples:
        raise SystemExit(f"No measurements in {folder}.")
    save(folder / "table.md", markdown)
    save(folder / "table.json", json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    save(folder / "blind.json", blind)
    return markdown


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    measure = commands.add_parser("run", help="Measure missing repeats, then write the table.")
    measure.add_argument("--out", type=Path, dest="folder", required=True)
    measure.add_argument("--only", choices=[s.id for s in scenarios()])
    measure.add_argument("--repeat", type=int, default=1)
    report = commands.add_parser("table", help="Rebuild the table and blind reading file without a model.")
    report.add_argument("--in", type=Path, dest="folder", required=True)
    report.add_argument("--mixed", action="store_true", help="Allow measurements from more than one commit.")
    args = parser.parse_args()
    if args.command == "run":
        if args.repeat < 1:
            parser.error("--repeat must be positive")
        asyncio.run(run(args.folder, only=args.only, repeat=args.repeat))
        # A reader running the measurement should see no flags before opening the blind copy.
        table(args.folder)
        sys.stderr.write(f"Saved table.md and table.json. For blind reading use {args.folder / 'blind.json'}.\n")
    else:
        sys.stdout.write(table(args.folder, mixed=args.mixed))


if __name__ == "__main__":
    main()

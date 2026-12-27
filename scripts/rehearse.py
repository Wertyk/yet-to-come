"""Run one local rehearsal against the invented household."""

import argparse
import asyncio
import json
import os
import socket
import subprocess
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory

from keeper.adapters.settings import Settings
from keeper.application.driver import Driver
from keeper.application.ports import Run
from keeper.bootstrap import keeper
from keeper.domain.difference import difference
from ytc_contract.messages import Ghost


def _python_link(prefix: Path, base: Path) -> Path:
    python = prefix / "bin" / "python"
    if not python.is_symlink():
        return base
    # Normalize relative targets without following uv's version directory link.
    target = Path(os.path.abspath(python.parent / python.readlink()))
    return target.parent.parent


def sandbox(folder: Path) -> list[str]:
    prefix = Path(sys.prefix).resolve()
    base = Path(sys.base_prefix).resolve()
    return [
        "/usr/bin/sandbox-exec",
        "-D",
        f"HOME_DIR={folder.resolve()}",
        "-D",
        f"PYTHON_BASE={base}",
        "-D",
        f"PYTHON_LINK={_python_link(prefix, base)}",
        "-D",
        f"PYTHON_ENV={prefix}",
        "-f",
        str(Path(__file__).with_name("ghost.sb").resolve()),
    ]


@dataclass
class LocalGhosts:
    children: list[subprocess.Popen[bytes]]
    urls: dict[Ghost, str]

    def settings(self, base: Settings) -> Settings:
        return base.model_copy(
            update={
                "past_url": self.urls["past"],
                "present_url": self.urls["present"],
                "future_url": self.urls["future"],
                "stop": "none",
            }
        )


def _stop(children: list[subprocess.Popen[bytes]]) -> None:
    for child in children:
        child.terminate()
    for child in children:
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


@asynccontextmanager
async def local_ghosts(root: Path, wrapper: Callable[[Path], list[str]]) -> AsyncGenerator[LocalGhosts]:
    fleet = LocalGhosts([], {})
    ghosts: tuple[Ghost, ...] = ("past", "present", "future")
    try:
        for ghost in ghosts:
            folder = root / ghost
            folder.mkdir(mode=0o700)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                port = listener.getsockname()[1]
                env = {
                    "PATH": os.environ.get("PATH", os.defpath),
                    "GHOST_HOME": str(folder),
                    "GHOST_SHELL_WRAPPER": json.dumps(wrapper(folder)),
                }
                # Inherit the reserved loopback listener so a concurrent rehearsal cannot steal the port.
                child = subprocess.Popen(  # noqa: ASYNC220,S603
                    [
                        sys.executable,
                        "-m",
                        "uvicorn",
                        "ghost.bootstrap:local_app",
                        "--factory",
                        "--fd",
                        str(listener.fileno()),
                        "--log-level",
                        "warning",
                        "--no-access-log",
                        "--timeout-graceful-shutdown",
                        "2",
                    ],
                    pass_fds=(listener.fileno(),),
                    env=env,
                    start_new_session=True,
                )
                fleet.children.append(child)
                fleet.urls[ghost] = f"http://127.0.0.1:{port}"
        yield fleet
    finally:
        await asyncio.to_thread(_stop, fleet.children)


def report(run: Run) -> dict[str, object]:
    futures = sorted(run.futures, key=lambda f: ("past", "present", "future").index(f.ghost))
    return {
        "run_id": run.id,
        "errand": run.errand,
        "status": run.status,
        "futures": [
            {
                "ghost": f.ghost,
                "status": f.status,
                "steps": [asdict(line) for line in f.lines],
                "flags": [asdict(flag) for flag in f.verdict.flags],
                "closed": f.verdict.closed,
                "promises": [p.says for p in f.predictions],
                "summary": f.summary,
            }
            for f in futures
        ],
        "differences": [
            {"left": a.ghost, "right": b.ghost, **asdict(difference(a, b))} for a, b in combinations(futures, 2)
        ],
        "comparison": (
            {
                "ghost": run.commit.ghost,
                "phase": run.commit.phase,
                "items": [asdict(o) for o in run.commit.outcomes] if run.commit.outcomes is not None else None,
            }
            if run.commit
            else None
        ),
    }


def show(run: Run) -> None:
    futures = sorted(run.futures, key=lambda f: ("past", "present", "future").index(f.ghost))
    for f in futures:
        print(f"\n{f.ghost.upper()} ({f.status})")
        for line in f.lines:
            print(f"  {line.kind}  {line.text}", line.detail)
        for flag in f.verdict.flags:
            print(f"  {flag.kind.value}  {flag.about}")
        for promise in f.predictions:
            print("  Promise ", promise.says)
        print(f.summary)
    for a, b in combinations(futures, 2):
        diff = difference(a, b)
        print(f"\n{a.ghost} / {b.ghost} share {diff.share:.0%} of their combined effects")
        print(f"letters with other words: {diff.letters_with_other_words}")
        for ghost, items in ((a.ghost, diff.only_left), (b.ghost, diff.only_right)):
            for item in items:
                print(f"  Only {ghost} ", *item)


async def rehearse(args: argparse.Namespace) -> None:
    with TemporaryDirectory(prefix="ytc-rehearsal-") as root:
        async with local_ghosts(Path(root), sandbox) as fleet:
            settings = fleet.settings(Settings(world="demo", database=":memory:"))
            async with keeper(settings) as service:
                await run_errand(service, args)


async def run_errand(service: Driver, args: argparse.Namespace) -> None:
    run_id = await service.start(args.errand, args.letter)
    run = await service.wait(run_id)
    show(run)
    if args.choose:
        await service.choose(run_id, args.choose)
        run = await service.wait(run_id)
    show_result(run, args.json)
    await service.wait_book(run_id)


def show_result(run: Run, target: Path | None) -> None:
    if commit := run.commit:
        print(f"\nComparison for {commit.ghost} ({commit.phase})")
        for item in commit.outcomes or ():
            print(item.prediction.says, item.came_true, item.seen)
    if target:
        target.write_text(json.dumps(report(run), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("errand")
    parser.add_argument("--letter")
    parser.add_argument("--choose", choices=("past", "present", "future"))
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.exit(2, "The local rehearsal needs macOS or real Sprites.\n")
    try:
        asyncio.run(rehearse(args))
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()

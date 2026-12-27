import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir

import uvicorn
from fastapi import FastAPI
from pydantic import TypeAdapter, ValidationError
from ytc_contract.messages import Brief

from ghost.adapters import jail
from ghost.adapters.disk import Disk
from ghost.adapters.outbox import Outbox
from ghost.adapters.server import RunningLife, server
from ghost.adapters.shell import Shell
from ghost.application.live import Live

_STARTUP = (
    "Run on a provisioned Sprite with GHOST_SEALED=1 or set GHOST_SHELL_WRAPPER "
    "to a nonempty JSON command list for your sandbox."
)


def _wrapper(root: Path) -> Callable[[Path], tuple[str, ...]]:
    value = os.environ.get("GHOST_SHELL_WRAPPER")
    if os.environ.get("GHOST_SEALED") == "1":
        if value is not None:
            raise SystemExit("A sealed ghost cannot use GHOST_SHELL_WRAPPER to run a command outside its cage.")
        with TemporaryDirectory(prefix="cage-check-", dir=root) as folder:
            jail.check(Path(folder))
        return lambda path: jail.wrapper(path, os.getuid(), os.getgid())
    if value is None:
        raise SystemExit(_STARTUP)
    try:
        args = TypeAdapter(list[str]).validate_json(value, strict=True)
    except ValidationError:
        raise SystemExit(_STARTUP) from None
    if not args or not args[0].strip() or any("\x00" in arg for arg in args):
        raise SystemExit(_STARTUP)
    return lambda _: tuple(args)


def create_app(root: Path, *, poll_timeout: float = 20, command_timeout: float = 30) -> FastAPI:
    root = root.resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    wrapper = _wrapper(root)

    def start(brief: Brief) -> RunningLife:
        folder = TemporaryDirectory(prefix="life-", dir=root)
        try:
            path = Path(folder.name)
            outbox = Outbox()
            live = Live(outbox, Shell(path, wrapper(path), timeout=command_timeout), Disk(path))

            async def run() -> None:
                outbox.finish(await live(brief))

            return RunningLife(brief.run_id, outbox, asyncio.create_task(run()), folder)
        except BaseException:
            folder.cleanup()
            raise

    return server(start, poll_timeout)


def local_app() -> FastAPI:
    root = Path(os.environ.get("GHOST_HOME", str(Path(gettempdir()) / "ytc-ghost")))
    return create_app(root)


def main() -> None:
    app = local_app()
    host = os.environ.get("GHOST_HOST", "0.0.0.0") if os.environ.get("GHOST_SEALED") == "1" else "127.0.0.1"  # noqa: S104
    uvicorn.run(
        app,
        host=host,
        port=int(os.environ.get("GHOST_PORT", "8080")),
        workers=1,
        access_log=False,
    )


if __name__ == "__main__":
    main()

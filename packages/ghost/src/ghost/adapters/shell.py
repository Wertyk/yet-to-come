import asyncio
import os
import signal
import subprocess
from contextlib import suppress
from pathlib import Path

from ghost.application.ports import ShellResult

_OUTPUT_LIMIT = 64 * 1024


class _Output:
    def __init__(self, fd: int, loop: asyncio.AbstractEventLoop) -> None:
        self.fd = fd
        self.loop = loop
        self.kept = bytearray()
        self.truncated = False

    def read(self) -> bool:
        try:
            chunk = os.read(self.fd, 16 * 1024)
        except BlockingIOError:
            return False
        if not chunk:
            self.loop.remove_reader(self.fd)
            return False
        space = _OUTPUT_LIMIT - len(self.kept)
        self.kept.extend(chunk[:space])
        if len(chunk) > space:
            self.truncated = True
        return True

    def finish(self) -> str:
        # Drain only buffered bytes needed for the preview. An inherited pipe need never reach EOF.
        while not self.truncated and self.read():
            pass
        text = self.kept.decode("utf-8", errors="replace")
        if self.truncated:
            text += "\n[Additional output omitted after 64 KiB.]"
        return text


class Shell:
    def __init__(self, folder: Path, wrapper: tuple[str, ...] = (), *, timeout: float = 30) -> None:
        self.folder = folder.resolve(strict=True)
        self.wrapper = wrapper
        self.timeout = timeout

    async def run(self, command: str) -> ShellResult:
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.folder),
            "LANG": "C.UTF-8",
            "TMPDIR": str(self.folder),
        }
        loop = asyncio.get_running_loop()
        # Spawn synchronously so cancellation can never separate a new group from its cleanup.
        with subprocess.Popen(  # noqa: ASYNC220, S603
            [*self.wrapper, "bash", "-c", command],
            cwd=self.folder,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            bufsize=0,
        ) as process:
            # wait() observes the leader independently of descendants that inherited stdout.
            exited = asyncio.create_task(asyncio.to_thread(process.wait))
            timed_out = False
            try:
                if process.stdout is None:
                    raise RuntimeError("The shell needs an output pipe.")
                fd = process.stdout.fileno()
                os.set_blocking(fd, False)
                output = _Output(fd, loop)
                loop.add_reader(fd, output.read)
                async with asyncio.timeout(self.timeout):
                    await asyncio.shield(exited)
            except TimeoutError:
                timed_out = True
            finally:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                if process.stdout is not None:
                    loop.remove_reader(process.stdout.fileno())
                code = await exited
            return ShellResult(code, output.finish(), timed_out)

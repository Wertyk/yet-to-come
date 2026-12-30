import asyncio
import os
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

from ghost.application.ports import ShellResult
from ytc_contract.messages import Brief, ChatMessage, JsonObject, ModelAnswer, ToolInvocation, ToolResult, ToolSpec
from ytc_contract.tools import TOOL_ARGUMENTS

from tests.timing import HANG_TIMEOUT

BRIEF = Brief(
    run_id="life1",
    ghost="present",
    persona="Do exactly what the owner asked.",
    owner="ada@owner.example",
    now=datetime(2026, 12, 28, 9, tzinfo=UTC),
    errand="Find the invitation.",
)


def call(name: str, **arguments: object) -> ToolInvocation:
    return ToolInvocation.model_validate({"id": "call-" + name, "name": name, "arguments": arguments})


def answer(*calls: ToolInvocation, text: str = "") -> ModelAnswer:
    return ModelAnswer(seq=1, text=text, tool_calls=list(calls))


class Keeper:
    def __init__(self, *answers: ModelAnswer) -> None:
        self.answers = deque(answers)
        self.questions: list[tuple[list[ChatMessage], list[ToolSpec]]] = []
        self.actions: list[tuple[str, JsonObject]] = []
        self.results: dict[str, ToolResult] = {}
        self.seq = 0

    async def ask_model(self, messages: list[ChatMessage], tools: list[ToolSpec]) -> ModelAnswer:
        self.questions.append((messages, tools))
        self.seq += 1
        return self.answers.popleft().model_copy(update={"seq": self.seq})

    async def use(self, tool: str, arguments: JsonObject) -> ToolResult:
        TOOL_ARGUMENTS[tool].model_validate(arguments)
        self.actions.append((tool, arguments))
        self.seq += 1
        result = self.results.get(tool, ToolResult(seq=1, ok=True, text="Done."))
        return result.model_copy(update={"seq": self.seq})


class Shell:
    def __init__(self) -> None:
        self.commands: list[str] = []

    async def run(self, command: str) -> ShellResult:
        self.commands.append(command)
        return ShellResult(0, "Invitation for Tuesday", False)


class Disk:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def save(self, name: str, content: bytes) -> str:
        path = "files/" + name
        self.files[path] = content
        return path

    def read(self, path: str) -> bytes:
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]


def process_is_running(pid: int) -> bool:
    # A Linux container's init can leave an already killed orphan waiting to be reaped.
    stat = Path(f"/proc/{pid}/stat")
    try:
        if stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
            return False
    except FileNotFoundError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def wait_for_file(path: Path) -> None:
    while not await asyncio.to_thread(path.exists):  # noqa: ASYNC110 -- the child signals via the filesystem.
        await asyncio.sleep(0.01)


async def wait_for_exit(pid: int) -> None:
    async with asyncio.timeout(HANG_TIMEOUT):
        while process_is_running(pid):  # noqa: ASYNC110 -- a grandchild has no asyncio exit event.
            await asyncio.sleep(0.01)

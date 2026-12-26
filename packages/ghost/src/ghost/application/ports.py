from dataclasses import dataclass
from typing import Protocol

from ytc_contract.messages import ChatMessage, JsonObject, ModelAnswer, ToolResult, ToolSpec


class Keeper(Protocol):
    async def ask_model(self, messages: list[ChatMessage], tools: list[ToolSpec]) -> ModelAnswer: ...
    async def use(self, tool: str, arguments: JsonObject) -> ToolResult: ...


@dataclass(frozen=True, slots=True)
class ShellResult:
    exit_code: int
    output: str
    timed_out: bool


class Shell(Protocol):
    async def run(self, command: str) -> ShellResult: ...


class Disk(Protocol):
    def save(self, name: str, content: bytes) -> str: ...
    def read(self, path: str) -> bytes: ...


class ToolRefused(ValueError):
    """An explanation that can be shown to the model."""

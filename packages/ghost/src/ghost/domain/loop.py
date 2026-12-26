from dataclasses import dataclass, replace
from typing import Literal, Self

MODEL_TURNS = 14
CALLS_PER_ANSWER = 7
RESULT_LIMIT = 20_000
SUMMARY_LIMIT = 2_000


@dataclass(frozen=True, slots=True)
class Call:
    id: str
    name: str
    arguments: str  # Immutable JSON, including nested model arguments.


@dataclass(frozen=True, slots=True)
class Message:
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    calls: tuple[Call, ...] = ()
    tool_name: str | None = None
    tool_call_id: str | None = None


@dataclass(frozen=True, slots=True)
class End:
    kind: Literal["finished", "failed"]
    text: str

    @classmethod
    def finished(cls, summary: str) -> Self:
        return cls("finished", summary.strip()[:SUMMARY_LIMIT])


def _out_of_steps(text: str) -> End:
    return End.finished(text) if text.strip() else End("failed", "ran out of steps")


@dataclass(frozen=True, slots=True)
class Life:
    messages: tuple[Message, ...]
    remaining: int = MODEL_TURNS
    previous: Literal["text", "empty"] | None = None

    @classmethod
    def start(cls, prompt: str, errand: str) -> Self:
        return cls((Message("system", prompt), Message("user", errand)))

    def question(self) -> tuple[Message, ...]:
        if self.remaining == 1:
            return (*self.messages, Message("user", "This is your last turn. Call finish with your summary."))
        return self.messages

    def answer(self, text: str, calls: tuple[Call, ...]) -> Life | Batch | End:
        remaining = self.remaining - 1
        selected = calls[:CALLS_PER_ANSWER]
        dropped = len(calls) - len(selected)
        if remaining == 0:
            selected = tuple(call for call in selected if call.name == "finish")
        if selected:
            return Batch(replace(self, remaining=remaining, previous=None), text, selected, dropped)
        if remaining == 0:
            return _out_of_steps(text)

        kind = "text" if text.strip() else "empty"
        if self.previous == kind:
            return End.finished(text) if kind == "text" else End("failed", "the model gave no usable answer twice")
        reminder = "Use a tool to carry out the errand or call finish with your summary."
        return Life((*self.messages, Message("assistant", text), Message("user", reminder)), remaining, kind)


@dataclass(frozen=True, slots=True)
class Batch:
    life: Life
    text: str
    calls: tuple[Call, ...]
    dropped: int

    def notice(self, index: int) -> str:
        if self.dropped and index == len(self.calls) - 1:
            noun = "call was" if self.dropped == 1 else "calls were"
            return f"\n{self.dropped} further tool {noun} skipped. You can ask for them again."
        return ""

    def resume(self, results: tuple[str, ...]) -> Life | End:
        if self.life.remaining == 0:
            return _out_of_steps(self.text)
        replies = (
            Message("tool", result, tool_name=call.name, tool_call_id=call.id)
            for call, result in zip(self.calls, results, strict=True)
        )
        return replace(self.life, messages=(*self.life.messages, Message("assistant", self.text, self.calls), *replies))


def preview(text: str, path: str, notice: str) -> str:
    suffix = f"\n[Remaining output omitted. Full tool result in {path}.]{notice}"
    return text[: RESULT_LIMIT - len(suffix)] + suffix

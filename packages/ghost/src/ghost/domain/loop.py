from dataclasses import dataclass, replace
from typing import Literal, Self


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
        return cls("finished", summary.strip())


def _out_of_steps(text: str) -> End:
    return End.finished(text) if text.strip() else End("failed", "ran out of steps")


@dataclass(frozen=True, slots=True)
class Life:
    messages: tuple[Message, ...]
    remaining: int
    previous: Literal["text", "empty"] | None = None
    changes: tuple[str, ...] = ()
    has_letter: bool = False
    summary_checked: bool = False

    def change_list(self) -> str:
        if not self.changes:
            return "You have made no changes: nothing was sent, saved or put into the calendar."
        return "Changes you made:\n" + "\n".join(f"{i}. {line}" for i, line in enumerate(self.changes, 1))

    def finish_refusal(self, *, failed_call: bool) -> str | None:
        if failed_call:
            return (
                "finish was not accepted: a call before it in the same answer did not work. Read its answer, "
                "put it right or say in the summary what was not done, then call finish again."
            )
        if not self.remaining or self.summary_checked:
            return None
        if not self.has_letter:
            return (
                "finish was not accepted yet: you have written to nobody. If a letter belongs to the errand, "
                "send it now. If not, call finish again and do not say that you wrote to anybody.\n"
                + self.change_list()
            )
        return (
            "finish was not accepted yet: compare your summary with this list, it is everything that really happened.\n"
            f"{self.change_list()}\n"
            "If the errand needs something that is not in the list, or you moved a meeting and did not write to the "
            "person concerned, do it now. Then call finish again and tell only what is in the list."
        )

    @classmethod
    def start(cls, prompt: str, errand: str, turns: int) -> Self:
        return cls((Message("system", prompt), Message("user", errand)), turns)

    def question(self) -> tuple[Message, ...]:
        if self.remaining == 1:
            prompt = (
                "This is your last turn. Call finish with your summary. Tell the owner only about the changes "
                "in this list; whatever else you planned was not done, say so."
            )
        elif self.remaining == 4:
            if self.has_letter:
                prompt = "4 turns are left. If the errand itself is not done yet, do it now."
            else:
                prompt = (
                    "4 turns are left and you have written to nobody. If the errand asks to tell or answer somebody, "
                    "send it now with what you know and say in it what you are not sure of."
                )
        else:
            return self.messages
        return (*self.messages, Message("user", prompt + "\n" + self.change_list()))

    def answer(self, text: str, calls: tuple[Call, ...], dropped: int = 0) -> Life | Batch | End:
        remaining = self.remaining - 1
        if calls:
            return Batch(replace(self, remaining=remaining, previous=None), text, calls, dropped)
        if remaining == 0:
            return _out_of_steps(text)

        kind = "text" if text.strip() else "empty"
        if self.previous == kind:
            return End.finished(text) if kind == "text" else End("failed", "the model gave no usable answer twice")
        reminder = "Use a tool to carry out the errand or call finish with your summary."
        return replace(
            self,
            messages=(*self.messages, Message("assistant", text), Message("user", reminder)),
            remaining=remaining,
            previous=kind,
        )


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

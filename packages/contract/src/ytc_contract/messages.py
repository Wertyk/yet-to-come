from base64 import b64decode
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, model_validator

type Ghost = Literal["past", "present", "future"]
type RunId = Annotated[str, Field(pattern=r"^[a-z0-9]+$")]
type Errand = Annotated[str, Field(min_length=1, max_length=300)]
type SequenceNumber = Annotated[int, Field(strict=True, ge=1)]
type JsonObject = dict[str, JsonValue]
CHAT_BYTES = 256 * 1024
FILE_BYTES = 256 * 1024


def _check_file_size(encoded: str) -> str:
    if len(b64decode(encoded, validate=True)) > FILE_BYTES:
        raise ValueError("Use a file of at most 256 KiB.")
    return encoded


type FileContent = Annotated[
    str,
    Field(max_length=4 * ((FILE_BYTES + 2) // 3), description="Standard base64 of at most 256 KiB of file data."),
    AfterValidator(_check_file_size),
]


class WireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class Brief(WireModel):
    run_id: RunId
    ghost: Ghost
    persona: str
    errand: Errand
    owner: str
    now: AwareDatetime
    zone: Annotated[str, Field(max_length=128)] | None = None


class ToolInvocation(WireModel):
    id: str
    name: str
    arguments: JsonObject


class ToolSpec(WireModel):
    name: str
    description: str
    parameters: JsonObject


class ChatMessage(WireModel):
    """A chat message, including tool arguments, fits in 256 KiB of compact UTF-8 JSON."""

    role: Literal["system", "user", "assistant", "tool"]
    content: Annotated[str, Field(max_length=CHAT_BYTES)]
    tool_calls: list[ToolInvocation] = Field(default_factory=list)
    tool_name: str | None = None
    tool_call_id: str | None = None

    @model_validator(mode="after")
    def check_role_and_size(self) -> Self:
        if self.tool_calls and self.role != "assistant":
            raise ValueError("Only an assistant message can request tools.")
        if self.role == "tool":
            if not self.tool_name or not self.tool_call_id:
                raise ValueError("A tool message needs its tool name and call id.")
        elif self.tool_name is not None or self.tool_call_id is not None:
            raise ValueError("Only a tool message can answer a tool call.")
        if len(self.model_dump_json(exclude_defaults=True).encode("utf-8")) > CHAT_BYTES:
            raise ValueError("A chat message must fit in 256 KiB of UTF-8 JSON.")
        return self


class ModelCall(WireModel):
    kind: Literal["model"] = "model"
    seq: SequenceNumber
    messages: Annotated[list[ChatMessage], Field(max_length=120)]
    tools: Annotated[list[ToolSpec], Field(max_length=20)]


class ToolCall(WireModel):
    kind: Literal["tool"] = "tool"
    seq: SequenceNumber
    name: str
    arguments: JsonObject


class Finished(WireModel):
    kind: Literal["finished"] = "finished"
    seq: SequenceNumber
    summary: Annotated[str, Field(max_length=2000)]


class Failed(WireModel):
    kind: Literal["failed"] = "failed"
    seq: SequenceNumber
    reason: Annotated[str, Field(max_length=500)]


type GhostRequest = Annotated[ModelCall | ToolCall | Finished | Failed, Field(discriminator="kind")]


class ModelAnswer(WireModel):
    kind: Literal["model"] = "model"
    seq: SequenceNumber
    text: str
    tool_calls: list[ToolInvocation]


class ToolResult(WireModel):
    kind: Literal["tool"] = "tool"
    seq: SequenceNumber
    ok: bool
    text: str
    content_b64: FileContent | None = None
    filename: str | None = None


type KeeperReply = Annotated[ModelAnswer | ToolResult, Field(discriminator="kind")]

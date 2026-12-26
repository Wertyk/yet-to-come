from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated

from pydantic import Field

from ytc_contract.messages import FileContent, WireModel

type Recipients = Annotated[list[str], Field(min_length=1, max_length=10)]
type Title = Annotated[str, Field(max_length=200)]
type LetterText = Annotated[str, Field(max_length=20_000)]


class WireFile(WireModel):
    filename: str
    content_type: str
    content_b64: FileContent


type LetterFiles = Annotated[list[WireFile], Field(max_length=5)]


class ListMessages(WireModel):
    pass


class ReadMessage(WireModel):
    id: str


class SaveAttachment(WireModel):
    message_id: str
    attachment_id: str


class ListFiles(WireModel):
    pass


class ReadFile(WireModel):
    path: str


class ListEvents(WireModel):
    pass


class SendEmail(WireModel):
    to: Recipients
    subject: Title
    text: LetterText
    files: LetterFiles = Field(default_factory=list)


class Reply(WireModel):
    message_id: str
    text: LetterText
    files: LetterFiles = Field(default_factory=list)
    to: Recipients | None = None


class CreateFolder(WireModel):
    path: str


class SaveFile(WireModel):
    path: str
    content_b64: FileContent


class AddEvent(WireModel):
    title: Title
    start: str
    end: str


class RemoveEvent(WireModel):
    uid: str


TOOL_ARGUMENTS: Mapping[str, type[WireModel]] = MappingProxyType(
    {
        "list_messages": ListMessages,
        "read_message": ReadMessage,
        "save_attachment": SaveAttachment,
        "list_files": ListFiles,
        "read_file": ReadFile,
        "list_events": ListEvents,
        "send_email": SendEmail,
        "reply": Reply,
        "create_folder": CreateFolder,
        "save_file": SaveFile,
        "add_event": AddEvent,
        "remove_event": RemoveEvent,
    }
)

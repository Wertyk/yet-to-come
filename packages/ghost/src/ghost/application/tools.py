from typing import Annotated, Self

from pydantic import ConfigDict, Field, model_validator
from ytc_contract.calls import Finish, Run
from ytc_contract.messages import ToolSpec, WireModel
from ytc_contract.tools import TOOL_ARGUMENTS, LetterText, Recipients, Title

type Attachments = Annotated[list[str], Field(max_length=5, description="Paths on your own disk.")]


class SendEmail(WireModel):
    to: Recipients
    subject: Title
    text: LetterText
    attachments: Attachments = Field(default_factory=list)


class Reply(WireModel):
    message_id: str
    text: LetterText
    attachments: Attachments = Field(default_factory=list)
    to: Recipients | None = None


class SaveFile(WireModel):
    model_config = ConfigDict(
        json_schema_extra={
            "oneOf": [{"required": [key], "properties": {key: {"type": "string"}}} for key in ("text", "local_file")],
        }
    )
    path: str
    text: str | None = None
    local_file: str | None = None

    @model_validator(mode="after")
    def one_source(self) -> Self:
        if (self.text is None) == (self.local_file is None):
            raise ValueError("Supply exactly one of text and local_file.")
        return self


ARGUMENTS: dict[str, type[WireModel]] = {
    **TOOL_ARGUMENTS,
    "send_email": SendEmail,
    "reply": Reply,
    "save_file": SaveFile,
    "run": Run,
    "finish": Finish,
}

_DESCRIPTIONS = {
    "list_messages": "List letters and their ids to find relevant correspondence. Use read_message for the full text.",
    "read_message": "Read one listed letter and its attachment ids. Use save_attachment for the contents of a file.",
    "save_attachment": "Save a letter attachment to your disk for inspection or reuse. Use read_file for Box files.",
    "list_files": "List the folders and files in the owner's storage. Use run to list files on your own disk.",
    "read_file": "Download a listed file from the owner's storage to your disk. Use run to inspect its local copy.",
    "list_events": "Check the owner's dates, overlaps and event ids. Use add_event or remove_event for changes.",
    "send_email": "Send a new letter with optional attachments from your disk. Use reply to answer an existing letter.",
    "reply": "Answer a listed letter with optional local files and recipients. Use send_email for a new subject.",
    "create_folder": "Create a folder in the owner's storage when it is needed. Use run for folders on your own disk.",
    "save_file": "Save text or a local file to the owner's storage. Use the event tools to change the calendar.",
    "add_event": "Schedule a new meeting with ISO start and end times. Use list_events to check existing plans.",
    "remove_event": (
        "Cancel a meeting when asked. Check its uid with list_events first. "
        "To resolve a clash, the Ghost of Yet to Come must add the errand's date first. "
        "Only if it overlaps, remove the meeting and add it again at a free time."
    ),
    "run": (
        "Run a shell command on your own computer to inspect local files or compute an answer. "
        "Python 3 is available and there is no internet. Files are kept only in your current folder."
        " Before you count anything, print the raw rows and look for repeated rows, mixed units and odd spellings; "
        "settle them in the code, count a repeated row once, and report only numbers your last run printed."
    ),
    "finish": (
        "When the errand is over, tell the owner what happened in the past tense in at most five sentences. "
        "Use the other tools while there is still work to do."
    ),
}

TOOLS = tuple(
    ToolSpec(name=name, description=_DESCRIPTIONS[name], parameters=schema.model_json_schema())
    for name, schema in ARGUMENTS.items()
)

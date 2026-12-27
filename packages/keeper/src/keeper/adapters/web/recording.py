"""One public SSE conversation, independent of the lifetime of the live run."""

import json
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from keeper.adapters.inboxes import inbox_pattern
from keeper.adapters.seed import save_private
from keeper.adapters.settings import Settings
from keeper.adapters.web.views import GHOSTS, View
from keeper.domain.text import RUN_LINK

VERSION = 1
INCOMPLETE = "A recording needs three futures and a finished comparison."
type Frame = tuple[int, str, View]


class RecordingError(ValueError):
    pass


def _check_letter(data: View) -> None:
    if data.get("letter") is not None or data.get("believer") is not None or data.get("can_believe"):
        raise RecordingError("A run with a visitor's letter cannot be recorded.")


class _File(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1]
    day: date
    model: str = Field(min_length=1)
    events: list[tuple[int, Literal["snapshot", "ghost", "run"], View]]


@dataclass(frozen=True)
class Playback:
    content: bytes
    label: str


def check_addresses(text: str, settings: Settings) -> None:
    for address in (settings.owner_inbox, settings.family_inbox, settings.work_inbox):
        if address and inbox_pattern(address).search(text):
            raise RecordingError("A recording cannot contain a real inbox address.")


def _validate(content: bytes, settings: Settings) -> Playback:
    try:
        version = json.loads(content).get("version")
        if type(version) is not int or version != VERSION:
            number = str(version) if type(version) is int else "unknown"
            raise RecordingError(f"Unsupported recording version {number}. This keeper reads version {VERSION}.")
        tape = _File.model_validate_json(content)
        text = tape.model_dump_json()
        check_addresses(text, settings)
        if RUN_LINK.search(text):
            raise RecordingError("A recording cannot publish a live run link.")
        previous = 0
        ready = False
        for index, (ms, kind, data) in enumerate(tape.events):
            _check_letter(data)
            if ms < previous or (kind == "snapshot") != (index == 0):
                raise RecordingError("The events in the recording are out of order.")
            previous = ms
            if kind == "ghost":
                if data["ghost"] not in GHOSTS:
                    raise RecordingError("Unknown ghost in recording.")
            else:
                if data["run_id"] != "replay":
                    raise RecordingError("A recording cannot publish a live run link.")
                if kind == "snapshot" and set(data["ghosts"]) != set(GHOSTS):
                    raise RecordingError(INCOMPLETE)
                if data["status"] == "ready" and data["commit"] is None:
                    ready = True
        if not ready:
            raise RecordingError(INCOMPLETE)
        commit = tape.events[-1][2].get("commit")
        if not commit or commit["phase"] != "verified" or commit["ghost"] not in GHOSTS or not commit["items"]:
            raise RecordingError(INCOMPLETE)
    except RecordingError:
        raise
    except ValueError, TypeError, KeyError, AttributeError, RecursionError:
        raise RecordingError("Could not read the recording. Check its format and events.") from None
    description = "a scripted rehearsal" if tape.model == "scripted" else "a real run"
    label = f"A recording of {description} on {tape.day.day} {tape.day:%B %Y}, waits shortened."
    return Playback(content, label)


def load_recording(path: Path, settings: Settings) -> Playback | None:
    if not path.is_file():
        return None
    return _validate(path.read_bytes(), settings)


class Recording:
    def __init__(self, model: str) -> None:
        self.day = datetime.now(UTC).date().isoformat()
        self.start = time.monotonic()
        self.model = model
        self.events: list[Frame] = []

    def add(self, kind: str, data: View) -> None:
        _check_letter(data)
        self.events.append((int(1000 * (time.monotonic() - self.start)), kind, data))

    def save(self, target: Path, settings: Settings) -> None:
        if not self.events or not (run_id := self.events[0][2].get("run_id")):
            raise RecordingError(INCOMPLETE)
        data = {"version": VERSION, "day": self.day, "model": self.model, "events": self.events}
        # Effect ids, including the keys in commit.steps, contain the private run link.
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        check_addresses(text, settings)
        playback = _validate((text.replace(run_id, "replay") + "\n").encode(), settings)
        save_private(target, playback.content)

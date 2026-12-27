import asyncio
from collections import defaultdict
from dataclasses import dataclass, field

from ytc_contract.messages import Ghost

from keeper.application.ports import Event, Line


@dataclass
class Progress:
    lines: list[Line] = field(default_factory=list)
    activity: str = "Waking up"
    revision: int = 0


class Events:
    """Readers get a wake-up bit. The producer never waits for a network reader."""

    PER_RUN = 20
    TOTAL = 60

    def __init__(self) -> None:
        self.progress: dict[str, dict[Ghost, Progress]] = defaultdict(dict)
        self.readers: dict[str, set[asyncio.Event]] = defaultdict(set)

    def subscribe(self, run_id: str) -> asyncio.Event | None:
        if len(self.readers.get(run_id, ())) >= self.PER_RUN or sum(map(len, self.readers.values())) >= self.TOTAL:
            return None
        signal = asyncio.Event()
        self.readers[run_id].add(signal)
        return signal

    def unsubscribe(self, run_id: str, signal: asyncio.Event) -> None:
        self.readers[run_id].remove(signal)
        if not self.readers[run_id]:
            del self.readers[run_id]

    async def publish(self, run_id: str, event: Event) -> None:
        if event.kind == "run.finished":
            self.progress.pop(run_id, None)
        elif event.ghost and event.kind.startswith("ghost."):
            progress = self.progress[run_id].setdefault(event.ghost, Progress())
            progress.revision += 1
            if event.kind == "ghost.thinking":
                progress.activity = "Thinking."
            elif event.line:
                progress.lines.append(event.line)
                progress.activity = "Working."
        for signal in self.readers.get(run_id, ()):
            signal.set()

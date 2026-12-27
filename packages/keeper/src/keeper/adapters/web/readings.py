import asyncio
from collections import OrderedDict
from collections.abc import Callable, Coroutine


class PageReadings[K, V]:
    """Share a page read on the keeper's event loop, even if its first visitor leaves."""

    def __init__(self, capacity: int, monotonic: Callable[[], float]) -> None:
        self._capacity = capacity
        self._now = monotonic
        self._ready: OrderedDict[K, tuple[float, V]] = OrderedDict()
        self._reading: dict[K, asyncio.Task[V]] = {}

    async def get(
        self,
        key: K,
        read: Callable[[], Coroutine[object, object, V]],
        *,
        wait_without_copy: float | None = None,
        fallback_after: float | None = None,
    ) -> V:
        if cached := self._ready.get(key):
            expires, value = cached
            if self._now() < expires:
                self._ready.move_to_end(key)
                return value
            if fallback_after is None:
                del self._ready[key]
                cached = None

        def finish(task: asyncio.Task[V]) -> None:
            del self._reading[key]
            # Collect errors even if every waiter has disconnected.
            if task.cancelled() or task.exception() is not None:
                return
            self._ready[key] = self._now() + 60, task.result()
            if len(self._ready) > self._capacity:
                self._ready.popitem(last=False)

        if key not in self._reading:
            task = asyncio.create_task(read())
            self._reading[key] = task
            task.add_done_callback(finish)
        try:
            # Limit just this visitor's wait. A late successful read still replaces the old copy.
            async with asyncio.timeout(fallback_after if cached else wait_without_copy):
                return await asyncio.shield(self._reading[key])
        except Exception:
            if cached:
                return cached[1]
            raise

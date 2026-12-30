from collections.abc import Generator
from contextlib import contextmanager
from time import process_time

# A backstop for deadlocked tests, independent of the deadlines being tested.
HANG_TIMEOUT = 15


@contextmanager
def cpu_budget(seconds: float) -> Generator[None]:
    """Catch quadratic work without charging time spent waiting for the CPU."""
    start = process_time()
    yield
    used = process_time() - start
    assert used < seconds, f"Used {used:.3f} CPU seconds (limit {seconds:g})"

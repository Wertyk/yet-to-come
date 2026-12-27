import logging
from contextvars import ContextVar
from hashlib import sha256

UNREAD_WORLD = "Nothing was done: the world could not be read. Choose again."

current_run = ContextVar("keeper_run_id", default="unavailable")


class ServiceFailure(Exception):
    def __init__(self, message: str = "", status: int | None = None, *, operation: str = "") -> None:
        super().__init__(message)
        self.operation = operation
        self.status = status


class DeliveryUnknown(ServiceFailure):
    """The service may have applied the write. Reconcile it before deciding on a retry."""


class DeliveryRejected(ServiceFailure):
    """The service definitively refused the write. Record the rejection and stop the commit."""


class WorldChanged(Exception):
    """The seed differs from the one the ghost saw. Start a new dream before choosing."""


class Busy(Exception):
    """Another operation owns the required slot. Retry after it finishes."""


class DailyLimit(Exception):
    """The UTC day's run or commit allowance is exhausted. Offer replay or wait for the next day."""

    def __init__(self, message: str = "", *, limit: int = 0, personal: bool = False) -> None:
        super().__init__(message)
        self.limit = limit
        self.personal = personal


class ChapterNameTaken(Exception):
    """The short id would let two runs overwrite one another's chapter."""


class FutureClosed(Exception):
    """The requested future cannot be chosen. Select a finished, open future of a ready run."""


class ModelUnavailable(ServiceFailure):
    """The provider could not answer. Retry once for the same turn, then fail this life."""


class ComparisonUnavailable(Exception):
    """An observation could not be read. Retry verification with the stored baseline."""


class ReadFailure(ComparisonUnavailable):
    """Keep the caller's operation separate from the provider's error message."""

    def __init__(self, message: str, status: int | None = None, *, operation: str) -> None:
        super().__init__(message)
        self.operation = operation
        self.status = status


class ToolRefused(ValueError):
    """The simulated tool cannot act on these arguments. Return the guidance to the ghost."""


class RepeatingEvents(ValueError):
    """The source calendar has a recurrence that the keeper cannot preserve."""


_LOG = logging.getLogger(__name__)


def run_reference(run_id: str) -> str:
    """Correlate diagnostics without disclosing the link to the run."""
    return sha256(run_id.encode()).hexdigest()[:12]


def warn_attempt(run_id: str, action: str, error: BaseException) -> None:
    seen: set[int] = set()
    operation = action
    status = None
    while id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, (ReadFailure, ServiceFailure)):
            operation = error.operation or action
            status = error.status
            break
        if response := getattr(error, "response", None):
            status = getattr(response, "status_code", None)
            break
        cause = error.__cause__ or error.__context__
        if cause is None:
            break
        error = cause
    _LOG.warning(
        "Run %s %s failed: %s, operation=%s, HTTP status=%s",
        run_reference(run_id),
        action,
        type(error).__name__,
        operation,
        status,
    )

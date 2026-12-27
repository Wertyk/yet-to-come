class DeliveryUnknown(Exception):
    """The service may have applied the write. Reconcile it before deciding on a retry."""


class DeliveryRejected(Exception):
    """The service definitively refused the write. Record the rejection and stop the commit."""


class WorldChanged(Exception):
    """The seed differs from the one the ghost saw. Start a new dream before choosing."""


class Busy(Exception):
    """Another operation owns the required slot. Retry after it finishes."""


class DailyLimit(Exception):
    """The UTC day's run or commit allowance is exhausted. Offer replay or wait for the next day."""


class FutureClosed(Exception):
    """The requested future cannot be chosen. Select a finished, open future of a ready run."""


class ModelUnavailable(Exception):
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

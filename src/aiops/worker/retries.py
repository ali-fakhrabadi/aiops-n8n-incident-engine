"""How long a failed stream message waits before it is tried again."""

from __future__ import annotations

from dataclasses import dataclass

from aiops.config import WorkerSettings


@dataclass(frozen=True)
class RetrySchedule:
    """Exponential back-off between deliveries of one message.

    `base_seconds` is also what tells a crashed worker from a busy one, so it must be
    longer than the handler can take.
    """

    base_seconds: float
    max_seconds: float
    max_deliveries: int

    def delay(self, deliveries: int) -> float:
        """Seconds a message rests after its `deliveries`-th delivery."""
        # Bounded first: 2 ** a large count does not fit a float.
        doubled = self.base_seconds * 2.0 ** min(deliveries - 1, 30)
        return min(doubled, max(self.max_seconds, self.base_seconds))


def analysis_schedule(settings: WorkerSettings) -> RetrySchedule:
    return RetrySchedule(
        settings.claim_idle_seconds, settings.claim_idle_seconds, settings.max_deliveries
    )


def context_schedule(settings: WorkerSettings) -> RetrySchedule:
    return RetrySchedule(
        settings.retry_idle_seconds,
        settings.retry_max_idle_seconds,
        settings.context_max_deliveries,
    )


def notification_schedule(settings: WorkerSettings) -> RetrySchedule:
    return RetrySchedule(
        settings.retry_idle_seconds,
        settings.retry_max_idle_seconds,
        settings.notification_max_deliveries,
    )

"""When a notification that failed is sent again."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from aiops.config import RuntimeSettings


@dataclass(frozen=True)
class RedeliveryPolicy:
    """Back-off between whole deliveries (engine, n8n, channel), not between HTTP attempts.

    n8n retries a channel call for seconds. An outage of the channel lasts minutes, and a
    message about a critical alert must survive it.
    """

    max_redeliveries: int
    backoff: timedelta

    @classmethod
    def of(cls, settings: RuntimeSettings) -> RedeliveryPolicy:
        return cls(
            settings.notification_max_redeliveries,
            timedelta(seconds=settings.notification_retry_backoff_seconds),
        )

    def retry_at(self, redeliveries: int, now: datetime) -> datetime | None:
        """When to send it again after `redeliveries` of them, or None to give up."""
        if redeliveries >= self.max_redeliveries:
            return None
        return now + self.backoff * 2.0**redeliveries

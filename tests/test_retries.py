from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from aiops.notifications.redelivery import RedeliveryPolicy
from aiops.worker.retries import (
    RetrySchedule,
    analysis_schedule,
    context_schedule,
    notification_schedule,
)
from tests.conftest import worker_settings

NO_DATABASE = {"db_password": SecretStr("unused"), "db_password_file": None}
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


def _span(schedule: RetrySchedule) -> float:
    """Seconds from the first attempt to the last."""
    return sum(schedule.delay(n) for n in range(1, schedule.max_deliveries))


def test_the_delay_doubles_up_to_its_ceiling() -> None:
    schedule = RetrySchedule(base_seconds=45, max_seconds=600, max_deliveries=10)

    assert [schedule.delay(n) for n in range(1, 7)] == [45, 90, 180, 360, 600, 600]
    assert schedule.delay(10_000) == 600


def test_the_defaults_outlast_an_hour_of_n8n_but_not_of_loki(tmp_path: Path) -> None:
    settings = worker_settings(
        tmp_path, retry_idle_seconds=45, claim_idle_seconds=600, **NO_DATABASE
    )

    assert _span(notification_schedule(settings)) > 3600
    assert _span(context_schedule(settings)) < 6 * 60
    assert analysis_schedule(settings).delay(1) > settings.llm_timeout_seconds


@pytest.mark.parametrize(
    "overrides", [{"retry_idle_seconds": 36}, {"n8n_timeout_seconds": 20}, {"n8n_attempts": 5}]
)
def test_a_retry_may_not_start_while_the_handoff_can_still_run(
    tmp_path: Path, overrides: dict[str, float]
) -> None:
    values = {**NO_DATABASE, "retry_idle_seconds": 45.0, **overrides}

    with pytest.raises(ValidationError, match="retry_idle_seconds must be longer"):
        worker_settings(tmp_path, **values)


def test_a_failed_notification_is_sent_again_for_half_an_hour() -> None:
    policy = RedeliveryPolicy(max_redeliveries=5, backoff=timedelta(minutes=1))

    due = [policy.retry_at(n, NOW) for n in range(6)]

    assert due == [*(NOW + timedelta(minutes=m) for m in (1, 2, 4, 8, 16)), None]

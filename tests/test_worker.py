from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from prometheus_client import CollectorRegistry
from redis.asyncio import Redis
from sqlalchemy import select, update

from aiops.config import WorkerSettings
from aiops.incidents.models import OutboxMessage
from aiops.worker.consumer import StreamConsumer
from aiops.worker.handlers import CollectLogContext
from aiops.worker.metrics import WorkerMetrics
from aiops.worker.retries import RetrySchedule
from tests.conftest import worker_settings
from tests.factories import STARTS_AT, alert
from tests.pipeline import LOKI, NOW, QUERY_RANGE, Pipeline, Sessions, entries, loki_lines

pytestmark = pytest.mark.integration


@pytest.fixture
async def pipeline(sessions: Sessions, redis: Redis, tmp_path: Path) -> AsyncIterator[Pipeline]:
    built = Pipeline(sessions, redis, worker_settings(tmp_path, loki_url=LOKI), loki=True)
    yield built
    await built.close()


@pytest.fixture
async def pipeline_without_loki(
    sessions: Sessions, redis: Redis, tmp_path: Path
) -> AsyncIterator[Pipeline]:
    built = Pipeline(sessions, redis, worker_settings(tmp_path), loki=False)
    yield built
    await built.close()


async def test_relay_publishes_each_outbox_event_once(
    pipeline_without_loki: Pipeline, redis: Redis
) -> None:
    pipeline = pipeline_without_loki
    [incident] = await pipeline.deliver(alert())

    first = await pipeline.relay.publish_batch()
    second = await pipeline.relay.publish_batch()

    assert (first, second) == (1, 0)
    published = await entries(redis, pipeline.settings.stream_name)
    assert len(published) == 1
    _, fields = published[0]
    assert fields["topic"] == "incident.opened"
    assert json.loads(fields["payload"]) == {"incident_id": str(incident.id)}
    assert pipeline.counter("aiops_outbox_published_total") == 1


async def test_relay_prunes_old_published_events(
    pipeline_without_loki: Pipeline, sessions: Sessions
) -> None:
    pipeline = pipeline_without_loki
    await pipeline.deliver(alert())
    await pipeline.relay.publish_batch()
    async with sessions() as session, session.begin():
        await session.execute(
            update(OutboxMessage).values(published_at=datetime.now(UTC) - timedelta(days=8))
        )

    assert await pipeline.relay.prune(datetime.now(UTC)) == 1


async def test_two_relays_never_publish_the_same_event(
    pipeline_without_loki: Pipeline, redis: Redis, sessions: Sessions
) -> None:
    """Rows one relay is publishing are skipped by the other, not waited for or repeated."""
    pipeline = pipeline_without_loki
    await pipeline.deliver(*(alert(fingerprint=f"{i:016x}") for i in range(6)))
    async with sessions() as session, session.begin():
        # The first relay, in the middle of its batch: it holds the locks on three rows.
        await session.scalars(
            select(OutboxMessage).order_by(OutboxMessage.id).limit(3).with_for_update()
        )
        published = await asyncio.wait_for(pipeline.relay.publish_batch(), timeout=2)

    assert published == 3
    assert await pipeline.relay.publish_batch() == 3
    assert len(await entries(redis, pipeline.settings.stream_name)) == 6


@respx.mock
async def test_log_context_is_collected_and_redacted(pipeline: Pipeline) -> None:
    route = respx.get(QUERY_RANGE).mock(
        return_value=httpx.Response(
            200,
            json=loki_lines(
                "starting worker",
                "ERROR db connect failed: postgres://app:hunter2@db:5432/shop",
                "panic: retries exhausted",
            ),
        )
    )
    [incident] = await pipeline.deliver(alert())

    assert await pipeline.run() == 1

    stored = await pipeline.incident(incident.id)
    assert stored.context_status == "collected"
    assert stored.context is not None
    assert stored.context["selector"] == '{compose_project="shop", compose_service="api"}'
    lines = [line["line"] for line in stored.context["lines"]]
    assert lines[0] == "starting worker"
    assert "hunter2" not in lines[1]
    assert lines[2] == "panic: retries exhausted"
    # Window: 15 minutes before the start to 2 minutes after.
    params = route.calls.last.request.url.params
    assert int(params["start"]) == int((STARTS_AT - timedelta(minutes=15)).timestamp() * 1e9)
    assert int(params["end"]) == int((STARTS_AT + timedelta(minutes=2)).timestamp() * 1e9)
    assert await pipeline.events(incident.id) == ["opened", "context_collected"]
    assert pipeline.counter("aiops_context_collections_total", status="collected") == 1
    assert (
        pipeline.counter(
            "aiops_worker_messages_total", topic="incident.opened", outcome="processed"
        )
        == 1
    )
    assert await pipeline.redis.xpending(pipeline.settings.stream_name, "test-workers") == {
        "pending": 0,
        "min": None,
        "max": None,
        "consumers": [],
    }


@respx.mock
async def test_no_lines_in_the_window_is_recorded_as_empty(pipeline: Pipeline) -> None:
    respx.get(QUERY_RANGE).mock(return_value=httpx.Response(200, json=loki_lines()))
    [incident] = await pipeline.deliver(alert())

    await pipeline.run()

    assert (await pipeline.incident(incident.id)).context_status == "empty"


async def test_alerts_without_log_labels_are_skipped(pipeline: Pipeline) -> None:
    host_alert = alert("HostDiskSpaceLow")
    host_alert["labels"] = {
        "alertname": "HostDiskSpaceLow",
        "instance": "host",
        "severity": "warning",
    }
    [incident] = await pipeline.deliver(host_alert)

    await pipeline.run()

    stored = await pipeline.incident(incident.id)
    assert stored.context_status == "skipped"
    assert stored.context == {"reason": "no log stream matches the alert's labels"}


async def test_without_loki_collection_is_skipped(pipeline_without_loki: Pipeline) -> None:
    pipeline = pipeline_without_loki
    [incident] = await pipeline.deliver(alert())

    await pipeline.run()

    stored = await pipeline.incident(incident.id)
    assert stored.context == {"reason": "Loki is not configured"}


@respx.mock
async def test_a_failing_loki_is_retried_until_it_answers(pipeline: Pipeline) -> None:
    route = respx.get(QUERY_RANGE).mock(
        side_effect=[httpx.Response(503), httpx.Response(200, json=loki_lines("recovered"))]
    )
    [incident] = await pipeline.deliver(alert())

    await pipeline.run()  # attempt 1: Loki fails, the message stays pending
    assert (await pipeline.incident(incident.id)).context_status == "pending"
    await pipeline.run()  # attempt 2: claimed again (retry_idle_seconds=0) and succeeds

    assert route.call_count == 2
    assert (await pipeline.incident(incident.id)).context_status == "collected"
    assert (
        pipeline.counter("aiops_worker_messages_total", topic="incident.opened", outcome="failed")
        == 1
    )


@respx.mock
async def test_exhausted_retries_end_in_the_dead_letter_stream(
    sessions: Sessions, redis: Redis, tmp_path: Path
) -> None:
    respx.get(QUERY_RANGE).mock(return_value=httpx.Response(503))
    settings = worker_settings(tmp_path, loki_url=LOKI, context_max_deliveries=2)
    pipeline = Pipeline(sessions, redis, settings, loki=True)
    [incident] = await pipeline.deliver(alert())

    try:
        for _ in range(2):  # the second attempt is the last: no third wait before giving up
            await pipeline.run()
    finally:
        await pipeline.close()

    stored = await pipeline.incident(incident.id)
    assert stored.context_status == "failed"
    assert stored.context == {"reason": "gave up after 2 attempts"}
    assert await pipeline.events(incident.id) == ["opened", "context_failed"]
    dead = await entries(redis, settings.dead_letter_stream_name)
    assert len(dead) == 1
    assert dead[0][1]["reason"] == "gave up after 2 attempts"
    assert (await redis.xpending(settings.stream_name, "test-workers"))["pending"] == 0


async def test_unhandled_and_malformed_messages_are_acknowledged(pipeline: Pipeline) -> None:
    stream = pipeline.settings.stream_name
    await pipeline.consumer.ensure_group()
    # A topic a newer worker version might add.
    await pipeline.redis.xadd(stream, {"topic": "incident.escalated", "payload": "{}"})
    await pipeline.redis.xadd(stream, {"topic": "incident.opened", "payload": "not json"})
    await pipeline.redis.xadd(
        stream, {"topic": "incident.opened", "payload": '{"incident_id": "nope"}'}
    )

    assert await pipeline.consumer.run_once() == 3

    assert (await pipeline.redis.xpending(stream, "test-workers"))["pending"] == 0
    assert (
        pipeline.counter(
            "aiops_worker_messages_total", topic="incident.escalated", outcome="ignored"
        )
        == 1
    )
    assert (
        pipeline.counter("aiops_worker_messages_total", topic="incident.opened", outcome="dropped")
        == 2
    )


@respx.mock
async def test_redelivery_of_finished_work_changes_nothing(pipeline: Pipeline) -> None:
    respx.get(QUERY_RANGE).mock(return_value=httpx.Response(200, json=loki_lines("one")))
    [incident] = await pipeline.deliver(alert())
    await pipeline.run()

    handler = CollectLogContext(
        pipeline.sessions, None, pipeline.settings, pipeline.metrics, clock=lambda: NOW
    )
    await handler.handle({"incident_id": str(incident.id)})  # the same message again

    assert (await pipeline.incident(incident.id)).context_status == "collected"
    assert await pipeline.events(incident.id) == ["opened", "context_collected"]


class SlowHandler:
    """Works for a while, like an analysis on a CPU, and looks at the heartbeat meanwhile."""

    topic = "incident.slow"
    retry = RetrySchedule(base_seconds=0, max_seconds=0, max_deliveries=1)

    def __init__(self, heartbeat: Path) -> None:
        self._heartbeat = heartbeat
        self.seen: list[float | None] = []

    async def handle(self, payload: Mapping[str, Any]) -> None:
        for _ in range(4):
            await asyncio.sleep(0.05)
            exists = self._heartbeat.exists()
            self.seen.append(self._heartbeat.stat().st_mtime_ns if exists else None)

    async def on_exhausted(self, payload: Mapping[str, Any], reason: str) -> None:
        raise AssertionError  # never called here


async def test_the_heartbeat_keeps_ticking_while_a_handler_works(
    redis: Redis, tmp_path: Path
) -> None:
    settings = worker_settings(tmp_path, heartbeat_interval_seconds=0.02)
    handler = SlowHandler(settings.heartbeat_file)
    consumer = StreamConsumer(
        redis, settings, {handler.topic: handler}, WorkerMetrics(CollectorRegistry()), "test"
    )
    await consumer.ensure_group()
    await redis.xadd(settings.stream_name, {"topic": handler.topic, "payload": "{}"})

    assert await consumer.run_once() == 1

    # run_once itself never touches it: the ticker did, again and again.
    assert None not in handler.seen
    assert len(set(handler.seen)) > 1


class FailingHandler:
    """Fails every time, and may fail to record that it did."""

    topic = "incident.failing"

    def __init__(self, retry: RetrySchedule, *, recording_failures: int = 0) -> None:
        self.retry = retry
        self.attempts = 0
        self.exhausted: list[str] = []
        self._recording_failures = recording_failures

    async def handle(self, payload: Mapping[str, Any]) -> None:
        self.attempts += 1
        msg = "still down"
        raise ConnectionError(msg)

    async def on_exhausted(self, payload: Mapping[str, Any], reason: str) -> None:
        if self._recording_failures:
            self._recording_failures -= 1
            msg = "the database is down too"
            raise ConnectionError(msg)
        self.exhausted.append(reason)


async def _consumer(
    redis: Redis, settings: WorkerSettings, handler: FailingHandler, name: str = "test"
) -> StreamConsumer:
    consumer = StreamConsumer(
        redis, settings, {handler.topic: handler}, WorkerMetrics(CollectorRegistry()), name
    )
    await consumer.ensure_group()
    return consumer


async def test_a_retry_waits_for_its_delay(redis: Redis, tmp_path: Path) -> None:
    settings = worker_settings(tmp_path)
    handler = FailingHandler(RetrySchedule(base_seconds=0.3, max_seconds=10, max_deliveries=9))
    consumer = await _consumer(redis, settings, handler)
    await redis.xadd(settings.stream_name, {"topic": handler.topic, "payload": "{}"})

    await consumer.run_once()
    await consumer.run_once()  # 0.1 s later (read_block_ms): too early
    assert handler.attempts == 1

    await asyncio.sleep(0.3)
    await consumer.run_once()
    assert handler.attempts == 2

    await asyncio.sleep(0.35)  # as long as the first time, but the delay has doubled
    await consumer.run_once()
    assert handler.attempts == 2


async def test_only_one_of_two_workers_takes_a_retry(redis: Redis, tmp_path: Path) -> None:
    settings = worker_settings(tmp_path)
    handler = FailingHandler(RetrySchedule(base_seconds=0.3, max_seconds=0.3, max_deliveries=9))
    first = await _consumer(redis, settings, handler, "first")
    second = await _consumer(redis, settings, handler, "second")
    await redis.xadd(settings.stream_name, {"topic": handler.topic, "payload": "{}"})
    await first.run_once()
    await asyncio.sleep(0.35)

    await asyncio.gather(first.run_once(), second.run_once())

    assert handler.attempts == 2


async def test_a_message_the_worker_died_with_on_its_last_attempt_is_given_up(
    redis: Redis, tmp_path: Path
) -> None:
    settings = worker_settings(tmp_path)
    handler = FailingHandler(RetrySchedule(base_seconds=0, max_seconds=0, max_deliveries=1))
    consumer = await _consumer(redis, settings, handler)
    await redis.xadd(settings.stream_name, {"topic": handler.topic, "payload": "{}"})
    # Read by a worker that never came back.
    await redis.xreadgroup(settings.consumer_group, "dead", {settings.stream_name: ">"}, count=1)

    await consumer.run_once()

    assert handler.attempts == 0
    assert handler.exhausted == ["gave up after 1 attempts"]
    assert len(await entries(redis, settings.dead_letter_stream_name)) == 1


async def test_a_failure_that_cannot_be_recorded_is_not_forgotten(
    redis: Redis, tmp_path: Path
) -> None:
    settings = worker_settings(tmp_path)
    handler = FailingHandler(
        RetrySchedule(base_seconds=0, max_seconds=0, max_deliveries=1), recording_failures=1
    )
    consumer = await _consumer(redis, settings, handler)
    await redis.xadd(settings.stream_name, {"topic": handler.topic, "payload": "{}"})

    await consumer.run_once()
    assert await entries(redis, settings.dead_letter_stream_name) == []
    await consumer.run_once()

    assert handler.exhausted == ["gave up after 1 attempts"]
    assert handler.attempts == 1
    assert len(await entries(redis, settings.dead_letter_stream_name)) == 1


async def test_a_pending_message_trimmed_from_the_stream_is_dropped(
    redis: Redis, tmp_path: Path
) -> None:
    settings = worker_settings(tmp_path)
    handler = FailingHandler(RetrySchedule(base_seconds=0, max_seconds=0, max_deliveries=9))
    consumer = await _consumer(redis, settings, handler)
    await redis.xadd(settings.stream_name, {"topic": handler.topic, "payload": "{}"})
    await consumer.run_once()
    await redis.xtrim(settings.stream_name, maxlen=0, approximate=False)

    await consumer.run_once()

    assert handler.attempts == 1
    assert (await redis.xpending(settings.stream_name, settings.consumer_group))["pending"] == 0

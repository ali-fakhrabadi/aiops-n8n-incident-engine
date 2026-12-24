"""Notifications nobody finished: n8n went silent, or the channel refused the message."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from redis.asyncio import Redis
from sqlalchemy import select

from aiops.incidents.models import Incident, IncidentEvent, Notification
from aiops.worker.requeue import (
    RequeueError,
    dead_letters,
    requeue_incident,
    requeue_notification,
)
from aiops.worker.upkeep import BacklogProbe
from tests.conftest import worker_settings
from tests.factories import STARTS_AT, alert
from tests.pipeline import N8N_WEBHOOK, NOW, Pipeline, Sessions

pytestmark = pytest.mark.integration

ACCEPTED = httpx.Response(202, json={"accepted": True})
MakePipeline = Callable[..., Pipeline]
MINUTE = timedelta(minutes=1)


@pytest.fixture
async def make_pipeline(
    sessions: Sessions, redis: Redis, tmp_path: Path
) -> AsyncIterator[MakePipeline]:
    built: list[Pipeline] = []

    def make(**overrides: Any) -> Pipeline:
        settings = worker_settings(tmp_path, **overrides)
        pipeline = Pipeline(sessions, redis, settings, loki=False, notify=True)
        built.append(pipeline)
        return pipeline

    yield make
    for pipeline in built:
        await pipeline.close()


async def _set(pipeline: Pipeline, notification_id: uuid.UUID, **values: Any) -> None:
    async with pipeline.sessions() as session, session.begin():
        row = await session.get_one(Notification, notification_id)
        for name, value in values.items():
            setattr(row, name, value)


async def _report(
    api: httpx.AsyncClient, notification_id: uuid.UUID, headers: dict[str, str], **body: object
) -> httpx.Response:
    return await api.post(
        f"/api/v1/notifications/{notification_id}/delivery", json=body, headers=headers
    )


def _sent(route: respx.Route) -> list[dict[str, Any]]:
    return [json.loads(json.loads(call.request.content)["payload"]) for call in route.calls]


async def _by_kind(pipeline: Pipeline, incident: Incident) -> dict[str, Notification]:
    return {row.kind: row for row in await pipeline.notifications(incident.id)}


@respx.mock
async def test_n8n_dying_after_its_claim_does_not_lose_the_message(
    make_pipeline: MakePipeline, api: httpx.AsyncClient, callback_headers: dict[str, str]
) -> None:
    route = respx.post(N8N_WEBHOOK).mock(return_value=ACCEPTED)
    pipeline = make_pipeline()
    [incident] = await pipeline.deliver(alert())
    await pipeline.run_until_idle()
    [notification] = await pipeline.notifications(incident.id)
    await _set(pipeline, notification.id, status="processing", claimed_at=NOW, execution_id="41")

    assert await pipeline.sweep(4 * MINUTE) == 0  # it may still be working on it
    assert await pipeline.sweep(6 * MINUTE) == 1
    await pipeline.run_until_idle()

    assert [item["notification"]["id"] for item in _sent(route)] == [str(notification.id)] * 2
    [again] = await pipeline.notifications(incident.id)
    assert (again.status, again.redeliveries, again.execution_id) == ("pending", 1, None)
    assert "notification_redelivered" in await pipeline.events(incident.id)
    # The execution given up may not fail what the next one is sending...
    lost = await _report(api, again.id, callback_headers, status="failed", execution_id="41")
    assert lost.status_code == 409
    claim = await _report(api, again.id, callback_headers, status="processing", execution_id="42")
    assert claim.status_code == 200
    # ... but if it did deliver, that is the truth.
    late = await _report(api, again.id, callback_headers, status="delivered", execution_id="41")
    assert late.json()["status"] == "delivered"


@respx.mock
async def test_a_message_n8n_accepted_and_forgot_is_handed_over_again(
    make_pipeline: MakePipeline,
) -> None:
    route = respx.post(N8N_WEBHOOK).mock(return_value=ACCEPTED)
    pipeline = make_pipeline()
    await pipeline.deliver(alert())
    await pipeline.run_until_idle()

    assert await pipeline.sweep(MINUTE) == 0
    assert await pipeline.sweep(2 * MINUTE) == 1
    await pipeline.run_until_idle()

    assert route.call_count == 2
    requeued = pipeline.counter(
        "aiops_notification_redeliveries_total",
        kind="firing",
        cause="unclaimed",
        outcome="requeued",
    )
    assert requeued == 1


@respx.mock
async def test_a_silent_n8n_is_given_up_in_the_end(make_pipeline: MakePipeline) -> None:
    respx.post(N8N_WEBHOOK).mock(return_value=ACCEPTED)
    pipeline = make_pipeline(notification_max_redeliveries=1)
    [incident] = await pipeline.deliver(alert())
    await pipeline.run_until_idle()

    await pipeline.sweep(2 * MINUTE)
    await pipeline.run_until_idle()
    await pipeline.sweep(4 * MINUTE)

    [notification] = await pipeline.notifications(incident.id)
    assert notification.status == "failed"
    assert notification.error == "unclaimed; gave up after 1 redeliveries"
    assert await pipeline.sweep(60 * MINUTE) == 0


@respx.mock
async def test_a_message_the_channel_refused_is_sent_again_later(
    make_pipeline: MakePipeline, api: httpx.AsyncClient, callback_headers: dict[str, str]
) -> None:
    route = respx.post(N8N_WEBHOOK).mock(return_value=ACCEPTED)
    pipeline = make_pipeline()
    [incident] = await pipeline.deliver(alert())
    await pipeline.run_until_idle()
    [notification] = await pipeline.notifications(incident.id)

    report = await _report(
        api, notification.id, callback_headers, status="failed", error="Telegram: 502"
    )

    assert report.json()["status"] == "failed"
    assert report.json()["retry_at"] is not None
    await _set(pipeline, notification.id, retry_at=NOW + MINUTE)
    assert await pipeline.sweep(MINUTE / 2) == 0
    assert await pipeline.sweep(2 * MINUTE) == 1
    await pipeline.run_until_idle()
    assert route.call_count == 2
    [again] = await pipeline.notifications(incident.id)
    assert (again.status, again.error, again.retry_at) == ("pending", None, None)


@respx.mock
async def test_the_last_failure_is_final(
    make_pipeline: MakePipeline, api: httpx.AsyncClient, callback_headers: dict[str, str]
) -> None:
    respx.post(N8N_WEBHOOK).mock(return_value=ACCEPTED)
    pipeline = make_pipeline()
    [incident] = await pipeline.deliver(alert())
    await pipeline.run_until_idle()
    [notification] = await pipeline.notifications(incident.id)
    await _set(pipeline, notification.id, redeliveries=5)

    report = await _report(api, notification.id, callback_headers, status="failed", error="502")

    assert report.json()["retry_at"] is None
    assert await pipeline.sweep(24 * 60 * MINUTE) == 0


@respx.mock
async def test_an_old_alarm_is_not_sent_after_the_alert_resolved(
    make_pipeline: MakePipeline,
) -> None:
    route = respx.post(N8N_WEBHOOK).mock(return_value=ACCEPTED)
    pipeline = make_pipeline()
    [incident] = await pipeline.deliver(alert())
    await pipeline.run_until_idle()
    await pipeline.deliver(alert(status="resolved", ends_at=STARTS_AT + 5 * MINUTE), minutes=6)
    await pipeline.run_until_idle()
    sent = await _by_kind(pipeline, incident)
    await _set(pipeline, sent["resolved"].id, status="delivered")

    assert await pipeline.sweep(10 * MINUTE) == 1
    await pipeline.run_until_idle()

    sent = await _by_kind(pipeline, incident)
    assert sent["firing"].status == "suppressed"
    assert sent["firing"].error == "unclaimed; the alert resolved before it could be sent again"
    assert route.call_count == 2  # the firing message and the all-clear, once each


@respx.mock
async def test_the_analysis_rings_when_the_page_failed(make_pipeline: MakePipeline) -> None:
    route = respx.post(N8N_WEBHOOK).mock(return_value=ACCEPTED)
    pipeline = make_pipeline()
    [incident] = await pipeline.deliver(alert("TargetDown", severity="critical"))
    await pipeline.relay.publish_batch()
    await pipeline.consumer.ensure_group()
    await pipeline.consumer.run_once()
    [page] = await pipeline.notifications(incident.id)
    await _set(pipeline, page.id, status="failed")

    await pipeline.run_until_idle()

    analysis = _sent(route)[-1]["notification"]
    # `follows_page` is what makes the workflow send it without sound.
    assert (analysis["kind"], analysis["follows_page"]) == ("firing", False)


@respx.mock
async def test_a_storm_of_pages_rings_a_few_times_only(make_pipeline: MakePipeline) -> None:
    route = respx.post(N8N_WEBHOOK).mock(return_value=ACCEPTED)
    pipeline = make_pipeline(page_burst_limit=2)
    await pipeline.deliver(
        *(alert("TargetDown", severity="critical", fingerprint=f"{i:016x}") for i in range(4))
    )
    await pipeline.run_until_idle()

    pages = [m["notification"] for m in _sent(route) if m["notification"]["kind"] == "page"]
    assert [page["silent"] for page in pages] == [False, False, True, True]  # none is lost
    assert pipeline.counter("aiops_pages_held_back_total") == 2


@respx.mock
async def test_without_a_limit_every_page_rings(make_pipeline: MakePipeline) -> None:
    route = respx.post(N8N_WEBHOOK).mock(return_value=ACCEPTED)
    pipeline = make_pipeline(page_burst_limit=0)
    await pipeline.deliver(
        *(alert("TargetDown", severity="critical", fingerprint=f"{i:016x}") for i in range(7))
    )
    await pipeline.run_until_idle()

    pages = [m["notification"] for m in _sent(route) if m["notification"]["kind"] == "page"]
    assert [page["silent"] for page in pages] == [False] * 7


@respx.mock
async def test_the_backlog_is_measured(make_pipeline: MakePipeline) -> None:
    respx.post(N8N_WEBHOOK).mock(return_value=ACCEPTED)
    pipeline = make_pipeline()

    async def measure() -> None:
        await BacklogProbe(
            pipeline.sessions,
            pipeline.redis,
            pipeline.settings,
            pipeline.metrics,
            clock=lambda: NOW + MINUTE,
        ).measure()

    await measure()  # before any stream exists
    assert pipeline.counter("aiops_outbox_unpublished") == 0
    await pipeline.deliver(alert())
    await measure()
    assert pipeline.counter("aiops_outbox_unpublished") == 1
    assert pipeline.counter("aiops_analysis_oldest_pending_seconds") == 30 * 60  # NOW is 09:30

    await pipeline.consumer.ensure_group()
    await pipeline.relay.publish_batch()
    await measure()
    stream = pipeline.settings.stream_name
    assert pipeline.counter("aiops_stream_messages", stream=stream, state="unread") == 1

    await pipeline.run_until_idle()
    await measure()
    assert pipeline.counter("aiops_outbox_unpublished") == 0
    assert pipeline.counter("aiops_stream_messages", stream=stream, state="unread") == 0
    assert pipeline.counter("aiops_stream_messages", stream=stream, state="pending") == 0
    assert pipeline.counter("aiops_notifications_open") == 1  # n8n has not reported yet
    assert pipeline.counter("aiops_notifications_oldest_seconds") == 60
    assert pipeline.counter("aiops_dead_letters") == 0


@respx.mock
async def test_an_operator_can_have_a_failed_notification_sent_again(
    make_pipeline: MakePipeline,
) -> None:
    route = respx.post(N8N_WEBHOOK).mock(return_value=httpx.Response(503))
    pipeline = make_pipeline(notification_max_deliveries=1)
    [incident] = await pipeline.deliver(alert())
    await pipeline.run_until_idle()
    [notification] = await pipeline.notifications(incident.id)
    [line] = await dead_letters(pipeline.redis, pipeline.settings)
    assert f"incident.analyzed  {incident.id}  gave up after 1 attempts" in line

    route.mock(return_value=ACCEPTED)
    message = await requeue_notification(pipeline.sessions, notification.id)
    await pipeline.run_until_idle()

    assert "is queued again" in message
    [again] = await pipeline.notifications(incident.id)
    assert (again.status, again.handed_off_at) == ("pending", NOW)
    with pytest.raises(RequeueError, match="is pending, not failed"):
        await requeue_notification(pipeline.sessions, notification.id)
    with pytest.raises(RequeueError, match="there is no notification"):
        await requeue_notification(pipeline.sessions, uuid.uuid4())


async def test_an_operator_can_have_a_failed_analysis_repeated(
    make_pipeline: MakePipeline,
) -> None:
    pipeline = make_pipeline()
    [incident] = await pipeline.deliver(alert())

    assert "incident.opened" in await requeue_incident(pipeline.sessions, incident.id)
    async with pipeline.sessions() as session, session.begin():
        row = await session.get_one(Incident, incident.id)
        row.context_status, row.analysis_status = "empty", "failed"
    assert "incident.context_ready" in await requeue_incident(pipeline.sessions, incident.id)
    assert (await pipeline.incident(incident.id)).analysis_status == "pending"

    async with pipeline.sessions() as session, session.begin():
        (await session.get_one(Incident, incident.id)).analysis_status = "completed"
        causes = await session.scalars(
            select(IncidentEvent.details["cause"].astext).where(IncidentEvent.kind == "requeued")
        )
        assert set(causes) == {"requested by an operator"}
    with pytest.raises(RequeueError, match="nothing to repeat"):
        await requeue_incident(pipeline.sessions, incident.id)
    with pytest.raises(RequeueError, match="there is no incident"):
        await requeue_incident(pipeline.sessions, uuid.uuid4())

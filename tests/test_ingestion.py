from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aiops.api.ratelimit import TokenBucket
from aiops.errors import PROBLEM_MEDIA_TYPE
from aiops.incidents.models import Incident, IncidentEvent, OutboxMessage
from tests.conftest import INGEST_TOKEN, METRICS_TOKEN, offline_settings, serve
from tests.factories import STARTS_AT, alert, webhook

URL = "/api/v1/alerts/alertmanager"
Sessions = async_sessionmaker[AsyncSession]


async def _incidents(sessions: Sessions) -> list[Incident]:
    async with sessions() as session:
        return list((await session.scalars(select(Incident).order_by(Incident.starts_at))).all())


async def _events(sessions: Sessions) -> list[tuple[str, dict[str, object]]]:
    async with sessions() as session:
        rows = (await session.scalars(select(IncidentEvent).order_by(IncidentEvent.id))).all()
    return [(row.kind, row.details) for row in rows]


async def _outbox(sessions: Sessions) -> list[str]:
    async with sessions() as session:
        rows = (await session.scalars(select(OutboxMessage).order_by(OutboxMessage.id))).all()
    return [row.topic for row in rows]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token-0123456789"},
        {"Authorization": f"Basic {INGEST_TOKEN}"},
    ],
)
async def test_delivery_needs_the_ingest_token(
    client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    response = await client.post(URL, json=webhook(alert()), headers=headers)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Bearer realm="ingest"'


async def test_invalid_delivery_is_a_problem_without_echo(
    client: httpx.AsyncClient, ingest_headers: dict[str, str]
) -> None:
    payload = webhook(alert())
    payload["alerts"][0]["startsAt"] = "secret-looking-not-a-date"

    response = await client.post(URL, json=payload, headers=ingest_headers)

    assert response.status_code == 422
    assert response.headers["content-type"] == PROBLEM_MEDIA_TYPE
    assert "secret-looking-not-a-date" not in response.text


async def test_a_runaway_sender_is_told_to_come_back(ingest_headers: dict[str, str]) -> None:
    async with serve(offline_settings(ingest_requests_per_minute=2)) as client:
        stranger = [await client.post(URL, json=webhook(alert())) for _ in range(3)]
        answers = [
            await client.post(URL, json=webhook(alert()), headers=ingest_headers) for _ in range(3)
        ]

    assert [answer.status_code for answer in stranger] == [401] * 3  # took no share
    # 503, not 429: Alertmanager retries only 5xx. (The first two reach the absent database.)
    assert [answer.json()["detail"] for answer in answers] == [
        "The database is unavailable; retry.",
        "The database is unavailable; retry.",
        "Too many deliveries; retry.",
    ]
    assert answers[2].status_code == 503
    assert 0 < int(answers[2].headers["retry-after"]) <= 30


def test_the_token_bucket_refills() -> None:
    now = 0.0
    bucket = TokenBucket(per_minute=60, clock=lambda: now)

    assert [bucket.take() for _ in range(60)] == [0.0] * 60
    assert bucket.take() == 1.0
    now = 1.5
    assert (bucket.take(), bucket.take()) == (0.0, 0.5)
    unlimited = TokenBucket(per_minute=0, clock=lambda: now)
    assert unlimited.take() == 0.0


async def test_too_many_alerts_are_refused(ingest_headers: dict[str, str]) -> None:
    alerts = [alert(fingerprint=f"{i:016x}") for i in range(3)]
    async with serve(offline_settings(max_alerts_per_request=2)) as client:
        response = await client.post(URL, json=webhook(*alerts), headers=ingest_headers)

    assert response.status_code == 413


async def test_database_outage_asks_alertmanager_to_retry(
    client: httpx.AsyncClient, ingest_headers: dict[str, str]
) -> None:
    response = await client.post(URL, json=webhook(alert()), headers=ingest_headers)

    assert response.status_code == 503
    assert response.json()["detail"] == "The database is unavailable; retry."


@pytest.mark.integration
async def test_a_firing_alert_opens_an_incident(
    api: httpx.AsyncClient, sessions: Sessions, ingest_headers: dict[str, str]
) -> None:
    response = await api.post(URL, json=webhook(alert()), headers=ingest_headers)

    assert response.status_code == 200
    assert response.json() == {
        "received": 1,
        "opened": 1,
        "updated": 0,
        "resolved": 0,
        "ignored": 0,
        "flapping": 0,
        "rejected": 0,
    }
    [incident] = await _incidents(sessions)
    assert incident.alertname == "ContainerRestarting"
    assert incident.severity == "warning"
    assert incident.status == "firing"
    assert incident.starts_at == STARTS_AT
    assert incident.labels["compose_service"] == "api"
    assert incident.notification_count == 1
    assert incident.context_status == "pending"
    assert not incident.flapping
    assert await _events(sessions) == [("opened", {"receiver": "aiops", "severity": "warning"})]
    assert await _outbox(sessions) == ["incident.opened"]


@pytest.mark.integration
async def test_lifecycle_repeat_resolve_and_late_retries(
    api: httpx.AsyncClient, sessions: Sessions, ingest_headers: dict[str, str]
) -> None:
    resolved_at = STARTS_AT + timedelta(minutes=7)
    deliveries = [
        alert(),  # fires
        alert(),  # repeated at the next group interval
        alert(status="resolved", ends_at=resolved_at),  # resolves
        alert(status="resolved", ends_at=resolved_at),  # the resolution, delivered twice
        alert(),  # a retried firing delivery arriving late
    ]
    outcomes = []
    for delivery in deliveries:
        response = await api.post(URL, json=webhook(delivery), headers=ingest_headers)
        body = response.json()
        outcomes.append(next(key for key in ("opened", "updated", "resolved") if body[key]))

    assert outcomes == ["opened", "updated", "resolved", "updated", "updated"]
    [incident] = await _incidents(sessions)
    assert incident.status == "resolved"  # never reopened by the late retry
    assert incident.ends_at == resolved_at
    assert incident.notification_count == 5
    assert [kind for kind, _ in await _events(sessions)] == ["opened", "resolved"]
    assert (await _events(sessions))[1][1] == {"duration_seconds": 420.0}
    assert await _outbox(sessions) == ["incident.opened", "incident.resolved"]


@pytest.mark.integration
async def test_a_new_start_time_is_a_new_incident(
    api: httpx.AsyncClient, sessions: Sessions, ingest_headers: dict[str, str]
) -> None:
    await api.post(URL, json=webhook(alert()), headers=ingest_headers)
    later = STARTS_AT + timedelta(hours=2)
    await api.post(URL, json=webhook(alert(starts_at=later)), headers=ingest_headers)

    incidents = await _incidents(sessions)

    assert [incident.starts_at for incident in incidents] == [STARTS_AT, later]
    assert len({incident.fingerprint for incident in incidents}) == 1


@pytest.mark.integration
async def test_resolved_on_arrival_needs_no_investigation(
    api: httpx.AsyncClient, sessions: Sessions, ingest_headers: dict[str, str]
) -> None:
    delivery = alert(status="resolved", ends_at=STARTS_AT + timedelta(minutes=1))
    await api.post(URL, json=webhook(delivery), headers=ingest_headers)

    [incident] = await _incidents(sessions)
    assert incident.status == "resolved"
    assert incident.context_status == "skipped"
    assert incident.analysis_status == "skipped"
    assert [kind for kind, _ in await _events(sessions)] == ["opened", "resolved"]
    assert await _outbox(sessions) == []


@pytest.mark.integration
async def test_heartbeat_alerts_are_ignored(
    api: httpx.AsyncClient, sessions: Sessions, ingest_headers: dict[str, str]
) -> None:
    response = await api.post(
        URL, json=webhook(alert("Watchdog", severity="none")), headers=ingest_headers
    )

    assert response.json()["ignored"] == 1
    assert await _incidents(sessions) == []


@pytest.mark.integration
async def test_an_alert_that_keeps_reopening_is_flagged_as_flapping(
    api: httpx.AsyncClient, sessions: Sessions, ingest_headers: dict[str, str]
) -> None:
    flags = []
    for minutes in (0, 10, 20):
        starts = STARTS_AT + timedelta(minutes=minutes)
        response = await api.post(
            URL, json=webhook(alert(starts_at=starts)), headers=ingest_headers
        )
        flags.append(response.json()["flapping"])

    assert flags == [0, 0, 1]
    incidents = await _incidents(sessions)
    assert [incident.flapping for incident in incidents] == [False, False, True]
    _, details = (await _events(sessions))[-1]
    assert details["flapping"] == {"occurrences": 3, "window_minutes": 60}


@pytest.mark.integration
async def test_concurrent_duplicate_deliveries_open_one_incident(
    api: httpx.AsyncClient, sessions: Sessions, ingest_headers: dict[str, str]
) -> None:
    # An Alertmanager HA pair delivers the same alert from every replica at once.
    batch = webhook(alert(), alert("HighMemory", fingerprint="ffffeeeeddddcccc"))
    responses = await asyncio.gather(
        *(api.post(URL, json=batch, headers=ingest_headers) for _ in range(5))
    )

    assert {response.status_code for response in responses} == {200}
    assert sum(response.json()["opened"] for response in responses) == 2
    incidents = await _incidents(sessions)
    assert len(incidents) == 2
    assert {incident.notification_count for incident in incidents} == {5}
    async with sessions() as session:
        outbox = await session.scalar(select(func.count()).select_from(OutboxMessage))
    assert outbox == 2


@pytest.mark.integration
@pytest.mark.parametrize(
    ("delivered", "topics"),
    [
        (alert(severity="critical"), ["incident.opened", "incident.page"]),
        (alert(severity="warning"), ["incident.opened"]),
        (
            alert(severity="critical", status="resolved", ends_at=STARTS_AT + timedelta(minutes=1)),
            [],
        ),
    ],
    ids=["critical-pages-at-once", "warning-waits-for-its-analysis", "resolved-on-arrival"],
)
async def test_only_a_firing_critical_alert_pages_at_once(
    api: httpx.AsyncClient,
    sessions: Sessions,
    ingest_headers: dict[str, str],
    delivered: dict[str, Any],
    topics: list[str],
) -> None:
    response = await api.post(URL, json=webhook(delivered), headers=ingest_headers)

    assert response.status_code == 200
    # (An alert resolved on arrival may queue its all-clear; it never pages.)
    assert [topic for topic in await _outbox(sessions) if topic != "incident.resolved"] == topics


@pytest.mark.integration
async def test_a_malformed_alert_does_not_take_its_group_with_it(
    api: httpx.AsyncClient, sessions: Sessions, ingest_headers: dict[str, str]
) -> None:
    broken = alert("Broken", fingerprint="not-hex!")
    payload = webhook(broken, alert(), alert("HighMemory", fingerprint="ffffeeeeddddcccc"))

    response = await api.post(URL, json=payload, headers=ingest_headers)

    assert response.status_code == 200
    body = response.json()
    assert (body["received"], body["opened"], body["rejected"]) == (3, 2, 1)
    assert {row.alertname for row in await _incidents(sessions)} == {
        "ContainerRestarting",
        "HighMemory",
    }
    metrics = (await api.get("/metrics", headers={"Authorization": f"Bearer {METRICS_TOKEN}"})).text
    assert 'aiops_alerts_total{outcome="rejected"} 1.0' in metrics
    assert 'aiops_alerts_total{outcome="opened"} 2.0' in metrics


@pytest.mark.integration
async def test_values_the_database_cannot_hold_are_made_to_fit(
    api: httpx.AsyncClient, sessions: Sessions, ingest_headers: dict[str, str]
) -> None:
    odd = alert("A" * 500, labels={"path": "a\x00b"})
    odd["annotations"] = {"summary": "nul \x00 inside", "description": "x" * 20_000}

    response = await api.post(URL, json=webhook(odd), headers=ingest_headers)

    assert response.json()["opened"] == 1
    [incident] = await _incidents(sessions)
    assert incident.alertname == "A" * 200
    assert incident.labels["alertname"] == "A" * 500  # the label itself stays whole
    assert incident.labels["path"] == "a\ufffdb"
    assert incident.annotations["summary"] == "nul \ufffd inside"
    assert len(incident.annotations["description"]) == 8192


@pytest.mark.integration
async def test_credentials_in_annotations_are_not_stored(
    api: httpx.AsyncClient, sessions: Sessions, ingest_headers: dict[str, str]
) -> None:
    leaky = alert()
    leaky["annotations"]["description"] = "cannot reach postgres://app:hunter2@db:5432/shop"
    for _ in range(2):  # opened, then updated
        await api.post(URL, json=webhook(leaky), headers=ingest_headers)

        [incident] = await _incidents(sessions)
        assert "hunter2" not in str(incident.annotations)


@pytest.mark.integration
async def test_batches_in_opposite_order_do_not_deadlock(
    api: httpx.AsyncClient, sessions: Sessions, ingest_headers: dict[str, str]
) -> None:
    """Rows are locked in one order whatever the order of the alerts in the delivery."""
    alerts = [alert(fingerprint=f"{i:016x}") for i in range(20)]
    await api.post(URL, json=webhook(*alerts), headers=ingest_headers)

    responses = await asyncio.gather(
        *(
            api.post(
                URL,
                json=webhook(*(alerts if turn % 2 else reversed(alerts))),
                headers=ingest_headers,
            )
            for turn in range(10)
        )
    )

    assert {response.status_code for response in responses} == {200}
    assert {row.notification_count for row in await _incidents(sessions)} == {11}


@pytest.mark.integration
async def test_the_log_names_the_incidents_a_delivery_opened(
    api: httpx.AsyncClient,
    sessions: Sessions,
    ingest_headers: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await api.post(URL, json=webhook(alert()), headers=ingest_headers)

    [incident] = await _incidents(sessions)
    [record] = [item for item in caplog.records if item.message == "alerts ingested"]
    assert vars(record)["incident_ids"] == [str(incident.id)]

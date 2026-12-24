"""Alertmanager webhook receiver."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import DataError, DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aiops.api.dependencies import get_ingest_metrics, get_session_factory, get_settings
from aiops.api.ratelimit import require_ingest_capacity
from aiops.config import Settings
from aiops.incidents.alertmanager import AlertmanagerDelivery
from aiops.incidents.ingest import IngestPolicy, ingest
from aiops.incidents.schemas import IngestResponse
from aiops.metrics import IngestMetrics

router = APIRouter(prefix="/api/v1/alerts", tags=["alerts"])
logger = logging.getLogger(__name__)

# Incident IDs or errors in one log line; a large delivery must not write a huge one.
MAX_LOGGED = 50


@router.post(
    "/alertmanager",
    summary="Receive an Alertmanager webhook delivery",
    dependencies=[Depends(require_ingest_capacity)],
    responses={
        status.HTTP_401_UNAUTHORIZED: {"description": "Missing or wrong ingest token"},
        HTTPStatus.REQUEST_ENTITY_TOO_LARGE: {"description": "Body or alert count over the limit"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "Database unavailable, or too many deliveries; retry"
        },
    },
)
async def receive_alertmanager(
    delivery: AlertmanagerDelivery,
    settings: Annotated[Settings, Depends(get_settings)],
    sessions: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    metrics: Annotated[IngestMetrics, Depends(get_ingest_metrics)],
) -> IngestResponse:
    """Idempotent: Alertmanager may deliver the same alerts more than once.

    Any 2xx tells Alertmanager the delivery is done; 5xx makes it retry, so a database
    outage delays alerts instead of losing them. A 4xx makes it give the delivery up, so
    malformed alerts are skipped (and counted) as long as one of the group is valid.
    """
    if len(delivery.alerts) > settings.max_alerts_per_request:
        raise HTTPException(
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            detail=f"At most {settings.max_alerts_per_request} alerts per request.",
        )
    webhook, errors = delivery.checked()
    if errors:
        metrics.alerts.labels("rejected").inc(len(errors))
        logger.error(
            "malformed alerts rejected",
            extra={
                "receiver": delivery.receiver,
                "rejected": len(errors),
                "errors": [
                    {"loc": list(error["loc"]), "msg": error["msg"]}
                    for error in errors[:MAX_LOGGED]
                ],
            },
        )
    if webhook is None:
        raise RequestValidationError(errors[:MAX_LOGGED])
    policy = IngestPolicy(
        flap_threshold=settings.flap_threshold,
        flap_window=timedelta(minutes=settings.flap_window_minutes),
    )
    try:
        async with sessions() as session, session.begin():
            result = await ingest(session, webhook, policy=policy, now=datetime.now(UTC))
    except DataError as exc:
        # A value the database cannot store will not fit next time either.
        logger.exception("the database refused an alert's data")
        raise HTTPException(
            HTTPStatus.UNPROCESSABLE_ENTITY, detail="The database cannot store these alerts."
        ) from exc
    except (DBAPIError, OSError, TimeoutError) as exc:
        logger.warning("alert ingestion failed", extra={"error": type(exc).__name__})
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail="The database is unavailable; retry."
        ) from exc
    for outcome in ("opened", "updated", "resolved", "ignored"):
        metrics.alerts.labels(outcome).inc(getattr(result, outcome))
    logger.info(
        "alerts ingested",
        extra={
            "receiver": webhook.receiver,
            "group_status": webhook.status,
            "received": result.received,
            "opened": result.opened,
            "resolved": result.resolved,
            "ignored": result.ignored,
            "incident_ids": [str(incident_id) for incident_id in result.opened_ids[:MAX_LOGGED]],
        },
    )
    return IngestResponse(
        received=len(delivery.alerts),
        opened=result.opened,
        updated=result.updated,
        resolved=result.resolved,
        ignored=result.ignored,
        flapping=result.flapping,
        rejected=len(errors),
    )

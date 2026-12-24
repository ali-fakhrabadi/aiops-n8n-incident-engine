"""Notification stage: hand each incident to n8n, once per message kind.

Up to three messages per incident:

* the page (critical alerts only, not flapping): sent at once, before any analysis;
* the analysis, once it is done (or has failed): a reply to the page, if there was one;
* the all-clear when the alert resolves, if a message announced it as firing. When the
  alert resolves before any message went out, the analysis reports the resolution.

Which of them applies is decided under a lock on the incident row, the same row the
ingestion updates when the alert resolves; so no two handlers can both decide that the
other one will report the resolution.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aiops.config import WorkerSettings
from aiops.incidents.models import (
    EventKind,
    Incident,
    IncidentEvent,
    IncidentStatus,
    Notification,
    NotificationKind,
    NotificationStatus,
)
from aiops.incidents.topics import TOPIC_ANALYZED, TOPIC_PAGE, TOPIC_RESOLVED
from aiops.notifications.client import N8nClient, NotifierRejectedError, NotifierUnavailableError
from aiops.notifications.payload import notification_payload
from aiops.notifications.redelivery import RedeliveryPolicy
from aiops.worker.handlers import PermanentError, incident_id_of
from aiops.worker.metrics import WorkerMetrics
from aiops.worker.retries import notification_schedule

logger = logging.getLogger(__name__)

TOPIC_KINDS = {
    TOPIC_PAGE: NotificationKind.PAGE,
    TOPIC_ANALYZED: NotificationKind.FIRING,
    TOPIC_RESOLVED: NotificationKind.RESOLVED,
}
KIND_TOPICS = {kind: topic for topic, kind in TOPIC_KINDS.items()}


class NotifyIncident:
    """incident.analyzed or incident.resolved -> a signed webhook to n8n."""

    def __init__(  # noqa: PLR0913 - the stage's collaborators, wired once per process
        self,
        topic: str,
        sessions: async_sessionmaker[AsyncSession],
        client: N8nClient | None,
        settings: WorkerSettings,
        metrics: WorkerMetrics,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.topic = topic
        self.retry = notification_schedule(settings)
        self._kind = TOPIC_KINDS[topic]
        self._redelivery = RedeliveryPolicy.of(settings)
        self._burst_limit = settings.page_burst_limit
        self._burst_window = timedelta(seconds=settings.page_burst_window_seconds)
        self._sessions = sessions
        self._client = client
        self._metrics = metrics
        self._clock = clock

    async def handle(self, payload: Mapping[str, Any]) -> None:
        incident_id = incident_id_of(payload)
        if self._client is None:
            return  # notifications are not configured
        prepared = await self._prepare(incident_id)
        if prepared is None:
            return
        notification_id, body = prepared
        await self._hand_off(self._client, incident_id, notification_id, body)

    async def on_exhausted(self, payload: Mapping[str, Any], reason: str) -> None:
        incident_id = incident_id_of(payload)
        async with self._sessions() as session:
            notification_id = await session.scalar(
                select(Notification.id).where(
                    Notification.incident_id == incident_id,
                    Notification.kind == self._kind,
                    Notification.handed_off_at.is_(None),
                )
            )
        if notification_id is not None:
            # Final: the attempts behind it already span an hour.
            await self._fail(incident_id, notification_id, reason, retry=False)

    async def _prepare(self, incident_id: uuid.UUID) -> tuple[uuid.UUID, dict[str, Any]] | None:
        """The notification to send now, with its payload, or None if there is none."""
        async with self._sessions() as session, session.begin():
            incident = await session.get(Incident, incident_id, with_for_update=True)
            if incident is None:
                msg = f"incident {incident_id} does not exist"
                raise PermanentError(msg)
            sent = {
                NotificationKind(row.kind): row
                for row in await session.scalars(
                    select(Notification).where(Notification.incident_id == incident_id)
                )
            }
            # The analysis answers the page in the chat, when there was one.
            page = (
                sent.get(NotificationKind.PAGE) if self._kind == NotificationKind.FIRING else None
            )
            existing = sent.pop(self._kind, None)
            if existing is not None:
                if existing.status == NotificationStatus.PENDING and existing.handed_off_at is None:
                    # Recorded, but n8n never accepted it: a retry, or a worker that died.
                    return existing.id, notification_payload(incident, existing, page)
                return None  # a redelivery of work already done
            if self._kind == NotificationKind.PAGE and incident.status != IncidentStatus.FIRING:
                return None  # resolved before the page went out: the analysis reports it
            if self._kind == NotificationKind.RESOLVED:
                reported = {row.reported_status for row in sent.values()}
                if IncidentStatus.FIRING not in reported:
                    return None  # nothing announced it yet: the analysis reports the resolution
                if IncidentStatus.RESOLVED in reported:
                    return None  # a message already reported it
            silent = await self._held_back(session, page)
            notification = Notification(
                id=uuid.uuid4(),
                incident_id=incident_id,
                kind=self._kind,
                status=NotificationStatus.PENDING,
                reported_status=incident.status,
                created_at=self._clock(),
                handoff_attempts=0,
                redeliveries=0,
                silent=silent,
            )
            session.add(notification)
            return notification.id, notification_payload(incident, notification, page)

    async def _held_back(self, session: AsyncSession, page: Notification | None) -> bool:
        """Whether this message arrives without sound because a burst of pages rang already.

        Fifty phones' worth of ringing for one broken switch hides the alert that matters.
        Every message is still sent. The count is not exact with several workers: two may
        both take the last place.
        """
        if self._kind != NotificationKind.PAGE:
            # The analysis rings in the place of a failed page, if that would have.
            return page is not None and page.silent
        if self._burst_limit == 0:
            return False
        rang = await session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(
                Notification.kind == NotificationKind.PAGE,
                Notification.created_at > self._clock() - self._burst_window,
                Notification.silent.is_(False),
            )
        )
        held_back = (rang or 0) >= self._burst_limit
        if held_back:
            self._metrics.pages_held_back.inc()
        return held_back

    async def _hand_off(
        self,
        client: N8nClient,
        incident_id: uuid.UUID,
        notification_id: uuid.UUID,
        body: dict[str, Any],
    ) -> None:
        started = time.perf_counter()
        try:
            attempts = await client.deliver(
                body, incident_id=str(incident_id), notification_id=str(notification_id)
            )
        except NotifierUnavailableError as exc:
            self._observe("unavailable", started)
            await self._count_attempts(notification_id, exc.attempts)
            raise  # retried as a stream message; on_exhausted records the failure
        except NotifierRejectedError as exc:
            self._observe("rejected", started)
            await self._count_attempts(notification_id, exc.attempts)
            await self._fail(incident_id, notification_id, str(exc), retry=True)
            return
        self._observe("accepted", started)
        await self._handed_off(incident_id, notification_id, attempts)

    def _observe(self, outcome: str, started: float) -> None:
        self._metrics.handoffs.labels(self._kind.value, outcome).inc()
        self._metrics.handoff_seconds.labels(outcome).observe(time.perf_counter() - started)

    async def _count_attempts(self, notification_id: uuid.UUID, attempts: int) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(Notification)
                .where(Notification.id == notification_id)
                .values(handoff_attempts=Notification.handoff_attempts + attempts)
            )

    async def _handed_off(
        self, incident_id: uuid.UUID, notification_id: uuid.UUID, attempts: int
    ) -> None:
        async with self._sessions() as session, session.begin():
            # n8n may already have claimed it (its status then is "processing"): only the
            # hand-off time and the attempts are the worker's to record.
            changed = await session.scalar(
                update(Notification)
                .where(Notification.id == notification_id, Notification.handed_off_at.is_(None))
                .values(
                    handed_off_at=self._clock(),
                    handoff_attempts=Notification.handoff_attempts + attempts,
                )
                .returning(Notification.id)
            )
            if changed is None:
                return
            session.add(
                IncidentEvent(
                    incident_id=incident_id,
                    kind=EventKind.NOTIFICATION_SENT,
                    details={
                        "notification_id": str(notification_id),
                        "kind": self._kind.value,
                        "attempts": attempts,
                    },
                )
            )
        logger.info(
            "notification handed to n8n",
            extra={"incident_id": str(incident_id), "kind": self._kind.value},
        )

    async def _fail(
        self, incident_id: uuid.UUID, notification_id: uuid.UUID, reason: str, *, retry: bool
    ) -> None:
        now = self._clock()
        async with self._sessions() as session, session.begin():
            notification = await session.get(Notification, notification_id, with_for_update=True)
            if notification is None or notification.status != NotificationStatus.PENDING:
                return
            notification.status = NotificationStatus.FAILED
            notification.completed_at = now
            notification.error = reason
            # A refusal is a wrong secret or workflow: someone may put it right meanwhile.
            due = self._redelivery.retry_at(notification.redeliveries, now) if retry else None
            notification.retry_at = due
            details = {
                "notification_id": str(notification_id),
                "kind": self._kind.value,
                "reason": reason,
            }
            if due is not None:
                details["retry_at"] = due.isoformat()
            session.add(
                IncidentEvent(
                    incident_id=incident_id, kind=EventKind.NOTIFICATION_FAILED, details=details
                )
            )
        logger.error(
            "notification failed",
            extra={"incident_id": str(incident_id), "kind": self._kind.value, "reason": reason},
        )

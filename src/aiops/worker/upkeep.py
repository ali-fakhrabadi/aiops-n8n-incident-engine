"""What no message triggers: notifications nobody finished, and the size of the backlog.

The engine hands a notification to n8n and waits for a report. If n8n restarts after it
claimed one, or cannot reach the API to report, no further event comes: the row would stay
"processing" for ever and on-call would never know. So the worker looks, every few
seconds, for notifications that are overdue, and queues them again through the outbox.

That can send a message twice: n8n may have reached the channel and died before it said
so. A repeated page is a nuisance, a lost one is an outage, so this errs on that side.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from redis.exceptions import ResponseError
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aiops.config import WorkerSettings
from aiops.incidents.models import (
    AnalysisStatus,
    EventKind,
    Incident,
    IncidentEvent,
    IncidentStatus,
    Notification,
    NotificationKind,
    NotificationStatus,
    OutboxMessage,
)
from aiops.worker.metrics import WorkerMetrics
from aiops.worker.notify import KIND_TOPICS

logger = logging.getLogger(__name__)

BATCH = 50


class NotificationSweeper:
    """Queue notifications again that n8n went silent about, or whose retry is due."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        settings: WorkerSettings,
        metrics: WorkerMetrics,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessions = sessions
        self._claim_timeout = timedelta(seconds=settings.notification_claim_timeout_seconds)
        self._delivery_timeout = timedelta(seconds=settings.notification_delivery_timeout_seconds)
        self._max_redeliveries = settings.notification_max_redeliveries
        self._metrics = metrics
        self._clock = clock

    async def sweep(self) -> int:
        """Settle up to one batch of overdue notifications; returns how many."""
        # One transaction each: a batch would hold locks on many incidents at once, in an
        # order the ingestion does not follow.
        for settled in range(BATCH):
            if not await self._settle_one():
                return settled
        return BATCH

    async def _settle_one(self) -> bool:
        now = self._clock()
        async with self._sessions() as session, session.begin():
            notification = await session.scalar(
                select(Notification)
                .where(
                    or_(
                        and_(
                            Notification.status == NotificationStatus.PENDING,
                            Notification.handed_off_at < now - self._claim_timeout,
                        ),
                        and_(
                            Notification.status == NotificationStatus.PROCESSING,
                            Notification.claimed_at < now - self._delivery_timeout,
                        ),
                        and_(
                            Notification.status == NotificationStatus.FAILED,
                            Notification.retry_at <= now,
                        ),
                    )
                )
                .order_by(Notification.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if notification is None:
                return False
            incident_status = await session.scalar(
                select(Incident.status).where(Incident.id == notification.incident_id)
            )
            cause = _cause(notification)
            if (
                notification.kind != NotificationKind.RESOLVED
                and notification.reported_status == IncidentStatus.FIRING
                and incident_status == IncidentStatus.RESOLVED
            ):
                # The all-clear is on its way; "firing" after it would raise a false alarm.
                outcome = "obsolete"
                self._close(session, notification, NotificationStatus.SUPPRESSED, now, cause)
            elif notification.redeliveries >= self._max_redeliveries:
                outcome = "gave_up"
                self._close(session, notification, NotificationStatus.FAILED, now, cause)
            else:
                outcome = "requeued"
                requeue(session, notification, cause)
                notification.redeliveries += 1
            kind, incident_id = notification.kind, notification.incident_id
        self._metrics.redeliveries.labels(kind, cause, outcome).inc()
        logger.warning(
            "overdue notification settled",
            extra={
                "incident_id": str(incident_id),
                "kind": kind,
                "cause": cause,
                "outcome": outcome,
            },
        )
        return True

    def _close(
        self,
        session: AsyncSession,
        notification: Notification,
        status: NotificationStatus,
        now: datetime,
        cause: str,
    ) -> None:
        failed = status == NotificationStatus.FAILED
        reason = (
            f"{cause}; gave up after {notification.redeliveries} redeliveries"
            if failed
            else f"{cause}; the alert resolved before it could be sent again"
        )
        notification.status = status
        notification.completed_at = now
        notification.retry_at = None
        notification.error = reason
        session.add(
            IncidentEvent(
                incident_id=notification.incident_id,
                kind=(
                    EventKind.NOTIFICATION_FAILED if failed else EventKind.NOTIFICATION_SUPPRESSED
                ),
                details={
                    "notification_id": str(notification.id),
                    "kind": notification.kind,
                    "reason": reason,
                },
            )
        )


def _cause(notification: Notification) -> str:
    if notification.status == NotificationStatus.PENDING:
        return "unclaimed"
    if notification.status == NotificationStatus.PROCESSING:
        return "unreported"
    return "failed"


def requeue(session: AsyncSession, notification: Notification, cause: str) -> None:
    """Back to pending, with an outbox event that makes the worker hand it over again."""
    notification.status = NotificationStatus.PENDING
    notification.handed_off_at = None
    notification.claimed_at = None
    notification.completed_at = None
    notification.execution_id = None
    notification.retry_at = None
    details = {
        "notification_id": str(notification.id),
        "kind": notification.kind,
        "cause": cause,
    }
    if notification.error:
        details["error"] = notification.error
    notification.error = None
    session.add(
        IncidentEvent(
            incident_id=notification.incident_id,
            kind=EventKind.NOTIFICATION_REDELIVERED,
            details=details,
        )
    )
    session.add(
        OutboxMessage(
            topic=KIND_TOPICS[NotificationKind(notification.kind)],
            payload={"incident_id": str(notification.incident_id)},
        )
    )


class BacklogProbe:
    """Measures what is waiting, so an alert can say so before a person notices."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        redis: Redis,
        settings: WorkerSettings,
        metrics: WorkerMetrics,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessions = sessions
        self._redis = redis
        self._settings = settings
        self._metrics = metrics
        self._clock = clock

    async def measure(self) -> None:
        now = self._clock()
        metrics = self._metrics
        async with self._sessions() as session:
            events, oldest_event = (
                await session.execute(
                    select(func.count(), func.min(OutboxMessage.created_at)).where(
                        OutboxMessage.published_at.is_(None)
                    )
                )
            ).one()
            open_count, oldest_open = (
                await session.execute(
                    select(func.count(), func.min(Notification.created_at)).where(
                        or_(
                            Notification.status.in_(
                                [NotificationStatus.PENDING, NotificationStatus.PROCESSING]
                            ),
                            Notification.retry_at.is_not(None),
                        )
                    )
                )
            ).one()
            oldest_analysis = await session.scalar(
                select(func.min(Incident.first_received_at)).where(
                    Incident.status == IncidentStatus.FIRING,
                    Incident.analysis_status == AnalysisStatus.PENDING,
                )
            )
        metrics.outbox_unpublished.set(events)
        metrics.outbox_oldest.set(_age(now, oldest_event))
        metrics.notifications_open.set(open_count)
        metrics.notifications_oldest.set(_age(now, oldest_open))
        metrics.analysis_oldest.set(_age(now, oldest_analysis))
        settings = self._settings
        for stream in (
            settings.stream_name,
            settings.critical_analysis_stream_name,
            settings.analysis_stream_name,
        ):
            unread, pending = await self._waiting(stream)
            metrics.stream_messages.labels(stream, "unread").set(unread)
            metrics.stream_messages.labels(stream, "pending").set(pending)
        metrics.dead_letters.set(await self._redis.xlen(settings.dead_letter_stream_name))

    async def _waiting(self, stream: str) -> tuple[int, int]:
        """Messages not yet read by the group, and those read but not acknowledged."""
        try:
            groups = await self._redis.xinfo_groups(stream)
        except ResponseError:
            return 0, 0  # no stream before the first message
        for group in groups:
            if group["name"] == self._settings.consumer_group:
                # Redis cannot always tell the lag (after XDEL); it says so with a null.
                return int(group.get("lag") or 0), int(group["pending"])
        return 0, 0


def _age(now: datetime, since: datetime | None) -> float:
    return max(0.0, (now - since).total_seconds()) if since is not None else 0.0


class Upkeep:
    """Runs both every `upkeep_interval_seconds` until told to stop."""

    def __init__(
        self,
        sweeper: NotificationSweeper | None,
        probe: BacklogProbe,
        interval_seconds: float,
    ) -> None:
        self._sweeper = sweeper
        self._probe = probe
        self._interval = interval_seconds

    async def run(self, stop: asyncio.Event) -> None:
        jobs: list[Callable[[], Awaitable[object]]] = [self._probe.measure]
        if self._sweeper is not None:
            jobs.insert(0, self._sweeper.sweep)
        while not stop.is_set():
            for job in jobs:
                try:
                    await job()
                except Exception:
                    logger.exception("upkeep failed; trying again at the next interval")
            with contextlib.suppress(TimeoutError):  # wake up at once on shutdown
                await asyncio.wait_for(stop.wait(), timeout=self._interval)

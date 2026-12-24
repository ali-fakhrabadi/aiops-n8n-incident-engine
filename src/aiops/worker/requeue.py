"""Operator tool: look at what was given up, and try it again.

    python -m aiops.worker.requeue dead                 list the dead letters, newest first
    python -m aiops.worker.requeue notification <id>    send one notification again
    python -m aiops.worker.requeue incident <id>        run the stage an incident stands at
    python -m aiops.worker.requeue clear-dead           forget the dead letters

Everything goes through the outbox, like the engine's own events: committed with a line in
the incident's timeline, and worked on by the running worker. `make requeue` runs it in the
worker's container.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from typing import cast

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aiops.config import WorkerSettings
from aiops.db.engine import create_database_engine
from aiops.incidents.models import (
    AnalysisStatus,
    ContextStatus,
    EventKind,
    Incident,
    IncidentEvent,
    Notification,
    NotificationStatus,
    OutboxMessage,
)
from aiops.incidents.topics import TOPIC_CONTEXT_READY, TOPIC_OPENED
from aiops.redis_client import create_redis_client
from aiops.worker.upkeep import requeue

LISTED = 50
CAUSE = "requested by an operator"


class RequeueError(Exception):
    """The request makes no sense for the state the row is in."""


async def requeue_notification(
    sessions: async_sessionmaker[AsyncSession], notification_id: uuid.UUID
) -> str:
    async with sessions() as session, session.begin():
        notification = await session.get(Notification, notification_id, with_for_update=True)
        if notification is None:
            msg = f"there is no notification {notification_id}"
            raise RequeueError(msg)
        if notification.status != NotificationStatus.FAILED:
            # A delivered one would arrive twice; an open one is the worker's already.
            msg = f"the notification is {notification.status}, not failed"
            raise RequeueError(msg)
        requeue(session, notification, CAUSE)
        notification.redeliveries = 0
        return f"notification {notification_id} ({notification.kind}) is queued again"


async def requeue_incident(
    sessions: async_sessionmaker[AsyncSession], incident_id: uuid.UUID
) -> str:
    async with sessions() as session, session.begin():
        incident = await session.get(Incident, incident_id, with_for_update=True)
        if incident is None:
            msg = f"there is no incident {incident_id}"
            raise RequeueError(msg)
        if incident.context_status == ContextStatus.PENDING:
            topic = TOPIC_OPENED
        elif incident.analysis_status in (AnalysisStatus.PENDING, AnalysisStatus.FAILED):
            topic = TOPIC_CONTEXT_READY
            incident.analysis_status = AnalysisStatus.PENDING
        else:
            msg = f"the analysis is {incident.analysis_status}: there is nothing to repeat"
            raise RequeueError(msg)
        payload = {"incident_id": str(incident_id), "severity": incident.severity}
        session.add(OutboxMessage(topic=topic, payload=payload))
        session.add(
            IncidentEvent(
                incident_id=incident_id,
                kind=EventKind.REQUEUED,
                details={"topic": topic, "cause": CAUSE},
            )
        )
        return f"incident {incident_id} is queued again ({topic})"


async def dead_letters(redis: Redis, settings: WorkerSettings) -> list[str]:
    """One line each; an incident's ID is what the other commands need."""
    entries = cast(
        "list[tuple[str, dict[str, str]]]",
        await redis.xrevrange(settings.dead_letter_stream_name, count=LISTED),
    )
    lines = []
    for entry_id, fields in entries:
        try:
            incident = json.loads(fields.get("payload", "")).get("incident_id", "?")
        except (ValueError, AttributeError):
            incident = "?"
        lines.append(f"{entry_id}  {fields.get('topic', '?')}  {incident}  {fields.get('reason')}")
    return lines


async def _run(args: argparse.Namespace, settings: WorkerSettings) -> str:
    engine = create_database_engine(settings)
    redis = create_redis_client(settings)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        if args.command == "notification":
            return await requeue_notification(sessions, args.id)
        if args.command == "incident":
            return await requeue_incident(sessions, args.id)
        if args.command == "clear-dead":
            count = await redis.xlen(settings.dead_letter_stream_name)
            await redis.delete(settings.dead_letter_stream_name)
            return f"{count} dead letters forgotten"
        return "\n".join(await dead_letters(redis, settings)) or "no dead letters"
    finally:
        await redis.aclose()
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aiops.worker.requeue")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("dead", help="list the dead letters, newest first")
    for name, text in (
        ("notification", "send one failed notification again"),
        ("incident", "run the stage an incident stands at (or a failed analysis) again"),
    ):
        commands.add_parser(name, help=text).add_argument("id", type=uuid.UUID)
    commands.add_parser("clear-dead", help="forget the dead letters")
    args = parser.parse_args(argv)
    try:
        answer = asyncio.run(_run(args, WorkerSettings()))
    except RequeueError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    sys.stdout.write(f"{answer}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

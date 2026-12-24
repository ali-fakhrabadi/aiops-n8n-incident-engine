"""Response models of the incident API (the OpenAPI schema is generated from these)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from aiops.incidents.models import (
    AnalysisStatus,
    ContextStatus,
    IncidentStatus,
    NotificationKind,
    NotificationStatus,
    Severity,
)


class IngestResponse(BaseModel):
    received: int
    opened: int
    updated: int
    resolved: int
    ignored: int
    flapping: int
    rejected: int


class IncidentSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    alertname: str
    severity: Severity
    status: IncidentStatus
    flapping: bool
    labels: dict[str, str]
    starts_at: datetime
    ends_at: datetime | None
    first_received_at: datetime
    last_received_at: datetime
    resolved_at: datetime | None
    notification_count: int
    context_status: ContextStatus
    analysis_status: AnalysisStatus


class IncidentEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    kind: str
    occurred_at: datetime
    details: dict[str, Any]


class NotificationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: NotificationKind
    status: NotificationStatus
    reported_status: IncidentStatus
    created_at: datetime
    handed_off_at: datetime | None
    handoff_attempts: int
    claimed_at: datetime | None
    completed_at: datetime | None
    route: str | None
    channel: str | None
    channel_message_id: str | None
    error: str | None
    redeliveries: int
    retry_at: datetime | None
    silent: bool


class IncidentDetail(IncidentSummary):
    fingerprint: str
    annotations: dict[str, str]
    generator_url: str | None
    context: dict[str, Any] | None
    context_updated_at: datetime | None
    analysis: dict[str, Any] | None
    analysis_updated_at: datetime | None
    notifications: list[NotificationOut]
    events: list[IncidentEventOut]


class IncidentPage(BaseModel):
    items: list[IncidentSummary]
    next_cursor: str | None

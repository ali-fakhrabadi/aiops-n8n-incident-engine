"""What n8n receives about an incident (payload version 1).

Only the checked parts of an analysis leave the engine: commands that passed the
read-only allowlist and evidence found in the logs or the alert. Rejected commands and
invented quotes stay in the incident record for review; so does a command an attacker
wrote into a log line that the model then quoted. Labels and annotations are redacted.
Every text field may still contain whatever the monitored systems wrote, so the workflow
escapes it before it reaches a chat.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from aiops.analysis.safety import withhold_commands
from aiops.incidents.models import (
    AnalysisStatus,
    Incident,
    IncidentStatus,
    Notification,
    NotificationStatus,
)
from aiops.logcontext.redaction import redact, redact_fields

PAYLOAD_VERSION = 1


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _analysis(incident: Incident) -> dict[str, Any]:
    stored = incident.analysis or {}
    analysis: dict[str, Any] = {"status": incident.analysis_status}
    if incident.analysis_status == AnalysisStatus.COMPLETED:
        analysis.update(
            {
                "provider": stored.get("provider"),
                "model": stored.get("model"),
                "duration_ms": stored.get("duration_ms"),
                "confidence": stored.get("confidence"),
                "summary": stored.get("summary"),
                "probable_cause": stored.get("probable_cause"),
                "evidence": [
                    {**item, "quote": withhold_commands(item["quote"])[0]}
                    for item in stored.get("evidence", [])
                ],
                "suggested_commands": stored.get("suggested_commands", []),
                "next_steps": stored.get("next_steps", []),
                "commands_rejected": len(stored.get("rejected_commands", []))
                + stored.get("commands_withheld", 0),
            }
        )
    elif incident.analysis_status == AnalysisStatus.FAILED:
        analysis.update(
            {
                "provider": stored.get("provider"),
                "model": stored.get("model"),
                "reason": stored.get("reason"),
            }
        )
    return analysis


def notification_payload(
    incident: Incident, notification: Notification, page: Notification | None = None
) -> dict[str, Any]:
    """`page` is the incident's page, for the analysis that follows it."""
    resolved = notification.reported_status == IncidentStatus.RESOLVED
    # A page that failed reached nobody: then the analysis is the first on-call hears.
    paged = page is not None and page.status != NotificationStatus.FAILED
    reply_to = (
        page.channel_message_id
        if page is not None and page.status == NotificationStatus.DELIVERED
        else None
    )
    return {
        "version": PAYLOAD_VERSION,
        "notification": {
            "id": str(notification.id),
            "kind": notification.kind,
            "created_at": _iso(notification.created_at),
            # On-call has been paged already: the analysis goes out silently, as a reply.
            "follows_page": paged,
            "reply_to_message_id": reply_to,
            # A burst of pages rang already: this one arrives without sound.
            "silent": notification.silent,
        },
        "incident": {
            "id": str(incident.id),
            "alertname": incident.alertname,
            "severity": incident.severity,
            # As of this message: a resent firing message stays a firing message, and the
            # all-clear that follows it reports the resolution.
            "status": notification.reported_status,
            "flapping": incident.flapping,
            "starts_at": _iso(incident.starts_at),
            "resolved_at": _iso(incident.resolved_at) if resolved else None,
            "first_received_at": _iso(incident.first_received_at),
            "labels": redact_fields(incident.labels),
            "annotations": redact_fields(incident.annotations),
            "generator_url": redact(incident.generator_url) if incident.generator_url else None,
        },
        "analysis": _analysis(incident),
    }

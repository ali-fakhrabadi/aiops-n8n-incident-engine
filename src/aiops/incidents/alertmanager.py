"""Alertmanager webhook payload (version 4), validated with explicit size limits.

https://prometheus.io/docs/alerting/latest/configuration/#webhook_config

Alertmanager drops a delivery that was refused with a 4xx, so one malformed alert must not
take the others of its group with it: the endpoint reads the envelope first
(AlertmanagerDelivery) and then every alert by itself.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)

from aiops.incidents.models import IncidentStatus, Severity

MAX_ANNOTATION_LENGTH = 8192
MAX_RECEIVER_LENGTH = 256


def _without_nul(value: Any) -> Any:
    # Valid in JSON, but PostgreSQL stores no NUL character in text or jsonb.
    return value.replace("\x00", "\ufffd") if isinstance(value, str) else value


LabelName = Annotated[
    str, BeforeValidator(_without_nul), StringConstraints(min_length=1, max_length=128)
]
LabelValue = Annotated[str, BeforeValidator(_without_nul), StringConstraints(max_length=1024)]
# Prose, so it is cut rather than refused: an alert is worth more than its description.
AnnotationValue = Annotated[
    str, BeforeValidator(_without_nul), AfterValidator(lambda text: text[:MAX_ANNOTATION_LENGTH])
]

Labels = Annotated[dict[LabelName, LabelValue], Field(max_length=64)]
Annotations = Annotated[dict[LabelName, AnnotationValue], Field(max_length=64)]

_SEVERITIES = {member.value for member in Severity} - {Severity.UNKNOWN.value}


def _zero_time_is_none(value: datetime | None) -> datetime | None:
    # Go's zero time, 0001-01-01T00:00:00Z, means "not set".
    if value is None or value.year <= 1:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class AlertmanagerAlert(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True, frozen=True)

    status: IncidentStatus
    labels: Labels
    annotations: Annotations = Field(default_factory=dict)
    starts_at: datetime = Field(alias="startsAt")
    ends_at: datetime | None = Field(default=None, alias="endsAt")
    generator_url: Annotated[
        str, BeforeValidator(_without_nul), StringConstraints(max_length=4096)
    ] = Field(default="", alias="generatorURL")
    fingerprint: Annotated[str, StringConstraints(max_length=64, pattern=r"^[0-9a-fA-F]*$")] = ""

    @field_validator("labels")
    @classmethod
    def _has_alertname(cls, labels: dict[str, str]) -> dict[str, str]:
        if not labels.get("alertname"):
            msg = "an alert needs an 'alertname' label"
            raise ValueError(msg)
        return labels

    @field_validator("starts_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        return value if value.tzinfo else value.replace(tzinfo=UTC)

    @field_validator("ends_at")
    @classmethod
    def _zero_is_unset(cls, value: datetime | None) -> datetime | None:
        return _zero_time_is_none(value)

    @property
    def alertname(self) -> str:
        return self.labels["alertname"]

    @property
    def severity(self) -> Severity:
        value = self.labels.get("severity", "").lower()
        return Severity(value) if value in _SEVERITIES else Severity.UNKNOWN

    @property
    def identity(self) -> str:
        """Alertmanager's fingerprint, or the same idea computed from the labels."""
        if self.fingerprint:
            return self.fingerprint.lower()
        canonical = json.dumps(self.labels, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()[:16]


class _Envelope(BaseModel):
    # Only what is used: the common labels and annotations repeat the alerts' own, and a
    # limit on them would refuse alerts that are fine.
    model_config = ConfigDict(extra="ignore", populate_by_name=True, frozen=True)

    version: Literal["4"]
    status: Literal["firing", "resolved"]
    receiver: Annotated[
        str,
        BeforeValidator(_without_nul),
        AfterValidator(lambda text: text[:MAX_RECEIVER_LENGTH]),
    ]


class AlertmanagerWebhook(_Envelope):
    """A delivery whose alerts are all valid."""

    alerts: Annotated[list[AlertmanagerAlert], Field(min_length=1, max_length=10_000)]


class AlertmanagerDelivery(_Envelope):
    """A delivery as received: each alert is checked by itself, in `checked`."""

    alerts: Annotated[
        list[Any],
        Field(
            min_length=1,
            max_length=10_000,
            description="Alertmanager's alerts. A malformed one is skipped and counted as "
            "`rejected`; the delivery is refused only if all of them are.",
        ),
    ]

    def checked(self) -> tuple[AlertmanagerWebhook | None, list[dict[str, Any]]]:
        """The valid alerts (None if there are none), and the errors of the others."""
        alerts: list[AlertmanagerAlert] = []
        errors: list[dict[str, Any]] = []
        for index, item in enumerate(self.alerts):
            try:
                alerts.append(AlertmanagerAlert.model_validate(item))
            except ValidationError as exc:
                # The first error of each is enough to find it; the input is not repeated.
                first = exc.errors(include_url=False, include_context=False, include_input=False)[0]
                errors.append({**first, "loc": ("body", "alerts", index, *first["loc"])})
        if not alerts:
            return None, errors
        webhook = AlertmanagerWebhook.model_construct(
            version=self.version, status=self.status, receiver=self.receiver, alerts=alerts
        )
        return webhook, errors

"""From an incident to a stored analysis: build the request, check the answer.

The checks here do not trust the model. Whatever the prompt said and whatever the logs
tried to make the model do:

* every suggested command passes the read-only allowlist or is moved to
  `rejected_commands` with the reason;
* every evidence quote must appear in the log lines or the alert as given to the model,
  or it is dropped, so the analysis cannot cite logs that do not exist;
* commands written into the prose (summary, cause, next steps, reasons) are withheld
  unless the allowlist knows them as read-only.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from aiops.analysis.prompt import (
    AlertFacts,
    AnalysisRequest,
    LogExcerpt,
    build_messages,
    select_lines,
)
from aiops.analysis.providers import AnalyzerResult
from aiops.analysis.safety import rejection_reason, withhold_commands
from aiops.incidents.models import Incident
from aiops.logcontext.redaction import redact, redact_fields

_SPACE = re.compile(r"\s+")


def _normalise(text: str) -> str:
    return _SPACE.sub(" ", text).strip().casefold()


def build_request(incident: Incident, *, max_lines: int, max_chars: int) -> AnalysisRequest:
    context: Mapping[str, Any] = incident.context or {}
    lines, omitted = select_lines(
        context.get("lines") or [], max_lines=max_lines, max_chars=max_chars
    )
    reason = (
        None if lines else str(context.get("reason") or f"log context {incident.context_status}")
    )
    alert = AlertFacts(
        incident_id=incident.id,
        alertname=redact(incident.alertname),
        severity=incident.severity,
        status=incident.status,
        starts_at=incident.starts_at,
        flapping=incident.flapping,
        labels=redact_fields(incident.labels),
        annotations=redact_fields(incident.annotations),
    )
    logs = LogExcerpt(lines=lines, omitted=omitted, no_lines_reason=reason)
    return AnalysisRequest(alert=alert, logs=logs, messages=build_messages(alert, logs))


def _sources(request: AnalysisRequest) -> list[str]:
    texts: Iterable[str] = (
        # The rendered line contains the raw text, so either form of quote is found.
        *(line.rendered for line in request.logs.lines),
        *request.alert.labels.values(),
        *request.alert.annotations.values(),
        request.alert.alertname,
    )
    return [_normalise(text) for text in texts]


class _Prose:
    """Withholds commands from the model's free text, and counts them."""

    def __init__(self) -> None:
        self.withheld = 0

    def checked(self, text: str) -> str:
        cleaned, count = withhold_commands(text)
        self.withheld += count
        return cleaned


def finalize(result: AnalyzerResult, request: AnalysisRequest, duration_ms: int) -> dict[str, Any]:
    """The analysis as stored: checked commands, grounded evidence, provenance."""
    analysis = result.analysis
    sources = _sources(request)
    prose = _Prose()
    evidence: list[dict[str, Any]] = []
    dropped: list[str] = []
    for item in analysis.evidence:
        quote = _normalise(item.quote)
        if quote and any(quote in source for source in sources):
            evidence.append({"quote": item.quote, "why": prose.checked(item.why)})
        else:
            dropped.append(item.quote)
    commands, rejected = [], []
    for suggestion in analysis.suggested_commands:
        reason = rejection_reason(suggestion.command)
        if reason is None:
            commands.append(
                {"command": suggestion.command, "purpose": prose.checked(suggestion.purpose)}
            )
        else:
            rejected.append({"command": suggestion.command, "reason": reason})
    summary = prose.checked(analysis.summary)
    probable_cause = prose.checked(analysis.probable_cause)
    next_steps = [prose.checked(step) for step in analysis.next_steps]
    return {
        "provider": result.provider,
        "model": result.model,
        "duration_ms": duration_ms,
        "prompt_tokens": result.prompt_tokens,
        "completion_tokens": result.completion_tokens,
        "summary": summary,
        "probable_cause": probable_cause,
        "confidence": analysis.confidence.value,
        "evidence": evidence,
        "evidence_dropped": len(dropped),
        # Kept for review: an invented quote is worth seeing, not only counting.
        "dropped_evidence": dropped,
        "suggested_commands": commands,
        "rejected_commands": rejected,
        "next_steps": next_steps,
        "commands_withheld": prose.withheld,
        "log_lines_used": len(request.logs.lines),
        "log_lines_omitted": request.logs.omitted,
    }

"""The alert rules ask for metrics the engine really has."""

from __future__ import annotations

import re

from prometheus_client import CollectorRegistry

from aiops.metrics import HttpMetrics, IngestMetrics, NotificationMetrics
from aiops.worker.metrics import WorkerMetrics
from tests.conftest import ROOT

RULES = ROOT / "monitoring" / "aiops-engine.rules.yml"


def test_every_metric_in_the_rules_exists() -> None:
    registry = CollectorRegistry()
    for metrics in (HttpMetrics, IngestMetrics, NotificationMetrics, WorkerMetrics):
        metrics(registry)
    names = {
        f"{family.name}_total" if family.type == "counter" else family.name
        for family in registry.collect()
    }

    expressions = re.findall(r"^ +expr: (.+)$", RULES.read_text(encoding="utf-8"), re.MULTILINE)
    used = {name for text in expressions for name in re.findall(r"aiops_\w+", text)}

    assert len(used) >= 8
    assert used <= names


def test_every_alert_is_in_the_operations_guide() -> None:
    alerts = re.findall(r"- alert: (\w+)", RULES.read_text(encoding="utf-8"))
    guide = (ROOT / "docs" / "operations.md").read_text(encoding="utf-8")

    assert [name for name in alerts if f"`{name}`" not in guide] == []

"""Prometheus metrics of the worker."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram


class WorkerMetrics:
    def __init__(self, registry: CollectorRegistry) -> None:
        self.messages = Counter(
            "aiops_worker_messages_total",
            "Stream messages handled, by topic and outcome "
            "(processed, failed, dropped, ignored, dead_lettered).",
            ["topic", "outcome"],
            registry=registry,
        )
        self.duration = Histogram(
            "aiops_worker_handle_seconds",
            "Time spent handling one message, by topic.",
            ["topic"],
            buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0),
            registry=registry,
        )
        self.published = Counter(
            "aiops_outbox_published_total",
            "Outbox events published to the Redis stream.",
            registry=registry,
        )
        self.contexts = Counter(
            "aiops_context_collections_total",
            "Log context collections by result (collected, empty, skipped, failed).",
            ["status"],
            registry=registry,
        )
        self.analyses = Counter(
            "aiops_analyses_total",
            "Root-cause analyses by provider and result (completed, failed).",
            ["provider", "status"],
            registry=registry,
        )
        self.analysis_seconds = Histogram(
            "aiops_analysis_seconds",
            "Time the analyser took per incident, by provider.",
            ["provider"],
            buckets=(0.05, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0),
            registry=registry,
        )
        self.commands_rejected = Counter(
            "aiops_analysis_commands_rejected_total",
            "Commands the read-only allowlist rejected, suggested ones and ones written "
            "into the analysis' prose, by provider.",
            ["provider"],
            registry=registry,
        )
        self.handoffs = Counter(
            "aiops_notification_handoffs_total",
            "Notifications handed to n8n, by kind and outcome (accepted, unavailable "
            "after the attempts of one delivery, rejected).",
            ["kind", "outcome"],
            registry=registry,
        )
        self.handoff_seconds = Histogram(
            "aiops_notification_handoff_seconds",
            "Time to hand one notification to n8n, retries and back-off included, by "
            "outcome (n8n answers before it calls the channel).",
            ["outcome"],
            buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0),
            registry=registry,
        )
        self.evidence_dropped = Counter(
            "aiops_analysis_evidence_dropped_total",
            "Evidence quotes dropped because they were not in the logs or the alert, by provider.",
            ["provider"],
            registry=registry,
        )
        self.redeliveries = Counter(
            "aiops_notification_redeliveries_total",
            "Overdue notifications by kind, cause (unclaimed or unreported by n8n, failed) "
            "and outcome (requeued, gave_up, obsolete: the alert had resolved).",
            ["kind", "cause", "outcome"],
            registry=registry,
        )
        self.pages_held_back = Counter(
            "aiops_pages_held_back_total",
            "Pages sent without sound because a burst of pages rang just before.",
            registry=registry,
        )
        # Measured by every replica from the same database and Redis: use max(), not sum().
        self.outbox_unpublished = Gauge(
            "aiops_outbox_unpublished",
            "Outbox events not yet published to Redis.",
            registry=registry,
        )
        self.outbox_oldest = Gauge(
            "aiops_outbox_oldest_seconds",
            "Age of the oldest unpublished outbox event.",
            registry=registry,
        )
        self.notifications_open = Gauge(
            "aiops_notifications_open",
            "Notifications without a final outcome, failed ones due for a retry included.",
            registry=registry,
        )
        self.notifications_oldest = Gauge(
            "aiops_notifications_oldest_seconds",
            "Age of the oldest notification without a final outcome.",
            registry=registry,
        )
        self.analysis_oldest = Gauge(
            "aiops_analysis_oldest_pending_seconds",
            "How long the longest-waiting firing incident has been without its analysis.",
            registry=registry,
        )
        self.stream_messages = Gauge(
            "aiops_stream_messages",
            "Messages waiting per stream: unread, or pending (read, not acknowledged).",
            ["stream", "state"],
            registry=registry,
        )
        self.dead_letters = Gauge(
            "aiops_dead_letters",
            "Messages in the dead-letter stream.",
            registry=registry,
        )

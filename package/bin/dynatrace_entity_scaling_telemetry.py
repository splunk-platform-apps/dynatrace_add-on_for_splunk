"""Bounded aggregate telemetry. Only the collector/writer thread updates it."""

from __future__ import annotations

from importlib import import_module
import sys
import time
from collections import Counter
from types import ModuleType
from typing import Union
from collections.abc import Iterable, Mapping

from dynatrace_entity_telemetry import LARGE_EVENT_BYTES, format_message, input_identity
from dynatrace_entity_watchdog import RunWatchdog

resource: ModuleType | None
try:
    resource = import_module("resource")
except ImportError:  # Windows: retain collection; report RSS as unavailable.
    resource = None

BUCKETS = (10, 50, 100, 250, 1000, 5000, 30000, 120000, float("inf"))
Scalar = Union[int, float, str]
HEALTH_FIELDS = frozenset(
    (
        "type_expected",
        "type_started",
        "type_completed",
        "list_pages",
        "listed_entities",
        "records_returned",
        "events_written",
        "requests",
        "list_requests",
        "descriptor_requests",
        "detail_requests",
        "bulk_requests",
        "http_failures",
        "status_429",
        "retries",
        "terminal_failures",
        "unwritten_occurrences",
        "fallback_occurrences",
        "fallback_requests",
        "batch_splits",
        "max_event_bytes",
        "large_events",
        "status",
        "elapsed_ms",
        "selected_types",
        "schedule_seconds",
        "diagnostics_enabled",
    )
)
DIAGNOSTIC_FIELDS = frozenset(
    (
        "http_total_ms",
        "http_max_ms",
        "list_http_ms",
        "descriptor_http_ms",
        "detail_http_ms",
        "bulk_http_ms",
        "headers_ms",
        "body_ms",
        "admission_ms",
        "response_bytes",
        "max_response_bytes",
        "decode_ms",
        "serialized_bytes",
        "serialize_ms",
        "event_create_ms",
        "write_ms",
        "max_write_ms",
        "http_p95_bucket_upper_ms",
        "cpu_ms",
        "peak_rss_bytes",
        "active_requests_high_water",
        "pending_jobs_high_water",
        "queued_body_bytes_high_water",
    )
)


def summary_fields(
    values: Mapping[str, Scalar], diagnostics: bool = False
) -> tuple[tuple[str, Scalar], ...]:
    allowed = DIAGNOSTIC_FIELDS if diagnostics else HEALTH_FIELDS
    return tuple(sorted((key, value) for key, value in values.items() if key in allowed))


def latency_p95(histogram) -> Scalar:
    threshold = max(1, (sum(histogram) * 95 + 99) // 100)
    cumulative = 0
    for upper, count in zip(BUCKETS, histogram):
        cumulative += count
        if cumulative >= threshold:
            return upper if upper != float("inf") else "over_120000"
    return 0


def peak_rss_bytes():
    if resource is None:
        return 0
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(value if sys.platform == "darwin" else value * 1024)


class ScalingTelemetry:
    def __init__(
        self,
        helper,
        correlation_id,
        types: Iterable[str],
        policy,
        schedule_seconds=0,
        clock=None,
        watchdog_poll_seconds=5,
    ):
        self.helper, self.correlation_id, self.policy = helper, correlation_id, policy
        self.diagnostics = policy.diagnostics
        self.schedule_seconds = schedule_seconds
        self.clock = clock or time.monotonic
        self.watchdog = RunWatchdog(self.log, schedule_seconds, self.clock, watchdog_poll_seconds)
        self.started = self.watchdog.started
        self.input_id = input_identity(helper)
        self.run_started_epoch = round(time.time(), 3)
        self.cpu_started = time.process_time() if self.diagnostics else 0.0
        types = tuple(types)
        self.rows = {t: Counter(type_expected=types.count(t)) for t in types}
        self.histograms = {t: [0] * len(BUCKETS) for t in types} if self.diagnostics else {}
        self.failures: set[tuple[str, str]] = set()
        self.warnings: set[tuple[str, str]] = set()
        self.pending_high_water = 0
        self.result_bytes_high_water = 0
        self.finished = False
        self.report: dict[str, Scalar] | None = None

    def log(self, level, event, fields):
        if self.helper is not None:
            getattr(self.helper, "log_" + level)(
                format_message(
                    event,
                    (
                        ("telemetry_version", 2),
                        ("correlation_id", self.correlation_id),
                        ("input_id", self.input_id),
                        ("run_started_epoch", self.run_started_epoch),
                        ("observed_epoch", round(time.time(), 3)),
                        ("mode", self.policy.mode),
                        *fields,
                    ),
                )
            )

    def start(self):
        self.log(
            "info",
            "dynatrace_entity_details_run_start",
            (
                ("schedule_seconds", self.schedule_seconds),
                ("selected_types", len(self.rows)),
                ("workers", self.policy.workers),
                ("request_rate_cap", self.policy.requests_per_second),
                ("max_response_bytes_limit", self.policy.max_response_bytes),
                ("max_batch_bytes_limit", self.policy.max_batch_bytes),
                ("diagnostics_enabled", int(self.diagnostics)),
            ),
        )
        if self.helper is not None:
            self.watchdog.start()

    def enter_stage(self, stage, entity_type=None):
        self.watchdog.stage(stage, entity_type)

    def observe(self, result):
        for observation in result.observations:
            row = self.rows[observation.entity_type]
            row["requests"] += 1
            row[observation.kind + "_requests"] += 1
            row["http_failures"] += observation.code != "ok"
            row["status_429"] += observation.status == 429
            if self.diagnostics:
                row["http_total_ms"] += observation.http_ms
                row[observation.kind + "_http_ms"] += observation.http_ms
                row["headers_ms"] += observation.headers_ms
                row["body_ms"] += observation.body_ms
                row["admission_ms"] += observation.admission_ms
                row["response_bytes"] += observation.response_bytes
                row["max_response_bytes"] = max(
                    row["max_response_bytes"], observation.response_bytes
                )
                row["http_max_ms"] = max(row["http_max_ms"], observation.http_ms)
                for i, upper in enumerate(BUCKETS):
                    if observation.http_ms <= upper:
                        self.histograms[observation.entity_type][i] += 1
                        break
        if result.observations:
            self.rows[result.observations[0].entity_type]["retries"] += len(result.observations) - 1
        self.watchdog.advanced(requests=len(result.observations))

    def warning(self, entity_type, reason):
        key = (entity_type, reason)
        if key not in self.warnings:
            self.warnings.add(key)
            self.log(
                "warning",
                "dynatrace_entity_details_type_warning",
                (("entity_type", entity_type), ("reason", reason)),
            )

    def failure(self, entity_type, code, status=0):
        self.rows[entity_type]["terminal_failures"] += 1
        if (entity_type, code) not in self.failures:
            self.failures.add((entity_type, code))
            self.log(
                "error",
                "dynatrace_entity_details_failure",
                (
                    ("entity_type", entity_type),
                    ("code", code),
                    ("http_status", status),
                ),
            )

    def written(self, entity_type, size, serialize_ms=0.0, create_ms=0.0, write_ms=0.0):
        row = self.rows[entity_type]
        row["events_written"] += 1
        row["max_event_bytes"] = max(row["max_event_bytes"], size)
        row["large_events"] += size > LARGE_EVENT_BYTES
        if self.diagnostics:
            row["serialized_bytes"] += size
            row["serialize_ms"] += serialize_ms
            row["event_create_ms"] += create_ms
            row["write_ms"] += write_ms
            row["max_write_ms"] = max(row["max_write_ms"], write_ms)
        self.watchdog.advanced(events=1)

    def progress(self, active=0):
        # A coordinator tick is not evidence of completed work.
        self.watchdog.activity(active)
        self.watchdog.check()

    def finish(self, active_high_water=0, aborted=False):
        if self.finished:
            return self.report
        completed = self.watchdog.finish()
        self.finished = True
        statuses = []
        max_fields = ("max_response_bytes", "http_max_ms", "max_event_bytes", "max_write_ms")
        total: Counter[str] = Counter()
        for entity_type, row in self.rows.items():
            incomplete = row["type_completed"] != row["type_expected"]
            complete = (
                not incomplete
                and not row["terminal_failures"]
                and (row["listed_entities"] == row["records_returned"] == row["events_written"])
            )
            status = "aborted" if aborted else "complete" if complete else "partial"
            statuses.append(status)
            fields = {k: round(v, 3) if isinstance(v, float) else v for k, v in row.items()}
            fields["unwritten_occurrences"] = max(0, row["listed_entities"] - row["events_written"])
            self.log(
                "info",
                "dynatrace_entity_details_type_summary",
                (("entity_type", entity_type), ("status", status), *summary_fields(fields)),
            )
            if row["large_events"]:
                self.warning(entity_type, "large_event")
            if self.diagnostics:
                self.log(
                    "info",
                    "dynatrace_entity_details_type_diagnostics",
                    (
                        ("entity_type", entity_type),
                        ("http_p95_bucket_upper_ms", latency_p95(self.histograms[entity_type])),
                        *summary_fields(fields, diagnostics=True),
                    ),
                )
            for key, value in row.items():
                total[key] = max(total[key], value) if key in max_fields else total[key] + value
        report: dict[str, Scalar] = {
            k: round(v, 3) if isinstance(v, float) else v for k, v in total.items()
        }
        report.update(
            {
                "status": "aborted"
                if aborted
                else "complete"
                if all(s == "complete" for s in statuses)
                else "partial",
                "elapsed_ms": round(completed.elapsed_seconds * 1000, 3),
                "unwritten_occurrences": max(0, total["listed_entities"] - total["events_written"]),
                "selected_types": len(self.rows),
                "schedule_seconds": self.schedule_seconds,
                "diagnostics_enabled": int(self.diagnostics),
            }
        )
        if self.diagnostics:
            report.update(
                {
                    "cpu_ms": round((time.process_time() - self.cpu_started) * 1000, 3),
                    "peak_rss_bytes": peak_rss_bytes(),
                    "active_requests_high_water": active_high_water,
                    "pending_jobs_high_water": self.pending_high_water,
                    "queued_body_bytes_high_water": self.result_bytes_high_water,
                }
            )
            self.log(
                "info",
                "dynatrace_entity_details_run_diagnostics",
                summary_fields(report, diagnostics=True),
            )
        self.log("info", "dynatrace_entity_details_run_summary", summary_fields(report))
        self.report = report
        return report

from __future__ import annotations

import re
import hashlib
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from collections.abc import Iterable, Mapping

from dynatrace_entity_request import (
    REQUEST_LIST,
    REQUEST_DESCRIPTOR,
    REQUEST_DETAIL,
    UNKNOWN_ENTITY_TYPE,
    normalize_entity_type,
)

STAGE_SERIALIZE = "serialize"
STAGE_EVENT_CREATE = "event_create"
STAGE_EVENT_WRITE = "event_write"
STAGE_IDLE = "idle"

LARGE_EVENT_BYTES = 10_000
HEARTBEAT_SECONDS = 5 * 60
STALL_SECONDS = 60
WATCHDOG_POLL_SECONDS = 5

_SAFE_VALUE = re.compile(r"[^A-Za-z0-9_.:-]")
_STAGE = re.compile(r"^(list|descriptor|detail|serialize|event_create|event_write|idle)$")


def normalize_stage(value: Any) -> str:
    if isinstance(value, str) and _STAGE.fullmatch(value):
        return value
    return STAGE_IDLE


def safe_value(value: Any) -> str:
    return _SAFE_VALUE.sub("_", str(value))[:128]


def format_message(event: str, fields: Iterable[tuple[str, Any]]) -> str:
    values = [("event", safe_value(event))]
    values.extend((safe_value(key), safe_value(value)) for key, value in fields)
    return " ".join(f"{key}={value}" for key, value in values)


def parse_schedule_seconds(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def input_identity(helper: Any) -> str:
    """Stable stanza fingerprint, without logging customer-chosen input names."""
    try:
        name = helper.get_input_stanza_names()
    except (AttributeError, KeyError):
        return "unknown"
    if isinstance(name, (tuple, list)) and len(name) == 1:
        name = name[0]
    if not isinstance(name, str) or not name:
        return "unknown"
    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:24]


def response_size(response: Any) -> int:
    content = getattr(response, "content", b"")
    try:
        return len(content)
    except TypeError:
        return 0


def response_status(response: Any) -> int:
    try:
        return int(getattr(response, "status_code", 0))
    except (TypeError, ValueError):
        return 0


def safe_api_error_message(
    correlation_id: Any,
    stage: Any,
    entity_type: Any,
    status_code: int,
    duration_ms: float,
    response_bytes: int,
    exception_class: str,
    diagnostics: bool = True,
) -> str:
    return format_message(
        "dynatrace_api_error",
        (
            ("correlation_id", correlation_id),
            ("stage", normalize_stage(stage)),
            ("entity_type", normalize_entity_type(entity_type)),
            ("http_status", max(0, int(status_code))),
            ("exception_class", exception_class),
        )
        + (
            (
                ("duration_ms", round(max(0.0, duration_ms), 3)),
                ("response_bytes", max(0, int(response_bytes))),
            )
            if diagnostics
            else ()
        ),
    )


@dataclass
class RequestStats:
    requests: int = 0
    successes: int = 0
    failures: int = 0
    status_429: int = 0
    response_bytes: int = 0
    max_response_bytes: int = 0
    total_ms: float = 0.0
    max_ms: float = 0.0


@dataclass
class EntityStats:
    requests: dict[str, RequestStats] = field(
        default_factory=lambda: {
            REQUEST_LIST: RequestStats(),
            REQUEST_DESCRIPTOR: RequestStats(),
            REQUEST_DETAIL: RequestStats(),
        }
    )
    list_pages: int = 0
    list_items: int = 0
    total_count: int | None = None
    descriptor_properties: int = 0
    detail_attempts: int = 0
    events_written: int = 0
    serialized_bytes: int = 0
    max_serialized_bytes: int = 0
    large_events: int = 0
    serialize_ms: float = 0.0
    event_create_ms: float = 0.0
    write_ms: float = 0.0
    max_write_ms: float = 0.0
    processing_failures: int = 0


@dataclass(frozen=True)
class WatchdogSnapshot:
    elapsed_seconds: float
    schedule_seconds: int
    current_stage: str
    entity_type: str
    stalled_seconds: float
    requests: int
    events_written: int
    active_requests: int = 0


@dataclass(frozen=True)
class WatchdogState:
    heartbeat_at: float = 0.0
    stall_at: float = 0.0
    warned_80_percent: bool = False
    logged_overrun: bool = False


def watchdog_actions(
    snapshot: WatchdogSnapshot, state: WatchdogState
) -> tuple[tuple[tuple[str, str], ...], WatchdogState]:
    actions = []
    heartbeat_at = state.heartbeat_at
    stall_at = state.stall_at
    warned_80_percent = state.warned_80_percent
    logged_overrun = state.logged_overrun

    if (
        snapshot.elapsed_seconds >= HEARTBEAT_SECONDS
        and snapshot.elapsed_seconds - heartbeat_at >= HEARTBEAT_SECONDS
    ):
        actions.append(("info", "dynatrace_entity_details_heartbeat"))
        heartbeat_at = snapshot.elapsed_seconds

    if snapshot.schedule_seconds > 0:
        utilization = snapshot.elapsed_seconds / snapshot.schedule_seconds
        if utilization >= 0.8 and not warned_80_percent:
            actions.append(("warning", "dynatrace_entity_details_schedule_warning"))
            warned_80_percent = True
        if utilization >= 1.0 and not logged_overrun:
            actions.append(("warning", "dynatrace_entity_details_schedule_overrun"))
            logged_overrun = True

    if (
        snapshot.current_stage != STAGE_IDLE
        and snapshot.stalled_seconds >= STALL_SECONDS
        and (stall_at == 0.0 or snapshot.elapsed_seconds - stall_at >= HEARTBEAT_SECONDS)
    ):
        actions.append(("warning", "dynatrace_entity_details_stage_stall"))
        stall_at = snapshot.elapsed_seconds

    return tuple(actions), WatchdogState(
        heartbeat_at=heartbeat_at,
        stall_at=stall_at,
        warned_80_percent=warned_80_percent,
        logged_overrun=logged_overrun,
    )


class EntityDetailsTelemetry:
    def __init__(
        self,
        helper: Any,
        correlation_id: Any,
        selected_entity_types: Iterable[str],
        schedule_seconds: int,
        lookback_minutes: int,
        clock: Callable[[], float] = time.monotonic,
        diagnostics: bool = False,
    ) -> None:
        self._helper = helper
        self._correlation_id = safe_value(correlation_id)
        self._input_id = input_identity(helper)
        self._run_started_epoch = round(time.time(), 3)
        self._schedule_seconds = parse_schedule_seconds(schedule_seconds)
        self._lookback_minutes = max(0, int(lookback_minutes))
        self._clock = clock
        self.diagnostics = diagnostics
        self._started = clock()
        self._last_progress = self._started
        self._current_stage = STAGE_IDLE
        self._current_entity_type = UNKNOWN_ENTITY_TYPE
        self._stats = {
            normalize_entity_type(entity_type): EntityStats()
            for entity_type in selected_entity_types
        }
        self._logged_errors: set[tuple[str, str]] = set()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self._watchdog_state = WatchdogState()

    @property
    def stats(self) -> Mapping[str, EntityStats]:
        return self._stats

    def _entity(self, entity_type: Any) -> EntityStats:
        normalized = normalize_entity_type(entity_type)
        return self._stats.setdefault(normalized, EntityStats())

    def start(self) -> None:
        self._helper.log_info(
            format_message(
                "dynatrace_entity_details_run_start",
                (
                    ("correlation_id", self._correlation_id),
                    ("input_id", self._input_id),
                    ("run_started_epoch", self._run_started_epoch),
                    ("observed_epoch", round(time.time(), 3)),
                    ("schedule_seconds", self._schedule_seconds),
                    ("lookback_minutes", self._lookback_minutes),
                    ("selected_types", len(self._stats)),
                    ("diagnostics_enabled", int(self.diagnostics)),
                ),
            )
        )
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            name="dynatrace-entity-details-watchdog",
            daemon=True,
        )
        self._watchdog_thread.start()

    def stop_watchdog(self) -> None:
        self._stop_event.set()
        if self._watchdog_thread is not None:
            self._watchdog_thread.join(timeout=1.0)

    def enter_stage(self, stage: Any, entity_type: Any) -> None:
        now = self._clock()
        with self._lock:
            self._current_stage = normalize_stage(stage)
            self._current_entity_type = normalize_entity_type(entity_type)
            self._last_progress = now

    def progress(self) -> None:
        with self._lock:
            self._last_progress = self._clock()

    def send(
        self,
        send_request: Callable[[], Any],
        stage: str,
        entity_type: str | None,
    ) -> Any:
        normalized_stage = normalize_stage(stage)
        normalized_type = normalize_entity_type(entity_type)
        self.enter_stage(normalized_stage, normalized_type)
        started = self._clock() if self.diagnostics else 0.0
        try:
            response = send_request()
        except Exception as error:
            duration_ms = (self._clock() - started) * 1000 if self.diagnostics else 0.0
            self._record_request(
                normalized_stage,
                normalized_type,
                duration_ms,
                0,
                0,
                type(error).__name__,
            )
            raise

        duration_ms = (self._clock() - started) * 1000 if self.diagnostics else 0.0
        status_code = response_status(response)
        self._record_request(
            normalized_stage,
            normalized_type,
            duration_ms,
            status_code,
            response_size(response) if self.diagnostics else 0,
            "HTTPError" if status_code >= 400 else "None",
        )
        return response

    def _record_request(
        self,
        stage: str,
        entity_type: str,
        duration_ms: float,
        status_code: int,
        response_bytes: int,
        exception_class: str,
    ) -> None:
        successful = 200 <= status_code < 400
        with self._lock:
            stats = self._entity(entity_type).requests[stage]
            stats.requests += 1
            stats.successes += int(successful)
            stats.failures += int(not successful)
            stats.status_429 += int(status_code == 429)
            if self.diagnostics:
                stats.response_bytes += response_bytes
                stats.max_response_bytes = max(stats.max_response_bytes, response_bytes)
                stats.total_ms += duration_ms
                stats.max_ms = max(stats.max_ms, duration_ms)
            self._last_progress = self._clock()
        if not successful:
            self._log_first_error(
                stage,
                entity_type,
                status_code,
                duration_ms,
                response_bytes,
                exception_class,
            )

    def _log_first_error(
        self,
        stage: str,
        entity_type: str,
        status_code: int,
        duration_ms: float,
        response_bytes: int,
        exception_class: str,
    ) -> None:
        key = normalize_entity_type(entity_type), normalize_stage(stage)
        with self._lock:
            if key in self._logged_errors:
                return
            self._logged_errors.add(key)
        self._helper.log_error(
            safe_api_error_message(
                self._correlation_id,
                stage,
                entity_type,
                status_code,
                duration_ms,
                response_bytes,
                exception_class,
                diagnostics=self.diagnostics,
            )
        )

    def record_processing_error(
        self, stage: str, entity_type: str | None, error: Exception
    ) -> None:
        normalized_type = normalize_entity_type(entity_type)
        with self._lock:
            self._entity(normalized_type).processing_failures += 1
        self._log_first_error(
            stage,
            normalized_type,
            0,
            0.0,
            0,
            type(error).__name__,
        )

    def observe_response(self, stage: str, entity_type: str | None, response_json: Any) -> None:
        normalized_type = normalize_entity_type(entity_type)
        if not isinstance(response_json, dict):
            return
        with self._lock:
            entity = self._entity(normalized_type)
            if stage == REQUEST_LIST:
                entities = response_json.get("entities", [])
                entity.list_pages += 1
                entity.list_items += len(entities) if isinstance(entities, list) else 0
                total_count = response_json.get("totalCount")
                if isinstance(total_count, int) and total_count >= 0:
                    entity.total_count = total_count
            elif stage == REQUEST_DESCRIPTOR and self.diagnostics:
                properties = response_json.get("properties", [])
                if isinstance(properties, list):
                    entity.descriptor_properties = max(
                        entity.descriptor_properties, len(properties)
                    )

    def record_detail_attempt(self, entity_type: str | None) -> None:
        normalized_type = normalize_entity_type(entity_type)
        with self._lock:
            self._entity(normalized_type).detail_attempts += 1
            self._last_progress = self._clock()

    def record_event(
        self,
        entity_type: str | None,
        serialized_bytes: int,
        serialize_ms: float,
        event_create_ms: float,
        write_ms: float,
    ) -> None:
        normalized_type = normalize_entity_type(entity_type)
        with self._lock:
            entity = self._entity(normalized_type)
            entity.events_written += 1
            entity.max_serialized_bytes = max(entity.max_serialized_bytes, serialized_bytes)
            entity.large_events += int(serialized_bytes > LARGE_EVENT_BYTES)
            if self.diagnostics:
                entity.serialized_bytes += serialized_bytes
                entity.serialize_ms += serialize_ms
                entity.event_create_ms += event_create_ms
                entity.write_ms += write_ms
                entity.max_write_ms = max(entity.max_write_ms, write_ms)
            self._last_progress = self._clock()

    def finish(self) -> None:
        self.stop_watchdog()
        snapshot = self._snapshot()
        actions, self._watchdog_state = watchdog_actions(snapshot, self._watchdog_state)
        self._emit_watchdog_actions(snapshot, actions)
        with self._lock:
            stats_items = tuple(sorted(self._stats.items()))
            elapsed_ms = (self._clock() - self._started) * 1000

        for entity_type, entity in stats_items:
            status, warning_reasons = _entity_status(entity)
            fields = _type_summary_fields(self._correlation_id, entity_type, entity, status)
            self._helper.log_info(format_message("dynatrace_entity_details_type_summary", fields))
            if self.diagnostics:
                self._helper.log_info(
                    format_message(
                        "dynatrace_entity_details_type_diagnostics",
                        (
                            ("correlation_id", self._correlation_id),
                            ("input_id", self._input_id),
                            ("entity_type", entity_type),
                            *_type_diagnostic_fields(entity),
                        ),
                    )
                )
            if warning_reasons:
                self._helper.log_warning(
                    format_message(
                        "dynatrace_entity_details_type_warning",
                        (
                            ("correlation_id", self._correlation_id),
                            ("entity_type", entity_type),
                            ("reasons", ":".join(warning_reasons)),
                            ("large_events", entity.large_events),
                            ("max_event_bytes", entity.max_serialized_bytes),
                        ),
                    )
                )

        self._helper.log_info(
            format_message(
                "dynatrace_entity_details_run_summary",
                (
                    *_run_summary_fields(
                        self._correlation_id, elapsed_ms, self._schedule_seconds, stats_items
                    ),
                    ("input_id", self._input_id),
                    ("diagnostics_enabled", int(self.diagnostics)),
                    ("run_started_epoch", self._run_started_epoch),
                    ("observed_epoch", round(time.time(), 3)),
                ),
            )
        )

        if self.diagnostics:
            self._helper.log_info(
                format_message(
                    "dynatrace_entity_details_run_diagnostics",
                    (
                        ("correlation_id", self._correlation_id),
                        ("input_id", self._input_id),
                        *_run_diagnostic_fields(stats_items),
                    ),
                )
            )

    def _snapshot(self) -> WatchdogSnapshot:
        now = self._clock()
        with self._lock:
            requests = sum(
                stage.requests
                for entity in self._stats.values()
                for stage in entity.requests.values()
            )
            events_written = sum(entity.events_written for entity in self._stats.values())
            return WatchdogSnapshot(
                elapsed_seconds=max(0.0, now - self._started),
                schedule_seconds=self._schedule_seconds,
                current_stage=self._current_stage,
                entity_type=self._current_entity_type,
                stalled_seconds=max(0.0, now - self._last_progress),
                requests=requests,
                events_written=events_written,
            )

    def _watchdog_loop(self) -> None:
        while not self._stop_event.wait(WATCHDOG_POLL_SECONDS):
            snapshot = self._snapshot()
            actions, self._watchdog_state = watchdog_actions(snapshot, self._watchdog_state)
            self._emit_watchdog_actions(snapshot, actions)

    def _emit_watchdog_actions(
        self,
        snapshot: WatchdogSnapshot,
        actions: tuple[tuple[str, str], ...],
    ) -> None:
        fields = (
            ("correlation_id", self._correlation_id),
            ("input_id", self._input_id),
            ("run_started_epoch", self._run_started_epoch),
            ("observed_epoch", round(time.time(), 3)),
            ("elapsed_seconds", round(snapshot.elapsed_seconds, 3)),
            ("schedule_seconds", snapshot.schedule_seconds),
            ("current_stage", snapshot.current_stage),
            ("entity_type", snapshot.entity_type),
            ("stalled_seconds", round(snapshot.stalled_seconds, 3)),
            ("requests", snapshot.requests),
            ("events_written", snapshot.events_written),
        )
        for level, event in actions:
            getattr(self._helper, f"log_{level}")(format_message(event, fields))


def _entity_status(entity: EntityStats) -> tuple[str, tuple[str, ...]]:
    list_requests = entity.requests[REQUEST_LIST]
    descriptor_requests = entity.requests[REQUEST_DESCRIPTOR]
    detail_requests = entity.requests[REQUEST_DETAIL]
    failures = tuple(
        reason
        for failed, reason in (
            (
                entity.total_count is not None and entity.list_items != entity.total_count,
                "pagination_incomplete",
            ),
            (entity.detail_attempts != entity.list_items, "detail_attempt_mismatch"),
            (detail_requests.successes != entity.events_written, "event_count_mismatch"),
            (entity.list_items and descriptor_requests.requests == 0, "descriptor_missing"),
            (
                list_requests.failures
                or descriptor_requests.failures
                or detail_requests.failures
                or entity.processing_failures,
                "request_failure",
            ),
        )
        if failed
    )
    # Size is advisory: a fully written large record is not a collection failure.
    warnings = failures + (("large_event",) if entity.large_events else ())
    if failures:
        return "partial", warnings
    if entity.list_items == 0 and entity.events_written == 0:
        return "empty", warnings
    return "complete", warnings


def _type_summary_fields(
    correlation_id: str, entity_type: str, entity: EntityStats, status: str
) -> tuple[tuple[str, Any], ...]:
    list_stats = entity.requests[REQUEST_LIST]
    descriptor_stats = entity.requests[REQUEST_DESCRIPTOR]
    detail_stats = entity.requests[REQUEST_DETAIL]
    request_stats = (list_stats, descriptor_stats, detail_stats)
    return (
        ("correlation_id", correlation_id),
        ("entity_type", entity_type),
        ("status", status),
        ("total_count", entity.total_count if entity.total_count is not None else -1),
        ("list_pages", entity.list_pages),
        ("list_items", entity.list_items),
        ("list_requests", list_stats.requests),
        ("list_failures", list_stats.failures),
        ("descriptor_requests", descriptor_stats.requests),
        ("descriptor_failures", descriptor_stats.failures),
        ("detail_attempts", entity.detail_attempts),
        ("detail_requests", detail_stats.requests),
        ("detail_successes", detail_stats.successes),
        ("detail_failures", detail_stats.failures),
        ("processing_failures", entity.processing_failures),
        ("requests", sum(item.requests for item in request_stats)),
        ("status_429", sum(item.status_429 for item in request_stats)),
        ("events_written", entity.events_written),
        ("max_event_bytes", entity.max_serialized_bytes),
        ("large_events", entity.large_events),
    )


def _run_summary_fields(
    correlation_id: str,
    elapsed_ms: float,
    schedule_seconds: int,
    stats_items: tuple[tuple[str, EntityStats], ...],
) -> tuple[tuple[str, Any], ...]:
    entities = tuple(entity for _entity_type, entity in stats_items)
    stages = tuple(stage for entity in entities for stage in entity.requests.values())
    statuses = tuple(_entity_status(entity)[0] for entity in entities)
    status = "complete" if all(value in ("complete", "empty") for value in statuses) else "partial"
    elapsed_seconds = elapsed_ms / 1000
    utilization = elapsed_seconds / schedule_seconds if schedule_seconds else 0.0
    return (
        ("correlation_id", correlation_id),
        ("status", status),
        ("elapsed_ms", round(elapsed_ms, 3)),
        ("schedule_seconds", schedule_seconds),
        ("schedule_utilization", round(utilization, 4)),
        ("selected_types", len(entities)),
        ("completed_types", sum(value in ("complete", "empty") for value in statuses)),
        ("listed_entities", sum(entity.list_items for entity in entities)),
        ("detail_attempts", sum(entity.detail_attempts for entity in entities)),
        ("detail_successes", sum(entity.requests[REQUEST_DETAIL].successes for entity in entities)),
        ("detail_failures", sum(entity.requests[REQUEST_DETAIL].failures for entity in entities)),
        ("processing_failures", sum(entity.processing_failures for entity in entities)),
        ("requests", sum(stage.requests for stage in stages)),
        ("status_429", sum(stage.status_429 for stage in stages)),
        ("events_written", sum(entity.events_written for entity in entities)),
        ("max_event_bytes", max((entity.max_serialized_bytes for entity in entities), default=0)),
        ("large_events", sum(entity.large_events for entity in entities)),
    )


def _type_diagnostic_fields(entity: EntityStats) -> tuple[tuple[str, Any], ...]:
    fields = tuple(
        item
        for kind, stats in entity.requests.items()
        for item in (
            (kind + "_http_ms", round(stats.total_ms, 3)),
            (kind + "_max_ms", round(stats.max_ms, 3)),
            (kind + "_response_bytes", stats.response_bytes),
        )
    )
    return (
        *fields,
        ("descriptor_properties", entity.descriptor_properties),
        *_run_diagnostic_fields((("", entity),)),
    )


def _run_diagnostic_fields(
    stats_items: tuple[tuple[str, EntityStats], ...],
) -> tuple[tuple[str, Any], ...]:
    entities = tuple(entity for _, entity in stats_items)
    stages = tuple(stage for entity in entities for stage in entity.requests.values())
    return (
        ("http_total_ms", round(sum(stage.total_ms for stage in stages), 3)),
        ("http_max_ms", round(max((stage.max_ms for stage in stages), default=0.0), 3)),
        ("response_bytes", sum(stage.response_bytes for stage in stages)),
        ("max_response_bytes", max((stage.max_response_bytes for stage in stages), default=0)),
        ("serialized_bytes", sum(entity.serialized_bytes for entity in entities)),
        ("serialize_ms", round(sum(entity.serialize_ms for entity in entities), 3)),
        ("event_create_ms", round(sum(entity.event_create_ms for entity in entities), 3)),
        ("write_ms", round(sum(entity.write_ms for entity in entities), 3)),
        ("max_write_ms", round(max((entity.max_write_ms for entity in entities), default=0.0), 3)),
    )

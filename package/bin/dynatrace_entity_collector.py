"""Coordinator for bounded Entity Details collection; workers return only bytes."""

from __future__ import annotations

import json
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import replace

from dynatrace_entity_plan import (
    CollectionError,
    Policy,
    RequestSpec,
    batch_spec,
    descriptor_fields,
    descriptor_spec,
    discovery_spec,
    legacy_projection,
    page_records,
    reconcile_records,
    single_spec,
    take_batch,
    validate_type,
)
from dynatrace_entity_scaling_telemetry import ScalingTelemetry


class EntityCollector:
    def __init__(
        self,
        transport,
        policy: Policy,
        entity_types,
        discovery_from,
        helper=None,
        correlation_id="entity-scaling",
        schedule_seconds=0,
    ):
        if policy.mode == "legacy_serial":
            raise CollectionError("legacy_requires_original_path")
        self.types = tuple(validate_type(t) for t in entity_types)
        if not self.types or len(self.types) > 1024:
            raise CollectionError("invalid_selected_types")
        self.transport, self.policy = transport, policy
        self.discovery_from = str(discovery_from)
        self.cancelled = transport.cancelled
        self.telemetry = ScalingTelemetry(
            helper, correlation_id, self.types, policy, schedule_seconds
        )
        self.executor: ThreadPoolExecutor | None = None
        self.pending: dict[Future, RequestSpec] = {}
        self.descriptors: dict[str, tuple[tuple[str, ...], str]] = {}
        self.bulk_disabled: set[str] = set()
        self.ordinal = 0
        self.closed = False

    def __enter__(self):
        self.executor = ThreadPoolExecutor(
            max_workers=self.policy.workers, thread_name_prefix="dynatrace-detail"
        )
        self.telemetry.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close(aborted=exc_type is not None)
        return False

    def close(self, aborted=False):
        if self.closed:
            return
        self.closed = True
        self.telemetry.enter_stage("drain")
        if aborted or self.pending:
            self.cancelled.set()
        for future in self.pending:
            future.cancel()
        if self.executor:
            self.executor.shutdown(wait=True)
        # Account for admitted requests that completed during cancellation/drain.
        for future in self.pending:
            if not future.cancelled():
                try:
                    self.telemetry.observe(future.result())
                except Exception:
                    pass
        self.pending.clear()
        self.transport.close()
        self.telemetry.finish(self.transport.admission.high_water, aborted=aborted)

    def _fetch(self, spec):
        self.telemetry.enter_stage(spec.kind, spec.entity_type)
        result = self.transport.fetch(spec)
        self.telemetry.observe(result)
        return result

    def _decode(self, result, entity_type):
        self.telemetry.enter_stage("decode", entity_type)
        if result.error:
            raise CollectionError(result.error, result.status)
        started = time.monotonic() if self.policy.diagnostics else 0.0
        try:
            value = json.loads(result.body)
        except (ValueError, UnicodeError, RecursionError):
            raise CollectionError("invalid_json") from None
        finally:
            if self.policy.diagnostics:
                self.telemetry.rows[entity_type]["decode_ms"] += (time.monotonic() - started) * 1000
        if not isinstance(value, dict):
            raise CollectionError("invalid_json_shape")
        return value

    def _metadata(self, entity_type):
        if entity_type not in self.descriptors:
            data = self._decode(self._fetch(descriptor_spec(entity_type)), entity_type)
            legacy = legacy_projection(data)
            fields = ()
            if self._bulk_enabled(entity_type):
                try:
                    fields = descriptor_fields(data, entity_type)
                except CollectionError:
                    # A custom descriptor may not be expressible in the bounded
                    # projection grammar; keep its historical single response.
                    self.bulk_disabled.add(entity_type)
                    self.telemetry.warning(entity_type, "projection_single_fallback")
            self.descriptors[entity_type] = (fields, legacy)
        return self.descriptors[entity_type]

    def _bulk_enabled(self, entity_type):
        return (
            self.policy.mode == "bulk_ids"
            and entity_type in self.policy.bulk_types
            and entity_type not in self.bulk_disabled
        )

    def _next_ordinal(self):
        value = self.ordinal
        self.ordinal += 1
        return value

    def _jobs(self, entity_type):
        initial = discovery_spec(entity_type, self.discovery_from, self.policy)
        spec = initial
        seen: deque[str] = deque(maxlen=64)
        carry = ()
        fields, legacy = None, None
        row = self.telemetry.rows[entity_type]
        first_total = None
        for page in range(self.policy.max_pages):
            data = self._decode(self._fetch(spec), entity_type)
            records, cursor = page_records(data, entity_type)
            if len(records) > self.policy.page_size:
                raise CollectionError("server_page_size_exceeded")
            row["list_pages"] += 1
            row["listed_entities"] += len(records)
            total = data.get("totalCount")
            if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
                if first_total is None:
                    first_total = total
                elif first_total != total:
                    self.telemetry.warning(entity_type, "inventory_total_changed")
            if records and fields is None:
                fields, legacy = self._metadata(entity_type)
            carry += tuple(record["entityId"] for record in records)
            while carry and (
                len(carry) >= self.policy.batch_size
                or cursor is None
                or not self._bulk_enabled(entity_type)
            ):
                if not self._bulk_enabled(entity_type):
                    if self.policy.mode == "bulk_ids":
                        row["fallback_occurrences"] += 1
                        if entity_type in self.policy.bulk_types:
                            self.telemetry.warning(entity_type, "single_detail_fallback")
                    entity_id, carry = carry[0], carry[1:]
                    yield single_spec(self._next_ordinal(), entity_type, entity_id, legacy)
                else:
                    try:
                        ids, carry = take_batch(
                            carry, fields, entity_type, self.transport.config.tenant, self.policy
                        )
                    except CollectionError as error:
                        if error.code != "batch_url_limit":
                            raise
                        self.bulk_disabled.add(entity_type)
                        self.telemetry.warning(entity_type, "bulk_url_limit_single_fallback")
                        continue
                    yield batch_spec(self._next_ordinal(), entity_type, ids, fields, self.policy)
            if cursor is None:
                return
            if cursor in seen:
                raise CollectionError("cursor_cycle")
            seen.append(cursor)
            spec = replace(initial, query=(("nextPageKey", cursor),))
        raise CollectionError("page_budget_exhausted")

    def _batch_records(self, spec, result):
        records = ()
        size = 0
        seen: deque[str] = deque(maxlen=64)
        for page in range(self.policy.max_pages):
            data = self._decode(result, spec.entity_type)
            size += len(result.body)
            if size > self.policy.max_batch_bytes:
                raise CollectionError("response_too_large")
            items, cursor = page_records(data, spec.entity_type)
            records += items
            # Reject unexpected/duplicate IDs early; retain at most one bounded batch.
            reconcile_records(spec.expected_ids, records, spec.entity_type)
            if len(records) > len(spec.expected_ids):
                raise CollectionError("unexpected_entity")
            if cursor is None:
                return records
            if cursor in seen:
                raise CollectionError("cursor_cycle")
            seen.append(cursor)
            next_spec = replace(spec, query=(("nextPageKey", cursor),), rolling_detail_window=False)
            result = self._fetch(next_spec)
        raise CollectionError("page_budget_exhausted")

    def _single_fallback(self, spec, ids):
        legacy = self.descriptors[spec.entity_type][1]
        records = ()
        for entity_id in tuple(dict.fromkeys(ids)):
            fallback = single_spec(spec.ordinal, spec.entity_type, entity_id, legacy)
            self.telemetry.rows[spec.entity_type]["fallback_requests"] += 1
            result = self._fetch(fallback)
            records += self._resolve(fallback, result)
        return records

    def _resolve(self, spec, result):
        try:
            if spec.kind == "detail":
                record = self._decode(result, spec.entity_type)
                return reconcile_records(spec.expected_ids, (record,), spec.entity_type).records
            records = self._batch_records(spec, result)
            reconciled = reconcile_records(spec.expected_ids, records, spec.entity_type)
            if reconciled.missing:
                self.telemetry.warning(spec.entity_type, "missing_bulk_ids")
                self.telemetry.rows[spec.entity_type]["fallback_occurrences"] += len(
                    reconciled.missing
                )
                records += self._single_fallback(spec, reconciled.missing)
            return reconcile_records(spec.expected_ids, records, spec.entity_type).records
        except CollectionError as error:
            if spec.kind == "bulk" and error.code in (
                "response_too_large",
                "url_too_large",
                "unsupported_fields",
            ):
                self.telemetry.warning(spec.entity_type, error.code)
                if error.code != "unsupported_fields" and len(spec.expected_ids) > 1:
                    fields = self.descriptors[spec.entity_type][0]
                    middle = len(spec.expected_ids) // 2
                    self.telemetry.rows[spec.entity_type]["batch_splits"] += 1
                    records = ()
                    # Bounded serial split, never a new unbounded executor fan-out.
                    for ids in (spec.expected_ids[:middle], spec.expected_ids[middle:]):
                        child = batch_spec(spec.ordinal, spec.entity_type, ids, fields, self.policy)
                        records += self._resolve(child, self._fetch(child))
                    return records
                if error.code == "unsupported_fields":
                    self.bulk_disabled.add(spec.entity_type)
                self.telemetry.rows[spec.entity_type]["fallback_occurrences"] += len(
                    spec.expected_ids
                )
                records = self._single_fallback(spec, spec.expected_ids)
                return reconcile_records(spec.expected_ids, records, spec.entity_type).records
            self.telemetry.failure(spec.entity_type, error.code, error.status)
            if error.code in ("authorization", "cancelled", "request_budget_exhausted"):
                raise
            return ()

    def records(self):
        if self.executor is None:
            raise CollectionError("collector_requires_context")
        for entity_type in self.types:
            if self.cancelled.is_set():
                raise CollectionError("cancelled")
            row = self.telemetry.rows[entity_type]
            row["type_started"] += 1
            jobs = self._jobs(entity_type)
            exhausted = False
            discovery_complete = False
            while not exhausted or self.pending:
                while not exhausted and len(self.pending) < self.policy.workers:
                    try:
                        spec = next(jobs)
                    except StopIteration:
                        exhausted = discovery_complete = True
                        break
                    except CollectionError as error:
                        self.telemetry.failure(entity_type, error.code, error.status)
                        exhausted = True
                        if error.code in ("authorization", "cancelled", "request_budget_exhausted"):
                            raise
                        break
                    future = self.executor.submit(self.transport.fetch, spec)
                    self.pending[future] = spec
                    if self.policy.diagnostics:
                        self.telemetry.pending_high_water = max(
                            self.telemetry.pending_high_water, len(self.pending)
                        )
                if not self.pending:
                    break
                self.telemetry.enter_stage("detail_wait", entity_type)
                done, _ = wait(self.pending, timeout=0.5, return_when=FIRST_COMPLETED)
                self.telemetry.progress(self.transport.admission.active)
                if not done:
                    continue
                if self.policy.diagnostics:
                    queued_bytes = sum(
                        len(f.result().body)
                        for f in self.pending
                        if f.done() and not f.cancelled() and f.exception() is None
                    )
                    self.telemetry.result_bytes_high_water = max(
                        self.telemetry.result_bytes_high_water, queued_bytes
                    )
                for future in sorted(done, key=lambda f: self.pending[f].ordinal):
                    spec = self.pending.pop(future)
                    try:
                        result = future.result()
                    except Exception:
                        self.telemetry.failure(entity_type, "worker_failure")
                        raise CollectionError("worker_failure") from None
                    self.telemetry.observe(result)
                    for record in self._resolve(spec, result):
                        row["records_returned"] += 1
                        self.telemetry.enter_stage("event_write", entity_type)
                        yield record
            if discovery_complete:
                row["type_completed"] += 1

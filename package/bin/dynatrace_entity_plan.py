"""Pure policy, request planning and response reconciliation for Entity Details."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any
from collections.abc import Mapping
from urllib.parse import quote, urlencode

MODES = ("legacy_serial", "parallel_single", "bulk_ids")
TYPE_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$")
FIELD_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,256}$")
PREFIX = "dynatrace_entity_"
CONFIG_DEFAULTS = (
    ("mode", "legacy_serial"),
    ("workers", "2"),
    ("batch_size", "50"),
    ("page_size", "50"),
    ("requests_per_second", "20"),
    ("bulk_types", ""),
    ("diagnostics", "false"),
)
BASE_FIELDS = ("type", "firstSeenTms", "lastSeenTms", "icon", "tags", "managementZones")


class CollectionError(Exception):
    """Only bounded, fixed error codes leave the collection boundary."""

    def __init__(self, code: str, status: int = 0):
        self.code = code
        self.status = status
        super().__init__(code)


@dataclass(frozen=True)
class Policy:
    mode: str = "legacy_serial"
    workers: int = 2
    batch_size: int = 50
    page_size: int = 50
    requests_per_second: float = 20.0
    bulk_types: tuple[str, ...] = ()
    diagnostics: bool = False
    max_response_bytes: int = 4 * 1024 * 1024
    max_batch_bytes: int = 16 * 1024 * 1024
    max_url_bytes: int = 16000
    max_pages: int = 100000
    max_requests: int = 300000
    connect_timeout: float = 10.0
    read_timeout: float = 30.0
    request_budget: float = 120.0
    retries: int = 2

    def __post_init__(self):
        if type(self.diagnostics) is not bool:
            raise CollectionError("invalid_diagnostics")
        if self.mode not in MODES:
            raise CollectionError("invalid_mode")
        integers = (
            (self.workers, 1, 16),
            (self.batch_size, 1, 50),
            (self.page_size, 1, 50),
            (self.max_response_bytes, 1024, 64 * 1024 * 1024),
            (self.max_batch_bytes, self.max_response_bytes, 256 * 1024 * 1024),
            (self.max_url_bytes, 512, 64000),
            (self.max_pages, 1, 100000),
            (self.max_requests, 1, 1000000),
            (self.retries, 0, 3),
        )
        if any(type(v) is not int or not lo <= v <= hi for v, lo, hi in integers):
            raise CollectionError("invalid_limit")
        times = (
            self.connect_timeout,
            self.read_timeout,
            self.request_budget,
            self.requests_per_second,
        )
        if any(
            isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0
            for v in times
        ):
            raise CollectionError("invalid_limit")
        if self.requests_per_second > 500 or self.request_budget > 300:
            raise CollectionError("invalid_limit")
        if not isinstance(self.bulk_types, tuple) or any(
            not isinstance(v, str) or not TYPE_PATTERN.fullmatch(v) for v in self.bulk_types
        ):
            raise CollectionError("invalid_bulk_types")


def policy_from_values(values: Mapping[str, Any]) -> Policy:
    raw = {name: values.get(PREFIX + name, default) for name, default in CONFIG_DEFAULTS}
    raw = {
        name: default if raw[name] is None or raw[name] == "" else raw[name]
        for name, default in CONFIG_DEFAULTS
    }
    if any(
        isinstance(raw[name], bool) or not re.fullmatch(r"[0-9]+", str(raw[name]))
        for name in ("workers", "batch_size", "page_size")
    ):
        raise CollectionError("invalid_config")
    if isinstance(raw["requests_per_second"], bool):
        raise CollectionError("invalid_config")
    if len(str(raw["bulk_types"])) > 4096:
        raise CollectionError("invalid_bulk_types")
    if str(raw["diagnostics"]).lower() not in ("true", "false"):
        raise CollectionError("invalid_diagnostics")
    try:
        return Policy(
            mode=str(raw["mode"]),
            workers=int(raw["workers"]),
            batch_size=int(raw["batch_size"]),
            page_size=int(raw["page_size"]),
            requests_per_second=float(raw["requests_per_second"]),
            bulk_types=tuple(
                dict.fromkeys(v.strip() for v in str(raw["bulk_types"]).split(",") if v.strip())
            ),
            diagnostics=str(raw["diagnostics"]).lower() == "true",
        )
    except (TypeError, ValueError, OverflowError):
        raise CollectionError("invalid_config") from None


@dataclass(frozen=True)
class RequestSpec:
    ordinal: int
    kind: str
    entity_type: str
    path: str = field(repr=False)
    query: tuple[tuple[str, str], ...] = field(repr=False, default=())
    expected_ids: tuple[str, ...] = field(repr=False, default=())
    rolling_detail_window: bool = False


def selector_for_ids(ids: tuple[str, ...]) -> str:
    # Entity IDs are opaque values; JSON escaping also protects selector quoting.
    if not ids or any(
        not isinstance(v, str) or not v or len(v) > 512 or any(ord(c) < 32 for c in v) for v in ids
    ):
        raise CollectionError("invalid_entity_id")
    return "entityId(" + ",".join(json.dumps(v, ensure_ascii=False) for v in ids) + ")"


def validate_type(entity_type: str) -> str:
    if not isinstance(entity_type, str) or not TYPE_PATTERN.fullmatch(entity_type):
        raise CollectionError("invalid_entity_type")
    return entity_type


def discovery_spec(entity_type: str, from_value: str, policy: Policy) -> RequestSpec:
    validate_type(entity_type)
    return RequestSpec(
        -1,
        "list",
        entity_type,
        "/api/v2/entities",
        (
            ("entitySelector", "type(" + json.dumps(entity_type) + ")"),
            ("from", str(from_value)),
            ("pageSize", str(policy.page_size)),
        ),
    )


def descriptor_spec(entity_type: str) -> RequestSpec:
    return RequestSpec(
        -1,
        "descriptor",
        validate_type(entity_type),
        "/api/v2/entityTypes/" + quote(entity_type, safe=""),
    )


def descriptor_fields(descriptor: Mapping[str, Any], entity_type: str) -> tuple[str, ...]:
    if not isinstance(descriptor, dict) or descriptor.get("type", entity_type) != entity_type:
        raise CollectionError("invalid_descriptor")
    fields = ["+" + name for name in BASE_FIELDS]
    for group in ("properties", "fromRelationships", "toRelationships"):
        items = descriptor.get(group, [])
        if not isinstance(items, list):
            raise CollectionError("invalid_descriptor")
        for item in items:
            name = item.get("id") if isinstance(item, dict) else None
            if not isinstance(name, str) or not FIELD_PATTERN.fullmatch(name):
                raise CollectionError("invalid_descriptor")
            fields.append("+" + group + "." + name)
    return tuple(dict.fromkeys(fields))


def legacy_projection(descriptor: Mapping[str, Any]) -> str:
    items = descriptor.get("properties")
    if not isinstance(items, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in items
    ):
        raise CollectionError("invalid_descriptor")
    return "fields=" + ",".join("+properties." + item["id"] for item in items)


def single_spec(ordinal: int, entity_type: str, entity_id: str, projection: str) -> RequestSpec:
    selector_for_ids((entity_id,))
    # Preserve the historical query shape intentionally, including url_params.
    return RequestSpec(
        ordinal,
        "detail",
        entity_type,
        "/api/v2/entities/" + quote(entity_id, safe=""),
        (("entityId", entity_id), ("url_params", projection)),
        (entity_id,),
        True,
    )


def batch_spec(
    ordinal: int, entity_type: str, ids: tuple[str, ...], fields: tuple[str, ...], policy: Policy
) -> RequestSpec:
    unique_ids = tuple(dict.fromkeys(ids))
    return RequestSpec(
        ordinal,
        "bulk",
        entity_type,
        "/api/v2/entities",
        (
            ("entitySelector", selector_for_ids(unique_ids)),
            ("fields", ",".join(fields)),
            ("pageSize", str(min(policy.page_size, len(unique_ids)))),
        ),
        ids,
        True,
    )


def dispatch_query(spec: RequestSpec, now_ms: int) -> tuple[tuple[str, str], ...]:
    return (
        (*spec.query, ("from", str(now_ms - 3600000))) if spec.rolling_detail_window else spec.query
    )


def request_fits(spec: RequestSpec, tenant: str, policy: Policy) -> bool:
    selector = dict(spec.query).get("entitySelector", "")
    # Reserve a twenty-digit timestamp for rolling windows.
    query = (*spec.query, ("from", "0" * 20)) if spec.rolling_detail_window else spec.query
    size = len((tenant.rstrip("/") + spec.path + "?" + urlencode(query)).encode("utf-8"))
    return len(selector) <= 2000 and size <= policy.max_url_bytes


def take_batch(
    ids: tuple[str, ...], fields: tuple[str, ...], entity_type: str, tenant: str, policy: Policy
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    taken: tuple[str, ...] = ()
    for entity_id in ids[: policy.batch_size]:
        candidate = (*taken, entity_id)
        if not request_fits(batch_spec(0, entity_type, candidate, fields, policy), tenant, policy):
            break
        taken = candidate
    if not taken:
        raise CollectionError("batch_url_limit")
    return taken, ids[len(taken) :]


def page_records(payload: Any, entity_type: str) -> tuple[tuple[dict, ...], str | None]:
    if not isinstance(payload, dict) or not isinstance(payload.get("entities"), list):
        raise CollectionError("invalid_list_response")
    records = tuple(payload["entities"])
    for record in records:
        if not isinstance(record, dict) or record.get("type") != entity_type:
            raise CollectionError("invalid_entity_type")
        identifier = record.get("entityId")
        if not isinstance(identifier, str):
            raise CollectionError("invalid_entity_id")
        selector_for_ids((identifier,))
    cursor = payload.get("nextPageKey")
    if cursor is not None and (not isinstance(cursor, str) or not cursor or len(cursor) > 16384):
        raise CollectionError("invalid_cursor")
    return records, cursor


@dataclass(frozen=True)
class Reconciliation:
    records: tuple[dict, ...] = field(repr=False)
    missing: tuple[str, ...] = field(repr=False)


def reconcile_records(
    expected: tuple[str, ...], records: tuple[dict, ...], entity_type: str
) -> Reconciliation:
    by_id = {}
    expected_set = frozenset(expected)
    for record in records:
        entity_id = record.get("entityId") if isinstance(record, dict) else None
        if entity_id not in expected_set or record.get("type") != entity_type:
            raise CollectionError("unexpected_entity")
        if entity_id in by_id:
            raise CollectionError("duplicate_batch_entity")
        by_id[entity_id] = record
    # Repeat discovery occurrences, but never invent records for missing IDs.
    return Reconciliation(
        tuple(by_id[value] for value in expected if value in by_id),
        tuple(value for value in expected if value not in by_id),
    )

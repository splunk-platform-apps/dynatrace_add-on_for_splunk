"""Synthetic classic Entity fixtures: no tenant data or credentials."""

from __future__ import annotations

import base64
import json
import threading
import time
from collections import Counter
from types import SimpleNamespace
from urllib.parse import unquote

from dynatrace_entity_plan import dispatch_query
from dynatrace_entity_transport import HttpResult, Observation, TransportConfig

NOW_MS = 1800000000000
TYPES = (
    "HOST",
    "PROCESS_GROUP_INSTANCE",
    "PROCESS_GROUP",
    "APPLICATION",
    "SERVICE",
    "SYNTHETIC_TEST",
    "SYNTHETIC_TEST_STEP",
    "KUBERNETES_CLUSTER",
    "KUBERNETES_NODE",
    "CLOUD_APPLICATION_NAMESPACE",
    "CLOUD_APPLICATION",
    "CLOUD_APPLICATION_INSTANCE",
    "CONTAINER_GROUP_INSTANCE",
)


def entity(entity_type, number, size=64):
    identifier = entity_type + "-" + format(number, "016X")
    value = {
        "entityId": identifier,
        "type": entity_type,
        "displayName": "synthetic-" + str(number),
        "firstSeenTms": NOW_MS - 7200000,
        "lastSeenTms": NOW_MS - 60000,
        "icon": {"primaryIconType": "test", "futureKey": "preserved"},
        "tags": [
            {
                "context": "CONTEXTLESS",
                "key": "test",
                "value": "synthetic",
                "source": "User provided tags",
            }
        ],
        "managementZones": [
            {"id": "test-zone", "name": "synthetic", "sourceSetting": "test-setting"}
        ],
        "properties": {
            "payload": "x" * size,
            "nested": {"a": [1, None, True]},
            "futureProperty": 1.5,
        },
        "fromRelationships": {
            "runsOn": [{"id": "HOST-0000000000000000", "type": "HOST", "extra": False}]
        },
        "toRelationships": {"isInstanceOf": []},
    }
    if number % 2:
        value["properties"]["optional"] = None
    return value


def descriptor(entity_type):
    return {
        "type": entity_type,
        "properties": [
            {"id": n, "type": "String"} for n in ("payload", "nested", "optional", "futureProperty")
        ],
        "fromRelationships": [{"id": "runsOn", "toTypes": ["HOST"]}],
        "toRelationships": [{"id": "isInstanceOf", "fromTypes": [entity_type]}],
    }


def project(record, fields):
    if not fields:
        return {k: record[k] for k in ("entityId", "type", "displayName")}
    result = {k: record[k] for k in ("entityId", "type", "displayName")}
    for field in fields.split(","):
        field = field.lstrip("+")
        if "." in field:
            parent, name = field.split(".", 1)
            if name in record.get(parent, {}):
                result.setdefault(parent, {})[name] = record[parent][name]
        elif field in record:
            result[field] = record[field]
    return result


def body_for(path, query, inventory, size=64, duplicate=False, bulk_page_size=None):
    if "/entityTypes/" in path:
        return descriptor(unquote(path.rsplit("/", 1)[1]))
    if "/entities/" in path:
        identifier = unquote(path.rsplit("/", 1)[1])
        entity_type, number = identifier.rsplit("-", 1)
        return entity(entity_type, int(number, 16), size)
    if path != "/api/v2/entities":
        raise AssertionError("unexpected test endpoint")
    query = dict(query)
    offset = 0
    if "nextPageKey" in query:
        state = json.loads(base64.urlsafe_b64decode(query["nextPageKey"]))
        query, offset = state["query"], state["offset"]
    selector = query["entitySelector"]
    bulk = selector.startswith("entityId(")
    if bulk:
        ids = json.loads("[" + selector[len("entityId(") : -1] + "]")
        entity_type = ids[0].rsplit("-", 1)[0]
        values = [int(i.rsplit("-", 1)[1], 16) for i in ids]
    else:
        entity_type = json.loads(selector[len("type(") : -1])
        values = range(inventory.get(entity_type, 0))
        if duplicate and values:
            values = (values[0], *tuple(values))
    page_size = int(query.get("pageSize", 50))
    if bulk and bulk_page_size:
        page_size = min(page_size, bulk_page_size)
    numbers = values[offset : offset + page_size]
    cursor = None
    if offset + page_size < len(values):
        cursor = base64.urlsafe_b64encode(
            json.dumps({"query": query, "offset": offset + page_size}).encode()
        ).decode()
    return {
        "entities": [project(entity(entity_type, n, size), query.get("fields")) for n in numbers],
        "totalCount": len(values),
        "pageSize": page_size,
        "nextPageKey": cursor,
    }


class MemoryTransport:
    def __init__(
        self,
        policy,
        inventory=None,
        size=64,
        delay=0,
        duplicate=False,
        bulk_page_size=None,
        fault=None,
        capture_calls=None,
    ):
        self.policy = policy
        self.inventory = inventory if inventory is not None else {"HOST": 5}
        self.size, self.delay, self.duplicate = size, delay, duplicate
        self.bulk_page_size, self.fault = bulk_page_size, fault
        self.cancelled = threading.Event()
        self.config = TransportConfig("https://synthetic.invalid", "not-a-token")
        self.admission = SimpleNamespace(active=0, high_water=0)
        self.lock = threading.Lock()
        self.calls = []
        self.capture_calls = capture_calls
        self.call_counts = Counter()
        self.closed = False

    def fetch(self, spec):
        with self.lock:
            if self.capture_calls is None or len(self.calls) < self.capture_calls:
                self.calls.append(spec)
            self.call_counts[spec.kind] += 1
            self.admission.active += 1
            self.admission.high_water = max(self.admission.high_water, self.admission.active)
        started = time.monotonic()
        try:
            if self.delay:
                time.sleep(self.delay)
            if self.fault:
                result = self.fault(spec)
                if result is not None:
                    return result
            data = body_for(
                spec.path,
                dispatch_query(spec, NOW_MS),
                self.inventory,
                self.size,
                self.duplicate,
                self.bulk_page_size,
            )
            body = json.dumps(data, separators=(",", ":")).encode()
            obs = Observation(
                spec.kind,
                spec.entity_type,
                200,
                "ok",
                (time.monotonic() - started) * 1000,
                0,
                0,
                len(body),
            )
            return HttpResult(body, (obs,), status=200)
        finally:
            with self.lock:
                self.admission.active -= 1

    def close(self):
        self.closed = True


def failure(spec, code, status=0):
    return HttpResult(
        b"", (Observation(spec.kind, spec.entity_type, status, code, 0, 0, 0, 0),), code, status
    )

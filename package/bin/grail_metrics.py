"""Classic metric equivalents on Grail: catalog, DQL planning and event shaping.

The Timeseries v1 input collects a fixed set of 34 metrics. CLASSIC_SET maps each one to
its Grail metric key so that a Grail tenant produces dynatrace:metrics events with the
same fields. Metrics API v2 selectors are translated to DQL by parse_selector.

Mappings follow Dynatrace's "Built-in metrics on Grail" and metric upgrade guides and were
checked against a live Grail tenant. Notes in docs/readme.md list the metrics without a
Grail equivalent.
"""

from __future__ import annotations

import calendar
import re
import time
from dataclasses import dataclass, field

MINUTE_MS = 60_000
# Grail metrics arrive with a short delay; only query windows that ended this long ago.
INGEST_DELAY_MS = 3 * MINUTE_MS
# Bound catch-up after downtime so one run cannot issue unbounded queries.
MAX_CATCH_UP_WINDOWS = 12

V1_INTERVALS = {
    "min": 1,
    "5mins": 5,
    "10mins": 10,
    "15mins": 15,
    "30mins": 30,
    "hour": 60,
    "2hours": 120,
}

HOST = "dt.entity.host"
DISK = "dt.entity.disk"
NIC = "dt.entity.network_interface"
PGI = "dt.entity.process_group_instance"
SERVICE = "dt.entity.service"
SYNTHETIC = "dt.entity.synthetic_test"
# New RUM frontends are not Classic entities: the ID and name are separate dimensions.
RUM_APP = "dt.rum.application.entity"
RUM_NAME = "frontend.name"


@dataclass(frozen=True)
class ClassicMetric:
    timeseries_id: str
    grail_key: str
    aggregation: str  # DQL aggregation over the window
    dims: tuple
    unit: str
    classic_aggregation: str | None = "AVG"
    # None, "per_minute" (sum divided by window minutes) or "failure_rate"
    derive: str | None = None
    note: str = ""


def _m(suffix, key, agg, dims, unit, classic_agg="AVG", derive=None, note=""):
    return ClassicMetric(
        "com.dynatrace.builtin:" + suffix, key, agg, dims, unit, classic_agg, derive, note
    )


PCT, BPS, PPS, BYTE, MS, US = (
    "Percent (%)",
    "BytePerSecond (B/s)",
    "PerSecond (count/s)",
    "Byte (B)",
    "MilliSecond (ms)",
    "MicroSecond (µs)",
)

# Order and aggregations follow dynatrace_timeseries_metrics.py.
CLASSIC_SET = (
    _m(
        "app.useractionduration",
        "dt.frontend.user_action.duration",
        "avg",
        (RUM_APP, RUM_NAME),
        MS,
        note="New RUM replacement; Dynatrace expects values to differ from Classic.",
    ),
    _m("service.responsetime", "dt.service.request.response_time", "avg", (SERVICE,), US),
    _m(
        "service.failurerate",
        "dt.service.request.failure_count",
        "sum",
        (SERVICE,),
        PCT,
        derive="failure_rate",
    ),
    _m(
        "app.apdex",
        "",
        "",
        (),
        "",
        "COUNT",
        note="No Grail equivalent; Dynatrace does not provide Apdex on Grail.",
    ),
    _m(
        "app.useractionsperminute",
        "dt.frontend.user_action.count",
        "sum",
        (RUM_APP, RUM_NAME),
        "PerMinute (count/min)",
        "COUNT",
        derive="per_minute",
    ),
    _m(
        "service.requestspermin",
        "dt.service.request.count",
        "sum",
        (SERVICE,),
        "PerMinute (count/min)",
        "COUNT",
        derive="per_minute",
    ),
    _m("host.cpu.idle", "dt.host.cpu.idle", "avg", (HOST,), PCT),
    _m("host.cpu.iowait", "dt.host.cpu.iowait", "avg", (HOST,), PCT),
    _m("host.cpu.other", "dt.host.cpu.other", "avg", (HOST,), PCT),
    _m("host.cpu.steal", "dt.host.cpu.steal", "avg", (HOST,), PCT),
    _m("host.cpu.system", "dt.host.cpu.system", "avg", (HOST,), PCT),
    _m("host.cpu.user", "dt.host.cpu.user", "avg", (HOST,), PCT),
    _m("host.mem.used", "dt.host.memory.used", "avg", (HOST,), BYTE),
    _m("host.mem.pagefaults", "dt.host.memory.avail.pfps", "avg", (HOST,), PPS),
    _m("host.nic.bytesreceived", "dt.host.net.nic.bytes_rx", "avg", (HOST, NIC), BPS),
    _m("host.nic.bytessent", "dt.host.net.nic.bytes_tx", "avg", (HOST, NIC), BPS),
    _m("host.nic.packetsreceived", "dt.host.net.nic.packets.rx", "avg", (HOST, NIC), PPS),
    _m(
        "host.nic.packetsreceiveddropped",
        "dt.host.net.nic.packets.dropped_rx",
        "avg",
        (HOST, NIC),
        PPS,
    ),
    _m(
        "host.nic.packetsreceivederrors",
        "dt.host.net.nic.packets.errors_rx",
        "avg",
        (HOST, NIC),
        PPS,
    ),
    _m(
        "host.nic.packetssentdropped",
        "dt.host.net.nic.packets.dropped_tx",
        "avg",
        (HOST, NIC),
        PPS,
    ),
    _m("host.nic.packetssenterrors", "dt.host.net.nic.packets.errors_tx", "avg", (HOST, NIC), PPS),
    _m("host.disk.readtime", "dt.host.disk.read_time", "avg", (HOST, DISK), MS),
    _m("host.disk.writetime", "dt.host.disk.write_time", "avg", (HOST, DISK), MS),
    _m("host.disk.freespacepercentage", "dt.host.disk.free", "avg", (HOST, DISK), PCT),
    _m("host.disk.availablespace", "dt.host.disk.avail", "avg", (HOST, DISK), BYTE),
    _m("host.disk.usedspace", "dt.host.disk.used", "avg", (HOST, DISK), BYTE),
    _m("pgi.cpu.usage", "dt.process.cpu.usage", "avg", (PGI,), PCT),
    _m("pgi.mem.usage", "dt.process.memory.usage", "avg", (PGI,), PCT),
    _m("pgi.nic.bytesreceived", "dt.process.network.bytes_rx", "avg", (PGI,), BPS),
    _m("pgi.nic.bytessent", "dt.process.network.bytes_tx", "avg", (PGI,), BPS),
    _m(
        "pgi.suspension",
        "dt.runtime.jvm.gc.suspension_time",
        "avg",
        (PGI,),
        PCT,
        note="Grail splits GC suspension by runtime; this covers JVM processes.",
    ),
    _m(
        "pgi.workerprocesses",
        "dt.process.process_count",
        "avg",
        (PGI,),
        "Count (count)",
        note="Closest Grail metric: processes per process group instance.",
    ),
    _m(
        "webcheck.availability",
        "dt.synthetic.browser.availability",
        "avg",
        (SYNTHETIC,),
        PCT,
        classic_agg=None,
    ),
    _m(
        "webcheck.performance.actionduration",
        "dt.synthetic.browser.user_actions.duration",
        "avg",
        (SYNTHETIC,),
        MS,
        note="Classic browser monitors have no documented mapping; closest Grail metric.",
    ),
)

# Metrics API v2 keys of the same metrics, for selector translation.
V2_KEYS = {
    "builtin:host.cpu.usage": "dt.host.cpu.usage",
    "builtin:host.cpu.idle": "dt.host.cpu.idle",
    "builtin:host.cpu.iowait": "dt.host.cpu.iowait",
    "builtin:host.cpu.other": "dt.host.cpu.other",
    "builtin:host.cpu.steal": "dt.host.cpu.steal",
    "builtin:host.cpu.system": "dt.host.cpu.system",
    "builtin:host.cpu.user": "dt.host.cpu.user",
    "builtin:host.cpu.load": "dt.host.cpu.load",
    "builtin:host.mem.usage": "dt.host.memory.usage",
    "builtin:host.mem.used": "dt.host.memory.used",
    "builtin:host.mem.avail.bytes": "dt.host.memory.avail.bytes",
    "builtin:host.mem.avail.pct": "dt.host.memory.avail.percent",
    "builtin:host.mem.avail.pfps": "dt.host.memory.avail.pfps",
    "builtin:host.net.nic.bytesRx": "dt.host.net.nic.bytes_rx",
    "builtin:host.net.nic.bytesTx": "dt.host.net.nic.bytes_tx",
    "builtin:host.net.nic.packets.rx": "dt.host.net.nic.packets.rx",
    "builtin:host.net.nic.packets.tx": "dt.host.net.nic.packets.tx",
    "builtin:host.net.nic.packets.droppedRx": "dt.host.net.nic.packets.dropped_rx",
    "builtin:host.net.nic.packets.droppedTx": "dt.host.net.nic.packets.dropped_tx",
    "builtin:host.net.nic.packets.errorsRx": "dt.host.net.nic.packets.errors_rx",
    "builtin:host.net.nic.packets.errorsTx": "dt.host.net.nic.packets.errors_tx",
    "builtin:host.disk.readTime": "dt.host.disk.read_time",
    "builtin:host.disk.writeTime": "dt.host.disk.write_time",
    "builtin:host.disk.free": "dt.host.disk.free",
    "builtin:host.disk.avail": "dt.host.disk.avail",
    "builtin:host.disk.used": "dt.host.disk.used",
    "builtin:host.disk.usedPct": "dt.host.disk.used.percent",
    "builtin:host.availability": "dt.host.availability",
    "builtin:tech.generic.cpu.usage": "dt.process.cpu.usage",
    "builtin:tech.generic.mem.usage": "dt.process.memory.usage",
    "builtin:tech.generic.mem.workingSetSize": "dt.process.memory.working_set_size",
    "builtin:tech.generic.network.bytesRx": "dt.process.network.bytes_rx",
    "builtin:tech.generic.network.bytesTx": "dt.process.network.bytes_tx",
    "builtin:tech.generic.processCount": "dt.process.process_count",
    "builtin:tech.jvm.memory.gc.suspensionTime": "dt.runtime.jvm.gc.suspension_time",
    "builtin:service.response.time": "dt.service.request.response_time",
    "builtin:service.requestCount.total": "dt.service.request.count",
    "builtin:service.errors.total.count": "dt.service.request.failure_count",
    "builtin:synthetic.browser.availability": "dt.synthetic.browser.availability",
    "builtin:synthetic.browser.duration": "dt.synthetic.browser.duration",
    "builtin:synthetic.http.availability.location.total": "dt.synthetic.http.availability",
    "builtin:synthetic.http.duration.geo": "dt.synthetic.http.duration",
}

# Default split for a Grail key prefix, mirroring the Classic default of splitting by the
# metric's entity dimensions.
DEFAULT_DIMS = (
    ("dt.host.net.nic.", (HOST, NIC)),
    ("dt.host.disk.", (HOST, DISK)),
    ("dt.host.", (HOST,)),
    ("dt.process.", (PGI,)),
    ("dt.runtime.", (PGI,)),
    ("dt.service.", (SERVICE,)),
    ("dt.synthetic.", (SYNTHETIC,)),
    ("dt.frontend.", (RUM_APP, RUM_NAME)),
)

AGGREGATIONS = {"avg", "min", "max", "sum", "count"}
_KEY = re.compile(r"^[A-Za-z0-9_.:-]+$")
_DIM = re.compile(r"^[A-Za-z0-9_.\-]+$")
_VALUE = re.compile(r"^[^\"\\]*$")


class SelectorError(ValueError):
    """A selector uses a transformation this input cannot translate."""


@dataclass(frozen=True)
class Query:
    """One DQL timeseries query and how to turn its records into events."""

    label: str  # metric_id or timeseriesId written to the event
    grail_key: str
    aggregation: str
    dims: tuple
    filters: tuple = field(default_factory=tuple)
    fold: bool = False


def default_dims(grail_key):
    for prefix, dims in DEFAULT_DIMS:
        if grail_key.startswith(prefix):
            return dims
    return ()


def _split_top_level(text, sep=":"):
    parts, depth, current, quoted = [], 0, "", False
    for char in text:
        if char == '"':
            quoted = not quoted
        elif not quoted and char == "(":
            depth += 1
        elif not quoted and char == ")":
            depth -= 1
        if char == sep and depth == 0 and not quoted:
            parts.append(current)
            current = ""
        else:
            current += char
    if depth or quoted:
        raise SelectorError("Unbalanced parentheses or quotes")
    parts.append(current)
    return parts


def _quoted_args(text):
    values = [v.strip() for v in _split_top_level(text, ",") if v.strip()]
    if not all(len(v) >= 2 and v[0] == v[-1] == '"' for v in values):
        raise SelectorError("Arguments must be quoted strings")
    return tuple(v[1:-1] for v in values)


def parse_selector(selector):
    """Translate one Metrics API v2 selector (or Grail key) into a Query.

    Supported: builtin keys from V2_KEYS or dt.* Grail keys, followed by any of
    :avg/:min/:max/:sum/:count/:value, :splitBy(...), :filter(eq("dim","value")) and
    :fold. Other transformations raise SelectorError so they are reported, not ignored.
    """
    selector = re.sub(r"\s+", "", selector)
    if selector.startswith("builtin:"):
        rest = selector[len("builtin:") :]
        key_part, _, transforms = rest.partition(":")
        classic_key = "builtin:" + key_part
        grail_key = V2_KEYS.get(classic_key)
        if not grail_key:
            raise SelectorError(f"No Grail mapping for {classic_key}")
    elif selector.startswith("dt."):
        grail_key, _, transforms = selector.partition(":")
    else:
        raise SelectorError("Selectors must start with builtin: or dt.")
    if not _KEY.match(grail_key):
        raise SelectorError("Invalid metric key")
    aggregation = "sum" if grail_key.endswith((".count", "_count")) else "avg"
    dims, filters, fold = default_dims(grail_key), [], False
    for transform in _split_top_level(transforms) if transforms else ():
        name, _, args = transform.partition("(")
        args = args[:-1] if args.endswith(")") else args
        if name in AGGREGATIONS or name == "value":
            aggregation = "avg" if name == "value" else name
        elif name == "splitBy":
            dims = _quoted_args(args) if args else ()
        elif name == "filter":
            match = re.fullmatch(r'eq\("([^"]+)","([^"]*)"\)', args)
            if not match:
                raise SelectorError('Only filter(eq("dimension","value")) is supported')
            filters.append((match[1], match[2]))
        elif name == "fold":
            fold = True
            if args:
                if args not in AGGREGATIONS:
                    raise SelectorError("Unsupported fold aggregation")
                aggregation = args
        elif name in ("sort", "limit", "names", "parents"):
            continue  # Presentation only; Splunk searches sort and limit.
        else:
            raise SelectorError(f"Unsupported transformation: {name}")
    if not all(_DIM.match(d) for d in dims) or not all(
        _DIM.match(k) and _VALUE.match(v) for k, v in filters
    ):
        raise SelectorError("Invalid dimension or filter value")
    return Query(selector, grail_key, aggregation, tuple(dims), tuple(filters), fold)


def classic_query(metric):
    return Query(metric.timeseries_id, metric.grail_key, metric.aggregation, metric.dims)


def plan_windows(now_ms, last_end_ms, window_minutes):
    """Return epoch-aligned (start, end) windows that are ready to query.

    Windows end at multiples of the window length so Grail returns one bucket per window.
    The first run collects only the latest complete window.
    """
    size = window_minutes * MINUTE_MS
    ready_end = (now_ms - INGEST_DELAY_MS) // size * size
    start = ready_end - size if last_end_ms is None else last_end_ms
    start = max(start, ready_end - MAX_CATCH_UP_WINDOWS * size)
    return [(s, s + size) for s in range(start, ready_end, size)]


def _iso(ms):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms / 1000)) + "Z"


def build_dql(query, start_ms, end_ms, interval_minutes, key=None):
    """Build a timeseries query with entity names added for Classic entity dimensions."""
    key = key or query.grail_key
    parts = [f"v = {query.aggregation}({key})"]
    if query.dims:
        parts.append("by:{" + ", ".join(query.dims) + "}")
    if query.filters:
        parts.append("filter:{" + " and ".join(f'{k} == "{v}"' for k, v in query.filters) + "}")
    parts.append(f'from:"{_iso(start_ms)}", to:"{_iso(end_ms)}", interval:{interval_minutes}m')
    dql = "timeseries " + ", ".join(parts)
    names = [f"`{d}.name` = entityName({d})" for d in query.dims if d.startswith("dt.entity.")]
    if names:
        dql += " | fieldsAdd " + ", ".join(names)
    return dql


def _bucket_start(record, start_ms, interval_ms, index):
    timeframe = record.get("timeframe") or {}
    first = timeframe.get("start")
    if first:
        base = calendar.timegm(time.strptime(first[:19], "%Y-%m-%dT%H:%M:%S"))
        return base * 1000 + index * interval_ms
    return start_ms + index * interval_ms


def series(records, start_ms, interval_ms):
    """Yield (record, bucket_start_ms, value) for every non-null value."""
    for record in records:
        values = record.get("v") or []
        for index, value in enumerate(values):
            if value is not None:
                yield record, _bucket_start(record, start_ms, interval_ms, index), value


def entity_fields(record, dims):
    """Classic v1 entity fields: hostId/hostName, serviceId/serviceName, ..."""
    fields = {}
    for dim in dims:
        value = record.get(dim)
        if not value:
            continue
        if dim == RUM_NAME:
            fields["applicationName"] = value
            continue
        entity_type, _, entity_id = str(value).partition("-")
        label = entity_type.lower()
        fields[label + "Id"] = entity_id or value
        name = record.get(dim + ".name") or (record.get(RUM_NAME) if dim == RUM_APP else None)
        if name:
            fields[label + "Name"] = name
    return fields


def v1_event(metric, record, bucket_end_ms, value):
    """Event fields matching dynatrace_timeseries_metrics.py (sourcetype dynatrace:metrics)."""
    event = entity_fields(record, metric.dims)
    event["timestamp"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(bucket_end_ms / 1000))
    event["value"] = value
    event["timeseriesId"] = metric.timeseries_id
    if metric.classic_aggregation:
        event["aggregation"] = metric.classic_aggregation
        event["unit"] = metric.unit
    event["collection_api"] = "grail"
    return event


def v2_event(query, record, timestamp_ms, value, tenant, interval_minutes):
    """Event fields matching dynatrace_timeseries_metrics_v2.py (dynatrace:metrics_v2)."""
    dimension_map = {d: record.get(d) for d in query.dims if record.get(d) is not None}
    return {
        "timestamp": timestamp_ms,
        "value": value,
        "metric_id": query.label,
        "unit": None,
        "aggregation_types": [query.aggregation],
        "dynatraceTenant": tenant,
        "resolution": f"{interval_minutes}m",
        "dimensions": list(dimension_map.values()),
        "dimension_map": dimension_map,
        "grail_metric_key": query.grail_key,
        "collection_api": "grail",
    }


def derive_values(metric, records, other_records, window_minutes):
    """Apply per-minute and failure-rate calculations to single-bucket records."""
    if metric.derive == "per_minute":
        for record in records:
            record["v"] = [None if v is None else v / window_minutes for v in record.get("v") or []]
        return records
    if metric.derive == "failure_rate":
        totals = {tuple(r.get(d) for d in metric.dims): r.get("v") or [] for r in other_records}
        for record in records:
            total = totals.get(tuple(record.get(d) for d in metric.dims), [])
            record["v"] = [
                None if f is None or not t else round(f / t * 100, 6)
                for f, t in zip(record.get("v") or [], total)
            ]
        return records
    return records

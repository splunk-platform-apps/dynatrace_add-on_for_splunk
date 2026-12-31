"""Offline contracts for the Grail metrics input: catalog, DQL, windows and events."""

import ast
import json
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from defusedxml.ElementTree import fromstring
from splunklib.modularinput import EventWriter

import dynatrace_grail_metrics as grail_input
import grail_client
import grail_metrics as gm

BIN = Path(gm.__file__).resolve().parent
MINUTE = gm.MINUTE_MS
# 2026-12-26T16:00:00Z, a multiple of every supported window length.
NOW = 1798300800000


def classic_input_metric_ids():
    """The timeseries IDs hard-coded in the Timeseries v1 input, in collection order."""
    tree = ast.parse((BIN / "dynatrace_timeseries_metrics.py").read_text())
    lists = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.List)
            and isinstance(node.targets[0], ast.Name)
        ):
            name = node.targets[0].id
            if name.endswith("_metrics") or name.startswith("service_metrics"):
                lists[name] = [elt.value for elt in node.value.elts]
    order = (
        "service_metrics_avg",
        "service_metrics_count",
        "host_metrics",
        "process_metrics",
        "synthetic_metrics",
    )
    return [metric for name in order for metric in lists[name]]


def test_catalog_covers_exactly_the_classic_timeseries_input():
    assert [m.timeseries_id for m in gm.CLASSIC_SET] == classic_input_metric_ids()
    assert len(gm.CLASSIC_SET) == 34


def test_only_apdex_lacks_a_grail_equivalent():
    unsupported = [m.timeseries_id for m in gm.CLASSIC_SET if not m.grail_key]
    assert unsupported == ["com.dynatrace.builtin:app.apdex"]


def test_classic_aggregation_labels_match_the_v1_input():
    by_id = {m.timeseries_id: m.classic_aggregation for m in gm.CLASSIC_SET}
    assert by_id["com.dynatrace.builtin:service.requestspermin"] == "COUNT"
    assert by_id["com.dynatrace.builtin:host.cpu.user"] == "AVG"
    assert by_id["com.dynatrace.builtin:webcheck.availability"] is None


@pytest.mark.parametrize(
    ("last_end", "window", "expected"),
    [
        (None, 5, [(NOW - 10 * MINUTE, NOW - 5 * MINUTE)]),
        (
            NOW - 15 * MINUTE,
            5,
            [(NOW - 15 * MINUTE, NOW - 10 * MINUTE), (NOW - 10 * MINUTE, NOW - 5 * MINUTE)],
        ),
        (NOW - 5 * MINUTE, 5, []),
        (None, 60, [(NOW - 60 * MINUTE, NOW)]),
    ],
)
def test_windows_are_aligned_and_wait_for_ingestion(last_end, window, expected):
    # The ingest delay keeps the window ending at NOW out until 3 minutes have passed.
    now = NOW + 2 * MINUTE if window == 5 else NOW + 3 * MINUTE
    assert gm.plan_windows(now, last_end, window) == expected


def test_catch_up_is_bounded():
    windows = gm.plan_windows(NOW + 3 * MINUTE, NOW - 1000 * MINUTE, 5)
    assert len(windows) == gm.MAX_CATCH_UP_WINDOWS
    assert windows[-1][1] == NOW


def test_classic_query_adds_entity_names_and_aligned_timeframe():
    metric = next(m for m in gm.CLASSIC_SET if m.timeseries_id.endswith("disk.readtime"))
    dql = gm.build_dql(gm.classic_query(metric), NOW - 5 * MINUTE, NOW, 5)
    assert dql == (
        "timeseries v = avg(dt.host.disk.read_time), by:{dt.entity.host, dt.entity.disk}, "
        'from:"2026-12-26T15:55:00Z", to:"2026-12-26T16:00:00Z", interval:5m'
        " | fieldsAdd `dt.entity.host.name` = entityName(dt.entity.host),"
        " `dt.entity.disk.name` = entityName(dt.entity.disk)"
    )


def test_rum_metrics_do_not_call_entity_name():
    metric = next(m for m in gm.CLASSIC_SET if m.timeseries_id.endswith("useractionduration"))
    dql = gm.build_dql(gm.classic_query(metric), NOW - 5 * MINUTE, NOW, 5)
    assert "entityName" not in dql
    assert "by:{dt.rum.application.entity, frontend.name}" in dql


@pytest.mark.parametrize(
    ("selector", "key", "aggregation", "dims", "filters", "fold"),
    [
        ("builtin:host.cpu.usage", "dt.host.cpu.usage", "avg", ("dt.entity.host",), (), False),
        ("builtin:host.cpu.usage:max", "dt.host.cpu.usage", "max", ("dt.entity.host",), (), False),
        ("builtin:host.cpu.usage:splitBy()", "dt.host.cpu.usage", "avg", (), (), False),
        (
            "builtin:host.cpu.usage:fold(max)",
            "dt.host.cpu.usage",
            "max",
            ("dt.entity.host",),
            (),
            True,
        ),
        (
            'builtin:service.requestCount.total:filter(eq("dt.entity.service","SERVICE-1"))'
            ':splitBy("dt.entity.service"):sum:sort(value(sum,descending)):limit(10)',
            "dt.service.request.count",
            "sum",
            ("dt.entity.service",),
            (("dt.entity.service", "SERVICE-1"),),
            False,
        ),
        ("dt.host.memory.used:max", "dt.host.memory.used", "max", ("dt.entity.host",), (), False),
        (
            "dt.service.request.count",
            "dt.service.request.count",
            "sum",
            ("dt.entity.service",),
            (),
            False,
        ),
    ],
)
def test_selector_translation(selector, key, aggregation, dims, filters, fold):
    query = gm.parse_selector(selector)
    assert (query.grail_key, query.aggregation, query.dims, query.filters, query.fold) == (
        key,
        aggregation,
        dims,
        filters,
        fold,
    )
    assert query.label == selector.replace(" ", "")


@pytest.mark.parametrize(
    "selector",
    [
        "builtin:kubernetes.pods:max",
        "builtin:host.cpu.usage:rate(1m)",
        'builtin:host.cpu.usage:filter(and(eq("a","b"),eq("c","d")))',
        "calc:service.custom",
        'dt.host.cpu.usage:splitBy("bad;dim")',
    ],
)
def test_untranslatable_selectors_are_rejected(selector):
    with pytest.raises(gm.SelectorError):
        gm.parse_selector(selector)


def test_selector_filter_reaches_dql():
    query = gm.parse_selector('builtin:host.cpu.usage:filter(eq("dt.entity.host","HOST-1"))')
    assert 'filter:{dt.entity.host == "HOST-1"}' in gm.build_dql(query, NOW - MINUTE, NOW, 1)


# A record shaped like a live Grail response (identifiers replaced).
DISK_RECORD = {
    "timeframe": {
        "start": "2026-12-26T15:55:00.000000000Z",
        "end": "2026-12-26T16:00:00.000000000Z",
    },
    "interval": "300000000000",
    "dt.entity.host": "HOST-A1",
    "dt.entity.disk": "DISK-D1",
    "v": [91.27],
    "dt.entity.host.name": "host-a.example",
    "dt.entity.disk.name": "/",
}


def test_v1_event_matches_classic_fields():
    metric = next(m for m in gm.CLASSIC_SET if m.timeseries_id.endswith("disk.readtime"))
    ((record, start, value),) = gm.series([DISK_RECORD], 0, 5 * MINUTE)
    assert start == NOW - 5 * MINUTE
    event = gm.v1_event(metric, record, start + 5 * MINUTE, value)
    assert event["hostId"] == "A1"
    assert event["hostName"] == "host-a.example"
    assert event["diskId"] == "D1"
    assert event["diskName"] == "/"
    assert event["timeseriesId"] == "com.dynatrace.builtin:host.disk.readtime"
    assert (event["value"], event["aggregation"], event["unit"]) == (
        91.27,
        "AVG",
        "MilliSecond (ms)",
    )
    assert event["collection_api"] == "grail"


def test_rum_event_uses_frontend_name():
    metric = next(m for m in gm.CLASSIC_SET if m.timeseries_id.endswith("useractionduration"))
    record = {"dt.rum.application.entity": "APPLICATION-ABC", "frontend.name": "shop", "v": [1]}
    event = gm.v1_event(metric, record, NOW, 1)
    assert (event["applicationId"], event["applicationName"]) == ("ABC", "shop")


def test_derived_rates():
    per_minute = next(m for m in gm.CLASSIC_SET if m.derive == "per_minute")
    assert gm.derive_values(per_minute, [{"v": [50, None]}], [], 5)[0]["v"] == [10, None]
    rate = next(m for m in gm.CLASSIC_SET if m.derive == "failure_rate")
    failed = [{"dt.entity.service": "SERVICE-1", "v": [5, 0, 1]}]
    total = [{"dt.entity.service": "SERVICE-1", "v": [20, 0, None]}]
    assert gm.derive_values(rate, failed, total, 5)[0]["v"] == [25.0, None, None]


class FakeResponse:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def test_client_polls_until_done_and_cancel_uses_query_parameter():
    session = Mock()
    session.request.side_effect = [
        FakeResponse(202, {"state": "RUNNING", "requestToken": "tok"}),
        FakeResponse(
            200, {"state": "SUCCEEDED", "result": {"records": [{"v": [1]}], "metadata": {}}}
        ),
    ]
    records, _ = grail_client.execute_query(session, "https://env.apps.dynatrace.com", "q")
    assert records == [{"v": [1]}]
    poll = session.request.call_args_list[1]
    assert poll.args[:2] == (
        "GET",
        "https://env.apps.dynatrace.com/platform/storage/query/v1/query:poll",
    )
    assert poll.kwargs["params"]["request-token"] == "tok"

    session = Mock()
    session.request.side_effect = [
        FakeResponse(202, {"state": "RUNNING", "requestToken": "tok"}),
        FakeResponse(200, {"state": "FAILED"}),
    ]
    with pytest.raises(grail_client.GrailQueryError):
        grail_client.execute_query(session, "https://env", "q")
    assert session.post.call_args.kwargs["params"] == {"request-token": "tok"}


def test_client_errors_never_include_response_bodies():
    session = Mock()
    body = {
        "error": {"code": 403, "message": "secret detail", "details": {"errorType": "FORBIDDEN"}}
    }
    session.request.return_value = FakeResponse(403, body)
    with pytest.raises(grail_client.GrailQueryError) as error:
        grail_client.execute_query(session, "https://env", "q")
    assert str(error.value) == "Grail API returned HTTP 403 (FORBIDDEN)"


def test_platform_url_converts_live_tenants():
    assert grail_input.platform_url("abc.live.dynatrace.com/") == "https://abc.apps.dynatrace.com"
    assert (
        grail_input.platform_url("https://abc.apps.dynatrace.com")
        == "https://abc.apps.dynatrace.com"
    )


def run_input(args, responses, checkpoint=None):
    helper = Mock()
    helper.get_arg.side_effect = args.__getitem__
    helper.get_input_stanza_names.return_value = "grail"
    helper.get_check_point.return_value = checkpoint
    helper._get_proxy_uri.return_value = None
    helper.correlation_id = "test"
    helper.new_event = grail_input.base_mi.BaseModInput.new_event.__get__(helper)
    stream = StringIO()
    writer = EventWriter(stream)
    with (
        patch.object(grail_input.util, "get_ssl_certificate_verification", return_value=True),
        patch.object(grail_input.time, "time", return_value=(NOW + 3 * MINUTE) / 1000),
        patch.object(grail_input.grail_client, "execute_query", side_effect=responses) as execute,
    ):
        grail_input.ModInputdynatrace_grail_metrics.collect_events(helper, writer)
    writer.close()
    events = fromstring(stream.getvalue() or "<stream/>").findall("event")
    return helper, execute, events


ARGS = {
    "dynatrace_account": {
        "username": "https://env.apps.dynatrace.com",
        "password": "token",  # pragma: allowlist secret
    },
    "index": "main",
    "dynatrace_collection_interval": "5mins",
    "dynatrace_grail_classic_set": "1",
    "dynatrace_grail_metric_selectors": "builtin:host.cpu.usage:max\nbuiltin:unknown.metric",
}


def test_input_writes_classic_and_selector_events_and_saves_checkpoints():
    def respond(session, tenant, dql):
        if "dt.host.cpu.usage" in dql:
            return [
                {
                    "dt.entity.host": "HOST-1",
                    "v": [1.0, 2.0, None, 3.0, 4.0],
                    "timeframe": {"start": "2026-12-26T15:55:00Z"},
                }
            ], {}
        if "dt.host.cpu.user" in dql:
            return [
                {
                    "dt.entity.host": "HOST-1",
                    "dt.entity.host.name": "h",
                    "v": [7.5],
                    "timeframe": {"start": "2026-12-26T15:55:00Z"},
                }
            ], {}
        return [], {}

    helper, execute, events = run_input(ARGS, respond)
    sourcetypes = [e.findtext("sourcetype") for e in events]
    v1 = [
        json.loads(e.findtext("data"))
        for e, s in zip(events, sourcetypes)
        if s == "dynatrace:metrics"
    ]
    v2 = [
        json.loads(e.findtext("data"))
        for e, s in zip(events, sourcetypes)
        if s == "dynatrace:metrics_v2"
    ]
    assert [e["timeseriesId"] for e in v1] == ["com.dynatrace.builtin:host.cpu.user"]
    assert float(events[sourcetypes.index("dynatrace:metrics")].findtext("time")) == NOW / 1000
    assert [e["value"] for e in v2] == [1.0, 2.0, 3.0, 4.0]
    assert v2[0]["metric_id"] == "builtin:host.cpu.usage:max"
    assert v2[0]["timestamp"] == NOW - 5 * MINUTE
    # 33 Classic queries (Apdex skipped) plus the failure-rate total, then one selector.
    assert execute.call_count == 33 + 1 + 1
    saved = dict(call.args for call in helper.save_check_point.call_args_list)
    assert saved == {"grail_grail_classic_set_end": NOW, "grail_grail_selectors_end": NOW}
    errors = " ".join(str(c.args[0]) for c in helper.log_error.call_args_list)
    assert "builtin:unknown.metric" in errors


def test_failed_queries_keep_the_checkpoint():
    def fail(session, tenant, dql):
        raise grail_client.GrailQueryError("Grail API returned HTTP 401 (unknown)")

    helper, _, events = run_input(dict(ARGS, dynatrace_grail_metric_selectors=""), fail)
    assert events == []
    helper.save_check_point.assert_not_called()

"""Offline metric selector, response and Splunk event contracts."""

import json
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from defusedxml.ElementTree import fromstring
from splunklib.modularinput import EventWriter

import dynatrace_timeseries_metrics_v2 as metrics_v2
import metrics_util
import util
from util import Endpoint


def test_metrics_v2_xml_time_uses_seconds_and_json_keeps_milliseconds():
    args = {
        "dynatrace_account": {
            "username": "https://tenant.invalid",
            "password": "fixture",  # pragma: allowlist secret
        },
        "index": "test",
        "dynatrace_collection_interval": "5",
        "dynatrace_metric_selectors_v2_textarea": "cpu",
    }
    helper = Mock()
    helper.get_arg.side_effect = args.__getitem__
    helper.new_event = metrics_v2.base_mi.BaseModInput.new_event.__get__(helper)
    timestamps = [1797854400123, 1797854460123]
    series = {"timestamps": timestamps, "values": [0, 1]}
    page = {"resolution": "1m", "result": [{"metricId": "cpu", "data": [series]}]}
    stream = StringIO()
    writer = EventWriter(stream)
    with patch.object(util, "execute_session", side_effect=[[], [page]]):
        metrics_v2.ModInputdynatrace_timeseries_metrics_v2.collect_events(helper, writer)
    writer.close()

    events = fromstring(stream.getvalue()).findall("event")
    assert [json.loads(e.findtext("data"))["timestamp"] for e in events] == timestamps
    assert [float(e.findtext("time")) for e in events] == [1797854400.123, 1797854460.123]


class TestMetricsUtil(unittest.TestCase):
    def test_parse_metric_selectors_from_file(self):
        selectors = metrics_util.parse_metric_selectors_from_file(
            Path(__file__).with_name("metric_selectors.txt")
        )
        self.assertEqual(
            selectors,
            [
                "builtin:host.cpu.usage:max",
                "builtin:host.cpu.usage:fold(max)",
                "builtin:host.cpu.usage:splitBy()",
                'builtin:kubernetes.pods:filter(eq("k8s.cluster.name","preproduction"))'
                ':splitBy("dt.entity.cloud_application"):max',
            ],
        )

    def test_parse_metric_selectors_text_area(self):
        single = "builtin:host.cpu.usage:merge(0):avg"
        parse = metrics_util.parse_metric_selectors_text_area
        self.assertEqual(parse(single), [single])
        self.assertEqual(
            parse("cpu:max,cpu:min\nmemory\n\t:splitBy()\n  :avg\n"),
            ["cpu:max,cpu:min", "memory:splitBy():avg"],
        )
        self.assertEqual(parse(""), [])
        self.assertEqual(
            parse(metrics_util.parse_metric_selector(["cpu", "memory"])), ["cpu", "memory"]
        )

    def test_metric_request_batching(self):
        selectors = ["cpu:max", "memory:avg"]
        tenant = "https://tenant.invalid"
        descriptors = util.prepare_dynatrace_params(
            tenant, Endpoint.METRICS, {"time": 123}, selectors
        )
        self.assertEqual(
            list(descriptors),
            [
                (
                    tenant + "/api/v2/metrics",
                    {
                        "fields": "unit,aggregationTypes",
                        "writtenSince": "123",
                        "metricSelector": "cpu:max,memory:avg",
                    },
                    Endpoint.METRICS,
                ),
            ],
        )
        queries = util.prepare_dynatrace_params(
            tenant, Endpoint.METRICS_QUERY, {"time": 123}, selectors
        )
        self.assertEqual(
            list(queries),
            [
                (
                    tenant + "/api/v2/metrics/query",
                    {"metricSelector": selector, "from": "123"},
                    Endpoint.METRICS_QUERY,
                )
                for selector in selectors
            ],
        )

    def test_metric_response_preserves_metadata(self):
        descriptor = {"metricId": "cpu", "unit": "Percent"}
        collection = {"metrics": [descriptor], "totalCount": 1}
        self.assertEqual(util.parse_dynatrace_response(collection, Endpoint.METRICS), collection)
        self.assertEqual(
            util.parse_dynatrace_response(descriptor, Endpoint.METRIC_DESCRIPTORS), descriptor
        )

    def test_timeseries_keeps_dimensions_resolution_and_nulls(self):
        response = {
            "resolution": "1m",
            "result": [
                {
                    "metricId": "cpu",
                    "data": [
                        {
                            "dimensionMap": {"host": "A"},
                            "timestamps": [1000, 61000],
                            "values": [0, None],
                        },
                        {"dimensionMap": {"host": "B"}, "timestamps": [1000], "values": [2.5]},
                    ],
                }
            ],
        }
        parsed = util.parse_dynatrace_response(response, Endpoint.METRICS_QUERY)
        self.assertEqual(
            list(metrics_util.flatten_and_zip_timeseries(parsed)),
            [
                {"host": "A", "timestamp": 1000, "value": 0, "resolution": "1m"},
                {"host": "A", "timestamp": 61000, "value": None, "resolution": "1m"},
                {"host": "B", "timestamp": 1000, "value": 2.5, "resolution": "1m"},
            ],
        )

    def test_build_event_data_with_and_without_unit(self):
        point = {"host": "A", "timestamp": 1000, "value": None, "resolution": "1m"}
        for unit in ({}, {"unit": "Percent"}):
            with self.subTest(unit=unit):
                event = metrics_util.build_event_data(
                    point.copy(), {"metricId": "cpu", **unit}, "https://tenant.invalid", "cpu:avg"
                )
                self.assertEqual(
                    event,
                    {
                        **point,
                        **unit,
                        "metric_name": "cpu",
                        "metric_selector_used": "cpu:avg",
                        "dynatraceTenant": "https://tenant.invalid",
                    },
                )

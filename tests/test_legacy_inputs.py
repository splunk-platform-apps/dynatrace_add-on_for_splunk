"""Exercise the legacy UCC inputs without contacting a tenant."""

import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import util
from dynatrace_entity import ModInputdynatrace_entity as Entities
from dynatrace_problem import ModInputdynatrace_problem as Problems
from dynatrace_timeseries_metrics import ModInputdynatrace_timeseries_metrics as Metrics
from dynatrace_timeseries_single_metric import (
    ModInputdynatrace_timeseries_single_metric as SingleMetric,
)
from tests.test_entity_details_integration import Helper, Writer


class LegacyInputTests(unittest.TestCase):
    def setUp(self):
        self.helper = Helper(
            {
                "entity_endpoints": ["hosts"],
                "dynatrace_metric": "cpu",
                "aggregation_type": "AVG",
            }
        )
        self.helper.send_http_request = Mock()
        verify = patch.object(util, "get_ssl_certificate_verification", return_value="/test/ca.pem")
        verify.start()
        self.addCleanup(verify.stop)

    def test_http_errors_do_not_expose_body_or_parse_failed_response(self):
        for collector in (Entities, Problems, Metrics, SingleMetric):
            with self.subTest(collector=collector.__name__):
                self.helper.logs.clear()
                response = requests.Response()
                response.status_code = 403
                response.url = "https://tenant.invalid/?token=private"
                response._content = b"private response\nforged log line"
                response.json = Mock(side_effect=AssertionError("parsed failed response"))
                self.helper.send_http_request.return_value = response
                collector.collect_events(self.helper, Writer())
                self.assertTrue(self.helper.logs)
                for message in self.helper.logs:
                    self.assertIn("http_status=403", message)
                    self.assertIn("correlation_id=synthetic-correlation", message)
                    self.assertNotIn("private", message)
                    self.assertNotIn("synthetic-secret", message)
                    self.assertNotIn("\n", message)

    def test_network_error_aborts_poll_without_exposing_url(self):
        self.helper.send_http_request.side_effect = requests.Timeout("private URL")
        with self.assertRaises(requests.RequestException) as caught:
            Metrics.collect_events(self.helper, Writer())
        self.helper.send_http_request.assert_called_once()
        self.assertIn("exception_class=Timeout", str(caught.exception))
        self.assertNotIn("private", str(caught.exception))

    def test_success_preserves_headers_tls_proxy_and_records(self):
        manifest = Path(util.__file__).resolve().parents[1] / "app.manifest"
        version = json.loads(manifest.read_text())["info"]["id"]["version"]
        series = {
            "result": {
                "entities": {"HOST-1": "private host"},
                "timeseriesId": "cpu",
                "aggregationType": "AVG",
                "unit": "Percent",
                "dataPoints": {"HOST-1": [[1704067200000, 42]]},
            }
        }
        for collector, payload, field, expected in [
            (
                Problems,
                {"result": {"problems": [{"id": "private problem"}]}},
                "id",
                "private problem",
            ),
            (Entities, [{"lastSeenTimestamp": 1704067200000}], "timestamp", 1704067200),
            (SingleMetric, series, "hostName", "private host"),
            (Metrics, series, "value", 42),
        ]:
            with self.subTest(collector=collector.__name__):
                self.helper.send_http_request.return_value.json.return_value = payload
                writer = Writer()
                collector.collect_events(self.helper, writer)
                args, kwargs = self.helper.send_http_request.call_args
                self.assertTrue(args[0].startswith("https://synthetic.invalid/api/v1/"))
                self.assertEqual(args[1], "GET")
                self.assertEqual(kwargs["headers"]["version"], "Splunk_TA_Dynatrace " + version)
                self.assertEqual(kwargs["headers"]["Authorization"], "Api-Token synthetic-secret")
                self.assertEqual(kwargs["verify"], "/test/ca.pem")
                self.assertTrue(kwargs["use_proxy"])
                self.assertEqual(json.loads(writer.events[0]["data"])[field], expected)
                self.assertEqual(
                    json.loads(writer.events[-1]["data"]),
                    {"dynatrace_server": "https://synthetic.invalid"},
                )
                self.assertNotIn("private", " ".join(self.helper.logs))

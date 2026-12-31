"""Dynatrace Environment API requests, pagination and opt-in live checks."""

import json
import os
import unittest
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests

import util
from util import Endpoint


TENANT = "https://tenant.invalid"


def response(payload, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(payload).encode()
    return result


class TestUtil(unittest.TestCase):
    def test_find_format_key(self):
        for endpoint in Endpoint:
            for value in (endpoint.params or {}).values():
                with self.subTest(endpoint=endpoint, value=value):
                    expected = value.split("{")[1].split("}")[0] if "{" in value else None
                    self.assertEqual(util.find_format_key(value), expected)

    def test_get_formatted_key_value_pair(self):
        for key, template, params, expected in [
            ("time", "{time}", {"time": "1234"}, "1234"),
            ("name", "test", {}, "test"),
            ("alias", "{name}", {"name": "test"}, "test"),
            ("missing", "{notfound}", {"time": "1234"}, "{notfound}"),
        ]:
            with self.subTest(key=key):
                self.assertEqual(
                    util.get_formatted_key_value_pair(key, template, params), (key, expected)
                )

    def test_format_url_consumes_only_the_path_parameter(self):
        url = TENANT + "/api/v2/entities/{entityId}"
        result = util.format_url_and_pop_path_params(
            Endpoint.ENTITY, url, {"entityId": "HOST-1", "name": "test"}
        )
        self.assertEqual(result, (TENANT + "/api/v2/entities/HOST-1", {"name": "test"}))

    def test_build_url_keeps_metric_transformations(self):
        key = "builtin:host.cpu.usage:merge(0):avg"
        self.assertEqual(
            util.build_url(Endpoint.METRIC_DESCRIPTORS, TENANT, {"metricKey": key}),
            TENANT + "/api/v2/metrics/" + key,
        )

    def test_endpoint_paths(self):
        # Explicit paths keep path regressions visible even if the enum changes.
        paths = {
            Endpoint.METRICS: "/api/v2/metrics",
            Endpoint.METRICS_QUERY: "/api/v2/metrics/query",
            Endpoint.METRIC_DESCRIPTORS: "/api/v2/metrics/id",
            Endpoint.ENTITIES: "/api/v2/entities",
            Endpoint.ENTITY: "/api/v2/entities/id",
            Endpoint.ENTITY_TYPES: "/api/v2/entityTypes/id",
            Endpoint.ENTITY_TYPES_LIST: "/api/v2/entityTypes",
            Endpoint.PROBLEM: "/api/v2/problems/id",
            Endpoint.PROBLEMS: "/api/v2/problems",
            Endpoint.EVENTS: "/api/v2/events",
            Endpoint.SYNTHETIC_LOCATIONS: "/api/v2/synthetic/locations",
            Endpoint.SYNTHETIC_TESTS_ON_DEMAND: "/api/v2/synthetic/executions",
            Endpoint.SYNTHETIC_TEST_ON_DEMAND: "/api/v2/synthetic/executions/id/fullReport",
            Endpoint.SYNTHETIC_MONITORS_HTTP: "/api/v1/synthetic/monitors",
            Endpoint.SYNTHETIC_MONITOR_HTTP: "/api/v1/synthetic/monitors/id",
            Endpoint.SYNTHETIC_MONITOR_HTTP_V2: "/api/v2/synthetic/execution/id",
            Endpoint.SYNTHETIC_MONITOR_ENTITY_V2: "/api/v2/synthetic/execution/id",
            Endpoint.SYNTHETIC_TESTS_RESULTS: "/api/v2/synthetic/tests/results",
        }
        self.assertEqual(set(paths), set(Endpoint))
        for endpoint, path in paths.items():
            with self.subTest(endpoint=endpoint):
                params = {endpoint.url_path_param: "id"} if endpoint.url_path_param else {}
                prepared = util.prepare_dynatrace_params(TENANT, endpoint, params)
                suffixes = [""]
                if endpoint in (
                    Endpoint.SYNTHETIC_MONITOR_HTTP_V2,
                    Endpoint.SYNTHETIC_MONITOR_ENTITY_V2,
                ):
                    suffixes = ["/SUCCESS", "/FAILED"]
                self.assertEqual(
                    [url for url, _, _ in prepared], [TENANT + path + suffix for suffix in suffixes]
                )

    def test_path_ids_are_not_repeated_as_query_parameters(self):
        for endpoint in Endpoint:
            key = endpoint.url_path_param
            if key:
                with self.subTest(endpoint=endpoint):
                    prepared = util.prepare_dynatrace_params(TENANT, endpoint, {key: "id"})
                    for _, query, _ in prepared:
                        self.assertNotIn(key, query)

    def test_prepare_dynatrace_request(self):
        # Expected query names from the Environment API 2.0.0 OpenAPI snapshot.
        cases = [
            (
                Endpoint.ENTITIES,
                {"pageSize": "10", "entitySelector": "HOST"},
                {"from": "1234", "pageSize": "10", "entitySelector": 'type("HOST")'},
            ),
            (Endpoint.ENTITY, {"entityId": "HOST-1"}, {"from": "1234"}),
            (Endpoint.PROBLEMS, {}, {"from": "1234"}),
            (Endpoint.EVENTS, {}, {"from": "1234"}),
            (Endpoint.SYNTHETIC_TESTS_ON_DEMAND, {}, {"schedulingFrom": "1234"}),
            (
                Endpoint.METRICS,
                {"pageSize": "10", "metricSelector": "cpu"},
                {
                    "writtenSince": "1234",
                    "fields": "unit,aggregationTypes",
                    "pageSize": "10",
                    "metricSelector": "cpu",
                },
            ),
            (
                Endpoint.METRICS_QUERY,
                {"metricSelector": "cpu:avg"},
                {"from": "1234", "metricSelector": "cpu:avg"},
            ),
        ]
        with requests.Session() as session:
            session.trust_env = False
            session.headers.update(util.prepare_dynatrace_headers("example"))
            for endpoint, params, expected in cases:
                with self.subTest(endpoint=endpoint):
                    [(url, query, actual)] = util.prepare_dynatrace_params(
                        TENANT, endpoint, {"time": 1234, **params}
                    )
                    self.assertIs(actual, endpoint)
                    request = util.prepare_dynatrace_request(session, url, query)
                    self.assertEqual(request.method, "GET")
                    self.assertEqual(request.headers["Authorization"], "Api-Token example")
                    self.assertEqual(
                        parse_qs(urlsplit(request.url).query, keep_blank_values=True),
                        {name: [value] for name, value in expected.items()},
                    )

    def test_entity_selectors_produce_separate_queries(self):
        prepared = util.prepare_dynatrace_params(TENANT, Endpoint.ENTITIES, {}, ["HOST", "SERVICE"])
        self.assertEqual(
            [params for _, params, _ in prepared],
            [{"entitySelector": 'type("HOST")'}, {"entitySelector": 'type("SERVICE")'}],
        )

    def test_format_metrics_preserves_custom_parameters(self):
        params = {"time": 1234, "pageSize": "10", "metricKey": "cpu:avg"}
        self.assertEqual(
            util.format_params(Endpoint.METRICS, params),
            {
                "writtenSince": "1234",
                "fields": "unit,aggregationTypes",
                "pageSize": "10",
                "metricKey": "cpu:avg",
            },
        )

    @patch.object(util, "datetime")
    def test_collection_time_windows(self, clock):
        clock.now.return_value = datetime(2024, 1, 1, 0, 5, tzinfo=timezone.utc)
        midnight_ms = 1704067200000
        self.assertEqual(util.get_from_time(5), midnight_ms)
        self.assertEqual(util.calculate_utc_start_timestamp(5), midnight_ms)
        self.assertEqual(util.get_from_time_utc(5), midnight_ms)
        self.assertEqual(util.default_time(), {"written_since": "1704067440.0"})
        for args, _ in clock.now.call_args_list:
            self.assertEqual(args, (timezone.utc,))
        clock.utcnow.assert_not_called()

    def test_get_dynatrace_data_paging(self):
        pages = [
            response({"events": [{"eventId": "a"}], "nextPageKey": "p+2="}),
            response({"events": [{"eventId": "b"}], "nextPageKey": "p3"}),
            response({"events": [{"eventId": "c"}], "nextPageKey": None}),
        ]
        queries = []

        def send(request, **settings):
            # Pagination mutates the same PreparedRequest, so snapshot each query here.
            queries.append(parse_qs(urlsplit(request.url).query))
            return pages.pop(0)

        with patch.object(requests.Session, "send", side_effect=send):
            events = list(
                util.execute_session(
                    Endpoint.EVENTS, TENANT, "example", {"time": 1234}, verify=True
                )
            )
        self.assertEqual(events, [{"eventId": "a"}, {"eventId": "b"}, {"eventId": "c"}])
        self.assertEqual(
            queries,
            [
                {"from": ["1234"]},
                {"nextPageKey": ["p+2="]},
                {"nextPageKey": ["p3"]},
            ],
        )

    def test_get_dynatrace_data(self):
        cases = [
            (Endpoint.ENTITIES, {"entities": [{"entityId": "HOST-1"}]}, [[{"entityId": "HOST-1"}]]),
            (Endpoint.PROBLEMS, {"problems": [{"problemId": "P1"}]}, [[{"problemId": "P1"}]]),
            (Endpoint.PROBLEM, {"problemId": "P1"}, [{"problemId": "P1"}]),
            (Endpoint.SYNTHETIC_LOCATIONS, {"locations": [{"id": "L1"}]}, [[{"id": "L1"}]]),
            (Endpoint.EVENTS, {"events": []}, []),
        ]
        with requests.Session() as session:
            session.trust_env = False
            for endpoint, payload, expected in cases:
                with self.subTest(endpoint=endpoint):
                    params = {"problemId": "P1"} if endpoint == Endpoint.PROBLEM else {}
                    prepared = util.prepare_dynatrace_params(TENANT, endpoint, params)
                    with patch.object(session, "send", return_value=response(payload)) as send:
                        actual = list(util.get_dynatrace_data(session, prepared, verify=True))
                    send.assert_called_once()
                    self.assertEqual(actual, expected)

    def test_failed_page_stops_pagination(self):
        pages = [
            response({"events": [{"eventId": "a"}], "nextPageKey": "p2"}),
            response({"error": "unavailable", "nextPageKey": "p3"}, status=503),
        ]
        with patch.object(requests.Session, "send", side_effect=pages) as send:
            events = list(util.execute_session(Endpoint.EVENTS, TENANT, "example", {}, verify=True))
        self.assertEqual(events, [{"eventId": "a"}])
        self.assertEqual(send.call_count, 2)


@unittest.skipUnless(os.getenv("DYNATRACE_TEST_LIVE") == "1", "requires a live Dynatrace tenant")
class TestLiveDynatrace(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Keep test credentials outside the generated app.
        path = Path(__file__).resolve().parents[1] / "package" / "secrets.env"
        secrets = dict(
            line.split("=", 1)
            for line in path.read_text().splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
        cls.tenant = secrets["dynatrace_tenant"].strip()
        cls.token = secrets["dynatrace_api_token"].strip()

    def check_session(self, endpoints, params, selectors=None):
        # Empty windows are valid. Fail on reported HTTP errors, not on zero records.
        helper = Mock(correlation_id="live-test")
        helper._get_proxy_uri.return_value = None
        helper.get_global_setting.return_value = None
        for record in util.execute_session(
            endpoints, self.tenant, self.token, params, selectors, opt_helper=helper
        ):
            self.assertIsInstance(record, dict)
        helper.log_error.assert_not_called()

    def test_live_endpoints(self):
        monitors = Endpoint.SYNTHETIC_MONITORS_HTTP
        for endpoints in [
            (Endpoint.ENTITIES, Endpoint.ENTITY),
            Endpoint.PROBLEMS,
            (Endpoint.PROBLEMS, Endpoint.PROBLEM),
            (monitors, Endpoint.SYNTHETIC_MONITOR_HTTP),
            (monitors, Endpoint.SYNTHETIC_MONITOR_ENTITY_V2),
            Endpoint.SYNTHETIC_LOCATIONS,
            Endpoint.SYNTHETIC_TESTS_ON_DEMAND,
            Endpoint.EVENTS,
        ]:
            with self.subTest(endpoints=endpoints):
                main, _ = util.parse_endpoints(endpoints)
                self.check_session(endpoints, {"time": util.get_from_time()} if main.params else {})

    def test_live_metrics(self):
        selectors = [
            "builtin:host.cpu.iowait",
            "builtin:synthetic.http.dns.geo",
            "builtin:synthetic.http.request.tlsHandshakeTime.geo",
            "builtin:host.cpu.idle",
            "builtin:host.cpu.user",
        ]
        self.check_session(Endpoint.METRICS, {}, selectors)
        self.check_session(Endpoint.METRICS_QUERY, {"time": util.get_from_time(2)}, selectors)

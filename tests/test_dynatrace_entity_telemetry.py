import importlib
import os
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

import requests


BIN_PATH = (
    Path(os.environ["DYNATRACE_TEST_APP"])
    if os.environ.get("DYNATRACE_TEST_APP")
    else Path(__file__).resolve().parents[1] / "package"
) / "bin"
if str(BIN_PATH) not in sys.path:
    sys.path.insert(0, str(BIN_PATH))

telemetry = importlib.import_module("dynatrace_entity_telemetry")
util = importlib.import_module("util")


class FakeHelper:
    def __init__(self):
        self.correlation_id = "safe-correlation"
        self.debug_messages = []
        self.info_messages = []
        self.warning_messages = []
        self.error_messages = []

    def log_info(self, message):
        self.info_messages.append(message)

    def log_warning(self, message):
        self.warning_messages.append(message)

    def log_error(self, message):
        self.error_messages.append(message)

    def log_debug(self, message):
        self.debug_messages.append(message)


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.content = requests.models.complexjson.dumps(payload).encode("utf-8")
        self.text = self.content.decode("utf-8")

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            error = requests.exceptions.HTTPError("sensitive exception text")
            error.response = self
            raise error


class TestEntityDetailsTelemetry(unittest.TestCase):
    def make_telemetry(self, entity_types=("HOST",), clock=lambda: 0.0):
        helper = FakeHelper()
        recorder = telemetry.EntityDetailsTelemetry(
            helper=helper,
            correlation_id="safe-correlation",
            selected_entity_types=entity_types,
            schedule_seconds=900,
            lookback_minutes=15,
            clock=clock,
        )
        return helper, recorder

    def test_safe_error_omits_url_query_body_identifier_and_exception_text(self):
        message = telemetry.safe_api_error_message(
            correlation_id="safe-correlation",
            stage="detail",
            entity_type="HOST",
            status_code=429,
            duration_ms=125.25,
            response_bytes=4096,
            exception_class="HTTPError",
        )

        self.assertIn("http_status=429", message)
        self.assertIn("exception_class=HTTPError", message)
        for secret in (
            "tenant.example",
            "Api-Token",
            "HOST-SECRET",
            "nextPageKey",
            "sensitive exception text",
        ):
            self.assertNotIn(secret, message)

    def test_request_errors_are_aggregated_and_logged_once_per_type_and_stage(self):
        helper, recorder = self.make_telemetry()

        for _ in range(3):
            recorder.send(
                lambda: FakeResponse({"error": "sensitive body"}, 429),
                telemetry.REQUEST_DETAIL,
                "HOST",
            )

        detail = recorder.stats["HOST"].requests[telemetry.REQUEST_DETAIL]
        self.assertEqual(3, detail.requests)
        self.assertEqual(3, detail.failures)
        self.assertEqual(3, detail.status_429)
        self.assertEqual(1, len(helper.error_messages))
        self.assertNotIn("sensitive body", helper.error_messages[0])

    def test_uninstrumented_api_error_fallback_omits_url_and_response_body(self):
        helper = FakeHelper()
        prepared = requests.PreparedRequest()
        prepared.prepare_url(
            "https://tenant.example/api/v2/entities/HOST-SECRET",
            {"nextPageKey": "SECRET-CURSOR"},
        )

        class ErrorSession:
            def send(self, _request, **_settings):
                return FakeResponse({"error": "sensitive response body"}, 404)

        records = list(
            util._get_dynatrace_data(
                ErrorSession(),
                prepared,
                {},
                helper,
                request_kind=telemetry.REQUEST_DETAIL,
                entity_type="HOST",
            )
        )

        self.assertEqual([], records)
        self.assertEqual(1, len(helper.error_messages))
        error_message = helper.error_messages[0]
        self.assertIn("http_status=404", error_message)
        for secret in (
            "tenant.example",
            "HOST-SECRET",
            "SECRET-CURSOR",
            "sensitive response body",
            "sensitive exception text",
        ):
            self.assertNotIn(secret, error_message)

    def test_type_and_run_summaries_are_flat_small_and_arithmetically_correct(self):
        helper, recorder = self.make_telemetry()
        list_response = FakeResponse(
            {"totalCount": 1, "entities": [{"entityId": "SECRET", "type": "HOST"}]}
        )
        recorder.send(lambda: list_response, telemetry.REQUEST_LIST, "HOST")
        recorder.observe_response(telemetry.REQUEST_LIST, "HOST", list_response.json())
        descriptor_response = FakeResponse({"properties": [{"id": "secret"}]})
        recorder.send(lambda: descriptor_response, telemetry.REQUEST_DESCRIPTOR, "HOST")
        recorder.observe_response(telemetry.REQUEST_DESCRIPTOR, "HOST", descriptor_response.json())
        recorder.record_detail_attempt("HOST")
        recorder.send(
            lambda: FakeResponse({"entityId": "SECRET", "type": "HOST"}),
            telemetry.REQUEST_DETAIL,
            "HOST",
        )
        recorder.record_event("HOST", 2048, 1.0, 2.0, 3.0)

        recorder.finish()

        self.assertEqual(2, len(helper.info_messages))
        type_summary, run_summary = helper.info_messages
        self.assertIn("status=complete", type_summary)
        self.assertIn("list_items=1", type_summary)
        self.assertIn("detail_successes=1", type_summary)
        self.assertIn("events_written=1", run_summary)
        self.assertLess(len(type_summary.encode("utf-8")), 2048)
        self.assertLess(len(run_summary.encode("utf-8")), 2048)
        self.assertEqual([], helper.warning_messages)
        self.assertNotIn("SECRET", " ".join(helper.info_messages))
        self.assertNotIn("secret", " ".join(helper.info_messages))

    def test_large_events_and_count_mismatches_emit_one_aggregate_warning(self):
        helper, recorder = self.make_telemetry()
        response = FakeResponse(
            {
                "totalCount": 2,
                "entities": [{"entityId": "SECRET", "type": "HOST"}],
            }
        )
        recorder.send(lambda: response, telemetry.REQUEST_LIST, "HOST")
        recorder.observe_response(telemetry.REQUEST_LIST, "HOST", response.json())
        recorder.record_event("HOST", telemetry.LARGE_EVENT_BYTES + 1, 0, 0, 0)

        recorder.finish()

        self.assertEqual(1, len(helper.warning_messages))
        warning = helper.warning_messages[0]
        self.assertIn("pagination_incomplete", warning)
        self.assertIn("detail_attempt_mismatch", warning)
        self.assertIn("event_count_mismatch", warning)
        self.assertIn("large_event", warning)

    def test_large_event_advisory_preserves_complete_type_and_run_status(self):
        for diagnostics in (False, True):
            with self.subTest(diagnostics=diagnostics):
                helper, recorder = self.make_telemetry()
                recorder.diagnostics = diagnostics
                for kind, payload in (
                    (
                        telemetry.REQUEST_LIST,
                        {"totalCount": 1, "entities": [{"entityId": "SECRET", "type": "HOST"}]},
                    ),
                    (telemetry.REQUEST_DESCRIPTOR, {"properties": []}),
                    (telemetry.REQUEST_DETAIL, {"entityId": "SECRET", "type": "HOST"}),
                ):
                    response = FakeResponse(payload)
                    recorder.send(lambda: response, kind, "HOST")
                    recorder.observe_response(kind, "HOST", payload)
                recorder.record_detail_attempt("HOST")
                recorder.record_event("HOST", telemetry.LARGE_EVENT_BYTES + 1, 0, 0, 0)
                recorder.finish()

                summaries = [
                    dict(part.split("=", 1) for part in message.split())
                    for message in helper.info_messages
                    if "_summary " in message
                ]
                self.assertEqual(2, len(summaries))
                for summary in summaries:
                    self.assertEqual("complete", summary["status"])
                    self.assertEqual("1", summary["events_written"])
                    self.assertEqual("1", summary["large_events"])
                self.assertEqual("1", summaries[-1]["completed_types"])
                self.assertEqual([], helper.error_messages)
                self.assertEqual(1, len(helper.warning_messages))
                self.assertIn("reasons=large_event ", helper.warning_messages[0])
                self.assertIn("large_events=1", helper.warning_messages[0])
                self.assertNotIn("SECRET", " ".join(helper.info_messages + helper.warning_messages))

    def test_size_advisory_does_not_mask_empty_mismatch_or_failure_status(self):
        complete = telemetry.EntityStats(
            list_items=1,
            total_count=1,
            detail_attempts=1,
            events_written=1,
            requests={
                telemetry.REQUEST_LIST: telemetry.RequestStats(requests=1, successes=1),
                telemetry.REQUEST_DESCRIPTOR: telemetry.RequestStats(requests=1, successes=1),
                telemetry.REQUEST_DETAIL: telemetry.RequestStats(requests=1, successes=1),
            },
        )
        # Pure status evaluation must not mutate either input snapshot or counters.
        for large_events in (0, 1):
            advisory = ("large_event",) if large_events else ()
            for state, status, reasons in (
                (complete, "complete", ()),
                (telemetry.EntityStats(total_count=0), "empty", ()),
                (replace(complete, total_count=2), "partial", ("pagination_incomplete",)),
                (replace(complete, detail_attempts=0), "partial", ("detail_attempt_mismatch",)),
                (replace(complete, events_written=0), "partial", ("event_count_mismatch",)),
                (replace(complete, processing_failures=1), "partial", ("request_failure",)),
                *(
                    (
                        replace(
                            complete,
                            requests=dict(
                                complete.requests,
                                **{kind: replace(complete.requests[kind], failures=1)},
                            ),
                        ),
                        "partial",
                        ("request_failure",),
                    )
                    for kind in complete.requests
                ),
                (
                    replace(
                        complete,
                        requests=dict(
                            complete.requests,
                            **{telemetry.REQUEST_DESCRIPTOR: telemetry.RequestStats()},
                        ),
                    ),
                    "partial",
                    ("descriptor_missing",),
                ),
            ):
                with self.subTest(large_events=large_events, status=status, reasons=reasons):
                    snapshot = replace(state, large_events=large_events)
                    before = repr(snapshot)
                    self.assertEqual(
                        (status, reasons + advisory), telemetry._entity_status(snapshot)
                    )
                    self.assertEqual(before, repr(snapshot))

    def test_memory_shape_is_bounded_after_one_hundred_thousand_events(self):
        _helper, recorder = self.make_telemetry()

        for _ in range(100_000):
            recorder.record_event("HOST", 256, 0.01, 0.01, 0.01)

        self.assertEqual(("HOST",), tuple(recorder.stats.keys()))
        host = recorder.stats["HOST"]
        self.assertEqual(100_000, host.events_written)
        self.assertFalse(any(isinstance(value, list) for value in vars(host).values()))

    def test_watchdog_thresholds_are_deterministic_and_rate_limited(self):
        state = telemetry.WatchdogState()
        stalled = telemetry.WatchdogSnapshot(
            elapsed_seconds=61,
            schedule_seconds=300,
            current_stage="detail",
            entity_type="HOST",
            stalled_seconds=61,
            requests=10,
            events_written=9,
        )
        actions, state = telemetry.watchdog_actions(stalled, state)
        self.assertEqual((("warning", "dynatrace_entity_details_stage_stall"),), actions)

        warning = telemetry.WatchdogSnapshot(
            elapsed_seconds=240,
            schedule_seconds=300,
            current_stage="detail",
            entity_type="HOST",
            stalled_seconds=0,
            requests=20,
            events_written=19,
        )
        actions, state = telemetry.watchdog_actions(warning, state)
        self.assertEqual((("warning", "dynatrace_entity_details_schedule_warning"),), actions)

        overrun = telemetry.WatchdogSnapshot(
            elapsed_seconds=300,
            schedule_seconds=300,
            current_stage="detail",
            entity_type="HOST",
            stalled_seconds=0,
            requests=30,
            events_written=29,
        )
        actions, state = telemetry.watchdog_actions(overrun, state)
        self.assertEqual(
            (
                ("info", "dynatrace_entity_details_heartbeat"),
                ("warning", "dynatrace_entity_details_schedule_overrun"),
            ),
            actions,
        )
        self.assertEqual((), telemetry.watchdog_actions(overrun, state)[0])

    def test_finish_emits_schedule_thresholds_crossed_between_watchdog_polls(self):
        now = [0.0]
        helper = FakeHelper()
        recorder = telemetry.EntityDetailsTelemetry(
            helper=helper,
            correlation_id="safe-correlation",
            selected_entity_types=("HOST",),
            schedule_seconds=300,
            lookback_minutes=15,
            clock=lambda: now[0],
        )
        now[0] = 301.0

        recorder.finish()

        self.assertTrue(
            any(
                "event=dynatrace_entity_details_schedule_warning" in message
                for message in helper.warning_messages
            )
        )
        self.assertTrue(
            any(
                "event=dynatrace_entity_details_schedule_overrun" in message
                for message in helper.warning_messages
            )
        )

    def test_actual_session_path_counts_two_pages_descriptors_and_details(self):
        actual_session = util.requests.Session

        class FakeSession:
            def __init__(self):
                self.headers = {}

            def __enter__(self):
                return self

            def __exit__(self, _type, _value, _traceback):
                return False

            def prepare_request(self, request):
                return actual_session().prepare_request(request)

            def merge_environment_settings(self, *_args, **_kwargs):
                return {}

            def send(self, prepared_request, **_settings):
                parsed = urlparse(prepared_request.url)
                if parsed.path.endswith("/api/v2/entities"):
                    if "nextPageKey=page-2" in parsed.query:
                        return FakeResponse(
                            {
                                "totalCount": 2,
                                "entities": [{"entityId": "HOST-2", "type": "HOST"}],
                            }
                        )
                    return FakeResponse(
                        {
                            "totalCount": 2,
                            "entities": [{"entityId": "HOST-1", "type": "HOST"}],
                            "nextPageKey": "page-2",
                        }
                    )
                if "/api/v2/entityTypes/" in parsed.path:
                    return FakeResponse({"properties": [{"id": "example"}]})
                if "/api/v2/entities/" in parsed.path:
                    return FakeResponse({"entityId": "DETAIL", "type": "HOST"})
                raise AssertionError("Unexpected request")

        _helper, recorder = self.make_telemetry()
        with mock.patch.object(util.requests, "Session", FakeSession):
            records = list(
                util.execute_session(
                    (util.Endpoint.ENTITIES, util.Endpoint.ENTITY),
                    "https://tenant.invalid",
                    "token-not-logged",
                    {"time": 1},
                    extra_params=["HOST"],
                    verify=True,
                    entity_telemetry=recorder,
                )
            )

        self.assertEqual(2, len(records))
        host = recorder.stats["HOST"]
        self.assertEqual(2, host.list_pages)
        self.assertEqual(2, host.list_items)
        self.assertEqual(2, host.requests[telemetry.REQUEST_LIST].requests)
        self.assertEqual(2, host.requests[telemetry.REQUEST_DESCRIPTOR].requests)
        self.assertEqual(2, host.detail_attempts)
        self.assertEqual(2, host.requests[telemetry.REQUEST_DETAIL].requests)


if __name__ == "__main__":
    unittest.main()

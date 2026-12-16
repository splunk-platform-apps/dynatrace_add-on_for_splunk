import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlparse

import requests
from requests import PreparedRequest, Response


BIN_DIR = (Path(os.environ["DYNATRACE_TEST_APP"]) if os.environ.get("DYNATRACE_TEST_APP")
           else Path(__file__).resolve().parents[1] / "package") / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

from tests.benchmarks import entity_details_profile as profile  # noqa: E402
import util  # noqa: E402


def response(payload, status_code=200):
    result = Response()
    result.status_code = status_code
    result._content = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return result


class DynatraceEntityProfileTests(unittest.TestCase):
    def test_profile_environment_is_explicit_and_schedule_is_bounded(self):
        self.assertFalse(profile.profiling_enabled({}))
        self.assertTrue(
            profile.profiling_enabled(
                {profile.PROFILE_ENVIRONMENT_VARIABLE: "true"}
            )
        )
        self.assertEqual(
            300,
            profile.profile_schedule_seconds(
                {profile.PROFILE_SCHEDULE_ENVIRONMENT_VARIABLE: "300"}
            ),
        )
        self.assertEqual(
            0,
            profile.profile_schedule_seconds(
                {profile.PROFILE_SCHEDULE_ENVIRONMENT_VARIABLE: "60"}
            ),
        )

    def test_non_secret_local_control_enables_profile_without_restart(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            control_path = Path(temporary_directory) / "profile.conf"
            control_path.write_text(
                "[profile]\n"
                "enabled = true\n"
                "schedule_seconds = 900\n"
                "legacy_enabled = true\n"
                "legacy_util = /private/tmp/canonical-2.1.6/util.py\n",
                encoding="utf-8",
            )
            control = profile.load_profile_control(control_path)

        self.assertTrue(profile.profiling_enabled({}, control))
        self.assertEqual(900, profile.profile_schedule_seconds({}, control))
        self.assertTrue(profile.legacy_profiling_enabled({}, control))
        self.assertEqual(
            "/private/tmp/canonical-2.1.6/util.py",
            profile.legacy_util_path({}, control),
        )
        self.assertNotIn("token", json.dumps(control))

    def test_classifies_only_templated_entity_request_classes(self):
        self.assertEqual(
            (profile.REQUEST_LIST, "HOST"),
            profile.classify_request_url(
                "https://tenant.invalid/api/v2/entities?"
                "entitySelector=type%28%22HOST%22%29&from=1",
                None,
            ),
        )
        self.assertEqual(
            (profile.REQUEST_DESCRIPTOR, "SERVICE"),
            profile.classify_request_url(
                "https://tenant.invalid/api/v2/entityTypes/SERVICE", "HOST"
            ),
        )
        self.assertEqual(
            (profile.REQUEST_DETAIL, "SERVICE"),
            profile.classify_request_url(
                "https://tenant.invalid/api/v2/entities/SERVICE-SECRET-ID?from=1",
                "SERVICE",
            ),
        )
        self.assertIsNone(
            profile.classify_request_url(
                "https://tenant.invalid/api/v2/problems", "SERVICE"
            )
        )

    def test_recorder_keeps_aggregate_inputs_without_http_metadata(self):
        recorder = profile.RequestProfileRecorder()
        result = recorder.send(
            lambda: response({"entities": [{"entityId": "HOST-SECRET"}]}),
            profile.REQUEST_LIST,
            "HOST",
        )

        self.assertEqual(200, result.status_code)
        observation = recorder.observations[0]
        self.assertEqual("HOST", observation.entity_type)
        self.assertEqual(1, observation.result_items)
        self.assertFalse(observation.proxy_used)
        self.assertFalse(hasattr(observation, "url"))
        self.assertFalse(hasattr(observation, "entity_id"))
        self.assertFalse(hasattr(observation, "response_body"))

    def test_recorder_records_failed_transport_without_exception_text(self):
        recorder = profile.RequestProfileRecorder()

        def fail():
            raise RuntimeError("tenant-token-and-url-must-not-be-retained")

        with self.assertRaises(RuntimeError):
            recorder.send(fail, profile.REQUEST_DETAIL, "SERVICE")

        observation = recorder.observations[0]
        self.assertEqual(0, observation.status_code)
        self.assertEqual(0, observation.response_bytes)
        self.assertFalse(observation.successful)
        self.assertNotIn("token", repr(observation))

    def test_safe_report_groups_requests_and_rejects_unbounded_labels(self):
        observations = (
            profile.RequestObservation("HOST", "list", 1.0, 200, 100, 2, True),
            profile.RequestObservation("HOST", "detail", 2.0, 200, 200, 1, True),
            profile.RequestObservation("HOST", "detail", 6.0, 500, 50, 0, False),
        )
        report = profile.safe_profile_report(
            source="canonical-2.1.8",
            selection="configured",
            lookback_minutes=5,
            schedule_seconds=300,
            event_count=1,
            run_duration_ms=10.0,
            observations=observations,
        )

        self.assertEqual(3, report["request_count"])
        self.assertEqual(1, report["error_count"])
        host_detail = next(
            group
            for group in report["groups"]
            if group["request_kind"] == "detail"
        )
        self.assertEqual(0, host_detail["proxied_requests"])
        serialized = profile.safe_profile_log_message("correlation", report)
        self.assertNotIn("tenant.invalid", serialized)
        self.assertNotIn("HOST-SECRET", serialized)
        with self.assertRaises(ValueError):
            profile.safe_profile_report(
                source="https://tenant.invalid",
                selection="configured",
                lookback_minutes=5,
                schedule_seconds=300,
                event_count=0,
                run_duration_ms=0,
                observations=(),
            )

    def test_session_wrapper_classifies_and_restores_send(self):
        recorder = profile.RequestProfileRecorder()
        actual_send = requests.sessions.Session.send

        def fake_send(_session, _request, **_kwargs):
            return response({"entities": []})

        requests.sessions.Session.send = fake_send
        try:
            before_wrapper = requests.sessions.Session.send
            prepared = PreparedRequest()
            prepared.prepare_url(
                "https://tenant.invalid/api/v2/entities",
                {"entitySelector": 'type("HOST")'},
            )
            with profile.profile_requests_session(requests, recorder):
                requests.Session().send(prepared)
                self.assertIsNot(before_wrapper, requests.sessions.Session.send)
            self.assertIs(before_wrapper, requests.sessions.Session.send)
        finally:
            requests.sessions.Session.send = actual_send

        self.assertEqual(1, len(recorder.observations))
        self.assertEqual("HOST", recorder.observations[0].entity_type)

    def test_execute_session_profiles_every_list_descriptor_and_detail_request(self):
        class FakeSession(requests.sessions.Session):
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
                        return response(
                            {
                                "entities": [
                                    {"entityId": "HOST-2", "type": "HOST"}
                                ]
                            }
                        )
                    return response(
                        {
                            "entities": [
                                {"entityId": "HOST-1", "type": "HOST"}
                            ],
                            "nextPageKey": "page-2",
                        }
                    )
                if "/api/v2/entityTypes/" in parsed.path:
                    return response({"properties": [{"id": "example"}]})
                if "/api/v2/entities/" in parsed.path:
                    return response({"entityId": "DETAIL", "type": "HOST"})
                raise AssertionError("Unexpected request class")

        recorder = profile.RequestProfileRecorder()
        actual_session = util.requests.Session
        util.requests.Session = FakeSession
        try:
            original_send = FakeSession.send
            def laboratory_send(session, request, **settings):
                return recorder.send(
                    lambda: original_send(session, request, **settings),
                    *profile.classify_request_url(request.url, recorder.current_entity_type),
                )
            FakeSession.send = laboratory_send
            records = list(util.execute_session(
                (util.Endpoint.ENTITIES, util.Endpoint.ENTITY),
                "https://tenant.invalid", "token-not-logged", {"time": 1},
                extra_params=["HOST"], verify=True,
            ))
        finally:
            FakeSession.send = original_send
            util.requests.Session = actual_session

        self.assertEqual(2, len(records))
        summaries = {
            summary.request_kind: summary
            for summary in profile.summarize_observations(recorder.observations)
        }
        self.assertEqual(2, summaries[profile.REQUEST_LIST].requests)
        self.assertEqual(2, summaries[profile.REQUEST_DESCRIPTOR].requests)
        self.assertEqual(2, summaries[profile.REQUEST_DETAIL].requests)
        self.assertEqual(2, summaries[profile.REQUEST_LIST].result_items)


if __name__ == "__main__":
    unittest.main()

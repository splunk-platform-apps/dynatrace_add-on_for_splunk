"""Production defaults, opt-in measurement, privacy and collection parity."""

import configparser
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import dynatrace_api_v2 as modinput
import dynatrace_entity_collector as collector_module
import dynatrace_entity_scaling_telemetry as scaling
import dynatrace_entity_telemetry as legacy
import dynatrace_entity_transport as transport_module
from dynatrace_entity_plan import CollectionError, Policy, PREFIX, RequestSpec, policy_from_values
from dynatrace_entity_collector import EntityCollector
from dynatrace_entity_transport import HttpResult, Observation, HttpTransport, TransportConfig
from tests.entity_details_synthetic import MemoryTransport, NOW_MS, TYPES, body_for, entity
from tests.test_dynatrace_entity_telemetry import FakeHelper, FakeResponse
from tests.test_entity_details_integration import Helper, Writer

ROOT = Path(__file__).resolve().parents[1]


def fields(message):
    return dict(item.split("=", 1) for item in message.split())


class ProductionLoggingTests(unittest.TestCase):
    def test_entity_details_parsing_preserves_complete_json_only(self):
        app = Path(os.environ.get("DYNATRACE_TEST_APP", ROOT / "package"))
        props = configparser.ConfigParser(interpolation=None)
        self.assertEqual(
            [str(app / "default/props.conf")], props.read(str(app / "default/props.conf"))
        )
        self.assertIn("dynatrace:entity_details", props)
        # Do not alter timestamping, line merging or extraction as part of this fix.
        self.assertEqual({"truncate": "0"}, dict(props["dynatrace:entity_details"]))

    def test_default_off_explicit_true_false_and_rejected_values(self):
        for value in (None, "", "false", False):
            self.assertFalse(policy_from_values({PREFIX + "diagnostics": value}).diagnostics)
        for value in ("true", True):
            self.assertTrue(policy_from_values({PREFIX + "diagnostics": value}).diagnostics)
        self.assertFalse(policy_from_values({}).diagnostics)
        for value in ("yes", "debug", "1", 1, [], "secret"):
            with self.subTest(value=value), self.assertRaises(CollectionError):
                policy_from_values({PREFIX + "diagnostics": value})
        with self.assertRaises(CollectionError):
            Policy(diagnostics="false")

    def test_scaling_default_skips_cpu_rss_histograms_and_optional_aggregates(self):
        helper = Helper()
        observation = Observation("detail", "HOST", 200, "ok", 17, 7, 10, 900, 4)
        with (
            patch.object(scaling.time, "process_time", side_effect=AssertionError("CPU sampled")),
            patch.object(scaling, "peak_rss_bytes", side_effect=AssertionError("RSS sampled")),
            patch.object(scaling, "latency_p95", side_effect=AssertionError("histogram used")),
        ):
            recorder = scaling.ScalingTelemetry(helper, "safe", ("HOST",), Policy())
            recorder.observe(HttpResult(b"{}", (observation,)))
            recorder.written("HOST", 123, 1, 2, 3)
            recorder.finish()
        self.assertEqual({}, recorder.histograms)
        self.assertFalse(scaling.DIAGNOSTIC_FIELDS & recorder.rows["HOST"].keys())
        self.assertFalse(scaling.DIAGNOSTIC_FIELDS & recorder.report.keys())
        self.assertEqual(1, recorder.report["events_written"])
        self.assertEqual(1, recorder.report["requests"])
        self.assertFalse(any("_diagnostics " in line for line in helper.logs))

    def test_scaling_diagnostics_are_separate_bounded_aggregates(self):
        for enabled in (False, True):
            self.assertEqual((), scaling.summary_fields({"unexpected_field": "SECRET"}, enabled))
        helper = Helper()
        recorder = scaling.ScalingTelemetry(helper, "safe", ("HOST",), Policy(diagnostics=True))
        recorder.observe(
            HttpResult(b"{}", (Observation("detail", "HOST", 200, "ok", 17, 7, 10, 900, 4),))
        )
        recorder.written("HOST", 123, 1, 2, 3)
        recorder.finish(active_high_water=2)
        parsed = [fields(line) for line in helper.logs]
        diagnostic = next(v for v in parsed if v["event"].endswith("type_diagnostics"))
        self.assertEqual("17", diagnostic["http_total_ms"])
        self.assertEqual("50", diagnostic["http_p95_bucket_upper_ms"])
        self.assertEqual("123", diagnostic["serialized_bytes"])
        self.assertEqual(2, sum(v["event"].endswith("_diagnostics") for v in parsed))
        for value in parsed:
            if value["event"].endswith("_summary"):
                self.assertFalse(scaling.DIAGNOSTIC_FIELDS & value.keys())
        self.assertEqual(2, recorder.report["active_requests_high_water"])

    def test_writer_does_not_sample_performance_clock_when_off(self):
        record = entity("HOST", 0)
        off_writer, on_writer = Writer(), Writer()
        off, on = Mock(), Mock()
        with patch.object(modinput.time, "perf_counter", side_effect=AssertionError("timer used")):
            modinput.write_entity_records(Helper(), off_writer, (record,), "synthetic", off)
        with patch.object(modinput.time, "perf_counter", side_effect=(1, 2, 3, 4)) as timer:
            modinput.write_entity_records(
                Helper(), on_writer, (record,), "synthetic", on, diagnostics=True
            )
        self.assertEqual(off_writer.events, on_writer.events)
        self.assertEqual((0, 0, 0), off.call_args.args[2:])
        self.assertEqual((1000, 1000, 1000), on.call_args.args[2:])
        self.assertEqual(4, timer.call_count)

    def test_collector_default_skips_decode_clock_and_queue_measurements(self):
        policy = Policy(mode="parallel_single")
        transport = MemoryTransport(policy)
        no_timing = SimpleNamespace(monotonic=Mock(side_effect=AssertionError("decode timer used")))
        with patch.object(collector_module, "time", no_timing):
            with EntityCollector(transport, policy, ("HOST",), NOW_MS) as collector:
                for record in collector.records():
                    collector.telemetry.written(record["type"], 100)
        self.assertEqual("complete", collector.telemetry.report["status"])
        self.assertEqual(0, collector.telemetry.pending_high_water)
        self.assertEqual(0, collector.telemetry.result_bytes_high_water)
        self.assertNotIn("decode_ms", collector.telemetry.rows["HOST"])

    def test_http_optional_clocks_are_gated_but_deadline_clocks_remain(self):
        measurements = []
        for enabled in (False, True):
            clock = Mock(side_effect=(n / 1000 for n in range(100)))
            test_time = SimpleNamespace(monotonic=clock, time=time.time)
            policy = Policy(mode="parallel_single", diagnostics=enabled)
            client = HttpTransport(TransportConfig("https://synthetic.invalid", "secret"), policy)
            session = Mock()
            session.prepare_request.return_value.url = "https://synthetic.invalid/test"
            session.send.return_value.status_code = 200
            with (
                patch.object(transport_module, "time", test_time),
                patch.object(client, "_session", return_value=session),
                patch.object(transport_module, "_body", return_value=b"{}"),
            ):
                result = client.fetch(RequestSpec(0, "detail", "HOST", "/test"))
            self.assertIsNone(result.error)
            self.assertEqual(b"{}", result.body)
            self.assertEqual(1, client.admission.requests)
            self.assertEqual(0, client.admission.active)
            self.assertEqual(int(enabled), client.admission.high_water)
            observation = result.observations[0]
            self.assertEqual(2 if enabled else 0, observation.response_bytes)
            self.assertEqual(enabled, observation.http_ms > 0)
            measurements.append(clock.call_count)
        self.assertEqual([3, 7], measurements)

    def test_legacy_default_skips_size_and_phase_measurements(self):
        helper = FakeHelper()
        clock = Mock(return_value=1.0)
        recorder = legacy.EntityDetailsTelemetry(helper, "safe", ("HOST",), 900, 15, clock)
        response = FakeResponse({"entityId": "secret"})
        with (
            patch.object(legacy, "response_size", side_effect=AssertionError("response sized")),
            patch.object(
                legacy, "_type_diagnostic_fields", side_effect=AssertionError("type diagnostics")
            ),
            patch.object(
                legacy, "_run_diagnostic_fields", side_effect=AssertionError("run diagnostics")
            ),
        ):
            recorder.send(lambda: response, "detail", "HOST")
            self.assertEqual(3, clock.call_count)  # start, stage, progress; no HTTP stopwatch
            recorder.record_event("HOST", 123, 1, 2, 3)
            recorder.finish()
        self.assertEqual(0, recorder.stats["HOST"].serialize_ms)
        self.assertEqual(0, recorder.stats["HOST"].serialized_bytes)
        self.assertEqual(0, recorder.stats["HOST"].requests["detail"].response_bytes)
        self.assertFalse(any("_diagnostics " in line for line in helper.info_messages))

    def test_legacy_opt_in_metrics_do_not_widen_health_summaries(self):
        helper = FakeHelper()
        recorder = legacy.EntityDetailsTelemetry(
            helper, "safe", ("HOST",), 900, 15, diagnostics=True
        )
        response = FakeResponse({"entityId": "SECRET-ID"})
        recorder.send(lambda: response, "detail", "HOST")
        recorder.record_event("HOST", 123, 1, 2, 3)
        recorder.finish()
        parsed = [fields(line) for line in helper.info_messages]
        diagnostics = [v for v in parsed if v["event"].endswith("_diagnostics")]
        self.assertEqual(2, len(diagnostics))
        self.assertEqual("123", diagnostics[0]["serialized_bytes"])
        self.assertEqual("1.0", diagnostics[0]["serialize_ms"])
        for value in parsed:
            if value["event"].endswith("_summary"):
                self.assertNotIn("http_total_ms", value)
                self.assertNotIn("write_ms", value)
        self.assertNotIn("SECRET-ID", " ".join(helper.info_messages))

    def test_all_modes_keep_identical_records_requests_and_safe_log_volume(self):
        inventory = {t: 3 for t in TYPES}
        for mode in ("legacy_serial", "parallel_single", "bulk_ids"):
            runs = []
            for enabled in (False, True):
                helper = Helper(
                    {
                        PREFIX + "mode": mode,
                        PREFIX + "bulk_types": ",".join(TYPES),
                        PREFIX + "diagnostics": str(enabled).lower(),
                    }
                )
                helper.log_debug = Mock(side_effect=AssertionError("global DEBUG used"))
                writer, requests = Writer(), []
                transports = []

                def respond(session, request, **settings):
                    parts = urlsplit(request.url)
                    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
                    requests.append(
                        (parts.path, tuple(sorted((k, v) for k, v in query.items() if k != "from")))
                    )
                    return FakeResponse(body_for(parts.path, query, inventory))

                def create_transport(config, policy):
                    client = MemoryTransport(policy, inventory)
                    transports.append(client)
                    return client

                with (
                    patch.object(modinput.util.requests.sessions.Session, "send", respond),
                    patch.object(modinput, "HttpTransport", side_effect=create_transport),
                    patch("socket.socket", side_effect=AssertionError("network forbidden")),
                ):
                    modinput.collect_entity_details(
                        helper,
                        writer,
                        "https://synthetic.invalid",
                        "SECRET-TOKEN",
                        NOW_MS,
                        TYPES,
                        True,
                        "synthetic",
                        15,
                    )
                if transports:
                    requests = [(s.path, s.query) for s in transports[0].calls]
                runs.append((Counter(e["data"] for e in writer.events), Counter(requests)))
                self.assertEqual(39, len(writer.events))
                self.assertEqual(29 if enabled else 15, len(helper.logs))
                diagnostic_logs = [
                    m for m in helper.logs if fields(m)["event"].endswith("_diagnostics")
                ]
                self.assertEqual(14 if enabled else 0, len(diagnostic_logs))
                for message in helper.logs:
                    self.assertLess(len(message.encode()), 2048)
                    for secret in (
                        "SECRET-TOKEN",
                        "https://",
                        "HOST-0000000000000000",
                        "futureProperty",
                        "payload",
                    ):
                        self.assertNotIn(secret, message)
            self.assertEqual(runs[0], runs[1], mode)

    def test_health_warnings_and_failure_counters_survive_both_modes(self):
        for enabled in (False, True):
            helper = FakeHelper()
            recorder = legacy.EntityDetailsTelemetry(
                helper, "safe", ("HOST",), 900, 15, diagnostics=enabled
            )
            for _ in range(2):
                recorder.send(lambda: FakeResponse({"error": "SECRET"}, 429), "detail", "HOST")
            recorder.record_event("HOST", legacy.LARGE_EVENT_BYTES + 1, 1, 2, 3)
            recorder.finish()
            self.assertEqual(1, len(helper.error_messages))
            self.assertEqual(1, len(helper.warning_messages))
            self.assertIn("large_event", helper.warning_messages[0])
            self.assertEqual(2, recorder.stats["HOST"].requests["detail"].status_429)
            self.assertNotIn("SECRET", " ".join(helper.error_messages))
            run = fields(
                next(m for m in helper.info_messages if fields(m)["event"].endswith("run_summary"))
            )
            self.assertEqual("2", run["detail_failures"])

    def test_scaling_large_events_are_warned_once_without_marking_valid_output_lost(self):
        helper = Helper()
        policy = Policy(mode="bulk_ids")  # Intentional singles, not an unexpected fallback.
        transport = MemoryTransport(policy, {"HOST": 5}, size=11000)
        with EntityCollector(transport, policy, ("HOST",), NOW_MS, helper) as collector:
            for record in collector.records():
                collector.telemetry.written("HOST", len(json.dumps(record).encode()))
        self.assertEqual("complete", collector.telemetry.report["status"])
        warnings = [m for m in helper.logs if "type_warning" in m]
        self.assertEqual(1, len(warnings))
        self.assertIn("reason=large_event", warnings[0])
        self.assertEqual(5, collector.telemetry.report["large_events"])
        self.assertEqual(5, collector.telemetry.report["fallback_occurrences"])

    def test_runtime_imports_without_repository_or_lab_profiler_on_path(self):
        self.assertFalse((ROOT / "package/bin/dynatrace_entity_profile.py").exists())
        for source in (ROOT / "package/bin").glob("*.py"):
            self.assertNotIn("RequestProfileRecorder", source.read_text())
            self.assertNotIn("request_profiler", source.read_text())
        app = (
            Path(os.environ["DYNATRACE_TEST_APP"]) if os.environ.get("DYNATRACE_TEST_APP") else None
        )
        library = app / "lib" if app else ROOT / "release-candidate/Splunk_TA_Dynatrace/lib"
        binary = app / "bin" if app else ROOT / "package/bin"
        environment = dict(
            os.environ,
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONPATH=os.pathsep.join(
                (
                    str(library),
                    str(binary),
                )
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    "import sys; import dynatrace_api_v2, util; "
                    "assert not any('profile' in name or 'benchmarks' in name.split('.') for name in sys.modules)",
                ],
                cwd=directory,
                env=environment,
                capture_output=True,
                text=True,
                timeout=20,
            )
        self.assertEqual(0, result.returncode, result.stderr)


if __name__ == "__main__":
    unittest.main()

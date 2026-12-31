import json
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import dynatrace_api_v2 as modinput
from dynatrace_entity_plan import CONFIG_DEFAULTS, PREFIX, CollectionError, Policy
from dynatrace_entity_collector import EntityCollector
from tests.entity_details_synthetic import MemoryTransport, NOW_MS, entity


class Helper:
    def __init__(self, values=None):
        self.args = {
            "dynatrace_account": {
                "username": "https://synthetic.invalid",
                "password": "synthetic-secret",  # pragma: allowlist secret
            },
            "dynatrace_apiv2_endpoint": "ENTITIES,ENTITY",
            "dynatrace_collection_interval": "15",
            "interval": "900",
            "index": "synthetic",
            "dynatrace_entity_selectors_v2_textarea": "HOST,SERVICE",
        }
        self.args.update(values or {})
        self.correlation_id = "synthetic-correlation"
        self.logs, self.threads = [], []
        self.proxy_calls = 0

    def get_arg(self, name):
        return self.args.get(name)

    def new_event(self, **kwargs):
        self.threads.append(threading.get_ident())
        return kwargs

    def _get_proxy_uri(self):
        self.proxy_calls += 1
        return None

    def log_info(self, message):
        self.logs.append(message)

    log_warning = log_error = log_debug = log_info


class Writer:
    def __init__(self):
        self.events = []

    def write_event(self, event):
        self.events.append(event)


class IntegrationTests(unittest.TestCase):
    def test_old_inputs_take_original_serial_path_and_preserve_event_metadata(self):
        helper, writer = Helper(), Writer()
        record = entity("HOST", 0)
        with (
            patch.object(modinput.util, "execute_session", return_value=iter((record,))) as execute,
            patch.object(modinput.util, "get_ssl_certificate_verification", return_value=True),
            patch.object(
                modinput, "HttpTransport", side_effect=AssertionError("new route invoked")
            ),
            patch("socket.socket", side_effect=AssertionError("network forbidden")),
        ):
            modinput.ModInputdynatrace_api_v2.collect_events(helper, writer)
        self.assertEqual(
            (modinput.Endpoint.ENTITIES, modinput.Endpoint.ENTITY), execute.call_args.args[0]
        )
        self.assertEqual(["HOST", "SERVICE"], execute.call_args.kwargs["extra_params"])
        self.assertEqual(0, helper.proxy_calls)
        self.assertEqual(
            {
                "data": json.dumps(record, sort_keys=True),
                "time": None,
                "host": None,
                "index": "synthetic",
                "source": None,
                "sourcetype": "dynatrace:entity_details",
                "done": True,
                "unbroken": True,
            },
            writer.events[0],
        )

    def test_only_entity_details_uses_opt_in_engine(self):
        for endpoint in ("ENTITIES", "PROBLEMS", "PROBLEMS,PROBLEM", "EVENTS"):
            helper = Helper(
                {
                    "dynatrace_apiv2_endpoint": endpoint,
                    PREFIX + "mode": "invalid",
                    PREFIX + "diagnostics": "invalid",
                }
            )
            with (
                patch.object(modinput.util, "execute_session", return_value=iter(())) as execute,
                patch.object(modinput.util, "get_ssl_certificate_verification", return_value=True),
                patch.object(
                    modinput, "collect_entity_details", side_effect=AssertionError("wrong route")
                ),
            ):
                modinput.ModInputdynatrace_api_v2.collect_events(helper, Writer())
            execute.assert_called_once()

    def test_opt_in_modes_one_writer_no_sensitive_info_and_full_records(self):
        owner = threading.get_ident()
        for mode in ("parallel_single", "bulk_ids"):
            helper = Helper({PREFIX + "mode": mode, PREFIX + "bulk_types": "HOST,SERVICE"})
            writer = Writer()
            transports = []

            def make_transport(config, policy):
                result = MemoryTransport(policy, {"HOST": 5, "SERVICE": 5}, size=940000)
                transports.append(result)
                return result

            with (
                patch.object(modinput, "HttpTransport", side_effect=make_transport),
                patch.object(modinput, "snapshot_transport", return_value=object()) as snapshot,
                patch.object(
                    modinput.util,
                    "get_ssl_certificate_verification",
                    return_value="/synthetic/ca.pem",
                ),
                patch("socket.socket", side_effect=AssertionError("network forbidden")),
            ):
                modinput.ModInputdynatrace_api_v2.collect_events(helper, writer)
            self.assertEqual(10, len(writer.events))
            self.assertEqual({owner}, set(helper.threads))
            self.assertEqual(1, helper.proxy_calls)
            self.assertEqual("/synthetic/ca.pem", snapshot.call_args.args[2])
            self.assertTrue(transports[0].closed)
            self.assertTrue(
                all(
                    len(json.loads(event["data"])["properties"]["payload"]) == 940000
                    for event in writer.events
                )
            )
            text = "\n".join(helper.logs)
            for forbidden in (
                "synthetic-secret",
                "https://synthetic.invalid",
                "HOST-0000000000000000",
                "futureProperty",
                "sourceSetting",
                '"payload"',
            ):
                self.assertNotIn(forbidden, text)
            self.assertIn("telemetry_version=2", text)
            self.assertIn("status=complete", text)
            self.assertLess(len(helper.logs), 20)

    def test_slow_writer_and_workers_do_not_enqueue_inventory(self):
        for workers in (1, 2, 4):
            policy = Policy(mode="parallel_single", workers=workers, diagnostics=True)
            transport = MemoryTransport(policy, {"HOST": 100})
            with EntityCollector(transport, policy, ("HOST",), NOW_MS) as collector:
                for record in collector.records():
                    time.sleep(0.0005)
                    collector.telemetry.written(record["type"], len(json.dumps(record).encode()))
            report = collector.telemetry.report
            self.assertEqual("complete", report["status"])
            self.assertLessEqual(report["pending_jobs_high_water"], workers)
            self.assertLessEqual(
                report["queued_body_bytes_high_water"], workers * policy.max_response_bytes
            )
            self.assertEqual(1, report["descriptor_requests"])

    def test_config_and_scheme_expose_same_optional_fields(self):
        root = Path(__file__).resolve().parents[1]
        config = json.loads((root / "globalConfig.json").read_text())
        service = next(
            s for s in config["pages"]["inputs"]["services"] if s["name"] == "dynatrace_api_v2"
        )
        fields = {field["field"]: field for field in service["entity"]}
        expected = {PREFIX + name: value for name, value in CONFIG_DEFAULTS}
        for name, value in expected.items():
            self.assertEqual(value, fields[name]["defaultValue"])
            self.assertFalse(fields[name]["required"])
        instance = object.__new__(modinput.ModInputdynatrace_api_v2)
        with patch.object(
            modinput.base_mi.BaseModInput, "get_scheme", return_value=modinput.smi.Scheme("test")
        ):
            xml = instance.get_scheme().to_xml()
        arguments = {a.attrib["name"]: a for a in xml.findall(".//arg")}
        self.assertTrue(expected.keys() <= arguments.keys())

    def test_validation_rejects_unsafe_values_only_for_entity_details(self):
        for mode in ("parallel_single", "bulk_ids"):
            definition = SimpleNamespace(
                parameters={
                    "dynatrace_apiv2_endpoint": "ENTITIES,ENTITY",
                    PREFIX + "mode": mode,
                    PREFIX + "workers": "0",
                }
            )
            with self.assertRaises(CollectionError):
                modinput.ModInputdynatrace_api_v2.validate_input(None, definition)
            definition.parameters["dynatrace_apiv2_endpoint"] = "ENTITIES"
            modinput.ModInputdynatrace_api_v2.validate_input(None, definition)

    def test_schedule_overrun_warns_but_keeps_collecting(self):
        helper = Helper()
        policy = Policy(mode="parallel_single")
        transport = MemoryTransport(policy, {"HOST": 10}, delay=0.001)
        with EntityCollector(
            transport, policy, ("HOST",), NOW_MS, helper, schedule_seconds=0.0001
        ) as collector:
            for value in collector.records():
                collector.telemetry.written(value["type"], 10)
        self.assertEqual(10, collector.telemetry.report["events_written"])
        self.assertEqual("complete", collector.telemetry.report["status"])
        self.assertEqual(
            1, sum("event=dynatrace_entity_details_schedule_overrun" in s for s in helper.logs)
        )

    def test_duplicate_selected_types_are_accounted_and_unstarted_types_are_partial(self):
        policy = Policy(mode="parallel_single")
        transport = MemoryTransport(policy, {"HOST": 2})
        with EntityCollector(transport, policy, ("HOST", "HOST"), NOW_MS) as collector:
            for value in collector.records():
                collector.telemetry.written(value["type"], 10)
        self.assertEqual(4, collector.telemetry.report["events_written"])
        self.assertEqual("complete", collector.telemetry.report["status"])
        transport = MemoryTransport(policy, {"HOST": 2})
        with EntityCollector(transport, policy, ("HOST", "SERVICE"), NOW_MS) as collector:
            pass
        self.assertEqual("partial", collector.telemetry.report["status"])

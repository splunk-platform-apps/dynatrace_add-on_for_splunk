import json
import tempfile
import unittest
from collections import Counter
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from dynatrace_entity_collector import EntityCollector
from dynatrace_entity_plan import (
    PREFIX,
    CollectionError,
    Policy,
    batch_spec,
    descriptor_fields,
    discovery_spec,
    dispatch_query,
    policy_from_values,
    reconcile_records,
    selector_for_ids,
    single_spec,
    take_batch,
)
from tests.entity_details_synthetic import (
    NOW_MS,
    TYPES,
    HttpResult,
    MemoryTransport,
    TransportConfig,
    body_for,
    descriptor,
    entity,
    failure,
    project,
)


def collect(policy, **options):
    transport = MemoryTransport(policy, **options)
    types = tuple(transport.inventory)
    values = []
    with EntityCollector(transport, policy, types, NOW_MS - 900000) as collector:
        for record in collector.records():
            values.append(record)
            collector.telemetry.written(record["type"], len(json.dumps(record).encode()))
    return values, collector, transport


class PlanningTests(unittest.TestCase):
    def test_defaults_preserve_serial_and_invalid_configuration_is_rejected(self):
        self.assertEqual("legacy_serial", policy_from_values({}).mode)
        for values in (
            {"workers": "0"},
            {"workers": "17"},
            {"mode": "auto"},
            {"requests_per_second": "nan"},
            {"batch_size": "51"},
            {"workers": True},
            {"workers": 1.5},
        ):
            with self.subTest(values=values), self.assertRaises(CollectionError):
                policy_from_values({PREFIX + k: v for k, v in values.items()})

    def test_policy_and_specs_are_frozen_and_sensitive_values_not_in_repr(self):
        spec = single_spec(0, "HOST", "HOST-SECRET", "fields=+properties.secret")
        with self.assertRaises(FrozenInstanceError):
            spec.ordinal = 2
        self.assertNotIn("SECRET", repr(spec))
        self.assertNotIn("secret", repr(spec))
        self.assertNotIn("secret", repr(TransportConfig("https://secret", "secret")))

    def test_selector_bounds_use_actual_strings_and_full_url(self):
        ids = tuple("PROCESS_GROUP_INSTANCE-" + format(n, "016X") for n in range(50))
        policy = Policy(mode="bulk_ids")
        head, tail = take_batch(
            ids, ("+tags",), "PROCESS_GROUP_INSTANCE", "https://fixture.invalid", policy
        )
        self.assertEqual((47, 3), (len(head), len(tail)))
        self.assertEqual(1983, len(selector_for_ids(head)))
        self.assertEqual(2109, len(selector_for_ids(ids)))
        with self.assertRaises(CollectionError):
            take_batch(
                ids,
                ("+" + "a" * 1000,),
                "PROCESS_GROUP_INSTANCE",
                "https://fixture.invalid",
                replace(policy, max_url_bytes=512),
            )

    def test_selector_escaping_and_projection_encoding(self):
        selector = selector_for_ids(('HOST-a"b', "HOST-c\\d"))
        self.assertEqual(['HOST-a"b', "HOST-c\\d"], json.loads("[" + selector[9:-1] + "]"))
        fields = descriptor_fields(descriptor("HOST"), "HOST")
        spec = batch_spec(0, "HOST", ("HOST-0000000000000000",), fields, Policy())
        query = parse_qs(urlencode(dispatch_query(spec, NOW_MS)))
        self.assertIn("+properties.nested", query["fields"][0])
        self.assertNotIn("url_params", query)
        self.assertEqual(str(NOW_MS - 3600000), query["from"][0])

    def test_discovery_and_detail_windows_are_independent(self):
        policy = Policy(mode="parallel_single")
        for minutes in (5, 15):
            discovery = discovery_spec("HOST", str(NOW_MS - minutes * 60000), policy)
            detail = single_spec(0, "HOST", "HOST-0", "fields=")
            self.assertEqual(str(NOW_MS - minutes * 60000), dict(discovery.query)["from"])
            self.assertEqual(str(NOW_MS - 3600000), dict(dispatch_query(detail, NOW_MS))["from"])

    def test_reconciliation_preserves_occurrences_unknowns_nulls_and_nested_arrays(self):
        value = entity("HOST", 1)
        value["unknown"] = {"array": [3, 1, None]}
        result = reconcile_records((value["entityId"], value["entityId"]), (value,), "HOST")
        self.assertEqual((value, value), result.records)
        self.assertIsNone(result.records[0]["properties"]["optional"])
        with self.assertRaises(CollectionError):
            reconcile_records((value["entityId"],), (value, value), "HOST")
        with self.assertRaises(CollectionError):
            reconcile_records(("HOST-other",), (value,), "HOST")

    def test_default_list_is_not_full_detail_and_projection_mock_is_not_permissive(self):
        value = entity("HOST", 0)
        self.assertNotEqual(value, project(value, None))
        self.assertNotEqual(value, project(value, "+tags"))
        self.assertEqual(
            value, project(value, ",".join(descriptor_fields(descriptor("HOST"), "HOST")))
        )


class CollectorTests(unittest.TestCase):
    def test_custom_descriptor_outside_bulk_grammar_keeps_single_control(self):
        def fault(spec):
            if spec.kind == "descriptor":
                value = descriptor("HOST")
                value["properties"].append({"id": "custom/property"})
                return HttpResult(json.dumps(value).encode(), ())

        for mode in ("parallel_single", "bulk_ids"):
            values, collector, transport = collect(
                Policy(mode=mode, bulk_types=("HOST",)), fault=fault
            )
            self.assertEqual(5, len(values))
            self.assertFalse(any(s.kind == "bulk" for s in transport.calls))
            self.assertEqual("complete", collector.telemetry.report["status"])

    def test_unexpected_or_duplicate_batch_records_are_not_emitted(self):
        for duplicate in (True, False):

            def fault(spec):
                if spec.kind == "bulk":
                    payload = body_for(spec.path, dispatch_query(spec, NOW_MS), {"HOST": 5})
                    payload["entities"].append(
                        payload["entities"][0] if duplicate else entity("HOST", 999)
                    )
                    return HttpResult(json.dumps(payload).encode(), ())

            values, collector, _ = collect(
                Policy(mode="bulk_ids", bulk_types=("HOST",)), fault=fault
            )
            self.assertEqual([], values)
            self.assertEqual("partial", collector.telemetry.report["status"])

    def test_oversized_single_is_explicit_partial_not_truncated(self):
        def fault(spec):
            return failure(spec, "response_too_large") if spec.kind == "detail" else None

        values, collector, _ = collect(Policy(mode="parallel_single"), fault=fault)
        self.assertEqual([], values)
        self.assertEqual(5, collector.telemetry.report["unwritten_occurrences"])
        self.assertEqual("partial", collector.telemetry.report["status"])

    def test_inventory_total_drift_warns_without_failing_complete_occurrences(self):
        def fault(spec):
            if spec.kind == "list":
                value = body_for(spec.path, dispatch_query(spec, NOW_MS), {"HOST": 51})
                if "nextPageKey" in dict(spec.query):
                    value["totalCount"] += 1
                return HttpResult(json.dumps(value).encode(), ())

        values, collector, _ = collect(
            Policy(mode="parallel_single"), inventory={"HOST": 51}, fault=fault
        )
        self.assertEqual(51, len(values))
        self.assertIn(("HOST", "inventory_total_changed"), collector.telemetry.warnings)
        self.assertEqual("complete", collector.telemetry.report["status"])

    def test_missing_single_fallback_remains_visible_partial(self):
        def fault(spec):
            if spec.kind == "bulk":
                value = body_for(spec.path, dispatch_query(spec, NOW_MS), {"HOST": 5})
                value["entities"] = value["entities"][:-1]
                return HttpResult(json.dumps(value).encode(), ())
            if spec.kind == "detail":
                return failure(spec, "http_error", 404)

        values, collector, transport = collect(
            Policy(mode="bulk_ids", bulk_types=("HOST",)), fault=fault
        )
        self.assertEqual(4, len(values))
        self.assertEqual(1, collector.telemetry.report["unwritten_occurrences"])
        self.assertEqual(1, sum(s.kind == "detail" for s in transport.calls))
        self.assertEqual("partial", collector.telemetry.report["status"])

    def test_thirteen_type_golden_parity_across_single_and_bulk(self):
        inventory = {t: 4 for t in TYPES}
        expected = Counter(
            json.dumps(entity(t, n), sort_keys=True) for t in TYPES for n in range(4)
        )
        with patch("socket.socket", side_effect=AssertionError("network forbidden")):
            for mode in ("parallel_single", "bulk_ids"):
                policy = Policy(mode=mode, bulk_types=TYPES, workers=4)
                values, collector, transport = collect(policy, inventory=inventory)
                self.assertEqual(expected, Counter(json.dumps(v, sort_keys=True) for v in values))
                self.assertEqual("complete", collector.telemetry.report["status"])
                self.assertEqual(13, sum(s.kind == "descriptor" for s in transport.calls))
                self.assertTrue(transport.closed)
                self.assertLessEqual(collector.telemetry.pending_high_water, 4)

    def test_unqualified_bulk_types_use_single_endpoint(self):
        values, collector, transport = collect(Policy(mode="bulk_ids"))
        self.assertEqual(5, len(values))
        self.assertFalse(any(s.kind == "bulk" for s in transport.calls))
        self.assertEqual(5, collector.telemetry.report["fallback_occurrences"])

    def test_pgi_selector_carry_reduces_small_page_tail_batches(self):
        policy = Policy(mode="bulk_ids", bulk_types=("PROCESS_GROUP_INSTANCE",))
        values, _collector, transport = collect(policy, inventory={"PROCESS_GROUP_INSTANCE": 100})
        # Workers can reach the transport out of order. Check planned batch
        # ordering by immutable ordinal, not thread arrival order.
        batches = sorted((s for s in transport.calls if s.kind == "bulk"), key=lambda s: s.ordinal)
        self.assertEqual([47, 47, 6], [len(s.expected_ids) for s in batches])
        self.assertEqual(100, len(values))
        self.assertCountEqual(
            [entity("PROCESS_GROUP_INSTANCE", n)["entityId"] for n in range(100)],
            [value["entityId"] for value in values],
        )
        self.assertEqual(1, sum(s.kind == "descriptor" for s in transport.calls))

    def test_pagination_of_bulk_and_duplicate_discovery_occurrences(self):
        policy = Policy(mode="bulk_ids", bulk_types=("HOST",))
        values, collector, transport = collect(
            policy, inventory={"HOST": 9}, duplicate=True, bulk_page_size=2
        )
        self.assertEqual(10, len(values))
        self.assertEqual(2, sum(v["entityId"] == "HOST-0000000000000000" for v in values))
        cursors = [s for s in transport.calls if dict(s.query).get("nextPageKey")]
        self.assertTrue(cursors)
        self.assertTrue(all(tuple(dict(s.query)) == ("nextPageKey",) for s in cursors))
        self.assertEqual("complete", collector.telemetry.report["status"])

    def test_missing_bulk_id_falls_back_only_that_id(self):
        missed = "HOST-0000000000000001"

        def fault(spec):
            if spec.kind == "bulk":
                payload = body_for(spec.path, dispatch_query(spec, NOW_MS), {"HOST": 5})
                payload["entities"] = [v for v in payload["entities"] if v["entityId"] != missed]
                return HttpResult(json.dumps(payload).encode(), ())

        values, collector, transport = collect(
            Policy(mode="bulk_ids", bulk_types=("HOST",)), fault=fault
        )
        self.assertEqual(5, len(values))
        singles = [s for s in transport.calls if s.kind == "detail"]
        self.assertEqual([(missed,)], [s.expected_ids for s in singles])
        self.assertEqual("complete", collector.telemetry.report["status"])

    def test_size_failure_splits_but_429_never_fans_out(self):
        def size_fault(spec):
            if spec.kind == "bulk" and len(spec.expected_ids) > 2:
                return failure(spec, "response_too_large", 413)

        policy = Policy(mode="bulk_ids", bulk_types=("HOST",))
        values, collector, transport = collect(policy, fault=size_fault)
        self.assertEqual(5, len(values))
        self.assertTrue(collector.telemetry.report["batch_splits"])

        def throttle(spec):
            return failure(spec, "rate_limited", 429) if spec.kind == "bulk" else None

        values, collector, transport = collect(policy, fault=throttle)
        self.assertEqual([], values)
        self.assertFalse(any(s.kind == "detail" for s in transport.calls))
        self.assertEqual("partial", collector.telemetry.report["status"])

    def test_unsupported_fields_falls_back_but_generic_400_does_not(self):
        policy = Policy(mode="bulk_ids", bulk_types=("HOST",))
        for code, count in (("unsupported_fields", 5), ("http_error", 0)):

            def fault(spec):
                return failure(spec, code, 400) if spec.kind == "bulk" else None

            values, _collector, _transport = collect(policy, fault=fault)
            self.assertEqual(count, len(values))

    def test_cycle_and_bad_json_are_not_empty_successes(self):
        policy = Policy(mode="parallel_single")
        for payload in (
            b"invalid-json",
            json.dumps({"entities": [], "nextPageKey": "same"}).encode(),
        ):

            def fault(spec):
                return HttpResult(payload, ()) if spec.kind == "list" else None

            values, collector, _ = collect(policy, fault=fault)
            self.assertEqual([], values)
            self.assertEqual("partial", collector.telemetry.report["status"])

    def test_empty_inventory_needs_no_descriptors_or_details(self):
        values, collector, transport = collect(
            Policy(mode="parallel_single"), inventory={"HOST": 0}
        )
        self.assertEqual([], values)
        self.assertEqual(["list"], [s.kind for s in transport.calls])
        self.assertEqual("complete", collector.telemetry.report["status"])

    def test_large_entity_content_is_preserved(self):
        policy = Policy(mode="bulk_ids", bulk_types=("HOST",))
        values, collector, _ = collect(policy, inventory={"HOST": 2}, size=940000)
        self.assertEqual([940000, 940000], [len(v["properties"]["payload"]) for v in values])
        self.assertGreater(collector.telemetry.report["max_event_bytes"], 940000)

    def test_early_consumer_exit_joins_workers_and_reports_aborted(self):
        policy = Policy(mode="parallel_single", workers=2)
        transport = MemoryTransport(policy, inventory={"HOST": 30}, delay=0.001)
        with self.assertRaises(RuntimeError):
            with EntityCollector(transport, policy, ("HOST",), NOW_MS) as collector:
                for value in collector.records():
                    raise RuntimeError("writer failed")
        self.assertTrue(transport.closed)
        self.assertEqual("aborted", collector.telemetry.report["status"])
        self.assertEqual({}, collector.pending)


class HistoricalContractTests(unittest.TestCase):
    def test_real_tag_request_preparation_retains_historical_url_params(self):
        from tests.benchmarks.entity_details_performance import _load_util_from_ref
        import requests

        root = Path(__file__).resolve().parents[1]
        for ref in ("v2.1.6", "v2.1.8"):
            with self.subTest(ref=ref), tempfile.TemporaryDirectory() as directory:
                module = _load_util_from_ref(root, ref, Path(directory))
                requests_seen = []

                def responses(session, prepared, *args, **kwargs):
                    for url, params, endpoint in prepared:
                        if endpoint == module.Endpoint.ENTITY_TYPES:
                            yield {"properties": [{"id": "exampleProperty"}]}
                        else:
                            request = module.prepare_dynatrace_request(session, url, params)
                            requests_seen.append(parse_qs(urlsplit(request.url).query))
                            yield {"entityId": "HOST-0000000000000000", "type": "HOST"}

                with (
                    requests.Session() as session,
                    patch.object(module, "get_dynatrace_data", responses),
                    patch("socket.socket", side_effect=AssertionError("network forbidden")),
                ):
                    result = list(
                        module.process_detail_endpoints(
                            [{"entityId": "HOST-0000000000000000", "type": "HOST"}],
                            (module.Endpoint.ENTITY,),
                            "https://synthetic.invalid",
                            None,
                            {"detail_count": 0, "detail_size": 0},
                            session,
                        )
                    )
                self.assertEqual(1, len(result))
                self.assertNotIn("fields", requests_seen[0])
                self.assertEqual(
                    ["fields=+properties.exampleProperty"], requests_seen[0]["url_params"]
                )
                self.assertEqual(["HOST-0000000000000000"], requests_seen[0]["entityId"])
                spec = single_spec(
                    0, "HOST", "HOST-0000000000000000", "fields=+properties.exampleProperty"
                )
                query = {k: v for k, v in requests_seen[0].items() if k != "from"}
                self.assertEqual(query, parse_qs(urlencode(spec.query)))

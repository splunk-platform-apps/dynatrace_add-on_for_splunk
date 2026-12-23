"""Small, sockets-forbidden checks of the shipped customer evaluation profile."""

import configparser
import json
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from dynatrace_entity_plan import CONFIG_DEFAULTS, PREFIX, policy_from_values
from tests.entity_details_synthetic import TYPES, entity
from tests.test_entity_details_scaling import collect

ROOT = Path(__file__).resolve().parents[1]
SINGLE_TYPES = ("APPLICATION", "SYNTHETIC_TEST", "SYNTHETIC_TEST_STEP")


def customer_values():
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(ROOT / "package" / "entity-details-inputs.conf.example")
    return dict(parser["dynatrace_api_v2://Dynatrace_API_v2_Entities_Details"])


class CustomerBetaTests(unittest.TestCase):
    def test_example_contains_only_six_explicit_opt_in_fields(self):
        values = customer_values()
        self.assertEqual(
            {PREFIX + name for name, _ in CONFIG_DEFAULTS if name != "diagnostics"}, set(values)
        )
        policy = policy_from_values(values)
        self.assertFalse(policy.diagnostics)
        self.assertEqual(
            ("bulk_ids", 4, 20, 50, 50),
            (
                policy.mode,
                policy.workers,
                policy.requests_per_second,
                policy.batch_size,
                policy.page_size,
            ),
        )
        self.assertEqual(tuple(t for t in TYPES if t not in SINGLE_TYPES), policy.bulk_types)

    def test_exact_profile_preserves_all_types_and_rich_records(self):
        policy = policy_from_values(customer_values())
        inventory = {t: 4 for t in TYPES}
        with patch("socket.socket", side_effect=AssertionError("network forbidden")):
            records, collector, transport = collect(policy, inventory=inventory)
        expected = Counter(
            json.dumps(entity(t, n), sort_keys=True) for t in TYPES for n in range(4)
        )
        self.assertEqual(expected, Counter(json.dumps(v, sort_keys=True) for v in records))
        self.assertEqual("complete", collector.telemetry.report["status"])
        self.assertEqual(0, collector.telemetry.report["unwritten_occurrences"])
        self.assertEqual(
            set(policy.bulk_types), {s.entity_type for s in transport.calls if s.kind == "bulk"}
        )
        self.assertEqual(
            set(SINGLE_TYPES), {s.entity_type for s in transport.calls if s.kind == "detail"}
        )
        self.assertEqual(
            Counter(list=13, descriptor=13, bulk=10, detail=12),
            Counter(s.kind for s in transport.calls),
        )
        self.assertLessEqual(collector.telemetry.pending_high_water, 4)
        self.assertFalse(collector.telemetry.warnings)

    def test_unknown_selected_type_stays_on_single_reads(self):
        policy = policy_from_values(customer_values())
        with patch("socket.socket", side_effect=AssertionError("network forbidden")):
            records, collector, transport = collect(policy, inventory={"CUSTOM_TYPE": 3})
        self.assertEqual(3, len(records))
        self.assertFalse(any(s.kind == "bulk" for s in transport.calls))
        self.assertEqual("complete", collector.telemetry.report["status"])

    def test_mode_only_control_and_rollback_are_valid(self):
        values = customer_values()
        for mode in ("parallel_single", "legacy_serial"):
            self.assertEqual(
                mode, policy_from_values(dict(values, dynatrace_entity_mode=mode)).mode
            )
        self.assertEqual("legacy_serial", policy_from_values({}).mode)
        self.assertEqual((), policy_from_values({}).bulk_types)
        config = json.loads((ROOT / "globalConfig.json").read_text())
        service = next(
            s for s in config["pages"]["inputs"]["services"] if s["name"] == "dynatrace_api_v2"
        )
        fields = {f["field"]: f for f in service["entity"]}
        self.assertEqual("legacy_serial", fields[PREFIX + "mode"]["defaultValue"])
        self.assertEqual("", fields[PREFIX + "bulk_types"]["defaultValue"])


if __name__ == "__main__":
    unittest.main()

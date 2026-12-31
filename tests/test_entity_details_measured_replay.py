# SPDX-FileCopyrightText: 2026 David Connett
# SPDX-License-Identifier: LicenseRef-Splunk-1-2020
"""Pure capacity and local transport checks for measured-workload replay."""

import unittest
from tests.benchmarks.entity_details_measured_replay import (
    TypeMetrics,
    blocked_socket,
    capacity_bounds,
    replay,
)
from tests.benchmarks.entity_details_loopback_probe import payload


class MeasuredReplayTests(unittest.TestCase):
    def setUp(self):
        self.metrics = (TypeMetrics("HOST", 100, 2, 8, 200, 100, 6500, 2000),)

    def test_capacity_arithmetic(self):
        value = capacity_bounds(self.metrics)
        self.assertEqual(value["events"], 100)
        self.assertEqual(value["http_seconds"], 6.8)
        self.assertAlmostEqual(value["descriptor_cache_saving_seconds"], 0.05)

    def test_concurrency_does_not_divide_serial_list_cost(self):
        row = capacity_bounds(self.metrics)["ideal_concurrency_projections"][2]
        self.assertEqual(row["workers"], 4)
        self.assertAlmostEqual(row["ideal_http_seconds"], 0.2 + 0.05 + 6.5 / 4)

    def test_faster_schedule_does_not_fix_saturated_serial_work(self):
        saturated = (TypeMetrics("HOST", 20000, 400, 8, 40000, 20000, 1300000, 2000),)
        values = capacity_bounds(saturated)["schedule_projections"]
        self.assertEqual(
            values[0]["steady_events_per_hour_http_only"],
            values[1]["steady_events_per_hour_http_only"],
        )

    def test_socket_guard_fails_closed(self):
        with self.assertRaisesRegex(AssertionError, "network socket"):
            blocked_socket()

    def test_replay_rejects_unbounded_or_invalid_workloads(self):
        for scale in (0, -1, 1.1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                replay(self.metrics, "v2.1.6", "seven", scale)

    def test_source_versions_have_matching_fixed_input_traces(self):
        first = replay(self.metrics, "v2.1.6", "seven", 1, helper_mode="info-no-proxy")
        second = replay(self.metrics, "v2.1.8", "seven", 1, helper_mode="info-no-proxy")
        for field in (
            "events",
            "requests",
            "sessions",
            "request_trace_sha256",
            "event_stream_sha256",
            "virtual_http_seconds",
        ):
            self.assertEqual(first[field], second[field], field)
        self.assertEqual(first["events"], 100)
        self.assertEqual(
            first["requests"], {"list_requests": 2, "property_requests": 2, "detail_requests": 100}
        )

    def test_loopback_pagination_is_complete_without_duplicate_ids(self):
        first = payload("/api/v2/entities", {}, 51)
        last = payload("/api/v2/entities", {"nextPageKey": [first["nextPageKey"]]}, 51)
        records = first["entities"] + last["entities"]
        self.assertEqual(len({row["entityId"] for row in records}), 51)
        self.assertIsNone(last["nextPageKey"])

    def test_loopback_rejects_unimplemented_paths(self):
        with self.assertRaises(ValueError):
            payload("/unimplemented", {}, 10)


if __name__ == "__main__":
    unittest.main()

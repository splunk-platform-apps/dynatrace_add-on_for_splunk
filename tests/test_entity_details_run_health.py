import io
import configparser
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import dynatrace_api_v2 as modinput
import dynatrace_entity_telemetry as legacy
from dynatrace_entity_plan import Policy, PREFIX
from dynatrace_entity_run_health import inspect_lines, main, parse_observation
from dynatrace_entity_scaling_telemetry import ScalingTelemetry
from dynatrace_entity_watchdog import RunWatchdog
from tests.entity_details_synthetic import MemoryTransport, NOW_MS
from tests.test_entity_details_integration import Helper, Writer

BIN = Path(__file__).resolve().parents[1] / "package" / "bin"


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value


class WatchdogTests(unittest.TestCase):
    def test_300_and_900_second_boundaries_once_including_completion(self):
        for schedule in (300, 900):
            with self.subTest(schedule=schedule):
                clock, messages = Clock(), []
                watchdog = RunWatchdog(lambda *args: messages.append(args), schedule, clock)
                for elapsed in (
                    schedule * 0.8 - 0.001,
                    schedule * 0.8,
                    schedule * 0.8,
                    schedule - 0.001,
                    schedule,
                    schedule,
                    schedule * 2,
                ):
                    clock.value = elapsed
                    watchdog.advanced(events=1)
                    watchdog.check()
                    self.assertEqual(
                        int(elapsed >= schedule * 0.8),
                        sum(m[1] == legacy_event("schedule_warning") for m in messages),
                    )
                    self.assertEqual(
                        int(elapsed >= schedule),
                        sum(m[1] == legacy_event("schedule_overrun") for m in messages),
                    )
                watchdog.finish()
                watchdog.finish()
                for event in ("schedule_warning", "schedule_overrun"):
                    matches = [m for m in messages if m[1] == legacy_event(event)]
                    self.assertEqual(1, len(matches))
                    self.assertEqual("warning", matches[0][0])

    def test_finish_alone_checks_budget_and_remains_idempotent(self):
        clock, helper = Clock(), Helper()
        recorder = ScalingTelemetry(helper, "test-run", ("HOST",), Policy(), 900, clock)
        clock.value = 901
        report = recorder.finish()
        self.assertEqual(report, recorder.finish())
        for event in ("schedule_warning", "schedule_overrun", "run_summary"):
            self.assertEqual(1, sum("event=" + legacy_event(event) + " " in m for m in helper.logs))
        self.assertEqual(901000, report["elapsed_ms"])
        summary = next(
            i for i, m in enumerate(helper.logs) if "event=" + legacy_event("run_summary") in m
        )
        overrun = next(
            i for i, m in enumerate(helper.logs) if "event=" + legacy_event("schedule_overrun") in m
        )
        self.assertLess(overrun, summary)

    def test_ticks_do_not_hide_stall_and_real_progress_recovers(self):
        clock, helper = Clock(), Helper()
        recorder = ScalingTelemetry(helper, "run", ("HOST",), Policy(), 900, clock)
        recorder.enter_stage("event_write", "HOST")
        for elapsed in (59, 60, 61, 120, 359):
            clock.value = elapsed
            recorder.progress()
        self.assertEqual(1, sum("stage_stall" in m for m in helper.logs))
        clock.value = 360
        recorder.progress()
        self.assertEqual(2, sum("stage_stall" in m for m in helper.logs))
        recorder.written("HOST", 10)
        clock.value = 400
        recorder.progress()
        self.assertEqual(2, sum("stage_stall" in m for m in helper.logs))
        recorder.finish()

    def test_summary_uses_same_completion_snapshot_as_budget_check(self):
        clock, helper = Clock(), Helper()
        recorder = ScalingTelemetry(helper, "run", ("HOST",), Policy(), 900, clock)
        clock.value = 899
        original_log = helper.log_info

        def slow_summary(message):
            original_log(message)
            clock.value += 10

        helper.log_info = slow_summary
        report = recorder.finish()
        self.assertEqual(899000, report["elapsed_ms"])
        self.assertFalse(any("schedule_overrun" in line for line in helper.logs))

    def test_no_interval_still_detects_stalls_but_no_schedule_warning(self):
        clock, messages = Clock(), []
        watchdog = RunWatchdog(lambda *args: messages.append(args), 0, clock)
        clock.value = 9999
        watchdog.finish()
        self.assertFalse(any("schedule_" in m[1] for m in messages))
        self.assertTrue(any("stage_stall" in m[1] for m in messages))

    def test_concurrent_checks_cannot_duplicate_thresholds(self):
        clock, messages = Clock(), []
        watchdog = RunWatchdog(lambda *args: messages.append(args), 300, clock)
        clock.value = 301
        threads = [threading.Thread(target=watchdog.check) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(2)
            self.assertFalse(thread.is_alive())
        watchdog.finish()
        self.assertEqual(1, sum(m[1] == legacy_event("schedule_warning") for m in messages))
        self.assertEqual(1, sum(m[1] == legacy_event("schedule_overrun") for m in messages))

    def test_logging_does_not_hold_progress_lock(self):
        entered, release = threading.Event(), threading.Event()
        clock = Clock()

        def emit(*args):
            entered.set()
            release.wait(2)

        watchdog = RunWatchdog(emit, 300, clock)
        clock.value = 240
        worker = threading.Thread(target=watchdog.check)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            updater = threading.Thread(target=lambda: watchdog.advanced(events=1))
            updater.start()
            updater.join(1)
            self.assertFalse(updater.is_alive(), "logger held the progress-state lock")
        finally:
            release.set()
            worker.join(2)
            watchdog.finish()

    def test_independent_monitor_survives_blocked_discovery_and_writer(self):
        for blocked_stage in ("list", "detail", "event_write"):
            with self.subTest(stage=blocked_stage):
                clock = Clock()
                entered, release, warned = threading.Event(), threading.Event(), threading.Event()
                phase_ready = threading.Event()
                expected_stage = "detail_wait" if blocked_stage == "detail" else blocked_stage
                helper = Helper({PREFIX + "mode": "parallel_single"})
                errors, recorders = [], []
                original_log = helper.log_info

                def log(message):
                    original_log(message)
                    if "stage_stall" in message:
                        warned.set()

                helper.log_info = helper.log_warning = helper.log_error = log

                def block():
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError("test release timeout")

                def fault(spec):
                    if blocked_stage in ("list", "detail") and spec.kind == blocked_stage:
                        block()

                class BlockingWriter(Writer):
                    def write_event(self, event):
                        if blocked_stage == "event_write":
                            block()
                        super().write_event(event)

                writer = BlockingWriter()

                def telemetry_factory(*args):
                    recorder = ScalingTelemetry(*args, clock=clock, watchdog_poll_seconds=0.01)
                    original_stage = recorder.enter_stage

                    def enter_stage(stage, entity_type=None):
                        original_stage(stage, entity_type)
                        if stage == expected_stage:
                            phase_ready.set()

                    recorder.enter_stage = enter_stage
                    recorders.append(recorder)
                    return recorder

                def run():
                    try:
                        modinput.collect_entity_details(
                            helper,
                            writer,
                            "https://fixture.invalid",
                            "secret",
                            NOW_MS,
                            ("HOST",),
                            True,
                            "synthetic",
                            15,
                        )
                    except BaseException as error:
                        errors.append(error)

                with (
                    patch(
                        "dynatrace_entity_collector.ScalingTelemetry", side_effect=telemetry_factory
                    ),
                    patch.object(
                        modinput,
                        "HttpTransport",
                        side_effect=lambda c, p: MemoryTransport(p, {"HOST": 1}, fault=fault),
                    ),
                    patch("socket.socket", side_effect=AssertionError("network forbidden")),
                ):
                    worker = threading.Thread(target=run)
                    worker.start()
                    try:
                        self.assertTrue(entered.wait(2))
                        self.assertTrue(phase_ready.wait(2))
                        clock.value = 901
                        self.assertTrue(
                            warned.wait(2), "no watchdog output while collector was blocked"
                        )
                        self.assertTrue(worker.is_alive())
                        self.assertTrue(
                            any(
                                "current_stage=" + expected_stage in m and "stage_stall" in m
                                for m in helper.logs
                            )
                        )
                        for event in ("schedule_warning", "schedule_overrun"):
                            self.assertEqual(
                                1,
                                sum("event=" + legacy_event(event) + " " in m for m in helper.logs),
                            )
                    finally:
                        release.set()
                        worker.join(3)
                self.assertFalse(worker.is_alive())
                self.assertEqual([], errors)
                self.assertEqual(1, len(writer.events))
                self.assertEqual("complete", recorders[0].report["status"])
                self.assertFalse(recorders[0].watchdog._thread.is_alive())
                for event in ("schedule_warning", "schedule_overrun"):
                    self.assertEqual(
                        1, sum("event=" + legacy_event(event) + " " in m for m in helper.logs)
                    )

    def test_abort_stops_monitor_and_fingerprint_omits_stanza_name(self):
        helper = Helper()
        helper.get_input_stanza_names = lambda: "dynatrace_api_v2://customer-sensitive-name"
        recorder = ScalingTelemetry(helper, "run", ("HOST",), Policy(), 900)
        recorder.start()
        recorder.finish(aborted=True)
        self.assertEqual("aborted", recorder.report["status"])
        self.assertEqual(24, len(recorder.input_id))
        self.assertNotIn("customer-sensitive-name", " ".join(helper.logs))
        self.assertFalse(recorder.watchdog._thread.is_alive())


def legacy_event(suffix):
    return "dynatrace_entity_details_" + suffix


def log_line(suffix, run="run", input_id="input-a", started=1000, observed=1000, schedule=300):
    return (
        "event="
        + legacy_event(suffix)
        + " correlation_id="
        + run
        + " input_id="
        + input_id
        + " run_started_epoch="
        + str(started)
        + " observed_epoch="
        + str(observed)
        + " schedule_seconds="
        + str(schedule)
    )


class ExternalHealthTests(unittest.TestCase):
    def test_actual_new_and_legacy_logs_are_external_checker_compatible(self):
        for mode in ("new", "legacy"):
            helper = Helper()
            helper.get_input_stanza_names = lambda: "sensitive-input"
            if mode == "new":
                recorder = ScalingTelemetry(helper, mode, ("HOST",), Policy(), 900)
            else:
                recorder = legacy.EntityDetailsTelemetry(helper, mode, ("HOST",), 900, 15)
            recorder.start()
            recorder.finish()
            report, code = inspect_lines(helper.logs, time.time() + 2000)
            self.assertEqual(0, code)
            self.assertEqual(1, report["runs_with_summary"])
            self.assertEqual(0, report["invalid_or_legacy_records"])
            self.assertNotIn("sensitive-input", json.dumps(report))

    def test_packaged_external_search_is_disabled_and_scoped(self):
        # Configuration assertions, not a substitute for running SPL in Splunk.
        config = configparser.ConfigParser(interpolation=None)
        config.read(BIN.parent / "default" / "savedsearches.conf")
        search = config["Dynatrace Entity Details - Overdue without completion"]
        self.assertEqual("1", search["disabled"])
        self.assertEqual("0", search["enableSched"])
        self.assertEqual("*/5 * * * *", search["cron_schedule"])
        self.assertEqual(
            "host,input_id,correlation_id,run_started_epoch", search["alert.suppress.fields"]
        )
        for text in (
            "index=_internal",
            "has_summary=0",
            "schedule_seconds+120",
            "by host health_input health_run health_started",
        ):
            self.assertIn(text, search["search"])
        self.assertNotIn("| outputlookup", search["search"])
        self.assertNotIn("| collect", search["search"])

    def test_grace_and_completion_even_out_of_order_duplicate_or_partial(self):
        start = log_line("run_start")
        report, code = inspect_lines((start,), 1419)
        self.assertEqual(0, code)
        report, code = inspect_lines((start, start), 1420)
        self.assertEqual(1, code)
        self.assertEqual(1, len(report["overdue_without_summary"]))
        finish = log_line("run_summary", observed=1350) + " status=partial"
        report, code = inspect_lines((finish, start, start, finish), 2000)
        self.assertEqual(0, code)
        self.assertEqual(1, report["runs_with_summary"])

    def test_rotated_start_can_be_recovered_from_heartbeat(self):
        report, code = inspect_lines((log_line("heartbeat", observed=1400),), 1500)
        self.assertEqual(1, code)
        self.assertFalse(report["overdue_without_summary"][0]["has_start"])
        self.assertEqual(100, report["overdue_without_summary"][0]["last_seen_seconds_ago"])

    def test_inputs_and_restarts_are_not_conflated(self):
        lines = (
            log_line("run_start"),
            log_line("run_summary", input_id="input-b", observed=1100),
            log_line("run_summary", started=1100, observed=1200),
        )
        report, code = inspect_lines(lines, 1500)
        self.assertEqual(1, code)
        self.assertEqual(3, report["runs_observed"])
        self.assertEqual(1, len(report["overdue_without_summary"]))

    def test_unknown_evidence_and_clock_are_not_success(self):
        for lines in (
            (),
            ("unrelated line",),
            ("event=" + legacy_event("run_start"),),
            (log_line("run_start", schedule=0),),
            (log_line("heartbeat", observed=2000),),
            (log_line("run_start", schedule="nan"),),
        ):
            with self.subTest(lines=lines):
                self.assertEqual(2, inspect_lines(lines, 1500)[1])

    def test_conflicting_schedule_and_resource_bound_are_explicit(self):
        with self.assertRaisesRegex(ValueError, "inconsistent_run_schedule"):
            inspect_lines((log_line("run_start"), log_line("heartbeat", schedule=900)), 1500)
        with self.assertRaisesRegex(ValueError, "run_limit_exceeded"):
            inspect_lines(
                (log_line("run_start"), log_line("run_start", run="different")), 1500, max_runs=1
            )

    def test_cli_multiple_files_and_no_raw_payload_or_path_leak(self):
        with tempfile.TemporaryDirectory() as directory:
            first, second = Path(directory) / "old.log", Path(directory) / "new.log"
            first.write_text(log_line("run_start") + " payload=SECRET\n")
            second.write_text(log_line("run_summary", observed=1200) + "\n")
            output = io.StringIO()
            with patch("sys.stdout", output):
                code = main([str(second), str(first), "--now-epoch", "1600"])
            self.assertEqual(0, code)
            self.assertNotIn("SECRET", output.getvalue())
            self.assertNotIn(directory, output.getvalue())
            with patch("sys.stdout", io.StringIO()) as output:
                code = main([str(first) + "missing"])
            self.assertEqual(2, code)
            self.assertNotIn(directory, output.getvalue())

    def test_real_collector_killed_without_finally_is_detected_externally(self):
        # The child runs the real collector against in-memory HTTP fixtures and
        # blocks its consumer, then SIGKILL bypasses context-manager cleanup.
        program = """
import threading
from dynatrace_entity_collector import EntityCollector
from dynatrace_entity_plan import Policy
from tests.entity_details_synthetic import MemoryTransport, NOW_MS
class Logger:
    def log_info(self, message): print(message, flush=True)
    log_warning = log_error = log_info
    def get_input_stanza_names(self): return "synthetic-input"
policy = Policy(mode="parallel_single")
with EntityCollector(MemoryTransport(policy, {"HOST": 1}), policy, ("HOST",), NOW_MS,
                     Logger(), "killed-run", 300) as collector:
    for record in collector.records():
        print("consumer_blocked", flush=True)
        threading.Event().wait(30)
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "api.log"
            with path.open("w") as output:
                process = subprocess.Popen(
                    [sys.executable, "-B", "-c", program], stdout=output, stderr=subprocess.DEVNULL
                )
                try:
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        if "consumer_blocked" in path.read_text():
                            break
                        if process.poll() is not None:
                            self.fail("collector exited before blocked consumer")
                        time.sleep(0.01)
                    self.assertIn("consumer_blocked", path.read_text())
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=3)
                self.assertLess(process.returncode, 0)
            lines = path.read_text().splitlines()
            self.assertFalse(any("event=" + legacy_event("run_summary") in line for line in lines))
            started = next(
                parse_observation(line).run_started_epoch
                for line in lines
                if "event=" + legacy_event("run_start") in line
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(BIN / "dynatrace_entity_run_health.py"),
                    str(path),
                    "--now-epoch",
                    str(started + 421),
                ],
                capture_output=True,
                text=True,
                timeout=3,
            )
            self.assertEqual(1, result.returncode, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual("killed-run", report["overdue_without_summary"][0]["correlation_id"])
            self.assertEqual(0, report["runs_with_summary"])


if __name__ == "__main__":
    unittest.main()

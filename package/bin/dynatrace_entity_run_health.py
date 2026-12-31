"""Read-only, external Entity Details completion check; Python standard library only."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from dataclasses import asdict, dataclass, replace
from collections.abc import Iterable

PREFIX = "dynatrace_entity_details_"
EVENTS = frozenset(
    PREFIX + suffix
    for suffix in (
        "run_start",
        "run_summary",
        "heartbeat",
        "schedule_warning",
        "schedule_overrun",
        "stage_stall",
    )
)
FIELD = re.compile(r"(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)=([^\s]+)")
IDENTITY = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


@dataclass(frozen=True)
class RunEvidence:
    correlation_id: str
    input_id: str
    run_started_epoch: float
    schedule_seconds: float
    last_observed_epoch: float
    has_start: bool = False
    has_summary: bool = False


def parse_observation(line: str) -> RunEvidence | None:
    """Ignore unrelated records; reject incomplete health evidence without echoing it."""
    fields = dict(FIELD.findall(line))
    event = fields.get("event")
    if event not in EVENTS:
        return None
    try:
        correlation, input_id = fields["correlation_id"], fields["input_id"]
        started, observed, schedule = (
            float(fields[key])
            for key in ("run_started_epoch", "observed_epoch", "schedule_seconds")
        )
        if (
            not IDENTITY.fullmatch(correlation)
            or not IDENTITY.fullmatch(input_id)
            or not all(math.isfinite(value) for value in (started, observed, schedule))
            or started <= 0
            or observed < started
            or schedule < 0
        ):
            raise ValueError
    except (KeyError, ValueError, OverflowError):
        raise ValueError("invalid_or_legacy_health_record") from None
    return RunEvidence(
        correlation,
        input_id,
        started,
        schedule,
        observed,
        event == PREFIX + "run_start",
        event == PREFIX + "run_summary",
    )


def merge_observation(previous: RunEvidence, incoming: RunEvidence) -> RunEvidence:
    if previous.schedule_seconds != incoming.schedule_seconds:
        raise ValueError("inconsistent_run_schedule")
    return replace(
        previous,
        last_observed_epoch=max(previous.last_observed_epoch, incoming.last_observed_epoch),
        has_start=previous.has_start or incoming.has_start,
        has_summary=previous.has_summary or incoming.has_summary,
    )


def unfinished_runs(runs: Iterable[RunEvidence], now: float, grace: float):
    """A completion of any outcome closes this check, not the data-integrity check."""
    overdue, unknown = [], []
    for run in sorted(runs, key=lambda r: (r.run_started_epoch, r.input_id, r.correlation_id)):
        if run.has_summary:
            continue
        if run.schedule_seconds <= 0 or run.last_observed_epoch > now:
            unknown.append(asdict(run))
            continue
        age = now - run.run_started_epoch
        if age >= run.schedule_seconds + grace:
            overdue.append(
                dict(
                    asdict(run),
                    elapsed_seconds=round(age, 3),
                    last_seen_seconds_ago=round(now - run.last_observed_epoch, 3),
                )
            )
    return overdue, unknown


def aggregate_lines(lines: Iterable[str], max_runs=100000):
    runs: dict[tuple[str, str, float], RunEvidence] = {}
    invalid = 0
    for line in lines:
        try:
            observation = parse_observation(line)
        except ValueError:
            invalid += 1
            continue
        if observation is None:
            continue
        key = (observation.input_id, observation.correlation_id, observation.run_started_epoch)
        if key not in runs:
            if len(runs) >= max_runs:
                raise ValueError("run_limit_exceeded")
            runs[key] = observation
        else:
            runs[key] = merge_observation(runs[key], observation)
    return tuple(runs.values()), invalid


def assess_runs(runs: tuple[RunEvidence, ...], invalid: int, now: float, grace: float):
    overdue, unknown = unfinished_runs(runs, now, grace)
    report = dict(
        runs_observed=len(runs),
        runs_with_summary=sum(r.has_summary for r in runs),
        overdue_without_summary=overdue,
        unknown_schedule_or_clock=unknown,
        invalid_or_legacy_records=invalid,
        evidence_scope="supplied_logs_only",
    )
    code = 1 if overdue else 2 if unknown or invalid or not runs else 0
    return report, code


def inspect_lines(lines: Iterable[str], now: float, grace=120.0, max_runs=100000):
    runs, invalid = aggregate_lines(lines, max_runs)
    return assess_runs(runs, invalid, now, grace)


def read_lines(paths: Iterable[str]):
    for path in paths:
        # Bound one corrupt line's memory; do not leak contents in an exception.
        with open(path, encoding="utf-8", errors="replace") as handle:
            while True:
                line = handle.readline(1024 * 1024 + 1)
                if not line:
                    break
                if len(line) > 1024 * 1024:
                    raise ValueError("log_line_limit_exceeded")
                yield line


def nonnegative(value):
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("must be finite and nonnegative")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "logs", nargs="+", help="current and rotated API v2 logs from one collector host"
    )
    parser.add_argument(
        "--grace-seconds",
        type=nonnegative,
        default=120.0,
        help="allow for log delivery delay (default: 120)",
    )
    parser.add_argument(
        "--now-epoch",
        type=nonnegative,
        default=None,
        help="observation time for offline replay; defaults to current time",
    )
    args = parser.parse_args(argv)
    try:
        runs, invalid = aggregate_lines(read_lines(args.logs))
        # Sample after reading: newly appended lines are not future-clock errors.
        now = time.time() if args.now_epoch is None else args.now_epoch
        report, code = assess_runs(runs, invalid, now, args.grace_seconds)
    except (OSError, ValueError):
        # No file names, raw lines or exception strings in shareable output.
        report, code = (
            {"error": "incomplete_log_evidence", "evidence_scope": "supplied_logs_only"},
            2,
        )
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())

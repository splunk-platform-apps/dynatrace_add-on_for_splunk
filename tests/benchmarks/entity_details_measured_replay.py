#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 David Connett
# SPDX-License-Identifier: LicenseRef-Splunk-1-2020
"""Offline real-source replay using allowlisted, aggregate Entity Details metrics.

HTTP durations are accumulated virtually, never slept. Bodies are synthetic and
use the measured mean size per type; this is not a replay of customer payloads.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import inspect
import json
import math
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tests.benchmarks import entity_details_performance as core  # noqa: E402


@dataclass(frozen=True)
class TypeMetrics:
    name: str
    count: int
    pages: int
    properties: int
    list_ms: float
    descriptor_ms: float
    detail_ms: float
    mean_detail_bytes: int


def read_metrics(path: Path) -> tuple[TypeMetrics, ...]:
    with path.open(newline="") as stream:
        rows = tuple(csv.DictReader(stream))
    metrics = tuple(
        TypeMetrics(
            name=row["entity_type"],
            count=int(row["detail_requests"]),
            pages=int(row["list_requests"]),
            properties=int(row["descriptor_properties"]),
            list_ms=float(row["list_http_ms"]),
            descriptor_ms=float(row["descriptor_http_ms"]),
            detail_ms=float(row["detail_http_ms"]),
            mean_detail_bytes=round(
                int(row["detail_response_bytes"]) / int(row["detail_requests"])
            ),
        )
        for row in rows
    )
    if len(metrics) != 13 or {item.name for item in metrics} != set(core.CUSTOMER_ENTITY_TYPES):
        raise ValueError("Expected exactly the thirteen customer type aggregates")
    if any(item.count <= 0 or item.pages != math.ceil(item.count / 50) for item in metrics):
        raise ValueError("Counts must be positive and agree with fifty-item pages")
    if any(
        int(row[key])
        for row in rows
        for key in (
            "list_failures",
            "descriptor_failures",
            "detail_failures",
            "processing_failures",
            "status_429",
        )
    ):
        raise ValueError("This replay models the observed zero-failure run only")
    if any(int(row["events_written"]) != int(row["detail_requests"]) for row in rows):
        raise ValueError("Detail and writer counts must agree")
    indexed = {item.name: item for item in metrics}
    return tuple(indexed[name] for name in core.CUSTOMER_ENTITY_TYPES)


def stage_totals(metrics: tuple[TypeMetrics, ...]) -> dict[str, float]:
    return {
        "list_seconds": sum(item.list_ms for item in metrics) / 1000,
        "descriptor_seconds": sum(item.descriptor_ms for item in metrics) / 1000,
        "detail_seconds": sum(item.detail_ms for item in metrics) / 1000,
    }


def capacity_bounds(metrics: tuple[TypeMetrics, ...]) -> dict[str, Any]:
    count = sum(item.count for item in metrics)
    stages = stage_totals(metrics)
    total = sum(stages.values())
    detail_budget_ms = (900 - stages["list_seconds"] - stages["descriptor_seconds"]) * 1000 / count
    cached_descriptors = sum(item.descriptor_ms / item.pages for item in metrics) / 1000
    concurrent = tuple(
        {
            "workers": workers,
            "ideal_http_seconds": stages["list_seconds"]
            + cached_descriptors
            + stages["detail_seconds"] / workers,
            "assumptions": "Perfectly balanced detail-only concurrency; sequential lists; one descriptor/type; no throttling or local work",
        }
        for workers in (1, 2, 4, 8, 12, 16)
    )
    return {
        "events": count,
        "pages": sum(item.pages for item in metrics),
        **stages,
        "http_seconds": total,
        "http_only_events_per_hour": count * 3600 / total,
        "max_mean_detail_ms_for_900s_without_local_work": detail_budget_ms,
        "max_events_if_only_detail_http_at_measured_mean_for_900s": 900
        * count
        / stages["detail_seconds"],
        "descriptor_cache_saving_seconds": stages["descriptor_seconds"] - cached_descriptors,
        "ideal_concurrency_projections": concurrent,
        "schedule_projections": tuple(
            {
                "schedule_seconds": interval,
                "steady_events_per_hour_http_only": count * 3600 / max(interval, total),
            }
            for interval in (300, 900)
        ),
    }


def blocked_socket(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("Offline replay attempted to open a network socket")


def replay(
    metrics: tuple[TypeMetrics, ...],
    ref: str,
    scope: str,
    scale: float,
    lookback: int = 15,
    helper_mode: str = "ucc7-no-proxy",
) -> dict[str, Any]:
    if not math.isfinite(scale) or not 0 < scale <= 1 or lookback not in (5, 15):
        raise ValueError("Replay is bounded to 0 < scale <= 1 and 5/15-minute lookbacks")
    selected = tuple(
        item for item in metrics if scope == "thirteen" or item.name in core.COMMON_ENTITY_TYPES
    )
    counts = tuple((item.name, max(1, round(item.count * scale))) for item in selected)
    workload = core.Workload(counts, page_size=50)
    indexed = {item.name: item for item in selected}
    state = core.BenchmarkSessionState()
    helper = core.build_benchmark_helper(helper_mode)
    requests_digest = hashlib.sha256()
    events_digest = hashlib.sha256()
    stages = {"list": 0.0, "property": 0.0, "detail": 0.0}
    session_count = 0
    with tempfile.TemporaryDirectory(prefix="dynatrace-measured-replay-") as directory:
        util = core._load_util_from_ref(ROOT, ref, Path(directory))
        base_session = core._make_benchmark_session_class(util.requests, workload, state)

        class MeasuredSession(base_session):
            def __init__(self) -> None:
                nonlocal session_count
                session_count += 1
                super().__init__()
                self._property_responses = {
                    item.name: core._json_bytes(
                        {
                            "type": item.name,
                            "properties": [
                                {"id": f"property_{number}"} for number in range(item.properties)
                            ],
                        }
                    )
                    for item in selected
                }

            def _prepare_detail_response(self, entity_type: str) -> bytes:
                body = json.loads(super()._prepare_detail_response(entity_type))
                body["properties"]["benchmarkPayload"] = ""
                body["properties"]["benchmarkPayload"] = "x" * max(
                    0, indexed[entity_type].mean_detail_bytes - len(core._json_bytes(body))
                )
                return core._json_bytes(body)

            def send(self, request: Any, **settings: Any) -> Any:
                parsed = urlparse(request.url)
                query = parse_qs(parsed.query)
                if parsed.path == "/api/v2/entities":
                    stage = "list"
                    token = query.get("nextPageKey", [None])[0]
                    name = (
                        unquote(token).split("|", 1)[0]
                        if token
                        else query["entitySelector"][0].split('"')[1]
                    )
                elif parsed.path.startswith("/api/v2/entityTypes/"):
                    stage, name = "property", unquote(parsed.path.rsplit("/", 1)[-1])
                else:
                    stage, name = (
                        "detail",
                        unquote(parsed.path.rsplit("/", 1)[-1]).rsplit("-", 1)[0],
                    )
                item = indexed[name]
                stages[stage] += {
                    "list": item.list_ms / item.pages,
                    "property": item.descriptor_ms / item.pages,
                    "detail": item.detail_ms / item.count,
                }[stage]
                requests_digest.update(
                    json.dumps(
                        [
                            request.method,
                            parsed.path,
                            sorted((key, tuple(value)) for key, value in query.items()),
                        ],
                        separators=(",", ":"),
                    ).encode()
                )
                response = super().send(request, **settings)
                response.encoding = "utf-8"
                return response

        kwargs = {"extra_params": list(workload.selectors), "opt_helper": helper}
        if "verify" in inspect.signature(util.execute_session).parameters:
            kwargs["verify"] = True
        start = time.perf_counter()
        events = serialized_bytes = 0
        # All side effects are scoped/restored. No token lookup, real send, or sleep.
        with (
            patch.object(util.requests, "Session", MeasuredSession),
            patch.object(util, "get_ssl_certificate_verification", lambda *a, **k: True),
            patch.object(
                util, "get_from_time", lambda minutes=60: 1_800_000_000_000 - minutes * 60_000
            ),
            patch.object(socket, "socket", blocked_socket),
        ):
            for record in util.execute_session(
                (util.Endpoint.ENTITIES, util.Endpoint.ENTITY),
                "https://benchmark.invalid",
                "synthetic-not-a-token",
                {"time": 1_800_000_000_000 - lookback * 60_000},
                **kwargs,
            ):
                encoded = json.dumps(record, sort_keys=True).encode()
                events_digest.update(encoded)
                serialized_bytes += len(encoded)
                events += 1
        elapsed = time.perf_counter() - start
    expected = core.expected_request_counts(workload)
    if events != workload.total_entities or state.requests() != expected or session_count != 1:
        raise AssertionError("Real-source event/request/session counts differed from the model")
    return {
        "ref": ref,
        "scope": scope,
        "scale": scale,
        "lookback_minutes": lookback,
        "events": events,
        "serialized_bytes": serialized_bytes,
        "requests": asdict(state.requests()),
        "sessions": session_count,
        "request_trace_sha256": requests_digest.hexdigest(),
        "event_stream_sha256": events_digest.hexdigest(),
        "virtual_stage_ms": stages,
        "virtual_http_seconds": sum(stages.values()) / 1000,
        "wall_seconds_without_network": elapsed,
        "settings_loads": helper.settings_loads,
        "proxy_lookups": helper.proxy_lookups,
        "debug_sink_bytes": helper.debug_sink_bytes,
        "requests_version": util.requests.__version__,
        "urllib3_version": util.urllib3.__version__,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metrics", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--ref", default="v2.1.8")
    parser.add_argument("--scope", choices=("seven", "thirteen"), default="thirteen")
    parser.add_argument("--scale", type=float, default=1.0)
    parser.add_argument("--lookback", type=int, default=15)
    parser.add_argument("--repetitions", type=int, default=2)
    args = parser.parse_args()
    if not 1 <= args.repetitions <= 3:
        parser.error("Repetitions must be between one and three")
    metrics = read_metrics(args.metrics)
    if args.worker:
        print(json.dumps(replay(metrics, args.ref, args.scope, args.scale, args.lookback)))
        return
    if args.output is None:
        parser.error("--output is required for a matrix")
    cases = tuple(
        (scope, scale, lookback)
        for scope, scale, lookback in (
            ("thirteen", 0.01, 15),
            ("thirteen", 0.1, 15),
            ("seven", 1.0, 15),
            ("thirteen", 1.0, 15),
            ("thirteen", 0.01, 5),
        )
    )
    results = []
    for scope, scale, lookback in cases:
        for repetition in range(args.repetitions):
            # Alternation limits consistent warm-machine/order bias.
            refs = ("v2.1.6", "v2.1.8") if repetition % 2 == 0 else ("v2.1.8", "v2.1.6")
            for ref in refs:
                print(
                    f"Running {ref} {scope} scale={scale} lookback={lookback} repeat={repetition + 1}",
                    flush=True,
                )
                completed = subprocess.run(
                    [
                        sys.executable,
                        str(Path(__file__).resolve()),
                        "--worker",
                        "--metrics",
                        str(args.metrics),
                        "--ref",
                        ref,
                        "--scope",
                        scope,
                        "--scale",
                        str(scale),
                        "--lookback",
                        str(lookback),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                result = json.loads(completed.stdout)
                results.append({**result, "repetition": repetition + 1})
                print(
                    f"  events={result['events']} wall={result['wall_seconds_without_network']:.3f}s virtual_http={result['virtual_http_seconds']:.3f}s",
                    flush=True,
                )
    comparisons = []
    for scope, scale, lookback in cases:
        rows = [
            row
            for row in results
            if (row["scope"], row["scale"], row["lookback_minutes"]) == (scope, scale, lookback)
        ]
        comparisons.append(
            {
                "scope": scope,
                "scale": scale,
                "lookback": lookback,
                "matching_request_traces": len({row["request_trace_sha256"] for row in rows}) == 1,
                "matching_event_streams": len({row["event_stream_sha256"] for row in rows}) == 1,
            }
        )
    if not all(
        row["matching_request_traces"] and row["matching_event_streams"] for row in comparisons
    ):
        raise AssertionError("Same-input cross-version parity failed")
    old = tuple(item for item in metrics if item.name in core.COMMON_ENTITY_TYPES)
    args.output.write_text(
        json.dumps(
            {
                "evidence": "Single supplied customer log; no historical runtime inferred",
                "transport": "No sockets; virtual mean latency per stage/type; synthetic mean-sized JSON bodies",
                "bounds": {"seven": capacity_bounds(old), "thirteen": capacity_bounds(metrics)},
                "comparisons": comparisons,
                "results": results,
            },
            indent=2,
        )
        + "\n"
    )
    print(
        f"Saved {len(results)} source runs; all {len(comparisons)} parity comparisons passed.",
        flush=True,
    )


if __name__ == "__main__":
    main()

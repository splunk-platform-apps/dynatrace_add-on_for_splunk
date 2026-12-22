#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 David Connett
# SPDX-License-Identifier: LicenseRef-Splunk-1-2020
"""Deterministic Entity Details simulation with invented public example defaults.

The OBSERVED_* names are retained for compatibility with the simulator API.
Their values below are synthetic, not customer measurements.
"""

from __future__ import annotations

import argparse
import configparser
import contextlib
import importlib
import importlib.util
import inspect
import io
import json
import logging
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import parse_qs, unquote, urlparse


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FIXTURE = (
    REPO_ROOT / "benchmarks" / "fixtures" / "synthetic_entity_details.inputs.conf"
)
DEFAULT_DEPLOYMENT_FIXTURE = (
    REPO_ROOT
    / "benchmarks"
    / "fixtures"
    / "synthetic_deployments.json"
)
OBSERVED_OLD_INTERVAL_MINUTES = 15.0
OBSERVED_NEW_INTERVAL_MINUTES = 120.0
OBSERVED_EVENTS_PER_RUN = 100_000
OBSERVED_OLD_EVENTS_PER_HOUR = 400_000
OBSERVED_NEW_EVENTS_PER_HOUR = 50_000

COMMON_ENTITY_TYPES = (
    "HOST",
    "PROCESS_GROUP_INSTANCE",
    "PROCESS_GROUP",
    "APPLICATION",
    "SERVICE",
    "SYNTHETIC_TEST",
    "SYNTHETIC_TEST_STEP",
)

CUSTOMER_ENTITY_TYPES = COMMON_ENTITY_TYPES + (
    "KUBERNETES_CLUSTER",
    "KUBERNETES_NODE",
    "CLOUD_APPLICATION_NAMESPACE",
    "CLOUD_APPLICATION",
    "CLOUD_APPLICATION_INSTANCE",
    "CONTAINER_GROUP_INSTANCE",
)


@dataclass(frozen=True)
class VersionSpec:
    name: str
    ref: str
    faithful_selectors: tuple[str, ...]


VERSION_SPECS = (
    VersionSpec("canonical-2.1.6", "v2.1.6", COMMON_ENTITY_TYPES),
    VersionSpec("canonical-2.1.8", "v2.1.8", CUSTOMER_ENTITY_TYPES),
)
DEFAULT_VERSION_NAMES = ",".join(version.name for version in VERSION_SPECS)


@dataclass(frozen=True)
class CustomerInput:
    stanza: str
    endpoint: str
    collection_interval_minutes: int
    scheduler_interval_seconds: int
    selectors: tuple[str, ...]


@dataclass(frozen=True)
class Workload:
    entity_counts: tuple[tuple[str, int], ...]
    page_size: int = 50
    detail_payload_bytes: int = 1_024
    property_count: int = 8

    @property
    def counts(self) -> dict[str, int]:
        return dict(self.entity_counts)

    @property
    def selectors(self) -> tuple[str, ...]:
        return tuple(entity_type for entity_type, _ in self.entity_counts)

    @property
    def total_entities(self) -> int:
        return sum(count for _, count in self.entity_counts)


@dataclass(frozen=True)
class RequestCounts:
    list_requests: int
    property_requests: int
    detail_requests: int

    @property
    def total(self) -> int:
        return self.list_requests + self.property_requests + self.detail_requests


@dataclass(frozen=True)
class LatencyModel:
    list_ms: float = 0.0
    property_ms: float = 0.0
    detail_ms: float = 0.0
    proxied_extra_ms: float = 75.0


@dataclass(frozen=True)
class EndpointLatency:
    list_ms: float = 0.0
    property_ms: float = 0.0
    detail_ms: float = 0.0


@dataclass(frozen=True)
class DeploymentProfile:
    label: str
    interval_seconds: float
    entities_per_run: int
    observed_events: int
    horizon_seconds: float = 86_400.0
    active_replicas: int = 1


@dataclass(frozen=True)
class ScheduleResult:
    policy: str
    attempts: int
    starts: int
    completions: int
    skipped_overlap: int
    events_written: int
    events_per_hour: float
    effective_cadence_seconds: float
    steady_state_events_per_hour: float


@dataclass(frozen=True)
class ScalingFit:
    intercept_seconds: float
    seconds_per_entity: float
    r_squared: float
    log_log_exponent: float
    superlinear_warning: bool


@dataclass(frozen=True)
class Scenario:
    label: str
    workload: Workload
    helper_mode: str = "info-no-proxy"
    warmups: int = 1
    repetitions: int = 3


@dataclass(frozen=True)
class WorkerResult:
    version: str
    ref: str
    scenario: str
    helper_mode: str
    total_entities: int
    page_size: int
    detail_payload_bytes: int
    property_count: int
    dependency_versions: tuple[tuple[str, str], ...]
    elapsed_samples_seconds: tuple[float, ...]
    median_seconds: float
    output_events: int
    output_bytes: int
    response_bytes: int
    request_counts: RequestCounts
    proxied_counts: RequestCounts
    proxy_lookups: int
    settings_loads: int
    debug_calls: int
    debug_characters: int
    detail_debug_characters: int
    debug_sink_bytes: int
    info_calls: int
    tls_lookups: int

    @property
    def microseconds_per_entity(self) -> float:
        if self.total_entities == 0:
            return 0.0
        return (self.median_seconds * 1_000_000.0) / self.total_entities


def normalize_selectors(value: str | Iterable[str]) -> tuple[str, ...]:
    raw_values = (value,) if isinstance(value, str) else value
    parts = (
        part.strip()
        for raw_value in raw_values
        for part in re.split(r"[~,\r\n]+", str(raw_value))
    )
    return tuple(dict.fromkeys(part for part in parts if part))


def read_customer_input(path: Path = DEFAULT_FIXTURE) -> CustomerInput:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(path)
    if len(parser.sections()) != 1:
        raise ValueError(f"Expected one input stanza in {path}")
    stanza = parser.sections()[0]
    values = parser[stanza]
    return CustomerInput(
        stanza=stanza,
        endpoint=values["dynatrace_apiv2_endpoint"],
        collection_interval_minutes=int(values["dynatrace_collection_interval"]),
        scheduler_interval_seconds=int(values["interval"]),
        selectors=normalize_selectors(
            values["dynatrace_entity_selectors_v2_textarea"]
        ),
    )


def implied_entities_per_run(
    observed_events: int,
    horizon_seconds: float,
    interval_seconds: float,
    active_replicas: int = 1,
) -> int:
    if observed_events < 0:
        raise ValueError("observed_events must be non-negative")
    if horizon_seconds <= 0 or interval_seconds <= 0:
        raise ValueError("horizon and interval must be positive")
    if active_replicas <= 0:
        raise ValueError("active_replicas must be positive")
    scheduled_runs = (horizon_seconds / interval_seconds) * active_replicas
    return round(observed_events / scheduled_runs)


def read_deployment_profiles(
    path: Path = DEFAULT_DEPLOYMENT_FIXTURE,
    active_replicas: int | None = None,
) -> tuple[DeploymentProfile, ...]:
    payload = json.loads(path.read_text())
    horizon_seconds = float(payload["horizon_seconds"])
    profiles = []
    for value in payload["profiles"]:
        replicas = (
            int(active_replicas)
            if active_replicas is not None
            else int(value.get("active_replicas", 1))
        )
        observed_events = int(value["events"])
        interval_seconds = float(value["interval_seconds"])
        profiles.append(
            DeploymentProfile(
                label=str(value["label"]),
                interval_seconds=interval_seconds,
                entities_per_run=implied_entities_per_run(
                    observed_events,
                    horizon_seconds,
                    interval_seconds,
                    replicas,
                ),
                observed_events=observed_events,
                horizon_seconds=horizon_seconds,
                active_replicas=replicas,
            )
        )
    return tuple(profiles)


def distribute_entities(
    total_entities: int, selectors: Sequence[str]
) -> tuple[tuple[str, int], ...]:
    if total_entities < 0:
        raise ValueError("total_entities must be non-negative")
    if not selectors:
        raise ValueError("selectors must not be empty")
    base, remainder = divmod(total_entities, len(selectors))
    return tuple(
        (entity_type, base + (1 if index < remainder else 0))
        for index, entity_type in enumerate(selectors)
    )


def workload_for_total(
    total_entities: int,
    selectors: Sequence[str] = CUSTOMER_ENTITY_TYPES,
    page_size: int = 50,
    detail_payload_bytes: int = 1_024,
    property_count: int = 8,
) -> Workload:
    return Workload(
        entity_counts=distribute_entities(total_entities, selectors),
        page_size=page_size,
        detail_payload_bytes=detail_payload_bytes,
        property_count=property_count,
    )


def workload_for_per_type(
    entities_per_type: int,
    selectors: Sequence[str],
    page_size: int = 50,
    detail_payload_bytes: int = 1_024,
    property_count: int = 8,
) -> Workload:
    if entities_per_type < 0:
        raise ValueError("entities_per_type must be non-negative")
    return Workload(
        entity_counts=tuple(
            (entity_type, entities_per_type) for entity_type in selectors
        ),
        page_size=page_size,
        detail_payload_bytes=detail_payload_bytes,
        property_count=property_count,
    )


def workload_for_selected_counts(
    entity_counts: Mapping[str, int],
    selectors: Sequence[str],
    page_size: int = 50,
    detail_payload_bytes: int = 1_024,
    property_count: int = 8,
) -> Workload:
    if not selectors:
        raise ValueError("selectors must not be empty")
    selected_counts = tuple(
        (entity_type, int(entity_counts.get(entity_type, 0)))
        for entity_type in selectors
    )
    if any(count < 0 for _, count in selected_counts):
        raise ValueError("entity counts must be non-negative")
    return Workload(
        entity_counts=selected_counts,
        page_size=page_size,
        detail_payload_bytes=detail_payload_bytes,
        property_count=property_count,
    )


def deployment_workloads(
    profile: DeploymentProfile,
    version: VersionSpec,
) -> tuple[tuple[str, Workload], ...]:
    fixed = workload_for_total(profile.entities_per_run, CUSTOMER_ENTITY_TYPES)
    if version.faithful_selectors == CUSTOMER_ENTITY_TYPES:
        return (("fixed-current-total", fixed),)
    reference_counts = dict(
        distribute_entities(profile.entities_per_run, CUSTOMER_ENTITY_TYPES)
    )
    faithful = workload_for_selected_counts(
        reference_counts,
        version.faithful_selectors,
    )
    return (
        ("fixed-current-total", fixed),
        ("faithful-uniform-cardinality", faithful),
    )


def expected_request_counts(workload: Workload) -> RequestCounts:
    list_requests = sum(
        max(1, math.ceil(count / workload.page_size))
        for _, count in workload.entity_counts
    )
    property_requests = sum(
        math.ceil(count / workload.page_size)
        for _, count in workload.entity_counts
        if count > 0
    )
    return RequestCounts(
        list_requests=list_requests,
        property_requests=property_requests,
        detail_requests=workload.total_entities,
    )


def expected_proxied_counts(
    version: VersionSpec, workload: Workload, proxy_enabled: bool
) -> RequestCounts:
    if not proxy_enabled:
        return RequestCounts(0, 0, 0)
    requests = expected_request_counts(workload)
    if version.name == "canonical-2.1.8":
        return requests
    return RequestCounts(requests.list_requests, 0, 0)


def projected_runtime_ms(
    request_counts: RequestCounts,
    proxied_counts: RequestCounts,
    latency: LatencyModel,
) -> float:
    base = (
        request_counts.list_requests * latency.list_ms
        + request_counts.property_requests * latency.property_ms
        + request_counts.detail_requests * latency.detail_ms
    )
    return base + (proxied_counts.total * latency.proxied_extra_ms)


def projected_direct_runtime_ms(
    request_counts: RequestCounts,
    latency: EndpointLatency,
) -> float:
    if min(latency.list_ms, latency.property_ms, latency.detail_ms) < 0:
        raise ValueError("endpoint latency must be non-negative")
    return (
        request_counts.list_requests * latency.list_ms
        + request_counts.property_requests * latency.property_ms
        + request_counts.detail_requests * latency.detail_ms
    )


def uniform_latency_to_target_ms(
    request_counts: RequestCounts,
    target_seconds: float,
    fixed_seconds: float = 0.0,
) -> float:
    if request_counts.total <= 0:
        raise ValueError("request count must be positive")
    if target_seconds < 0 or fixed_seconds < 0:
        raise ValueError("time values must be non-negative")
    remaining_seconds = max(0.0, target_seconds - fixed_seconds)
    return remaining_seconds * 1_000.0 / request_counts.total


def simulate_schedule(
    profile: DeploymentProfile,
    run_seconds: float,
    policy: str,
) -> ScheduleResult:
    if run_seconds < 0:
        raise ValueError("run_seconds must be non-negative")
    if policy not in ("skip-to-next-tick", "restart-after-completion"):
        raise ValueError(f"Unknown schedule policy: {policy}")

    nominal_attempts = math.ceil(
        profile.horizon_seconds / profile.interval_seconds
    )
    if policy == "skip-to-next-tick":
        effective_cadence_seconds = profile.interval_seconds * max(
            1,
            math.ceil(run_seconds / profile.interval_seconds),
        )
        starts = 0
        completions = 0
        active_until = -1.0
        for attempt in range(nominal_attempts):
            started_at = attempt * profile.interval_seconds
            if started_at < active_until:
                continue
            starts += 1
            active_until = started_at + run_seconds
            if active_until <= profile.horizon_seconds:
                completions += 1
    else:
        effective_cadence_seconds = max(
            profile.interval_seconds,
            run_seconds,
        )
        starts = math.ceil(
            profile.horizon_seconds / effective_cadence_seconds
        )
        completions = sum(
            1
            for start_index in range(starts)
            if (start_index * effective_cadence_seconds) + run_seconds
            <= profile.horizon_seconds
        )

    attempts = nominal_attempts * profile.active_replicas
    starts *= profile.active_replicas
    completions *= profile.active_replicas
    skipped = max(0, attempts - starts)
    events_written = completions * profile.entities_per_run
    return ScheduleResult(
        policy=policy,
        attempts=attempts,
        starts=starts,
        completions=completions,
        skipped_overlap=skipped,
        events_written=events_written,
        events_per_hour=(
            events_written * 3_600.0 / profile.horizon_seconds
        ),
        effective_cadence_seconds=effective_cadence_seconds,
        steady_state_events_per_hour=(
            profile.entities_per_run
            * profile.active_replicas
            * 3_600.0
            / effective_cadence_seconds
        ),
    )


def required_added_latency_ms(
    affected_requests: int,
    old_minutes: float = OBSERVED_OLD_INTERVAL_MINUTES,
    new_minutes: float = OBSERVED_NEW_INTERVAL_MINUTES,
) -> float:
    if affected_requests <= 0:
        raise ValueError("affected_requests must be positive")
    return ((new_minutes - old_minutes) * 60_000.0) / affected_requests


def _linear_fit(points: Sequence[tuple[float, float]]) -> tuple[float, float, float]:
    if len(points) < 2:
        return 0.0, 0.0, 1.0
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    x_mean = statistics.fmean(xs)
    y_mean = statistics.fmean(ys)
    denominator = sum((value - x_mean) ** 2 for value in xs)
    slope = (
        sum((x - x_mean) * (y - y_mean) for x, y in points) / denominator
        if denominator
        else 0.0
    )
    intercept = y_mean - (slope * x_mean)
    residual = sum((y - (intercept + (slope * x))) ** 2 for x, y in points)
    total = sum((y - y_mean) ** 2 for y in ys)
    r_squared = 1.0 - (residual / total) if total else 1.0
    return intercept, slope, r_squared


def fit_scaling(points: Sequence[tuple[int, float]]) -> ScalingFit:
    ordered = sorted(
        (float(entities), float(seconds))
        for entities, seconds in points
        if entities > 0 and seconds > 0
    )
    if len(ordered) < 2:
        return ScalingFit(0.0, 0.0, 1.0, 1.0, False)
    intercept, slope, r_squared = _linear_fit(ordered)
    log_points = [(math.log(x), math.log(y)) for x, y in ordered]
    _, exponent, _ = _linear_fit(log_points)
    first_normalized = ordered[0][1] / ordered[0][0]
    last_normalized = ordered[-1][1] / ordered[-1][0]
    superlinear = exponent > 1.15 and last_normalized > first_normalized * 1.15
    return ScalingFit(intercept, slope, r_squared, exponent, superlinear)


def read_ref_file(repo: Path, ref: str, relative_path: str) -> str:
    result = subprocess.run(
        ["git", "show", f"{ref}:{relative_path}"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def validate_ref(repo: Path, ref: str) -> None:
    subprocess.run(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _load_util_from_ref(repo: Path, ref: str, destination: Path) -> Any:
    for file_name in ("util.py", "dynatrace_types_37.py"):
        source = read_ref_file(repo, ref, f"package/bin/{file_name}")
        (destination / file_name).write_text(source)

    sys.modules.pop("dynatrace_types_37", None)
    sys.path.insert(0, str(destination))
    try:
        importlib.import_module("dynatrace_types_37")
        module_name = f"benchmark_util_{re.sub(r'[^A-Za-z0-9_]', '_', ref)}"
        specification = importlib.util.spec_from_file_location(
            module_name, destination / "util.py"
        )
        if specification is None or specification.loader is None:
            raise RuntimeError(f"Unable to load util.py from {ref}")
        module = importlib.util.module_from_spec(specification)
        specification.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(destination))


def _json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()


class BenchmarkHelper:
    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.correlation_id = "benchmark-correlation"
        self.proxy_lookups = 0
        self.settings_loads = 0
        self.debug_calls = 0
        self.debug_characters = 0
        self.detail_debug_characters = 0
        self.debug_sink_bytes = 0
        self.info_calls = 0

    def __bool__(self) -> bool:
        return self.mode != "falsey-helper"

    def _get_proxy_uri(self) -> str | None:
        self.proxy_lookups += 1
        return (
            "http://benchmark-proxy.invalid:8080"
            if self.mode in ("info-proxy", "debug-count-proxy")
            else None
        )

    def log_debug(self, message: Any) -> None:
        text = str(message)
        self.debug_calls += 1
        self.debug_characters += len(text)
        if "benchmarkPayload" in text or '"entityId":"DETAIL"' in text:
            self.detail_debug_characters += len(text)
        if self.mode == "debug-count-proxy":
            self.debug_sink_bytes += len(text.encode())

    def log_info(self, message: Any) -> None:
        del message
        self.info_calls += 1

    def log_warning(self, message: Any) -> None:
        del message

    def log_error(self, message: Any) -> None:
        raise RuntimeError(f"Benchmark source logged an error: {message}")


class UccNoProxyHelper(BenchmarkHelper):
    def __init__(self, missing_proxy_entity: bool = False) -> None:
        super().__init__(
            "ucc7-missing-proxy"
            if missing_proxy_entity
            else "ucc7-no-proxy"
        )
        with contextlib.redirect_stdout(io.StringIO()):
            from splunktaucclib.modinput_wrapper.base_modinput import BaseModInput
            from splunktaucclib.splunk_aoblib.setup_util import Setup_Util

        settings = [
            {"name": "logging", "loglevel": "INFO"},
            {"name": "certificates", "user_certificate": ""},
        ]
        if not missing_proxy_entity:
            settings.insert(
                0,
                {
                    "name": "proxy",
                    "proxy_enabled": "0",
                    "proxy_rdns": "0",
                    "proxy_type": "http",
                    "proxy_url": "",
                    "proxy_port": "",
                    "proxy_username": "",
                    "proxy_password": "",
                },
            )

        class CountingSettings:
            def __init__(self, owner: UccNoProxyHelper) -> None:
                self.owner = owner

            def load(self) -> dict[str, list[dict[str, str]]]:
                self.owner.settings_loads += 1
                return {"settings": [dict(item) for item in settings]}

        logger = logging.getLogger(f"entity-details-{id(self)}")
        logger.handlers = [logging.NullHandler()]
        logger.propagate = False
        logger.setLevel(logging.INFO)
        setup_util = Setup_Util(
            "https://127.0.0.1:8089",
            "benchmark-session",
            logger,
        )
        setup_util._Setup_Util__global_config = SimpleNamespace(
            settings=CountingSettings(self)
        )
        base_modinput = object.__new__(BaseModInput)
        base_modinput.setup_util = setup_util
        self._base_modinput = base_modinput
        self._get_proxy = BaseModInput._get_proxy_uri

    def _get_proxy_uri(self) -> None:
        self.proxy_lookups += 1
        proxy_uri = self._get_proxy(self._base_modinput)
        if proxy_uri is not None:
            raise AssertionError("No-proxy helper unexpectedly returned a URI")
        return None


def build_benchmark_helper(mode: str) -> BenchmarkHelper:
    if mode == "ucc7-no-proxy":
        return UccNoProxyHelper()
    if mode == "ucc7-missing-proxy":
        return UccNoProxyHelper(missing_proxy_entity=True)
    return BenchmarkHelper(mode)


class BenchmarkSessionState:
    def __init__(self) -> None:
        self.request_counts = {"list": 0, "property": 0, "detail": 0}
        self.proxied_counts = {"list": 0, "property": 0, "detail": 0}
        self.response_bytes = 0

    def record(self, endpoint_class: str, proxied: bool, response_bytes: int) -> None:
        self.request_counts[endpoint_class] += 1
        if proxied:
            self.proxied_counts[endpoint_class] += 1
        self.response_bytes += response_bytes

    def requests(self) -> RequestCounts:
        return RequestCounts(
            self.request_counts["list"],
            self.request_counts["property"],
            self.request_counts["detail"],
        )

    def proxied(self) -> RequestCounts:
        return RequestCounts(
            self.proxied_counts["list"],
            self.proxied_counts["property"],
            self.proxied_counts["detail"],
        )


def _make_benchmark_session_class(
    requests_module: Any, workload: Workload, state: BenchmarkSessionState
) -> type:
    original_session = requests_module.Session
    counts = workload.counts

    class BenchmarkSession(original_session):
        def __init__(self) -> None:
            super().__init__()
            self._list_responses = self._prepare_list_responses()
            self._property_responses = {
                entity_type: _json_bytes(
                    {
                        "type": entity_type,
                        "properties": [
                            {"id": f"property_{index}"}
                            for index in range(workload.property_count)
                        ],
                    }
                )
                for entity_type in counts
            }
            self._detail_responses = {
                entity_type: self._prepare_detail_response(entity_type)
                for entity_type in counts
            }

        def _prepare_list_responses(self) -> dict[tuple[str, int], bytes]:
            responses: dict[tuple[str, int], bytes] = {}
            for entity_type, entity_count in counts.items():
                page_count = max(1, math.ceil(entity_count / workload.page_size))
                for page_index in range(page_count):
                    start = page_index * workload.page_size
                    end = min(start + workload.page_size, entity_count)
                    entities = [
                        {
                            "entityId": f"{entity_type}-{index:08d}",
                            "type": entity_type,
                        }
                        for index in range(start, end)
                    ]
                    next_page = (
                        f"{entity_type}|{page_index + 1}"
                        if page_index + 1 < page_count
                        else None
                    )
                    responses[(entity_type, page_index)] = _json_bytes(
                        {
                            "entities": entities,
                            "nextPageKey": next_page,
                            "pageSize": workload.page_size,
                            "totalCount": entity_count,
                        }
                    )
            return responses

        def _prepare_detail_response(self, entity_type: str) -> bytes:
            base = {
                "displayName": "Benchmark detail",
                "entityId": "DETAIL",
                "fromRelationships": {},
                "managementZones": [],
                "properties": {"benchmarkPayload": ""},
                "tags": [],
                "toRelationships": {},
                "type": entity_type,
            }
            base_size = len(_json_bytes(base))
            base["properties"]["benchmarkPayload"] = "x" * max(
                0, workload.detail_payload_bytes - base_size
            )
            return _json_bytes(base)

        def merge_environment_settings(
            self,
            url: str,
            proxies: Mapping[str, str],
            stream: Any,
            verify: Any,
            cert: Any,
        ) -> dict[str, Any]:
            del url
            return {
                "proxies": dict(proxies),
                "stream": stream,
                "verify": verify,
                "cert": cert,
            }

        def send(self, request: Any, **settings: Any) -> Any:
            parsed = urlparse(request.url)
            query = parse_qs(parsed.query)
            if parsed.path == "/api/v2/entities":
                endpoint_class = "list"
                next_page = query.get("nextPageKey", [None])[0]
                if next_page:
                    entity_type, page_text = unquote(next_page).split("|", 1)
                    page_index = int(page_text)
                else:
                    selector = query.get("entitySelector", [""])[0]
                    match = re.search(r'type\("([^"]+)"\)', selector)
                    if not match:
                        raise AssertionError(
                            f"Missing entity type in request: {request.url}"
                        )
                    entity_type = match.group(1)
                    page_index = 0
                content = self._list_responses[(entity_type, page_index)]
            elif parsed.path.startswith("/api/v2/entityTypes/"):
                endpoint_class = "property"
                entity_type = unquote(parsed.path.rsplit("/", 1)[-1])
                content = self._property_responses[entity_type]
            elif parsed.path.startswith("/api/v2/entities/"):
                endpoint_class = "detail"
                entity_id = unquote(parsed.path.rsplit("/", 1)[-1])
                entity_type = entity_id.rsplit("-", 1)[0]
                content = self._detail_responses[entity_type]
            else:
                raise AssertionError(f"Unexpected benchmark request: {request.url}")

            proxied = bool(settings.get("proxies"))
            state.record(endpoint_class, proxied, len(content))
            response = requests_module.Response()
            response.status_code = 200
            response._content = content
            response.url = request.url
            response.request = request
            return response

    return BenchmarkSession


def _run_iteration(
    util: Any,
    version: VersionSpec,
    scenario: Scenario,
) -> tuple[float, dict[str, Any]]:
    state = BenchmarkSessionState()
    helper = build_benchmark_helper(scenario.helper_mode)
    tls_lookups = 0

    def benchmark_tls(*args: Any, **kwargs: Any) -> bool:
        nonlocal tls_lookups
        del args, kwargs
        tls_lookups += 1
        return True

    original_session = util.requests.Session
    original_tls = util.get_ssl_certificate_verification
    benchmark_session_class = _make_benchmark_session_class(
        util.requests, scenario.workload, state
    )
    util.requests.Session = benchmark_session_class
    util.get_ssl_certificate_verification = benchmark_tls

    try:
        execute_parameters = inspect.signature(util.execute_session).parameters
        supported_kwargs: dict[str, Any] = {
            "extra_params": list(scenario.workload.selectors),
            "opt_helper": helper,
        }
        outer_verify = benchmark_tls(helper)
        if "verify" in execute_parameters:
            supported_kwargs["verify"] = outer_verify

        start = time.perf_counter()
        output_events = 0
        output_bytes = 0
        for record in util.execute_session(
            (util.Endpoint.ENTITIES, util.Endpoint.ENTITY),
            "https://benchmark.invalid",
            "benchmark-token",
            {"time": "now-15m"},
            **supported_kwargs,
        ):
            output_events += 1
            output_bytes += len(json.dumps(record, sort_keys=True).encode())
        elapsed = time.perf_counter() - start
    finally:
        util.requests.Session = original_session
        util.get_ssl_certificate_verification = original_tls

    return elapsed, {
        "output_events": output_events,
        "output_bytes": output_bytes,
        "response_bytes": state.response_bytes,
        "request_counts": state.requests(),
        "proxied_counts": state.proxied(),
        "proxy_lookups": helper.proxy_lookups,
        "settings_loads": helper.settings_loads,
        "debug_calls": helper.debug_calls,
        "debug_characters": helper.debug_characters,
        "detail_debug_characters": helper.detail_debug_characters,
        "debug_sink_bytes": helper.debug_sink_bytes,
        "info_calls": helper.info_calls,
        "tls_lookups": tls_lookups,
    }


def dependency_versions() -> tuple[tuple[str, str], ...]:
    packages = ("requests", "urllib3", "splunktaucclib", "solnlib")
    versions = []
    for package in packages:
        try:
            package_version = metadata.version(package)
        except metadata.PackageNotFoundError:
            package_version = "not-installed"
        versions.append((package, package_version))
    return tuple(versions)


def execute_worker(
    repo: Path,
    version: VersionSpec,
    scenario: Scenario,
) -> WorkerResult:
    with tempfile.TemporaryDirectory(prefix="dynatrace-entity-benchmark-") as temp:
        util = _load_util_from_ref(repo, version.ref, Path(temp))
        for _ in range(scenario.warmups):
            _run_iteration(util, version, scenario)
        samples: list[float] = []
        metrics: dict[str, Any] | None = None
        for _ in range(scenario.repetitions):
            elapsed, current_metrics = _run_iteration(util, version, scenario)
            samples.append(elapsed)
            if metrics is None:
                metrics = current_metrics
            elif current_metrics != metrics:
                raise AssertionError("Deterministic benchmark counters changed")

    if metrics is None:
        raise ValueError("repetitions must be positive")
    return WorkerResult(
        version=version.name,
        ref=version.ref,
        scenario=scenario.label,
        helper_mode=scenario.helper_mode,
        total_entities=scenario.workload.total_entities,
        page_size=scenario.workload.page_size,
        detail_payload_bytes=scenario.workload.detail_payload_bytes,
        property_count=scenario.workload.property_count,
        dependency_versions=dependency_versions(),
        elapsed_samples_seconds=tuple(samples),
        median_seconds=statistics.median(samples),
        output_events=metrics["output_events"],
        output_bytes=metrics["output_bytes"],
        response_bytes=metrics["response_bytes"],
        request_counts=metrics["request_counts"],
        proxied_counts=metrics["proxied_counts"],
        proxy_lookups=metrics["proxy_lookups"],
        settings_loads=metrics["settings_loads"],
        debug_calls=metrics["debug_calls"],
        debug_characters=metrics["debug_characters"],
        detail_debug_characters=metrics["detail_debug_characters"],
        debug_sink_bytes=metrics["debug_sink_bytes"],
        info_calls=metrics["info_calls"],
        tls_lookups=metrics["tls_lookups"],
    )


def _scenario_to_dict(scenario: Scenario) -> dict[str, Any]:
    return {
        "label": scenario.label,
        "workload": asdict(scenario.workload),
        "helper_mode": scenario.helper_mode,
        "warmups": scenario.warmups,
        "repetitions": scenario.repetitions,
    }


def _scenario_from_dict(value: Mapping[str, Any]) -> Scenario:
    workload_value = value["workload"]
    return Scenario(
        label=str(value["label"]),
        workload=Workload(
            entity_counts=tuple(
                (str(entity_type), int(count))
                for entity_type, count in workload_value["entity_counts"]
            ),
            page_size=int(workload_value["page_size"]),
            detail_payload_bytes=int(workload_value["detail_payload_bytes"]),
            property_count=int(workload_value["property_count"]),
        ),
        helper_mode=str(value["helper_mode"]),
        warmups=int(value["warmups"]),
        repetitions=int(value["repetitions"]),
    )


def _request_counts_from_dict(value: Mapping[str, Any]) -> RequestCounts:
    return RequestCounts(
        int(value["list_requests"]),
        int(value["property_requests"]),
        int(value["detail_requests"]),
    )


def _worker_result_to_dict(result: WorkerResult) -> dict[str, Any]:
    value = asdict(result)
    value["microseconds_per_entity"] = result.microseconds_per_entity
    return value


def _worker_result_from_dict(value: Mapping[str, Any]) -> WorkerResult:
    return WorkerResult(
        version=str(value["version"]),
        ref=str(value["ref"]),
        scenario=str(value["scenario"]),
        helper_mode=str(value["helper_mode"]),
        total_entities=int(value["total_entities"]),
        page_size=int(value["page_size"]),
        detail_payload_bytes=int(value["detail_payload_bytes"]),
        property_count=int(value["property_count"]),
        dependency_versions=tuple(
            (str(package), str(package_version))
            for package, package_version in value.get("dependency_versions", ())
        ),
        elapsed_samples_seconds=tuple(
            float(sample) for sample in value["elapsed_samples_seconds"]
        ),
        median_seconds=float(value["median_seconds"]),
        output_events=int(value["output_events"]),
        output_bytes=int(value["output_bytes"]),
        response_bytes=int(value["response_bytes"]),
        request_counts=_request_counts_from_dict(value["request_counts"]),
        proxied_counts=_request_counts_from_dict(value["proxied_counts"]),
        proxy_lookups=int(value["proxy_lookups"]),
        settings_loads=int(value.get("settings_loads", 0)),
        debug_calls=int(value["debug_calls"]),
        debug_characters=int(value["debug_characters"]),
        detail_debug_characters=int(value["detail_debug_characters"]),
        debug_sink_bytes=int(value["debug_sink_bytes"]),
        info_calls=int(value["info_calls"]),
        tls_lookups=int(value["tls_lookups"]),
    )


def run_worker_process(
    repo: Path,
    version: VersionSpec,
    scenario: Scenario,
) -> WorkerResult:
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--worker",
        "--repo",
        str(repo),
        "--version-name",
        version.name,
        "--ref",
        version.ref,
        "--scenario-json",
        json.dumps(_scenario_to_dict(scenario), separators=(",", ":")),
    ]
    result = subprocess.run(
        command,
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )
    return _worker_result_from_dict(json.loads(result.stdout))


def build_scenarios(
    matrix: str,
    version: VersionSpec,
    customer_selectors: Sequence[str],
    helper_mode: str,
    full: bool,
    warmups: int | None = None,
    repetitions: int | None = None,
) -> tuple[Scenario, ...]:
    scenario_warmups = 1 if warmups is None else warmups
    scenario_repetitions = (
        (2 if full else 3) if repetitions is None else repetitions
    )
    if matrix == "fixed":
        totals = (1_000, 4_000, 16_000, OBSERVED_EVENTS_PER_RUN) if full else (
            250,
            1_000,
            4_000,
        )
        return tuple(
            Scenario(
                label=f"fixed-{total}",
                workload=workload_for_total(total, customer_selectors),
                helper_mode=helper_mode,
                warmups=scenario_warmups,
                repetitions=scenario_repetitions,
            )
            for total in totals
        )
    if matrix == "faithful":
        per_type_values = (100, 400, 1_600, 6_500) if full else (25, 100, 400)
        return tuple(
            Scenario(
                label=f"faithful-{per_type}-per-type",
                workload=workload_for_per_type(
                    per_type, version.faithful_selectors
                ),
                helper_mode=helper_mode,
                warmups=scenario_warmups,
                repetitions=scenario_repetitions,
            )
            for per_type in per_type_values
        )
    if matrix == "payload":
        payloads = (512, 4_096, 32_768)
        entities = 8_000 if full else 1_000
        return tuple(
            Scenario(
                label=f"payload-{payload}",
                workload=workload_for_total(
                    entities,
                    customer_selectors,
                    detail_payload_bytes=payload,
                ),
                helper_mode=helper_mode,
                warmups=scenario_warmups,
                repetitions=scenario_repetitions,
            )
            for payload in payloads
        )
    raise ValueError(f"Unknown matrix: {matrix}")


def scaling_fits(results: Sequence[WorkerResult]) -> dict[str, ScalingFit]:
    grouped: dict[str, list[tuple[int, float]]] = {}
    for result in results:
        key = f"{result.version}:{result.scenario.split('-', 1)[0]}"
        grouped.setdefault(key, []).append(
            (result.total_entities, result.median_seconds)
        )
    return {
        key: fit_scaling(points)
        for key, points in grouped.items()
        if len({entities for entities, _ in points}) >= 2
    }


def observed_projection(
    version: VersionSpec,
    customer_selectors: Sequence[str],
    latency: LatencyModel,
) -> dict[str, Any]:
    workload = workload_for_total(
        OBSERVED_EVENTS_PER_RUN, customer_selectors
    )
    requests = expected_request_counts(workload)
    proxied = expected_proxied_counts(version, workload, proxy_enabled=True)
    affected = requests.property_requests + requests.detail_requests
    return {
        "version": version.name,
        "entities": workload.total_entities,
        "request_counts": asdict(requests),
        "proxied_counts": asdict(proxied),
        "projected_minutes": projected_runtime_ms(
            requests, proxied, latency
        )
        / 60_000.0,
        "required_added_ms_per_newly_affected_request": required_added_latency_ms(
            affected
        ),
    }


def render_results(
    results: Sequence[WorkerResult],
    fits: Mapping[str, ScalingFit],
    projections: Sequence[Mapping[str, Any]],
) -> str:
    lines = [
        "# Entity Details performance simulation",
        "",
        "| Version | Scenario | Entities | Median s | us/entity | Requests | "
        "Proxied | Debug MB | TLS lookups |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for result in results:
        lines.append(
            "| {version} | {scenario} | {entities} | {seconds:.6f} | "
            "{us:.3f} | {requests} | {proxied} | {debug_mb:.3f} | {tls} |".format(
                version=result.version,
                scenario=result.scenario,
                entities=result.total_entities,
                seconds=result.median_seconds,
                us=result.microseconds_per_entity,
                requests=result.request_counts.total,
                proxied=result.proxied_counts.total,
                debug_mb=result.debug_characters / 1_000_000.0,
                tls=result.tls_lookups,
            )
        )
    lines.extend(
        [
            "",
            "## Scaling fits",
            "",
            "| Series | seconds/entity | R2 | log-log exponent | CPU projection "
            "| Warning |",
            "| --- | ---: | ---: | ---: | ---: | --- |",
        ]
    )
    for key, fit in sorted(fits.items()):
        projected_minutes = max(
            0.0,
            fit.intercept_seconds
            + (fit.seconds_per_entity * OBSERVED_EVENTS_PER_RUN),
        ) / 60.0
        lines.append(
            f"| {key} | {fit.seconds_per_entity:.9f} | "
            f"{fit.r_squared:.5f} | {fit.log_log_exponent:.4f} | "
            f"{projected_minutes:.3f} min at {OBSERVED_EVENTS_PER_RUN:,} | "
            f"{'superlinear' if fit.superlinear_warning else 'linear-compatible'} |"
        )
    lines.extend(
        [
            "",
            "## Observed-scale virtual projection",
            "",
            "| Version | Requests | Proxied | Projected proxy-added minutes | "
            "Required added ms/affected request |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for projection in projections:
        request_total = sum(projection["request_counts"].values())
        proxied_total = sum(projection["proxied_counts"].values())
        lines.append(
            f"| {projection['version']} | {request_total} | {proxied_total} | "
            f"{projection['projected_minutes']:.3f} | "
            f"{projection['required_added_ms_per_newly_affected_request']:.3f} |"
        )
    projection_by_version = {
        str(projection["version"]): float(projection["projected_minutes"])
        for projection in projections
    }
    old_projection = projection_by_version.get("canonical-2.1.6")
    new_projection = projection_by_version.get("canonical-2.1.8")
    if old_projection is not None and new_projection is not None:
        lines.extend(
            [
                "",
                "At the default 68 ms proxy-path assumption, the 2.1.8 minus "
                f"2.1.6 projection is {new_projection - old_projection:.3f} "
                "minutes. The observed collection-duration increase was "
                f"{OBSERVED_NEW_INTERVAL_MINUTES - OBSERVED_OLD_INTERVAL_MINUTES:.3f} "
                "minutes.",
            ]
        )
    lines.extend(
        [
            "",
            "Measured rows use a zero-latency mock. Projection rows are "
            "arithmetic models, not reproduced network timings.",
        ]
    )
    return "\n".join(lines)


def _load_entity_counts(path: str | None) -> dict[str, dict[str, int]]:
    if not path:
        return {}
    payload = json.loads(Path(path).read_text())
    return {
        str(label): {
            str(entity_type): int(count)
            for entity_type, count in counts.items()
        }
        for label, counts in payload.items()
    }


def _deployment_workloads_for_counts(
    profile: DeploymentProfile,
    version: VersionSpec,
    observed_counts: Mapping[str, int] | None,
) -> tuple[tuple[str, Workload], ...]:
    if observed_counts is None:
        return deployment_workloads(profile, version)
    fixed = workload_for_selected_counts(observed_counts, CUSTOMER_ENTITY_TYPES)
    faithful = workload_for_selected_counts(
        observed_counts,
        version.faithful_selectors,
    )
    if faithful.entity_counts == fixed.entity_counts:
        return (("fixed-observed-cardinality", fixed),)
    return (
        ("fixed-observed-cardinality", fixed),
        ("faithful-observed-cardinality", faithful),
    )


def _profile_for_workload(
    profile: DeploymentProfile,
    workload: Workload,
) -> DeploymentProfile:
    return DeploymentProfile(
        label=profile.label,
        interval_seconds=profile.interval_seconds,
        entities_per_run=workload.total_entities,
        observed_events=profile.observed_events,
        horizon_seconds=profile.horizon_seconds,
        active_replicas=profile.active_replicas,
    )


def _deployment_latency_cases(
    profile: DeploymentProfile,
    request_counts: RequestCounts,
    local_cpu_seconds: float,
    production_fit_ms: float,
    user_latency: EndpointLatency | None,
) -> tuple[tuple[str, EndpointLatency], ...]:
    budget_ms = uniform_latency_to_target_ms(
        request_counts,
        profile.interval_seconds,
        local_cpu_seconds,
    )
    cases = [
        ("zero-transport", EndpointLatency()),
        (
            "configured-interval-budget",
            EndpointLatency(budget_ms, budget_ms, budget_ms),
        ),
        (
            "synthetic-120m-fit",
            EndpointLatency(
                production_fit_ms,
                production_fit_ms,
                production_fit_ms,
            ),
        ),
    ]
    if user_latency is not None:
        cases.append(("user-supplied", user_latency))
    return tuple(cases)


def _render_deployment_report(
    profiles: Sequence[DeploymentProfile],
    measured: Sequence[WorkerResult],
    projections: Sequence[Mapping[str, Any]],
    production_fit_ms: float,
) -> str:
    lines = [
        "# Entity Details no-proxy deployment simulation",
        "",
        "## Inferred current deployment profiles",
        "",
        "| Profile | Interval | Observed 24h events | Active replicas | "
        "Implied events/run |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for profile in profiles:
        lines.append(
            f"| {profile.label} | {profile.interval_seconds:.0f}s | "
            f"{profile.observed_events:,} | {profile.active_replicas} | "
            f"{profile.entities_per_run:,} |"
        )
    lines.extend(
        [
            "",
            "The events/run values assume every configured run completed in the "
            "24-hour screenshot window. They are calibration inputs, not proof.",
            "",
            "## Measured real-source, zero-network runs",
            "",
            "| Version | Profile | Runtime | Entities | Requests | Median s | "
            "Helper lookups | Settings loads | Proxied | Debug MB |",
            "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | "
            "---: |",
        ]
    )
    for result in measured:
        profile_name = result.scenario.split("-fixed", 1)[0].removeprefix(
            "deployment-"
        )
        runtime = " ".join(
            f"{package}={version}"
            for package, version in result.dependency_versions
            if package in ("requests", "splunktaucclib")
        )
        lines.append(
            f"| {result.version} | {profile_name} | {runtime} | "
            f"{result.total_entities:,} | {result.request_counts.total:,} | "
            f"{result.median_seconds:.3f} | {result.proxy_lookups:,} | "
            f"{result.settings_loads:,} | {result.proxied_counts.total:,} | "
            f"{result.debug_characters / 1_000_000.0:.3f} |"
        )
    lines.extend(
        [
            "",
            "## Virtual direct-latency and scheduling projections",
            "",
            f"The production-fit uniform direct latency is {production_fit_ms:.3f} "
            "ms/request after the measured local CPU component. No proxy latency "
            "is modeled.",
            "",
            "| Version | Profile | Workload | Entities | Requests | Latency case | "
            "Direct ms/req | Run min | Policy | Completed/day | Skipped | "
            "Window events/hour | Steady events/hour |",
            "| --- | --- | --- | ---: | ---: | --- | ---: | ---: | --- | "
            "---: | ---: | ---: | ---: |",
        ]
    )
    for row in projections:
        latency = row["latency"]
        uniform_latency = (
            latency["detail_ms"]
            if latency["list_ms"] == latency["property_ms"] == latency["detail_ms"]
            else float("nan")
        )
        schedule = row["schedule"]
        lines.append(
            f"| {row['version']} | {row['profile']} | {row['workload_mode']} | "
            f"{row['entities']:,} | {sum(row['request_counts'].values()):,} | "
            f"{row['latency_case']} | {uniform_latency:.3f} | "
            f"{row['projected_run_seconds'] / 60.0:.3f} | "
            f"{schedule['policy']} | {schedule['completions']} | "
            f"{schedule['skipped_overlap']} | "
            f"{schedule['events_per_hour']:.1f} | "
            f"{schedule['steady_state_events_per_hour']:.1f} |"
        )
    lines.extend(
        [
            "",
            f"Original reported rates: {OBSERVED_OLD_EVENTS_PER_HOUR:,}/hour "
            f"before upgrade and {OBSERVED_NEW_EVENTS_PER_HOUR:,}/hour after.",
            "",
            "Measured rows execute real historical util.py with a deterministic "
            "no-socket transport. Projection rows use a virtual clock and are not "
            "a reproduction of customer API latency or collector topology.",
        ]
    )
    return "\n".join(lines)


def _run_deployment_matrix(
    arguments: argparse.Namespace,
    versions: Sequence[VersionSpec],
) -> int:
    profiles = read_deployment_profiles(
        Path(arguments.deployment_fixture),
        active_replicas=arguments.active_replicas,
    )
    requested_profiles = set(
        normalize_selectors(arguments.deployment_profiles)
    )
    if requested_profiles:
        available_profiles = {profile.label for profile in profiles}
        missing_profiles = requested_profiles - available_profiles
        if missing_profiles:
            raise ValueError(
                f"Unknown deployment profiles: {sorted(missing_profiles)}"
            )
        profiles = tuple(
            profile
            for profile in profiles
            if profile.label in requested_profiles
        )
    entity_counts = _load_entity_counts(arguments.entity_counts_json)
    measured: list[WorkerResult] = []
    measured_by_version_profile: dict[tuple[str, str], WorkerResult] = {}

    if not arguments.projection_only:
        warmups = 0 if arguments.warmups is None else arguments.warmups
        repetitions = 1 if arguments.repetitions is None else arguments.repetitions
        for version in versions:
            for profile in profiles:
                fixed_workload = _deployment_workloads_for_counts(
                    profile,
                    version,
                    entity_counts.get(profile.label),
                )[0][1]
                scenario = Scenario(
                    label=f"deployment-{profile.label}-fixed",
                    workload=fixed_workload,
                    helper_mode=arguments.deployment_helper_mode,
                    warmups=warmups,
                    repetitions=repetitions,
                )
                result = run_worker_process(Path(arguments.repo), version, scenario)
                measured.append(result)
                measured_by_version_profile[(version.name, profile.label)] = result
                print(
                    f"completed {result.version} {result.scenario}: "
                    f"{result.median_seconds:.6f}s",
                    file=sys.stderr,
                )

    production = next(
        (profile for profile in profiles if profile.label == "production"),
        profiles[-1],
    )
    production_workload = _deployment_workloads_for_counts(
        production,
        next(
            version
            for version in VERSION_SPECS
            if version.name == "canonical-2.1.8"
        ),
        entity_counts.get(production.label),
    )[0][1]
    production_requests = expected_request_counts(production_workload)
    production_result = measured_by_version_profile.get(
        ("canonical-2.1.8", production.label)
    )
    production_cpu = production_result.median_seconds if production_result else 0.0
    production_fit_ms = uniform_latency_to_target_ms(
        production_requests,
        OBSERVED_NEW_INTERVAL_MINUTES * 60.0,
        production_cpu,
    )

    user_latency = None
    if any(
        value is not None
        for value in (
            arguments.direct_list_ms,
            arguments.direct_property_ms,
            arguments.direct_detail_ms,
        )
    ):
        user_latency = EndpointLatency(
            arguments.direct_list_ms or 0.0,
            arguments.direct_property_ms or 0.0,
            arguments.direct_detail_ms or 0.0,
        )

    projections: list[dict[str, Any]] = []
    for version in versions:
        for profile in profiles:
            measured_result = measured_by_version_profile.get(
                (version.name, profile.label)
            )
            measured_cpu = measured_result.median_seconds if measured_result else 0.0
            measured_entities = (
                measured_result.total_entities if measured_result else 0
            )
            for workload_mode, workload in _deployment_workloads_for_counts(
                profile,
                version,
                entity_counts.get(profile.label),
            ):
                request_counts = expected_request_counts(workload)
                local_cpu_seconds = (
                    measured_cpu * workload.total_entities / measured_entities
                    if measured_entities
                    else 0.0
                )
                workload_profile = _profile_for_workload(profile, workload)
                for latency_name, latency in _deployment_latency_cases(
                    workload_profile,
                    request_counts,
                    local_cpu_seconds,
                    production_fit_ms,
                    user_latency,
                ):
                    projected_run_seconds = local_cpu_seconds + (
                        projected_direct_runtime_ms(request_counts, latency) / 1_000.0
                    )
                    for policy in (
                        "skip-to-next-tick",
                        "restart-after-completion",
                    ):
                        projections.append(
                            {
                                "version": version.name,
                                "ref": version.ref,
                                "profile": profile.label,
                                "workload_mode": workload_mode,
                                "selectors": workload.selectors,
                                "entities": workload.total_entities,
                                "request_counts": asdict(request_counts),
                                "effective_proxied_requests": 0,
                                "local_cpu_seconds": local_cpu_seconds,
                                "local_cpu_source": (
                                    "measured"
                                    if workload.total_entities == measured_entities
                                    else "linear-scaled-from-fixed"
                                ),
                                "latency_case": latency_name,
                                "latency": asdict(latency),
                                "projected_run_seconds": projected_run_seconds,
                                "schedule": asdict(
                                    simulate_schedule(
                                        workload_profile,
                                        projected_run_seconds,
                                        policy,
                                    )
                                ),
                            }
                        )

    report = _render_deployment_report(
        profiles,
        measured,
        projections,
        production_fit_ms,
    )
    print(report)
    if arguments.json_out:
        output = {
            "profiles": [asdict(profile) for profile in profiles],
            "measured_results": [
                _worker_result_to_dict(result) for result in measured
            ],
            "production_fit_uniform_direct_ms": production_fit_ms,
            "projections": projections,
        }
        Path(arguments.json_out).write_text(json.dumps(output, indent=2) + "\n")
    return 0


def _parse_versions(names: str) -> tuple[VersionSpec, ...]:
    requested = set(normalize_selectors(names))
    selected = tuple(version for version in VERSION_SPECS if version.name in requested)
    missing = requested - {version.name for version in selected}
    if missing:
        raise ValueError(f"Unknown versions: {sorted(missing)}")
    return selected


def _worker_main(arguments: argparse.Namespace) -> int:
    version = VersionSpec(
        arguments.version_name,
        arguments.ref,
        CUSTOMER_ENTITY_TYPES,
    )
    scenario = _scenario_from_dict(json.loads(arguments.scenario_json))
    result = execute_worker(Path(arguments.repo), version, scenario)
    print(json.dumps(_worker_result_to_dict(result), separators=(",", ":")))
    return 0


def _parent_main(arguments: argparse.Namespace) -> int:
    if arguments.warmups is not None and arguments.warmups < 0:
        raise ValueError("--warmups must be non-negative")
    if arguments.repetitions is not None and arguments.repetitions <= 0:
        raise ValueError("--repetitions must be positive")
    customer = read_customer_input(Path(arguments.fixture))
    versions = _parse_versions(arguments.versions)
    if arguments.matrix == "deployment" and arguments.versions == DEFAULT_VERSION_NAMES:
        versions = tuple(
            version
            for version in versions
            if version.name in ("canonical-2.1.6", "canonical-2.1.8")
        )
    for version in versions:
        validate_ref(Path(arguments.repo), version.ref)

    if arguments.matrix == "deployment":
        return _run_deployment_matrix(arguments, versions)

    matrices = (
        ("fixed", "faithful", "payload")
        if arguments.matrix == "all"
        else (arguments.matrix,)
    )
    results: list[WorkerResult] = []
    for matrix in matrices:
        for version in versions:
            scenarios = build_scenarios(
                matrix,
                version,
                customer.selectors,
                arguments.helper_mode,
                arguments.full,
                arguments.warmups,
                arguments.repetitions,
            )
            for scenario in scenarios:
                result = run_worker_process(Path(arguments.repo), version, scenario)
                results.append(result)
                print(
                    f"completed {result.version} {result.scenario}: "
                    f"{result.median_seconds:.6f}s",
                    file=sys.stderr,
                )

    latency = LatencyModel(proxied_extra_ms=arguments.proxy_extra_ms)
    fits = scaling_fits(results)
    projections = tuple(
        observed_projection(version, customer.selectors, latency)
        for version in versions
    )
    report = render_results(results, fits, projections)
    print(report)

    if arguments.json_out:
        output = {
            "customer_input": asdict(customer),
            "results": [_worker_result_to_dict(result) for result in results],
            "scaling_fits": {
                key: asdict(value) for key, value in fits.items()
            },
            "observed_projections": projections,
        }
        Path(arguments.json_out).write_text(json.dumps(output, indent=2) + "\n")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--repo", default=str(REPO_ROOT))
    parser.add_argument("--version-name", help=argparse.SUPPRESS)
    parser.add_argument("--ref", help=argparse.SUPPRESS)
    parser.add_argument("--scenario-json", help=argparse.SUPPRESS)
    parser.add_argument("--fixture", default=str(DEFAULT_FIXTURE))
    parser.add_argument(
        "--versions",
        default=DEFAULT_VERSION_NAMES,
    )
    parser.add_argument(
        "--matrix",
        choices=("fixed", "faithful", "payload", "deployment", "all"),
        default="all",
    )
    parser.add_argument(
        "--helper-mode",
        choices=(
            "info-no-proxy",
            "info-proxy",
            "debug-count-proxy",
            "falsey-helper",
            "ucc7-no-proxy",
            "ucc7-missing-proxy",
        ),
        default="info-no-proxy",
    )
    parser.add_argument("--proxy-extra-ms", type=float, default=68.0)
    parser.add_argument(
        "--deployment-fixture",
        default=str(DEFAULT_DEPLOYMENT_FIXTURE),
    )
    parser.add_argument(
        "--deployment-helper-mode",
        choices=("ucc7-no-proxy", "ucc7-missing-proxy", "info-no-proxy"),
        default="ucc7-no-proxy",
    )
    parser.add_argument(
        "--deployment-profiles",
        default="qa,production",
        help="Comma-separated deployment fixture profiles to execute",
    )
    parser.add_argument("--active-replicas", type=int)
    parser.add_argument("--entity-counts-json")
    parser.add_argument("--direct-list-ms", type=float)
    parser.add_argument("--direct-property-ms", type=float)
    parser.add_argument("--direct-detail-ms", type=float)
    parser.add_argument("--projection-only", action="store_true")
    parser.add_argument(
        "--warmups",
        type=int,
        help="Override warm-up iterations per scenario",
    )
    parser.add_argument(
        "--repetitions",
        type=int,
        help="Override measured iterations per scenario",
    )
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--json-out")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    if arguments.worker:
        return _worker_main(arguments)
    return _parent_main(arguments)


if __name__ == "__main__":
    raise SystemExit(main())

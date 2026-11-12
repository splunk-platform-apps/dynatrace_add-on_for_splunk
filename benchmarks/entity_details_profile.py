from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import time
from configparser import ConfigParser, Error as ConfigParserError
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from dynatrace_entity_request import (
    REQUEST_LIST, REQUEST_DESCRIPTOR, REQUEST_DETAIL, UNKNOWN_ENTITY_TYPE,
    normalize_entity_type, entity_type_from_selector, request_kind_from_endpoint_name,
)


PROFILE_ENVIRONMENT_VARIABLE = "DYNATRACE_ENTITY_DETAILS_PROFILE"
PROFILE_SCHEDULE_ENVIRONMENT_VARIABLE = "DYNATRACE_ENTITY_PROFILE_SCHEDULE_SECONDS"
PROFILE_LEGACY_ENVIRONMENT_VARIABLE = "DYNATRACE_ENTITY_PROFILE_LEGACY"
PROFILE_LEGACY_UTIL_ENVIRONMENT_VARIABLE = "DYNATRACE_ENTITY_PROFILE_216_UTIL"
PROFILE_CONTROL_FILE_NAME = "dynatrace_entity_profile.conf"
CANONICAL_216_UTIL_SHA256 = (
    "6b10977c1db14d1c5a5b5653d56aa8bd470328ed72e28749d0fc97026ce2403b"
)


@dataclass(frozen=True)
class RequestObservation:
    entity_type: str
    request_kind: str
    duration_ms: float
    status_code: int
    response_bytes: int
    result_items: int
    successful: bool
    proxy_used: bool = False


@dataclass(frozen=True)
class RequestSummary:
    entity_type: str
    request_kind: str
    requests: int
    successful_requests: int
    error_requests: int
    transport_errors: int
    status_2xx: int
    status_3xx: int
    status_4xx: int
    status_5xx: int
    proxied_requests: int
    result_items: int
    response_bytes: int
    total_ms: float
    mean_ms: float
    p50_ms: float
    p95_ms: float
    max_ms: float


def default_profile_control_path(module_path: Path = Path(__file__)) -> Path:
    return module_path.resolve().parent.parent / "local" / PROFILE_CONTROL_FILE_NAME


def load_profile_control(path: Optional[Path] = None) -> Mapping[str, str]:
    control_path = path or default_profile_control_path()
    if not control_path.is_file():
        return {}
    parser = ConfigParser(interpolation=None)
    try:
        parser.read(control_path, encoding="utf-8")
    except (OSError, ConfigParserError):
        return {}
    return dict(parser.items("profile")) if parser.has_section("profile") else {}


def _profile_setting(
    environment: Mapping[str, str],
    environment_name: str,
    control: Optional[Mapping[str, str]],
    control_name: str,
) -> str:
    environment_value = environment.get(environment_name)
    if environment_value is not None:
        return environment_value
    return (control or {}).get(control_name, "")


def profiling_enabled(
    environment: Mapping[str, str] = os.environ,
    control: Optional[Mapping[str, str]] = None,
) -> bool:
    return _profile_setting(
        environment, PROFILE_ENVIRONMENT_VARIABLE, control, "enabled"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
    }


def legacy_profiling_enabled(
    environment: Mapping[str, str] = os.environ,
    control: Optional[Mapping[str, str]] = None,
) -> bool:
    return _profile_setting(
        environment, PROFILE_LEGACY_ENVIRONMENT_VARIABLE, control, "legacy_enabled"
    ).strip().lower() in {
        "1",
        "true",
        "yes",
    }


def profile_schedule_seconds(
    environment: Mapping[str, str] = os.environ,
    control: Optional[Mapping[str, str]] = None,
) -> int:
    value = _profile_setting(
        environment,
        PROFILE_SCHEDULE_ENVIRONMENT_VARIABLE,
        control,
        "schedule_seconds",
    ).strip()
    try:
        parsed = int(value)
    except ValueError:
        return 0
    return parsed if parsed in (300, 900) else 0


def legacy_util_path(
    environment: Mapping[str, str] = os.environ,
    control: Optional[Mapping[str, str]] = None,
) -> str:
    return _profile_setting(
        environment,
        PROFILE_LEGACY_UTIL_ENVIRONMENT_VARIABLE,
        control,
        "legacy_util",
    ).strip()


def classify_request_url(
    url: str, current_entity_type: Optional[str]
) -> Optional[Tuple[str, str]]:
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    if path.endswith("/api/v2/entities"):
        selector = parse_qs(parsed.query).get("entitySelector", [None])[0]
        entity_type = entity_type_from_selector(selector) or current_entity_type
        return REQUEST_LIST, normalize_entity_type(entity_type)
    if "/api/v2/entityTypes/" in path:
        return REQUEST_DESCRIPTOR, normalize_entity_type(unquote(path.rsplit("/", 1)[1]))
    if "/api/v2/entities/" in path:
        return REQUEST_DETAIL, normalize_entity_type(current_entity_type)
    return None


def _nearest_rank(values: Iterable[float], percentile: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    rank = max(1, math.ceil(percentile * len(ordered)))
    return ordered[rank - 1]


def summarize_observations(
    observations: Iterable[RequestObservation],
) -> Tuple[RequestSummary, ...]:
    grouped: Dict[Tuple[str, str], List[RequestObservation]] = {}
    for observation in observations:
        key = observation.entity_type, observation.request_kind
        grouped.setdefault(key, []).append(observation)

    summaries = []
    for (entity_type, request_kind), group in sorted(grouped.items()):
        durations = [observation.duration_ms for observation in group]
        total_ms = sum(durations)
        successes = sum(observation.successful for observation in group)
        status_codes = [observation.status_code for observation in group]
        summaries.append(
            RequestSummary(
                entity_type=entity_type,
                request_kind=request_kind,
                requests=len(group),
                successful_requests=successes,
                error_requests=len(group) - successes,
                transport_errors=sum(code == 0 for code in status_codes),
                status_2xx=sum(200 <= code < 300 for code in status_codes),
                status_3xx=sum(300 <= code < 400 for code in status_codes),
                status_4xx=sum(400 <= code < 500 for code in status_codes),
                status_5xx=sum(500 <= code < 600 for code in status_codes),
                proxied_requests=sum(observation.proxy_used for observation in group),
                result_items=sum(observation.result_items for observation in group),
                response_bytes=sum(observation.response_bytes for observation in group),
                total_ms=round(total_ms, 3),
                mean_ms=round(total_ms / len(group), 3),
                p50_ms=round(_nearest_rank(durations, 0.50), 3),
                p95_ms=round(_nearest_rank(durations, 0.95), 3),
                max_ms=round(max(durations), 3),
            )
        )
    return tuple(summaries)


def safe_profile_report(
    source: str,
    selection: str,
    lookback_minutes: int,
    schedule_seconds: int,
    event_count: int,
    run_duration_ms: float,
    observations: Iterable[RequestObservation],
) -> Mapping[str, Any]:
    allowed_sources = {"canonical-2.1.6", "canonical-2.1.8"}
    allowed_selections = {"fixed-seven", "forced-thirteen", "configured"}
    if source not in allowed_sources:
        raise ValueError("Unsupported profile source")
    if selection not in allowed_selections:
        raise ValueError("Unsupported profile selection")
    if lookback_minutes not in (5, 15):
        raise ValueError("Profile lookback must be 5 or 15 minutes")
    if schedule_seconds not in (300, 900):
        raise ValueError("Profile schedule must be 300 or 900 seconds")

    summaries = summarize_observations(observations)
    return {
        "schema": 1,
        "source": source,
        "selection": selection,
        "lookback_minutes": lookback_minutes,
        "schedule_seconds": schedule_seconds,
        "event_count": event_count,
        "run_duration_ms": round(run_duration_ms, 3),
        "request_count": sum(summary.requests for summary in summaries),
        "error_count": sum(summary.error_requests for summary in summaries),
        "groups": [asdict(summary) for summary in summaries],
    }


def safe_profile_log_message(correlation_id: Any, report: Mapping[str, Any]) -> str:
    return "correlation_id: {}, entity_details_profile={}".format(
        correlation_id,
        json.dumps(report, separators=(",", ":"), sort_keys=True),
    )


def _response_result_items(response: Any, request_kind: str) -> int:
    if not 200 <= int(response.status_code) < 400:
        return 0
    if request_kind == REQUEST_DETAIL:
        return 1
    try:
        payload = response.json()
    except (TypeError, ValueError, json.JSONDecodeError):
        return 0
    if not isinstance(payload, Mapping):
        return 0
    key = "entities" if request_kind == REQUEST_LIST else "properties"
    values = payload.get(key)
    return len(values) if isinstance(values, list) else 0


class RequestProfileRecorder:
    def __init__(self) -> None:
        self._observations: List[RequestObservation] = []
        self._current_entity_type: Optional[str] = None

    @property
    def observations(self) -> Tuple[RequestObservation, ...]:
        return tuple(self._observations)

    @property
    def current_entity_type(self) -> Optional[str]:
        return self._current_entity_type

    def send(
        self,
        send_request: Callable[[], Any],
        request_kind: str,
        entity_type: Optional[str],
        proxy_used: bool = False,
    ) -> Any:
        normalized_type = normalize_entity_type(
            entity_type or self._current_entity_type
        )
        if normalized_type != UNKNOWN_ENTITY_TYPE:
            self._current_entity_type = normalized_type

        started_ns = time.perf_counter_ns()
        try:
            response = send_request()
        except Exception:
            duration_ms = (time.perf_counter_ns() - started_ns) / 1_000_000
            self._observations.append(
                RequestObservation(
                    entity_type=normalized_type,
                    request_kind=request_kind,
                    duration_ms=duration_ms,
                    status_code=0,
                    response_bytes=0,
                    result_items=0,
                    successful=False,
                    proxy_used=proxy_used,
                )
            )
            raise

        duration_ms = (time.perf_counter_ns() - started_ns) / 1_000_000
        status_code = int(response.status_code)
        self._observations.append(
            RequestObservation(
                entity_type=normalized_type,
                request_kind=request_kind,
                duration_ms=duration_ms,
                status_code=status_code,
                response_bytes=len(response.content),
                result_items=_response_result_items(response, request_kind),
                successful=200 <= status_code < 400,
                proxy_used=proxy_used,
            )
        )
        return response


@contextmanager
def profile_requests_session(
    requests_module: Any, recorder: RequestProfileRecorder
) -> Iterator[None]:
    original_send = requests_module.sessions.Session.send

    def profiled_send(session: Any, request: Any, **kwargs: Any) -> Any:
        classification = classify_request_url(
            request.url, recorder.current_entity_type
        )
        if classification is None:
            return original_send(session, request, **kwargs)
        request_kind, entity_type = classification
        return recorder.send(
            lambda: original_send(session, request, **kwargs),
            request_kind,
            entity_type,
            proxy_used=bool(kwargs.get("proxies")),
        )

    requests_module.sessions.Session.send = profiled_send
    try:
        yield
    finally:
        requests_module.sessions.Session.send = original_send


def load_verified_canonical_216_util(path: Path) -> Any:
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != CANONICAL_216_UTIL_SHA256:
        raise ValueError("Canonical 2.1.6 util.py hash mismatch")
    specification = importlib.util.spec_from_file_location(
        "dynatrace_profile_canonical_216_util", path
    )
    if specification is None or specification.loader is None:
        raise RuntimeError("Unable to load canonical 2.1.6 util.py")
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module

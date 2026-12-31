"""Owned HTTP sessions, bounded admission and cancellable response IO."""

from __future__ import annotations

import io
import json
import math
import socket
import threading
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable
from urllib.parse import urlsplit

import requests
import urllib3
from urllib3.util.ssltransport import SSLTransport

from dynatrace_entity_plan import CollectionError, Policy, RequestSpec, dispatch_query


@dataclass(frozen=True)
class TransportConfig:
    tenant: str = field(repr=False)
    token: str = field(repr=False)
    verify: object = field(default=True, repr=False)
    proxies: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    cert: object = field(default=None, repr=False)
    version_header: str | None = None


def snapshot_transport(
    tenant, token, verify=True, proxies=None, version_header=None
) -> TransportConfig:
    parsed = urlsplit(tenant)
    local_http = parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")
    if (
        (parsed.scheme != "https" and not local_http)
        or not parsed.hostname
        or (parsed.username or parsed.password or parsed.query or parsed.fragment)
    ):
        raise CollectionError("invalid_tenant")
    # Only the coordinator invokes helpers or resolves process environment settings.
    with requests.Session() as session:
        settings = session.merge_environment_settings(
            tenant.rstrip("/") + "/api/v2/entities", dict(proxies or {}), True, verify, None
        )
    return TransportConfig(
        tenant.rstrip("/"),
        token,
        settings["verify"],
        tuple(settings["proxies"].items()),
        settings["cert"],
        version_header,
    )


@dataclass(frozen=True)
class Observation:
    kind: str
    entity_type: str
    status: int
    code: str
    http_ms: float
    headers_ms: float
    body_ms: float
    response_bytes: int
    admission_ms: float = 0.0


@dataclass(frozen=True)
class HttpResult:
    body: bytes = field(repr=False)
    observations: tuple[Observation, ...]
    error: str | None = None
    status: int = 0


def retry_after_seconds(value: str, now: datetime | None = None) -> float | None:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            seconds = (date - (now or datetime.now(timezone.utc))).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    return max(0.0, seconds) if math.isfinite(seconds) else None


def retry_delay(attempt: int, ordinal: int, retry_after: float | None) -> float:
    # Stateless deterministic jitter; no shared random generator.
    backoff = min(8.0, 0.25 * 2**attempt) + ((ordinal + attempt) % 17) / 100
    return max(backoff, retry_after or 0.0)


class Admission:
    """All mutation here is protected; requests/retries share this one budget."""

    def __init__(self, policy: Policy, cancelled: threading.Event):
        self.policy = policy
        self.cancelled = cancelled
        self.condition = threading.Condition()
        self.next_at = 0.0
        self.cooldown_until = 0.0
        self.requests = 0
        self.active = 0
        self.high_water = 0

    def acquire(self, deadline: float):
        with self.condition:
            while True:
                now = time.monotonic()
                if self.cancelled.is_set():
                    raise CollectionError("cancelled")
                if now >= deadline:
                    raise CollectionError("request_deadline")
                if self.requests >= self.policy.max_requests:
                    raise CollectionError("request_budget_exhausted")
                at = max(self.next_at, self.cooldown_until)
                if self.active < self.policy.workers and now >= at:
                    self.active += 1
                    if self.policy.diagnostics:
                        self.high_water = max(self.high_water, self.active)
                    self.requests += 1
                    self.next_at = now + 1 / self.policy.requests_per_second
                    return
                rate_wait = at - now if at > now else 0.1
                self.condition.wait(min(0.1, deadline - now, rate_wait))

    def release(self):
        with self.condition:
            self.active -= 1
            self.condition.notify_all()

    def cooldown(self, seconds: float):
        with self.condition:
            self.cooldown_until = max(self.cooldown_until, time.monotonic() + seconds)
            self.condition.notify_all()


def _response_socket(response):
    """Pinned urllib3 socket adapter, exercised by real HTTP(S)/proxy tests.

    Closing a buffered response from another thread can wait on the reader lock.
    Shutdown the owned socket instead, then let its owning worker close normally.
    This also bounds slow trickles that never trigger an inactivity timeout.
    """
    connection = getattr(response.raw, "_connection", None)
    sock = getattr(connection, "sock", None)
    if sock is None:
        fp = getattr(getattr(response.raw, "_fp", None), "fp", None)
        sock = getattr(getattr(fp, "raw", None), "_sock", None)
    # HTTPS-over-HTTPS uses a TLS-in-TLS wrapper without shutdown(). Interrupt
    # its owned underlying socket, not the buffered reader or TLS state machine.
    if isinstance(sock, SSLTransport):
        sock = sock.socket
    return sock if isinstance(sock, socket.socket) else None


def _body(response, cap: int, deadline: float, cancelled: threading.Event) -> bytes:
    encoding = response.headers.get("Content-Encoding", "identity").lower().strip()
    if encoding not in ("identity", "", "gzip", "deflate"):
        raise CollectionError("unsupported_content_encoding")
    declared = response.headers.get("Content-Length")
    try:
        declared = None if declared is None else int(declared)
        if declared is not None and declared < 0:
            raise ValueError()
    except ValueError:
        raise CollectionError("invalid_content_length") from None
    if declared is not None and declared > cap:
        raise CollectionError("response_too_large")
    if declared == 0:
        return b""
    sock = _response_socket(response)
    if sock is None:
        raise CollectionError("unsupported_deadline_transport")
    done = threading.Event()
    timed_out = threading.Event()

    def watch():
        while not done.wait(0.05):
            if cancelled.is_set() or time.monotonic() >= deadline:
                timed_out.set()
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return

    watcher = threading.Thread(target=watch, name="dynatrace-body-deadline", daemon=True)
    watcher.start()
    decoder = (
        zlib.decompressobj(16 + zlib.MAX_WBITS)
        if encoding == "gzip"
        else zlib.decompressobj()
        if encoding == "deflate"
        else None
    )
    encoded = 0
    output = io.BytesIO()
    try:
        for chunk in response.raw.stream(65536, decode_content=False):
            if cancelled.is_set():
                raise CollectionError("cancelled")
            if timed_out.is_set() or time.monotonic() >= deadline:
                raise CollectionError("request_deadline")
            encoded += len(chunk)
            if encoded > cap:
                raise CollectionError("response_too_large")
            if decoder:
                chunk = decoder.decompress(chunk, cap - output.tell() + 1)
            if output.tell() + len(chunk) > cap:
                raise CollectionError("response_too_large")
            output.write(chunk)
        if cancelled.is_set():
            raise CollectionError("cancelled")
        if timed_out.is_set() or time.monotonic() >= deadline:
            raise CollectionError("request_deadline")
        if declared is not None and encoded != declared:
            raise CollectionError("incomplete_body")
        if decoder and (not decoder.eof or decoder.unused_data):
            raise CollectionError("invalid_compressed_body")
        return output.getvalue()
    except zlib.error:
        raise CollectionError("invalid_compressed_body") from None
    finally:
        done.set()
        watcher.join(timeout=0.2)
        output.close()


def _unsupported_fields(body: bytes) -> bool:
    try:
        payload = json.loads(body)
        violations = payload.get("error", {}).get("constraintViolations", ())
        return any(
            isinstance(item, dict)
            and item.get("path") == "fields"
            and item.get("parameterLocation") == "QUERY"
            for item in violations
        )
    except (ValueError, AttributeError, TypeError):
        return False


class HttpTransport:
    def __init__(
        self,
        config: TransportConfig,
        policy: Policy,
        cancelled: threading.Event | None = None,
        clock_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ):
        self.config, self.policy = config, policy
        self.cancelled = cancelled if cancelled is not None else threading.Event()
        self.admission = Admission(policy, self.cancelled)
        self.clock_ms = clock_ms
        self.local = threading.local()
        self.sessions: list[requests.Session] = []
        self.lock = threading.Lock()

    def _session(self):
        if not hasattr(self.local, "session"):
            session = NoRedirectSession()
            session.trust_env = False
            session.headers.update(
                {
                    "Authorization": "Api-Token " + self.config.token,
                    "Accept-Encoding": "gzip",
                    "Accept": "application/json",
                }
            )
            if self.config.version_header:
                session.headers["version"] = self.config.version_header
            # Retries belong to this module's shared budget, not urllib3's adapter.
            session.mount("https://", requests.adapters.HTTPAdapter(max_retries=0))
            session.mount("http://", requests.adapters.HTTPAdapter(max_retries=0))
            self.local.session = session
            with self.lock:
                self.sessions.append(session)
        return self.local.session

    def close(self):
        # Caller must join workers before closing their sessions.
        with self.lock:
            for session in self.sessions:
                session.close()
            self.sessions.clear()

    def fetch(self, spec: RequestSpec) -> HttpResult:
        observations: list[Observation] = []
        deadline = time.monotonic() + self.policy.request_budget
        query = None
        for attempt in range(self.policy.retries + 1):
            waiting = time.monotonic() if self.policy.diagnostics else 0.0
            try:
                self.admission.acquire(deadline)
            except CollectionError as error:
                return HttpResult(b"", tuple(observations), error.code)
            started = time.monotonic() if self.policy.diagnostics else 0.0
            response = None
            status, code, body = 0, "ok", b""
            headers_at = started
            retry_after = None
            try:
                if query is None:
                    # Evaluate the rolling detail window at actual first dispatch.
                    query = dispatch_query(spec, self.clock_ms())
                session = self._session()
                prepared = session.prepare_request(
                    requests.Request("GET", self.config.tenant + spec.path, params=query)
                )
                if len(prepared.url.encode("utf-8")) > self.policy.max_url_bytes:
                    raise CollectionError("url_too_large")
                remaining = max(0.001, deadline - time.monotonic())
                response = session.send(
                    prepared,
                    stream=True,
                    allow_redirects=False,
                    verify=self.config.verify,
                    proxies=dict(self.config.proxies),
                    cert=self.config.cert,
                    timeout=(
                        min(self.policy.connect_timeout, remaining),
                        min(self.policy.read_timeout, remaining),
                    ),
                )
                headers_at = time.monotonic() if self.policy.diagnostics else 0.0
                status = response.status_code
                # Classify auth and overload from headers, even if their error
                # body is malformed or huge. Neither permits bulk fan-out.
                if status in (401, 403):
                    code = "authorization"
                    self.cancelled.set()
                elif status == 429:
                    code = "rate_limited"
                    retry_after = retry_after_seconds(response.headers.get("Retry-After"))
                    # Publish pressure before releasing this slot. Otherwise a
                    # waiting worker could slip through between release/cooldown.
                    self.admission.cooldown(retry_delay(attempt, spec.ordinal, retry_after))
                elif 300 <= status < 400:
                    code = "http_error"
                else:
                    body = _body(response, self.policy.max_response_bytes, deadline, self.cancelled)
                if code != "ok":
                    pass
                elif status in (413, 414):
                    code = "response_too_large" if status == 413 else "url_too_large"
                elif status == 400 and _unsupported_fields(body):
                    code = "unsupported_fields"
                elif status != 200:
                    code = "http_error"
            except CollectionError as error:
                code = error.code
            except (requests.RequestException, urllib3.exceptions.HTTPError, OSError):
                code = (
                    "cancelled"
                    if self.cancelled.is_set()
                    else "request_deadline"
                    if time.monotonic() >= deadline
                    else "transport_error"
                )
            finally:
                try:
                    if response is not None:
                        response.close()
                finally:
                    self.admission.release()
            ended = time.monotonic() if self.policy.diagnostics else 0.0
            if response is None:
                headers_at = ended
            observations.append(
                Observation(
                    spec.kind,
                    spec.entity_type,
                    status,
                    code,
                    (ended - started) * 1000,
                    (headers_at - started) * 1000,
                    (ended - headers_at) * 1000,
                    len(body) if self.policy.diagnostics else 0,
                    (started - waiting) * 1000,
                )
            )
            if code == "ok":
                return HttpResult(body, tuple(observations), status=status)
            retryable = code in ("rate_limited", "transport_error", "incomplete_body") or (
                code == "http_error" and status in (500, 502, 503, 504)
            )
            delay = retry_delay(attempt, spec.ordinal, retry_after)
            if not retryable or attempt == self.policy.retries:
                return HttpResult(b"", tuple(observations), code, status)
            if time.monotonic() + delay >= deadline:
                return HttpResult(b"", tuple(observations), "retry_budget_exhausted", status)
            if self.cancelled.wait(delay):
                return HttpResult(b"", tuple(observations), "cancelled", status)
        raise AssertionError("unreachable")


class NoRedirectSession(requests.Session):
    def resolve_redirects(self, *args, **kwargs):
        # Even allow_redirects=False normally pre-consumes the redirect body to
        # prepare Response.next. Bypass that path so no uncapped body is read.
        return iter(())

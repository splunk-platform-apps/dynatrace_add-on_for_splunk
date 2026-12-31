import gzip
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from dynatrace_entity_plan import CollectionError, Policy, RequestSpec, single_spec
from dynatrace_entity_transport import (
    Admission,
    HttpTransport,
    TransportConfig,
    retry_after_seconds,
    snapshot_transport,
)
from dynatrace_entity_collector import EntityCollector
from tests.entity_details_http_fixture import LocalServer, Reply
from tests.entity_details_synthetic import NOW_MS, body_for, entity

SPEC = RequestSpec(0, "detail", "HOST", "/test")


class TransportTests(unittest.TestCase):
    def transport(self, server, **kwargs):
        config = TransportConfig(server.url, "synthetic-test-credential")
        client = HttpTransport(
            config, Policy(mode="parallel_single", retries=0, requests_per_second=500, **kwargs)
        )
        self.addCleanup(client.close)
        return client

    def test_retry_after_seconds_and_dates(self):
        self.assertEqual(2.5, retry_after_seconds("2.5"))
        self.assertEqual(0, retry_after_seconds("-1"))
        for value in (None, "", "NaN", "inf", "not-a-date"):
            self.assertIsNone(retry_after_seconds(value))
        self.assertEqual(
            60,
            retry_after_seconds(
                "Thu, 08 Oct 2026 12:01:00 GMT", datetime(2026, 10, 8, 12, tzinfo=timezone.utc)
            ),
        )

    def test_keepalive_reuse_and_worker_ownership(self):
        with LocalServer(lambda _: Reply(delay=0.02)) as server:
            client = self.transport(server, workers=2, diagnostics=True)
            barrier = threading.Barrier(2)

            def worker(_):
                barrier.wait()
                return [client.fetch(SPEC) for _ in range(3)]

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(worker, range(2)))
            self.assertTrue(all(r.error is None for group in results for r in group))
            self.assertEqual(2, server.connections)
            self.assertEqual(2, len(client.sessions))
            self.assertEqual(2, client.admission.high_water)
            self.assertEqual(0, client.admission.active)
            self.assertTrue(
                all(s.authorization == "Api-Token synthetic-test-credential" for s in server.calls)
            )
            client.close()
            self.assertEqual([], client.sessions)

    def test_rate_limit_and_request_budget_are_shared(self):
        for delay_first in (False, True):
            with self.subTest(delay_first=delay_first):
                first_arrival = threading.Event()

                def respond(_):
                    first_arrival.set()
                    return Reply()

                with LocalServer(respond) as server:
                    policy = Policy(
                        mode="parallel_single",
                        workers=4,
                        diagnostics=True,
                        requests_per_second=20,
                        max_requests=5,
                        retries=0,
                    )
                    client = HttpTransport(TransportConfig(server.url, "synthetic"), policy)
                    self.addCleanup(client.close)
                    acquire, session = client.admission.acquire, client._session
                    grants = []
                    period = 1 / policy.requests_per_second

                    def observe_grant(deadline):
                        # Capture the limiter's grant clock before another worker
                        # can mutate it. Condition.wait releases this RLock fully.
                        with client.admission.condition:
                            acquire(deadline)
                            permit = client.admission.requests
                            grants.append(
                                (
                                    permit,
                                    client.admission.next_at - period,
                                    client.admission.active,
                                    client.local.fixture_ordinal,
                                )
                            )
                            client.local.fixture_permit = permit

                    def delayed_session():
                        if delay_first and client.local.fixture_permit == 1:
                            self.assertTrue(first_arrival.wait(5), "second worker never arrived")
                        return session()

                    def worker(ordinal):
                        client.local.fixture_ordinal = ordinal
                        return client.fetch(replace(SPEC, ordinal=ordinal, path=f"/test/{ordinal}"))

                    with (
                        patch.object(client.admission, "acquire", observe_grant),
                        patch.object(client, "_session", delayed_session),
                        ThreadPoolExecutor(max_workers=4) as pool,
                    ):
                        results = tuple(pool.map(worker, range(8)))
                    observed = tuple(grants)
                    self.assertEqual(tuple(range(1, 6)), tuple(grant[0] for grant in observed))
                    self.assertTrue(
                        all(b[1] - a[1] >= period - 1e-8 for a, b in zip(observed, observed[1:])),
                        observed,
                    )
                    self.assertTrue(all(1 <= grant[2] <= policy.workers for grant in observed))
                    self.assertLessEqual(client.admission.high_water, policy.workers)
                    self.assertEqual(0, client.admission.active)
                    self.assertEqual(5, client.admission.requests)
                    self.assertEqual(5, len(server.calls))
                    self.assertEqual(5, sum(result.error is None for result in results))
                    self.assertEqual(
                        3, sum(result.error == "request_budget_exhausted" for result in results)
                    )
                    if delay_first:
                        # Admission order does not imply server-arrival order or
                        # spacing; network/worker delays occur after the grant.
                        self.assertNotEqual(
                            f"/test/{observed[0][3]}", urlsplit(server.calls[0].path).path
                        )

    def test_admission_paces_from_current_time_without_catchup_after_stall(self):
        policy = Policy(workers=2, requests_per_second=4, max_requests=4)
        admission = Admission(policy, threading.Event())
        clock = [100.0]
        waits, grants = [], []

        def advance(seconds):
            self.assertGreater(seconds, 0)
            self.assertLessEqual(seconds, 0.1)
            waits.append(seconds)
            clock[0] += seconds

        # Replace only this module's clock, not the global time module used by
        # threads and fixtures. No real sleeping or HTTP is involved here.
        with (
            patch("dynatrace_entity_transport.time", SimpleNamespace(monotonic=lambda: clock[0])),
            patch.object(admission.condition, "wait", advance),
        ):
            for stall in (None, None, 110.0, None):
                if stall is not None:
                    clock[0] = stall
                admission.acquire(200)
                grants.append(clock[0])
                admission.release()
            with self.assertRaises(CollectionError) as caught:
                admission.acquire(200)
        self.assertEqual("request_budget_exhausted", caught.exception.code)
        self.assertEqual((100.0, 100.25, 110.0, 110.25), tuple(grants))
        self.assertTrue(waits)
        self.assertEqual(110.5, admission.next_at)
        self.assertEqual(4, admission.requests)
        self.assertEqual(0, admission.active)

    def test_final_429_cools_down_other_requests(self):
        def response(seen):
            return (
                Reply(status=429, headers=(("Retry-After", ".35"),))
                if seen.number == 0
                else Reply()
            )

        with LocalServer(response) as server:
            client = self.transport(server)
            first = client.fetch(SPEC)
            second = client.fetch(SPEC)
            self.assertEqual("rate_limited", first.error)
            self.assertIsNone(second.error)
            self.assertGreaterEqual(server.calls[1].at - server.calls[0].at, 0.33)

    def test_retries_are_bounded_and_observed(self):
        with LocalServer(lambda _: Reply(status=503)) as server:
            client = HttpTransport(
                TransportConfig(server.url, "synthetic"),
                Policy(mode="parallel_single", retries=1, request_budget=2),
            )
            self.addCleanup(client.close)
            result = client.fetch(SPEC)
            self.assertEqual(2, len(result.observations))
            self.assertEqual(2, len(server.calls))
            self.assertEqual("http_error", result.error)

    def test_retry_after_beyond_budget_does_not_sleep_or_retry(self):
        with LocalServer(lambda _: Reply(status=429, headers=(("Retry-After", "300"),))) as server:
            client = HttpTransport(
                TransportConfig(server.url, "synthetic"),
                Policy(mode="parallel_single", request_budget=0.4),
            )
            self.addCleanup(client.close)
            result = client.fetch(SPEC)
            self.assertEqual("retry_budget_exhausted", result.error)
            self.assertEqual(1, len(server.calls))

    def test_auth_failure_cancels_future_dispatch_and_redirect_is_not_followed(self):
        for status in (401, 403, 302):
            with (
                self.subTest(status=status),
                LocalServer(
                    lambda _: Reply(
                        status=status, headers=(("Location", "http://external.invalid/token"),)
                    )
                ) as server,
            ):
                client = self.transport(server)
                result = client.fetch(SPEC)
                self.assertEqual("http_error" if status == 302 else "authorization", result.error)
                if status != 302:
                    self.assertEqual("cancelled", client.fetch(SPEC).error)
                self.assertEqual(1, len(server.calls))

    def test_recognized_fields_constraint_only(self):
        recognized = {
            "error": {"constraintViolations": [{"path": "fields", "parameterLocation": "QUERY"}]}
        }
        for value, expected in ((recognized, "unsupported_fields"), ({"error": {}}, "http_error")):
            with LocalServer(
                lambda _: Reply(status=400, body=json.dumps(value).encode())
            ) as server:
                self.assertEqual(expected, self.transport(server).fetch(SPEC).error)

    def test_body_limits_apply_to_decoded_gzip_and_chunked_bytes(self):
        replies = (
            Reply(body=b"x" * 2048),
            Reply(body=b"x" * 2048, chunked=True),
            Reply(body=gzip.compress(b"x" * 100000), headers=(("Content-Encoding", "gzip"),)),
        )
        for reply in replies:
            with self.subTest(reply=reply.headers), LocalServer(lambda _: reply) as server:
                result = self.transport(server, max_response_bytes=1024).fetch(SPEC)
                self.assertEqual("response_too_large", result.error)
                self.assertEqual(b"", result.body)

    def test_gzip_chunked_connection_close_and_exact_cap_success(self):
        for reply in (
            Reply(body=gzip.compress(b"x" * 1024), headers=(("Content-Encoding", "gzip"),)),
            Reply(body=b"x" * 1024, chunked=True),
            Reply(body=b"x" * 1024, close=True),
        ):
            with self.subTest(reply=reply.headers), LocalServer(lambda _: reply) as server:
                result = self.transport(server, max_response_bytes=1024).fetch(SPEC)
                self.assertIsNone(result.error)
                self.assertEqual(b"x" * 1024, result.body)

    def test_truncated_or_invalid_compressed_body_is_not_a_success(self):
        replies = (
            Reply(body=b"x" * 80, truncate=20),
            Reply(body=b"invalid-gzip", headers=(("Content-Encoding", "gzip"),)),
        )
        for reply in replies:
            with LocalServer(lambda _: reply) as server:
                result = self.transport(server).fetch(SPEC)
                self.assertIn(
                    result.error, ("incomplete_body", "transport_error", "invalid_compressed_body")
                )

    def test_slow_trickle_absolute_body_deadline_and_cancellation(self):
        for cancel in (False, True):
            with (
                self.subTest(cancel=cancel),
                LocalServer(lambda _: Reply(body=b"x" * 200, trickle=0.02)) as server,
            ):
                client = self.transport(
                    server, request_budget=0.25 if not cancel else 5, read_timeout=1
                )
                timer = threading.Timer(0.15, client.cancelled.set) if cancel else None
                started = time.monotonic()
                if timer:
                    timer.start()
                result = client.fetch(SPEC)
                if timer:
                    timer.join()
                self.assertLess(time.monotonic() - started, 1)
                self.assertEqual("cancelled" if cancel else "request_deadline", result.error)
                self.assertEqual(0, client.admission.active)

    def test_dispatch_window_and_literal_plus_are_encoded_on_wire(self):
        with LocalServer(lambda _: Reply()) as server:
            client = self.transport(server)
            client.clock_ms = lambda: NOW_MS
            spec = single_spec(0, "HOST", "HOST-0001", "fields=+properties.test")
            self.assertIsNone(client.fetch(spec).error)
            query = parse_qs(urlsplit(server.calls[0].path).query)
            self.assertEqual(["fields=+properties.test"], query["url_params"])
            self.assertNotIn("fields", query)
            self.assertEqual([str(NOW_MS - 3600000)], query["from"])

    def test_stalled_headers_hit_inactivity_timeout(self):
        with LocalServer(lambda _: Reply(delay=0.3)) as server:
            client = self.transport(server, request_budget=0.2, read_timeout=0.05)
            started = time.monotonic()
            result = client.fetch(SPEC)
            self.assertEqual("transport_error", result.error)
            self.assertLess(time.monotonic() - started, 0.3)
            self.assertEqual(0, client.admission.active)

    def test_missing_socket_adapter_fails_closed(self):
        with (
            LocalServer(lambda _: Reply()) as server,
            patch("dynatrace_entity_transport._response_socket", return_value=None),
        ):
            result = self.transport(server).fetch(SPEC)
            self.assertEqual("unsupported_deadline_transport", result.error)
            self.assertEqual(b"", result.body)

    def test_proxy_and_tls_settings_snapshot_is_not_reloaded_on_workers(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch(
                "requests.Session.merge_environment_settings",
                return_value={
                    "verify": "/test/ca.pem",
                    "proxies": {"https": "http://test-proxy:8080"},
                    "cert": ("/test/client.pem", "/test/key.pem"),
                },
            ) as merge,
        ):
            config = snapshot_transport("https://synthetic.invalid", "synthetic", True)
            client = HttpTransport(config, Policy())
            try:
                session = client._session()
                self.assertFalse(session.trust_env)
                merge.assert_called_once()
                self.assertEqual("/test/ca.pem", config.verify)
                self.assertEqual((("https", "http://test-proxy:8080"),), config.proxies)
                self.assertEqual(("/test/client.pem", "/test/key.pem"), config.cert)
            finally:
                client.close()
        for tenant in (
            "http://external.invalid",
            "https://user:secret@synthetic.invalid",  # pragma: allowlist secret
            "https://synthetic.invalid?secret=1",
        ):
            with self.assertRaises(Exception):
                snapshot_transport(tenant, "synthetic")

    def test_real_http_collector_preserves_payload_and_request_budget(self):
        inventory = {"HOST": 12, "PROCESS_GROUP_INSTANCE": 80}

        def respond(seen):
            parts = urlsplit(seen.path)
            query = {k: v[0] for k, v in parse_qs(parts.query).items()}
            return Reply(
                body=json.dumps(body_for(parts.path, query, inventory)).encode(), delay=0.003
            )

        with LocalServer(respond) as server:
            policy = Policy(
                mode="bulk_ids", workers=2, requests_per_second=100, bulk_types=tuple(inventory)
            )
            client = HttpTransport(
                TransportConfig(server.url, "synthetic"), policy, clock_ms=lambda: NOW_MS
            )
            values = []
            with EntityCollector(client, policy, tuple(inventory), NOW_MS - 900000) as collector:
                for record in collector.records():
                    values.append(record)
                    collector.telemetry.written(record["type"], len(json.dumps(record).encode()))
            expected = [entity(t, n) for t, count in inventory.items() for n in range(count)]

            def canonical(value):
                return json.dumps(value, sort_keys=True)

            self.assertEqual(sorted(map(canonical, expected)), sorted(map(canonical, values)))
            self.assertEqual("complete", collector.telemetry.report["status"])
            self.assertEqual(8, len(server.calls))  # 3 list + 2 metadata + 3 bulk
            self.assertLessEqual(client.admission.high_water, 2)

    def test_huge_auth_redirect_and_throttle_bodies_are_not_consumed_or_reclassified(self):
        for status, code in ((401, "authorization"), (302, "http_error"), (429, "rate_limited")):
            with (
                self.subTest(status=status),
                LocalServer(
                    lambda _: Reply(
                        status=status,
                        body=gzip.compress(b"x" * 1000000),
                        headers=(
                            ("Location", "http://external.invalid/"),
                            ("Content-Encoding", "gzip"),
                        ),
                    )
                ) as server,
            ):
                result = self.transport(server, max_response_bytes=1024).fetch(SPEC)
                self.assertEqual(code, result.error)
                self.assertEqual(0, result.observations[0].response_bytes)
                self.assertEqual(1, len(server.calls))


class TLSTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix="entity-scaling-tls-")
        root = Path(cls.directory.name)
        cls.cert, cls.key = root / "cert.pem", root / "key.pem"
        openssl = shutil.which("openssl")
        if not openssl:
            raise unittest.SkipTest("openssl unavailable; TLS qualification not performed")
        subprocess.run(
            [
                openssl,
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                str(cls.key),
                "-out",
                str(cls.cert),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def test_verified_https_reuses_connection_and_untrusted_cert_fails(self):
        with LocalServer(lambda _: Reply(), self.cert, self.key) as server:
            for verify, succeeds in ((str(self.cert), True), (True, False)):
                client = HttpTransport(
                    TransportConfig(server.url, "synthetic", verify),
                    Policy(mode="parallel_single", retries=0),
                )
                try:
                    results = [client.fetch(SPEC) for _ in range(2)]
                    self.assertEqual(succeeds, all(r.error is None for r in results))
                finally:
                    client.close()
            self.assertEqual(2, len(server.calls))
            self.assertEqual(1, len({s.peer_port for s in server.calls}))

    def test_https_slow_trickle_deadline(self):
        with LocalServer(
            lambda _: Reply(body=b"x" * 100, trickle=0.02), self.cert, self.key
        ) as server:
            client = HttpTransport(
                TransportConfig(server.url, "synthetic", str(self.cert)),
                Policy(mode="parallel_single", retries=0, request_budget=0.3),
            )
            try:
                started = time.monotonic()
                result = client.fetch(SPEC)
                self.assertEqual("request_deadline", result.error)
                self.assertLess(time.monotonic() - started, 1)
            finally:
                client.close()

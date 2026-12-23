#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 David Connett
# SPDX-License-Identifier: LicenseRef-Splunk-1-2020
"""Bounded HTTPS keep-alive probe for release sources and selectable dependencies.

Only a newly created 127.0.0.1 listener is contacted. No credentials or customer
payloads are read. Delay is server-side test injection, not a simulated WAN RTT.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tests.benchmarks import entity_details_performance as core  # noqa: E402


def payload(path: str, query: dict[str, list[str]], count: int) -> dict:
    if path == "/api/v2/entities":
        page = int(query.get("nextPageKey", ["0"])[0])
        start, end = page * 50, min((page + 1) * 50, count)
        return {
            "entities": [
                {"entityId": f"PROCESS_GROUP_INSTANCE-{number}", "type": "PROCESS_GROUP_INSTANCE"}
                for number in range(start, end)
            ],
            "totalCount": count,
            "nextPageKey": str(page + 1) if end < count else None,
        }
    if path.startswith("/api/v2/entityTypes/"):
        return {"properties": [{"id": f"property_{number}"} for number in range(36)]}
    if path.startswith("/api/v2/entities/PROCESS_GROUP_INSTANCE-"):
        return {
            "entityId": path.rsplit("/", 1)[-1],
            "type": "PROCESS_GROUP_INSTANCE",
            "properties": {"synthetic": "x" * 2700},
        }
    raise ValueError("Unexpected loopback endpoint")


def probe(ref: str, count: int, delay_ms: float, cert: Path, key: Path, directory: Path) -> dict:
    observed = {"connections": 0, "requests": 0}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def setup(self):
            super().setup()
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        def do_GET(self):
            parsed = urlparse(self.path)
            body = json.dumps(
                payload(parsed.path, parse_qs(parsed.query), count), separators=(",", ":")
            ).encode()
            observed["requests"] += 1
            if delay_ms:
                time.sleep(delay_ms / 1000)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def get_request(self):
            connection, address = super().get_request()
            observed["connections"] += 1
            return connection, address

    server = Server(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    util = core._load_util_from_ref(ROOT, ref, directory)
    original_session = util.requests.Session
    target = f"https://127.0.0.1:{server.server_port}"

    class LocalOnlySession(original_session):
        def __init__(self):
            super().__init__()
            self.trust_env = False

        def send(self, request, **kwargs):
            if not request.url.startswith(target + "/"):
                raise AssertionError("Probe attempted a non-loopback request")
            kwargs["timeout"] = 5
            return super().send(request, **kwargs)

    helper = core.BenchmarkHelper("info-no-proxy")
    kwargs = {"extra_params": ["PROCESS_GROUP_INSTANCE"], "opt_helper": helper}
    if "verify" in inspect.signature(util.execute_session).parameters:
        kwargs["verify"] = str(cert)
    digest = hashlib.sha256()
    events = 0
    start = time.perf_counter()
    try:
        with (
            patch.object(util.requests, "Session", LocalOnlySession),
            patch.object(util, "get_ssl_certificate_verification", lambda *a, **k: str(cert)),
        ):
            for record in util.execute_session(
                (util.Endpoint.ENTITIES, util.Endpoint.ENTITY),
                target,
                "synthetic-not-a-token",
                {"time": 1_800_000_000_000},
                **kwargs,
            ):
                digest.update(json.dumps(record, sort_keys=True).encode())
                events += 1
        elapsed = time.perf_counter() - start
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    expected = core.expected_request_counts(core.Workload((("PROCESS_GROUP_INSTANCE", count),)))
    if events != count or observed["requests"] != expected.total:
        raise AssertionError("Loopback counts failed")
    return {
        "ref": ref,
        "delay_per_http_ms": delay_ms,
        "events": events,
        **observed,
        "elapsed_seconds": elapsed,
        "requests_version": util.requests.__version__,
        "urllib3_version": util.urllib3.__version__,
        "event_stream_sha256": digest.hexdigest(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--count", type=int, default=500)
    args = parser.parse_args()
    if not 1 <= args.count <= 1000:
        parser.error("Probe is bounded to 1-1000 entities")
    with tempfile.TemporaryDirectory(prefix="dynatrace-loopback-") as temp:
        directory = Path(temp)
        cert, key = directory / "cert.pem", directory / "key.pem"
        subprocess.run(
            [
                "/opt/homebrew/bin/openssl",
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
                str(key),
                "-out",
                str(cert),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        results = []
        for delay in (0, 10):
            for ref in ("v2.1.6", "v2.1.8"):
                row = probe(ref, args.count, delay, cert, key, directory)
                results.append(row)
                print(json.dumps(row), flush=True)
    if len({row["event_stream_sha256"] for row in results}) != 1:
        raise AssertionError("Loopback source output parity failed")
    args.output.write_text(
        json.dumps(
            {"transport": "HTTPS on 127.0.0.1 only; TLS verified", "results": results}, indent=2
        )
        + "\n"
    )


if __name__ == "__main__":
    main()

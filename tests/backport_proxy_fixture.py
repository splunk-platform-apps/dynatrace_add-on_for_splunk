"""Bounded loopback-only proxy. No external DNS, destinations or real credentials."""

from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import select
import shutil
import socket
import ssl
import subprocess
import threading
import time

from tests.entity_details_http_fixture import Reply


@dataclass(frozen=True)
class Certificate:
    cert: Path
    key: Path


@dataclass(frozen=True)
class ProxyCall:
    method: str
    path: str
    headers: tuple
    client_certificate: bool


def certificate(directory, name):
    openssl = shutil.which("openssl")
    if not openssl:
        raise RuntimeError("openssl required; TLS qualification cannot be skipped")
    pair = Certificate(directory / (name + ".pem"), directory / (name + "-key.pem"))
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
            "/CN=" + name,
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(pair.key),
            "-out",
            str(pair.cert),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=20,
    )
    pair.key.chmod(0o600)
    return pair


def server_context(pair, client=None):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(pair.cert), str(pair.key))
    if client:
        context.load_verify_locations(str(client.cert))
        context.verify_mode = ssl.CERT_OPTIONAL
    return context


def trusted_context(pair):
    return ssl.create_default_context(cafile=str(pair.cert))


class LoopbackProxy:
    """CONNECT only to one supplied loopback port; forwarding replies are fixtures."""

    def __init__(self, origin_port=None, context=None, respond=lambda _: Reply()):
        if origin_port is not None and not (1 <= origin_port <= 65535):
            raise ValueError("Invalid fixture port")
        owner = self
        self.calls = []
        self.active = set()
        self.condition = threading.Condition()
        self.stopped = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            rbufsize = 0

            def log_message(self, *args):
                pass

            def setup(self):
                super().setup()
                self.connection.settimeout(2)

            def record(self):
                call = ProxyCall(
                    self.command,
                    self.path,
                    tuple(self.headers.items()),
                    bool(self.connection.getpeercert())
                    if isinstance(self.connection, ssl.SSLSocket)
                    else False,
                )
                with owner.condition:
                    owner.calls.append(call)
                return call

            def do_GET(self):
                reply = respond(self.record())
                self.send_response(reply.status)
                for name, value in reply.headers:
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(reply.body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(reply.body)
                self.close_connection = True

            def do_CONNECT(self):
                self.record()
                if origin_port is None or self.path != "127.0.0.1:" + str(origin_port):
                    self.send_error(403, "Only the fixed loopback fixture is allowed")
                    return
                with socket.create_connection(("127.0.0.1", origin_port), timeout=2) as upstream:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.flush()
                    peers = (self.connection, upstream)
                    deadline = time.monotonic() + 8
                    try:
                        while not owner.stopped.is_set() and time.monotonic() < deadline:
                            ready, _, _ = select.select(peers, (), (), 0.05)
                            for source in peers:
                                pending = isinstance(source, ssl.SSLSocket) and source.pending()
                                if source not in ready and not pending:
                                    continue
                                data = source.recv(65536)
                                if not data:
                                    return
                                peers[1 if source is peers[0] else 0].sendall(data)
                    except (OSError, ValueError):
                        pass  # Expected during certificate rejection and client cancellation.
                    finally:
                        self.close_connection = True

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def get_request(self):
                connection, address = super().get_request()
                connection.settimeout(2)
                if context:
                    try:
                        connection = context.wrap_socket(connection, server_side=True)
                    except OSError:
                        connection.close()
                        raise
                with owner.condition:
                    owner.active.add(connection)
                return connection, address

            def process_request_thread(self, request, address):
                try:
                    super().process_request_thread(request, address)
                finally:
                    with owner.condition:
                        owner.active.discard(request)
                        owner.condition.notify_all()

            def handle_error(self, request, address):
                import sys

                if not isinstance(sys.exc_info()[1], OSError):
                    super().handle_error(request, address)

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = "{}://127.0.0.1:{}".format(
            "https" if context else "http", self.server.server_port
        )
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.02),
            name="backport-loopback-proxy",
            daemon=True,
        )

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stopped.set()
        with self.condition:
            for connection in tuple(self.active):
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        with self.condition:
            finished = self.condition.wait_for(lambda: not self.active, timeout=3)
        if self.thread.is_alive() or not finished:
            raise RuntimeError("Proxy fixture did not terminate")

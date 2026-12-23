"""Local-only HTTP(S) fault server; all content and credentials are synthetic."""

from __future__ import annotations

import socket
import ssl
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@dataclass(frozen=True)
class Reply:
    body: bytes = b'{"ok":true}'
    status: int = 200
    headers: tuple = ()
    delay: float = 0
    chunked: bool = False
    close: bool = False
    truncate: int = 0
    trickle: float = 0


@dataclass(frozen=True)
class Seen:
    number: int
    path: str
    at: float
    peer_port: int
    authorization: str


class LocalServer:
    def __init__(self, respond, certificate=None, key=None):
        owner = self
        self.respond = respond
        self.calls = []
        self.active = self.high_water = self.connections = 0
        self.lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def setup(self):
                super().setup()
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.connection.settimeout(2)

            def do_GET(self):
                with owner.lock:
                    seen = Seen(
                        len(owner.calls),
                        self.path,
                        time.monotonic(),
                        self.client_address[1],
                        self.headers.get("Authorization", ""),
                    )
                    owner.calls.append(seen)
                    owner.active += 1
                    owner.high_water = max(owner.high_water, owner.active)
                try:
                    reply = owner.respond(seen)
                    if reply.delay:
                        time.sleep(reply.delay)
                    self.send_response(reply.status)
                    for name, value in reply.headers:
                        self.send_header(name, value)
                    if reply.chunked:
                        self.send_header("Transfer-Encoding", "chunked")
                    else:
                        self.send_header("Content-Length", str(len(reply.body)))
                    if reply.close or reply.truncate:
                        self.send_header("Connection", "close")
                        self.close_connection = True
                    self.end_headers()
                    body = reply.body[: -reply.truncate] if reply.truncate else reply.body
                    chunks = (
                        (body[i : i + 1] for i in range(len(body))) if reply.trickle else (body,)
                    )
                    for chunk in chunks:
                        if reply.trickle:
                            time.sleep(reply.trickle)
                        if reply.chunked:
                            self.wfile.write((f"{len(chunk):x}\r\n").encode())
                        self.wfile.write(chunk)
                        if reply.chunked:
                            self.wfile.write(b"\r\n")
                        self.wfile.flush()
                    if reply.chunked:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    self.close_connection = True
                finally:
                    with owner.lock:
                        owner.active -= 1

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                # Abrupt client shutdown is intentional in body/deadline tests.
                import sys

                if not isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError)):
                    super().handle_error(request, client_address)

            def get_request(self):
                connection, address = super().get_request()
                with owner.lock:
                    owner.connections += 1
                return connection, address

        self.server = Server(("127.0.0.1", 0), Handler)
        scheme = "http"
        if certificate:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(str(certificate), str(key))
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
            scheme = "https"
        self.url = f"{scheme}://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.02), daemon=True
        )

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

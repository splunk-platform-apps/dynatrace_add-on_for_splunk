"""Real proxy/TLS regressions against packaged dependencies, using only loopback."""

from pathlib import Path
import socket
import ssl
import tempfile
import time
import unittest
import warnings
from types import SimpleNamespace

import requests
import urllib3

from dynatrace_entity_plan import Policy, RequestSpec
from dynatrace_entity_transport import HttpTransport, TransportConfig, _response_socket
from urllib3.util.ssltransport import SSLTransport
from tests.backport_proxy_fixture import LoopbackProxy, certificate, server_context, trusted_context
from tests.entity_details_http_fixture import LocalServer, Reply


class BackportTLSIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix="dynatrace-backport-proxy-")
        cls.addClassCleanup(cls.directory.cleanup)
        root = Path(cls.directory.name)
        cls.origin = certificate(root, "origin-fixture")
        cls.proxy = certificate(root, "proxy-fixture")
        cls.client = certificate(root, "client-fixture")

    def manager(self, proxy, **kwargs):
        manager = urllib3.ProxyManager(proxy.url, **kwargs)
        self.addCleanup(manager.clear)
        return manager

    def test_socket_adapter_unwraps_only_known_tls_wrapper_and_fails_closed(self):
        with socket.socket() as owned:
            wrapper = SSLTransport.__new__(SSLTransport)
            wrapper.socket = owned
            for candidate, expected in ((owned, owned), (wrapper, owned), (object(), None)):
                response = SimpleNamespace(
                    raw=SimpleNamespace(_connection=SimpleNamespace(sock=candidate))
                )
                self.assertIs(expected, _response_socket(response))
            response = SimpleNamespace(
                raw=SimpleNamespace(
                    _connection=None,
                    _fp=SimpleNamespace(fp=SimpleNamespace(raw=SimpleNamespace(_sock=wrapper))),
                )
            )
            self.assertIs(owned, _response_socket(response))
            wrapper.socket = object()
            self.assertIsNone(_response_socket(response))

    def test_requests_http_connect_verifies_origin_and_reuses_tunnel(self):
        with (
            LocalServer(lambda _: Reply(), self.origin.cert, self.origin.key) as origin,
            LoopbackProxy(origin.server.server_port) as proxy,
            requests.Session() as session,
        ):
            session.trust_env = False
            for _ in range(2):
                response = session.get(
                    origin.url,
                    proxies={"https": proxy.url},
                    verify=str(self.origin.cert),
                    timeout=2,
                )
                self.assertEqual(200, response.status_code)
                response.close()
            self.assertEqual(1, len(proxy.calls))
            self.assertEqual(2, len(origin.calls))
            with self.assertRaises(requests.exceptions.SSLError):
                session.get(
                    origin.url, proxies={"https": proxy.url}, verify=str(self.proxy.cert), timeout=2
                )
            self.assertEqual(2, len(origin.calls))

    def test_https_connect_has_independent_proxy_and_origin_trust(self):
        with (
            LocalServer(lambda _: Reply(), self.origin.cert, self.origin.key) as origin,
            LoopbackProxy(origin.server.server_port, server_context(self.proxy)) as proxy,
        ):
            manager = self.manager(
                proxy,
                proxy_ssl_context=trusted_context(self.proxy),
                ssl_context=trusted_context(self.origin),
            )
            response = manager.request("GET", origin.url, timeout=2, retries=False)
            self.assertEqual(200, response.status)
            self.assertEqual(["CONNECT"], [call.method for call in proxy.calls])
            manager.clear()

    def test_origin_insecure_policy_does_not_disable_https_proxy_verification(self):
        for forwarding in (False, True):
            with (
                self.subTest(forwarding=forwarding),
                LoopbackProxy(context=server_context(self.proxy)) as proxy,
                warnings.catch_warnings(),
            ):
                warnings.simplefilter("ignore", FutureWarning)
                manager = self.manager(
                    proxy,
                    proxy_ssl_context=trusted_context(self.origin),
                    cert_reqs=ssl.CERT_NONE,
                    assert_hostname=False,
                    use_forwarding_for_https=forwarding,
                )
                with self.assertRaises(
                    (urllib3.exceptions.ProxyError, urllib3.exceptions.SSLError)
                ):
                    manager.request("GET", "https://127.0.0.1:443/", timeout=2, retries=False)
                self.assertEqual([], proxy.calls)
                manager.clear()

    def test_forwarding_does_not_apply_origin_identity_or_client_certificate_to_proxy(self):
        with LoopbackProxy(context=server_context(self.proxy, self.client)) as proxy:
            manager = self.manager(
                proxy,
                proxy_ssl_context=trusted_context(self.proxy),
                use_forwarding_for_https=True,
                server_hostname="origin.invalid",
                assert_hostname="origin.invalid",
                assert_fingerprint="00" * 32,
                cert_file=str(self.client.cert),
                key_file=str(self.client.key),
            )
            response = manager.request(
                "GET", "https://origin.invalid/fixture", timeout=2, retries=False
            )
            self.assertEqual(200, response.status)
            self.assertEqual(1, len(proxy.calls))
            self.assertFalse(proxy.calls[0].client_certificate)
            manager.clear()

    def test_explicit_proxy_client_certificate_is_supported(self):
        with LoopbackProxy(context=server_context(self.proxy, self.client)) as proxy:
            context = trusted_context(self.proxy)
            context.load_cert_chain(str(self.client.cert), str(self.client.key))
            manager = self.manager(proxy, proxy_ssl_context=context, use_forwarding_for_https=True)
            self.assertEqual(
                200,
                manager.request(
                    "GET", "https://origin.invalid/fixture", timeout=2, retries=False
                ).status,
            )
            self.assertTrue(proxy.calls[0].client_certificate)
            manager.clear()

    def test_proxy_pool_cross_host_redirect_strips_credentials_on_wire(self):
        def respond(call):
            if call.path == "http://first.invalid/fixture":
                return Reply(status=302, headers=(("Location", "http://second.invalid/fixture"),))
            return Reply()

        headers = {
            "Authorization": "synthetic-origin",
            "Cookie": "synthetic-cookie",
            "Proxy-Authorization": "synthetic-proxy",
            "X-Safe": "kept",
        }
        with LoopbackProxy(respond=respond) as proxy:
            manager = self.manager(proxy)
            pool = manager.connection_from_url("http://first.invalid/fixture")
            response = pool.urlopen(
                "GET",
                "http://first.invalid/fixture",
                headers=headers,
                retries=1,
                timeout=2,
                assert_same_host=False,
            )
            self.assertEqual(200, response.status)
            self.assertEqual(2, len(proxy.calls))
            first, second = (dict((k.lower(), v) for k, v in call.headers) for call in proxy.calls)
            for name in ("authorization", "cookie", "proxy-authorization"):
                self.assertIn(name, first)
                self.assertNotIn(name, second)
            self.assertEqual("kept", second["x-safe"])
            self.assertEqual(4, len(headers))
            manager.clear()

    def test_addon_transport_https_proxy_body_deadline(self):
        # Requests exposes one CA bundle. It must contain both separate roots.
        bundle = Path(self.directory.name) / "combined.pem"
        bundle.write_bytes(self.origin.cert.read_bytes() + self.proxy.cert.read_bytes())
        for trickle in (0, 0.02):
            with (
                self.subTest(trickle=trickle),
                LocalServer(
                    lambda _: Reply(body=b"x" * 100, trickle=trickle),
                    self.origin.cert,
                    self.origin.key,
                ) as origin,
                LoopbackProxy(origin.server.server_port, server_context(self.proxy)) as proxy,
            ):
                config = TransportConfig(
                    origin.url, "synthetic-token", str(bundle), (("https", proxy.url),)
                )
                client = HttpTransport(
                    config,
                    Policy(mode="parallel_single", retries=0, request_budget=0.4 if trickle else 2),
                )
                try:
                    started = time.monotonic()
                    result = client.fetch(RequestSpec(0, "detail", "HOST", "/fixture"))
                    self.assertEqual("request_deadline" if trickle else None, result.error)
                    self.assertLess(time.monotonic() - started, 1.5)
                    self.assertEqual(0, client.admission.active)
                    self.assertEqual(b"" if trickle else b"x" * 100, result.body)
                finally:
                    client.close()


if __name__ == "__main__":
    unittest.main()

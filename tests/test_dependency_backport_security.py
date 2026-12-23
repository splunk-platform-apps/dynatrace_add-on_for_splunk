"""Focused behavior checks; run against the resolved review dependencies."""

import gzip
import http.client
import io
import os
from pathlib import Path
import ssl
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile
import zlib

import requests
import urllib3
from urllib3.exceptions import DecodeError, ProtocolError
from urllib3.response import DeflateDecoder, HTTPResponse, MultiDecoder


def chunked_response(body, encoding=None):
    raw = io.BytesIO(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + body)
    original = http.client.HTTPResponse(SimpleNamespace(makefile=lambda *args: raw), method="GET")
    original.begin()
    headers = dict(original.getheaders())
    if encoding:
        headers["content-encoding"] = encoding
    return HTTPResponse(
        original, headers=headers, original_response=original, preload_content=False
    )


class BackportSecurityTests(unittest.TestCase):
    def test_requests_checks_public_version_and_keeps_compatibility_bounds(self):
        requests.check_compatibility("2.6.3+dynatrace.1", None, "3.5.2")
        for version in ("0.9.0+dynatrace.1", "1.20.0+dynatrace.1", "invalid+dynatrace.1"):
            with self.subTest(version=version), self.assertRaises((ValueError, AssertionError)):
                requests.check_compatibility(version, None, "3.5.2")

    def test_proxy_pool_cross_host_redirect_strips_sensitive_headers(self):
        headers = {
            "Authorization": "fixture",
            "Cookie": "fixture",
            "Proxy-Authorization": "fixture",
            "X-Safe": "kept",
        }
        manager = urllib3.ProxyManager("http://proxy.test:8080")
        pool = manager.connection_from_url("http://origin.test")
        responses = [
            HTTPResponse(status=302, headers={"location": "http://other.test/path"}),
            HTTPResponse(status=200),
        ]
        with patch.object(pool, "_make_request", side_effect=responses) as request:
            response = pool.urlopen(
                "GET", "http://origin.test/path", headers=headers, retries=1, assert_same_host=False
            )
        self.assertEqual(200, response.status)
        self.assertEqual({"X-Safe": "kept"}, request.call_args_list[1].kwargs["headers"])
        self.assertIn("Authorization", headers)  # Caller-owned input was not mutated.
        manager.clear()

    def test_local_versions_are_explicit_and_dependency_is_patched(self):
        import splunktaucclib

        self.assertEqual("2.32.5+dynatrace.1", requests.__version__)
        self.assertEqual("2.6.3+dynatrace.1", urllib3.__version__)
        self.assertEqual("8.2.0+dynatrace.1", splunktaucclib.__version__)

    def test_netrc_uses_destination_hostname_not_userinfo(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "netrc"
            path.write_text(
                "machine victim.test login victim password fixture-v\n"
                "machine attacker.test login attacker password fixture-a\n"
            )
            path.chmod(0o600)
            with patch.dict(os.environ, NETRC=str(path)):
                result = requests.utils.get_netrc_auth("http://victim.test:80@attacker.test/")
            self.assertEqual(("attacker", "fixture-a"), result)

    def test_zip_extraction_uses_distinct_private_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / "fixture.zip"
            with zipfile.ZipFile(archive, "w") as stream:
                stream.writestr("inside/cert.pem", b"fixture certificate")
            original = tempfile.mkstemp

            def local_temp(*args, **kwargs):
                return original(*args, dir=directory, **kwargs)

            with patch("requests.utils.tempfile.mkstemp", side_effect=local_temp):
                first = Path(requests.utils.extract_zipped_paths(str(archive / "inside/cert.pem")))
                second = Path(requests.utils.extract_zipped_paths(str(archive / "inside/cert.pem")))
            self.assertNotEqual(first, second)
            self.assertEqual(b"fixture certificate", first.read_bytes())
            self.assertEqual(0, first.stat().st_mode & 0o077)

    def test_decoder_chain_limit_and_bounded_gzip_reads(self):
        with self.assertRaises(DecodeError):
            MultiDecoder(",".join(["gzip"] * 6))
        response = HTTPResponse(
            io.BytesIO(gzip.compress(b"A" * 100000)),
            headers={"content-encoding": "gzip"},
            preload_content=False,
        )
        self.assertEqual(b"A" * 32, response.read(32, decode_content=True))
        self.assertEqual(b"A" * 16, response.read(16, decode_content=True))
        response.close()

    def test_drain_does_not_continue_decoding_after_partial_read(self):
        response = HTTPResponse(
            io.BytesIO(gzip.compress(b"A" * 100000)),
            headers={"content-encoding": "gzip"},
            preload_content=False,
        )
        response.read(32, decode_content=True)
        with patch.object(
            response._decoder, "decompress", side_effect=AssertionError("unbounded decode")
        ):
            response.drain_conn()
        self.assertIsNone(response._decoder)
        response.close()

    def test_deflate_eof_does_not_leave_an_infinite_tail(self):
        decoder = DeflateDecoder()
        parts = [decoder.decompress(zlib.compress(b"A" * 100) + b"tail", max_length=50)]
        for _ in range(4):
            if not decoder.has_unconsumed_tail:
                break
            parts.append(decoder.decompress(b"", max_length=50))
        self.assertFalse(decoder.has_unconsumed_tail)
        self.assertEqual(b"A" * 100, b"".join(parts))

    def test_chunk_size_and_trailer_lines_are_bounded(self):
        for body in (b"F" * 65537 + b"\r\n", b"3\r\nfoo\r\n0\r\nX:" + b"x" * 65537 + b"\r\n\r\n"):
            with self.subTest(kind=body[:3]):
                response = chunked_response(body)
                with self.assertRaisesRegex(ProtocolError, "maximum allowed length"):
                    list(response.read_chunked())
                response.close()

    def test_https_proxy_certificate_policy_is_separate_from_origin(self):
        from urllib3.connection import _WrappedAndVerifiedSocket

        proxy_context = ssl.create_default_context()
        origin_context = ssl._create_unverified_context()
        manager = urllib3.ProxyManager(
            "https://proxy.test:8443",
            proxy_ssl_context=proxy_context,
            ssl_context=origin_context,
            cert_reqs=ssl.CERT_NONE,
            assert_hostname=False,
            assert_fingerprint="origin-fingerprint",
            cert_file="origin-certificate",
            key_file="origin-key",
        )
        connection = manager.connection_from_url("https://origin.test")._new_conn()
        fake_socket = object()
        with patch(
            "urllib3.connection._ssl_wrap_socket_and_match_hostname",
            return_value=_WrappedAndVerifiedSocket(fake_socket, True),
        ) as wrap:
            self.assertIs(fake_socket, connection._connect_tls_proxy("proxy.test", fake_socket))
        settings = wrap.call_args.kwargs
        self.assertIs(proxy_context, settings["ssl_context"])
        self.assertEqual(ssl.CERT_REQUIRED, settings["cert_reqs"])
        self.assertIsNone(settings["assert_hostname"])
        self.assertIsNone(settings["assert_fingerprint"])
        self.assertIsNone(settings["cert_file"])
        self.assertIsNone(settings["key_file"])
        manager.clear()


if __name__ == "__main__":
    unittest.main()

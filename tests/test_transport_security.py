from __future__ import annotations

import asyncio
import gzip
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

from src.net.url_guard import UnsafeUrlError, resolve_public_target, validate_public_http_url
from src.net.egress_gateway import _target
from src.scraping.browser_fetch import http_fast_fetch
from src.scraping.engine_contract import FailureKind
from src.scraping.isolated_service import _handle
from src.scraping.isolated_service import _gateway_ready


class _Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path
        if path == "/loop":
            self.send_response(302)
            self.send_header("Location", "/loop")
            self.end_headers()
            return
        if path == "/private":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.end_headers()
            return
        if path == "/slow":
            time.sleep(0.5)
            body = b"<html>" + b"hello " * 100 + b"</html>"
        elif path == "/bomb":
            body = gzip.compress(b"<html>" + b"A" * 100_000 + b"</html>")
        elif path == "/malformed":
            body = b"bad gzip data"
        else:
            body = b"<html>" + b"A" * 100_000 + b"</html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        if path in {"/bomb", "/malformed"}:
            self.send_header("Content-Encoding", "gzip")
        if path == "/chunked":
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for chunk in (body[i:i+2048] for i in range(0, len(body), 2048)):
                try:
                    self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    return
            self.wfile.write(b"0\r\n\r\n")
            return
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


class BoundedHttpFixtureTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Fixture)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    async def _fetch(self, path, **kwargs):
        base = f"http://127.0.0.1:{self.server.server_port}"
        original = validate_public_http_url

        def test_only_policy(url, **kwargs):
            if url.startswith(base + "/"):
                return url  # Controlled loopback fixture only; never installed in production.
            return original(url)

        def test_only_target(url):
            if url.startswith(base + "/"):
                return url, "127.0.0.1", self.server.server_port
            return resolve_public_target(url)

        with patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=test_only_policy), \
             patch("src.net.limited_http.validate_public_http_url", side_effect=test_only_policy), \
             patch("src.net.limited_http.resolve_public_target", side_effect=test_only_target):
            return await http_fast_fetch(base + path, **kwargs)

    async def test_oversized_stream_aborts_on_wire_limit(self):
        result = await self._fetch("/large", max_response_bytes=4096)
        self.assertEqual(result.failure_kind, FailureKind.LIMIT_EXCEEDED)
        self.assertLessEqual(result.downloaded_bytes, 4097)
        self.assertIsNone(result.html)

    async def test_chunked_stream_aborts_on_wire_limit(self):
        result = await self._fetch("/chunked", max_response_bytes=4096)
        self.assertEqual(result.failure_kind, FailureKind.LIMIT_EXCEEDED)

    async def test_compressed_bomb_hits_decoded_limit(self):
        result = await self._fetch("/bomb", max_response_bytes=4096, max_decompressed_bytes=4096)
        self.assertEqual(result.failure_kind, FailureKind.LIMIT_EXCEEDED)
        self.assertIsNone(result.html)

    async def test_malformed_gzip_rejected(self):
        result = await self._fetch("/malformed")
        self.assertEqual(result.failure_kind, FailureKind.MALFORMED)

    async def test_redirect_loop_has_cumulative_budget(self):
        result = await self._fetch("/loop", max_redirects=2)
        self.assertEqual(result.failure_kind, FailureKind.LIMIT_EXCEEDED)
        self.assertEqual(len(result.redirects), 2)

    async def test_private_redirect_denied(self):
        result = await self._fetch("/private")
        self.assertEqual(result.failure_kind, FailureKind.POLICY_DENIED)

    async def test_slow_response_hits_total_deadline(self):
        result = await self._fetch("/slow", timeout_s=0.05)
        self.assertEqual(result.failure_kind, FailureKind.TIMEOUT)

    async def test_cancellation_releases_request(self):
        task = asyncio.create_task(self._fetch("/slow", timeout_s=2))
        await asyncio.sleep(0.02)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task


class StrictNetworkPolicyTests(unittest.TestCase):
    def test_dns_answer_is_used_once_for_pinned_target(self):
        calls = 0

        def resolver(host):
            nonlocal calls
            calls += 1
            return ["93.184.216.34"] if calls == 1 else ["127.0.0.1"]

        _, address, port = resolve_public_target("https://rebind.example/", resolver=resolver)
        self.assertEqual((address, port, calls), ("93.184.216.34", 443, 1))

    def test_mapped_ipv6_and_alternate_loopback_denied(self):
        for url in ("http://[::ffff:127.0.0.1]/", "http://2130706433/",
                    "http://0x7f000001/", "http://127.1/"):
            with self.subTest(url=url), self.assertRaises(UnsafeUrlError):
                resolve_public_target(url)

    def test_strict_dns_fails_closed(self):
        def unavailable(host):
            raise socket.gaierror("offline")

        with self.assertRaises(UnsafeUrlError):
            validate_public_http_url("https://unknown.example/", resolver=unavailable, strict_dns=True)

    def test_gateway_denies_internal_destinations_and_ports(self):
        for target in ("http://127.0.0.1:5432/", "http://169.254.169.254/",
                       "http://10.0.0.2/", "http://example.com:5432/"):
            with self.subTest(target=target), self.assertRaises(UnsafeUrlError):
                _target("GET", target)


class IsolatedCrawlerAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_gateway_socket_fails_health(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "egress.sock")
            server = await asyncio.start_unix_server(lambda r, w: None, path=path)
            server.close()
            await server.wait_closed()
            with patch("src.scraping.isolated_service.EGRESS_SOCKET", path):
                self.assertFalse(await _gateway_ready())

    async def test_invalid_internal_token_rejected_before_dispatch(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {
            "CRAWLER_INTERNAL_TOKEN": "a" * 32,
        }):
            path = str(Path(folder) / "crawler.sock")
            server = await asyncio.start_unix_server(
                lambda reader, writer: _handle(reader, writer, SimpleNamespace()), path=path)
            async with server:
                reader, writer = await asyncio.open_unix_connection(path)
                writer.write(b'{"token":"wrong","op":"health"}\n')
                await writer.drain()
                response = await reader.readline()
                self.assertIn(b"unauthorized", response)
                writer.close()
                await writer.wait_closed()

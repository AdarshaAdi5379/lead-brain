from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from src.net import egress_gateway, url_guard
from src.net.egress_gateway import EgressGateway, query_egress_control
from src.net.limited_http import bounded_get
from src.net.network_policy import (
    EgressLimits,
    NetworkConfigError,
    NetworkMode,
    NetworkProfile,
    UpstreamProxyConfig,
    UpstreamTrustPolicy,
    validate_local_proxy_url,
)
from src.net.proxy_metrics import ProxyMetrics
from src.scraping.browser_fetch import http_fast_fetch
from src.scraping.engine_contract import FailureKind


def _generate_leaf_cert(folder: Path, cn: str = "normal.fixture.test") -> tuple[Path, Path, ssl.SSLContext]:
    cert = folder / "leaf.pem"
    key = folder / "leaf.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-subj",
            f"/CN={cn}",
            "-addext",
            f"subjectAltName=DNS:{cn},DNS:*.fixture.test",
            "-addext",
            "basicConstraints=critical,CA:FALSE",
            "-addext",
            "extendedKeyUsage=serverAuth",
        ],
        check=True,
        capture_output=True,
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    return cert, key, ctx


class NetworkProfileTests(unittest.TestCase):
    def test_default_profile_is_built_in_egress_without_external_proxy(self):
        profile = NetworkProfile.from_env({})
        self.assertEqual(profile.mode, NetworkMode.BUILT_IN_EGRESS)
        self.assertFalse(profile.upstream_enabled)
        self.assertIsNone(profile.upstream)
        self.assertEqual(profile.public_health()["network_mode"], "built_in_egress")

    def test_disabled_upstream_rejects_configured_upstream_url(self):
        with self.assertRaises(NetworkConfigError):
            NetworkProfile.from_env(
                {
                    "CRAWLER_NETWORK_MODE": "disabled_upstream",
                    "CRAWLER_UPSTREAM_PROXY_URL": "http://127.0.0.1:9000",
                }
            )
        profile = NetworkProfile.from_env({"CRAWLER_NETWORK_MODE": "disabled_upstream"})
        self.assertEqual(profile.mode, NetworkMode.DISABLED_UPSTREAM)
        self.assertFalse(profile.upstream_enabled)

    def test_authorized_upstream_fails_closed_unless_pinned_and_acknowledged(self):
        with self.assertRaises(NetworkConfigError):
            NetworkProfile.from_env({"CRAWLER_NETWORK_MODE": "authorized_upstream"})
        with self.assertRaisesRegex(NetworkConfigError, "delegate_dns"):
            NetworkProfile.from_env(
                {
                    "CRAWLER_NETWORK_MODE": "authorized_upstream",
                    "CRAWLER_UPSTREAM_PROXY_URL": "http://127.0.0.1:9000",
                    "CRAWLER_UPSTREAM_PROXY_POLICY": "delegate_dns",
                    "CRAWLER_UPSTREAM_PROXY_ACKNOWLEDGED": "1",
                }
            )
        with self.assertRaisesRegex(NetworkConfigError, "ACKNOWLEDGED"):
            NetworkProfile.from_env(
                {
                    "CRAWLER_NETWORK_MODE": "authorized_upstream",
                    "CRAWLER_UPSTREAM_PROXY_URL": "http://127.0.0.1:9000",
                    "CRAWLER_UPSTREAM_PROXY_POLICY": "pinned_ip",
                }
            )
        profile = NetworkProfile.from_env(
            {
                "CRAWLER_NETWORK_MODE": "authorized_upstream",
                "CRAWLER_UPSTREAM_PROXY_URL": "http://127.0.0.1:9000",
                "CRAWLER_UPSTREAM_PROXY_POLICY": "pinned_ip",
                "CRAWLER_UPSTREAM_PROXY_ACKNOWLEDGED": "1",
                "CRAWLER_UPSTREAM_PROXY_USERNAME": "op-user",
                "CRAWLER_UPSTREAM_PROXY_PASSWORD": "op-secret-password",
            }
        )
        self.assertTrue(profile.upstream_enabled)
        self.assertEqual(profile.upstream.policy, UpstreamTrustPolicy.PINNED_IP)
        # Credential isolation in repr and public summaries
        self.assertNotIn("op-secret-password", repr(profile))
        self.assertNotIn("op-secret-password", repr(profile.upstream))
        self.assertNotIn("op-user", json.dumps(profile.public_health()))
        self.assertNotIn("127.0.0.1:9000", json.dumps(profile.public_health()))
        self.assertNotIn("op-secret-password", json.dumps(profile.upstream.redacted_summary()))

    def test_unknown_network_mode_and_non_loopback_crawler_proxy_rejected(self):
        with self.assertRaises(NetworkConfigError):
            NetworkProfile.from_env({"CRAWLER_NETWORK_MODE": "public_open_proxy"})
        for bad in ("http://10.0.0.5:8888", "https://127.0.0.1:8888", "http://user:pass@127.0.0.1:8888", "socks5://127.0.0.1:1080"):
            with self.subTest(bad=bad), self.assertRaises(NetworkConfigError):
                validate_local_proxy_url(bad)


class _UpstreamProxyFixture:
    """Explicitly authorized local HTTP/CONNECT upstream proxy fixture."""

    def __init__(self, *, expected_auth: str) -> None:
        self.expected_auth = expected_auth
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.server: asyncio.AbstractServer | None = None
        self.port: int = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_writer = None
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            lines = raw.decode("latin1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            self.requests.append((method, target, headers))
            if headers.get("proxy-authorization") != self.expected_auth:
                writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            if method == "CONNECT":
                host_part, port_part = target.rsplit(":", 1)
                host_clean = host_part.strip("[]")
                up_r, upstream_writer = await asyncio.open_connection(host_clean, int(port_part))
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                async def pipe(src, dst):
                    try:
                        while chunk := await src.read(16_384):
                            dst.write(chunk)
                            await dst.drain()
                    except OSError:
                        pass
                    finally:
                        try:
                            dst.write_eof()
                        except OSError:
                            pass
                tasks = [asyncio.create_task(pipe(reader, upstream_writer)), asyncio.create_task(pipe(up_r, writer))]
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            else:
                from urllib.parse import urlsplit
                parts = urlsplit(target)
                host_clean = parts.hostname or "127.0.0.1"
                port_num = parts.port or 80
                path = parts.path or "/"
                if parts.query:
                    path += "?" + parts.query
                up_r, upstream_writer = await asyncio.open_connection(host_clean, port_num)
                out_headers = [
                    f"{k}: {v}"
                    for k, v in headers.items()
                    if not k.startswith("proxy-") and k != "connection"
                ]
                wire = (
                    f"{method} {path} HTTP/1.1\r\n"
                    + "\r\n".join(out_headers)
                    + "\r\nConnection: close\r\n\r\n"
                ).encode("latin1")
                upstream_writer.write(wire)
                await upstream_writer.drain()
                while chunk := await up_r.read(16_384):
                    writer.write(chunk)
                    await writer.drain()
        except Exception:
            pass
        finally:
            if upstream_writer is not None:
                upstream_writer.close()
            writer.close()


class BuiltInProxyIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def _start_gateway(self, profile: NetworkProfile, tmpdir: Path):
        gateway = EgressGateway(profile)
        sock = str(tmpdir / "gateway.sock")
        ctrl = str(tmpdir / "control.sock")
        unix_srv = await asyncio.start_unix_server(gateway.handle_client, path=sock)
        ctrl_srv = await asyncio.start_unix_server(gateway.handle_control, path=ctrl)

        async def bridge(r, w):
            up_r, up_w = await asyncio.open_unix_connection(sock)
            async def pipe(src, dst):
                try:
                    while data := await src.read(16_384):
                        dst.write(data)
                        await dst.drain()
                except OSError:
                    pass
                finally:
                    try:
                        dst.write_eof()
                    except OSError:
                        pass
            t1 = asyncio.create_task(pipe(r, up_w))
            t2 = asyncio.create_task(pipe(up_r, w))
            await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for t in (t1, t2):
                t.cancel()
            await asyncio.gather(t1, t2, return_exceptions=True)
            up_w.close()
            w.close()

        tcp_bridge = await asyncio.start_server(bridge, "127.0.0.1", 0)
        bridge_port = tcp_bridge.sockets[0].getsockname()[1]
        return gateway, sock, ctrl, tcp_bridge, f"http://127.0.0.1:{bridge_port}", unix_srv, ctrl_srv

    async def test_http_https_cert_verification_and_pool_reuse(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            cert, _, tls_ctx = _generate_leaf_cert(tmp, "normal.fixture.test")
            origin_conns = 0
            received_headers: list[dict[str, str]] = []

            async def origin(r: asyncio.StreamReader, w: asyncio.StreamWriter):
                nonlocal origin_conns
                origin_conns += 1
                try:
                    while True:
                        try:
                            raw = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 2)
                        except asyncio.IncompleteReadError:
                            break
                        hdrs = {}
                        for line in raw.decode("latin1").split("\r\n")[1:]:
                            if ":" in line:
                                k, v = line.split(":", 1)
                                hdrs[k.strip().lower()] = v.strip()
                        received_headers.append(hdrs)
                        body = (b"<html><body><h1>Fixture OK</h1><p>" + b"Keep-alive business site content. " * 20 + b"</p></body></html>")
                        w.write(
                            b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
                            b"X-Lead-Egress-Error: spoofed_by_origin\r\n"
                            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                            b"Connection: keep-alive\r\n\r\n" + body
                        )
                        await w.drain()
                finally:
                    w.close()

            http_srv = await asyncio.start_server(origin, "127.0.0.2", 0)
            https_srv = await asyncio.start_server(origin, "127.0.0.2", 0, ssl=tls_ctx)
            http_port = http_srv.sockets[0].getsockname()[1]
            https_port = https_srv.sockets[0].getsockname()[1]

            profile = NetworkProfile(mode=NetworkMode.BUILT_IN_EGRESS, limits=EgressLimits(pool_max_idle=8, pool_max_per_host=2))
            gateway, _, ctrl, bridge, proxy_url, u_srv, c_srv = await self._start_gateway(profile, tmp)

            def fake_target(method: str, value: str):
                from urllib.parse import urlsplit
                url = f"https://{value}/" if method == "CONNECT" else value
                parts = urlsplit(url)
                if parts.hostname == "normal.fixture.test":
                    return url, "127.0.0.2", parts.port or (443 if parts.scheme == "https" else 80)
                if parts.hostname == "mismatch.other.test":
                    return url, "127.0.0.2", parts.port or 443
                return egress_gateway.resolve_public_target(url)

            original_target = egress_gateway._target
            try:
                with patch.object(egress_gateway, "_target", side_effect=fake_target), \
                     patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=lambda u, **kw: u), \
                     patch("src.net.limited_http.validate_public_http_url", side_effect=lambda u, **kw: u), \
                     patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)}):
                    r1 = await http_fast_fetch(f"http://normal.fixture.test:{http_port}/one", proxy_url=proxy_url)
                    r2 = await http_fast_fetch(f"http://normal.fixture.test:{http_port}/two", proxy_url=proxy_url)
                    self.assertTrue(r1.success and r2.success)
                    # Spoofed x-lead-egress-error stripped from origin response
                    self.assertNotIn("x-lead-egress-error", r1.headers)
                    # Upstream keep-alive pool reused the single connection!
                    self.assertEqual(origin_conns, 1)
                    self.assertGreaterEqual(gateway.metrics.pool_reused_connections, 1)

                    # HTTPS CONNECT with real leaf verification succeeds
                    r_https = await http_fast_fetch(f"https://normal.fixture.test:{https_port}/tls", proxy_url=proxy_url)
                    self.assertTrue(r_https.success, r_https.error)

                    # Hostname mismatch fails TLS verification inside client
                    r_bad = await http_fast_fetch(f"https://mismatch.other.test:{https_port}/tls", proxy_url=proxy_url)
                    self.assertFalse(r_bad.success)
                    self.assertEqual(r_bad.failure_kind, FailureKind.FETCH_FAILED)

                    health = await query_egress_control("health", control_socket=ctrl)
                    self.assertTrue(health["ok"])
                    self.assertEqual(health["network_mode"], "built_in_egress")
                    self.assertGreaterEqual(health["connection_successes"], 3)
            finally:
                await gateway.shutdown()
                for srv in (http_srv, https_srv, bridge, u_srv, c_srv):
                    srv.close()
                    await srv.wait_closed()

    async def test_dns_rebinding_bypasses_pool_when_ip_changes_to_private(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            dns_ip = "127.0.0.2"
            prohibited_hits = 0

            async def allowed_srv(r, w):
                await r.readuntil(b"\r\n\r\n")
                body = (b"<html><body><p>" + b"Allowed public site body content for extraction. " * 15 + b"</p></body></html>")
                w.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: " + str(len(body)).encode() + b"\r\nConnection: keep-alive\r\n\r\n" + body)
                await w.drain()
                w.close()

            async def forbidden_srv(r, w):
                nonlocal prohibited_hits
                prohibited_hits += 1
                w.close()

            s1 = await asyncio.start_server(allowed_srv, "127.0.0.2", 0)
            s2 = await asyncio.start_server(forbidden_srv, "127.0.0.3", 0)
            p1 = s1.sockets[0].getsockname()[1]

            profile = NetworkProfile(mode=NetworkMode.BUILT_IN_EGRESS, limits=EgressLimits(pool_max_idle=8))
            gateway, _, _, bridge, proxy_url, u_srv, c_srv = await self._start_gateway(profile, tmp)

            def target_fn(method, value):
                from urllib.parse import urlsplit
                url = value
                parts = urlsplit(url)
                if dns_ip == "127.0.0.2":
                    return url, "127.0.0.2", p1
                # Switched DNS to private IP must fail closed BEFORE checking pool!
                return egress_gateway.resolve_public_target(f"http://127.0.0.3:{p1}/")

            try:
                with patch.object(egress_gateway, "_target", side_effect=target_fn), \
                     patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=lambda u, **kw: u), \
                     patch("src.net.limited_http.validate_public_http_url", side_effect=lambda u, **kw: u):
                    ok_res = await http_fast_fetch(f"http://rebind.fixture.test:{p1}/", proxy_url=proxy_url)
                    self.assertTrue(ok_res.success)

                    # Now DNS changes to 127.0.0.3
                    dns_ip = "127.0.0.3"
                    denied = await http_fast_fetch(f"http://rebind.fixture.test:{p1}/", proxy_url=proxy_url)
                    self.assertFalse(denied.success)
                    self.assertEqual(denied.failure_kind, FailureKind.POLICY_DENIED)
                    self.assertEqual(prohibited_hits, 0)
                    self.assertGreaterEqual(gateway.metrics.policy_denials, 1)
            finally:
                await gateway.shutdown()
                for srv in (s1, s2, bridge, u_srv, c_srv):
                    srv.close()
                    await srv.wait_closed()

    async def test_concurrency_aggregate_limits_malformed_slow_and_graceful_shutdown(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            gate = asyncio.Event()

            async def slow_origin(r, w):
                try:
                    await r.readuntil(b"\r\n\r\n")
                    await gate.wait()
                    body = b"<html><body><p>Completed after gate release and long response content.</p></body></html>"
                    w.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
                    await w.drain()
                except (asyncio.IncompleteReadError, OSError):
                    pass
                finally:
                    w.close()

            srv = await asyncio.start_server(slow_origin, "127.0.0.2", 0)
            port = srv.sockets[0].getsockname()[1]

            limits = EgressLimits(
                max_connections=3,
                max_host_connections=1,
                header_timeout_s=0.3,
                connect_timeout_s=1.0,
                idle_timeout_s=0.4,
                connection_timeout_s=1.5,
                max_connection_bytes=16_384,
                max_aggregate_bytes=1024,
                shutdown_grace_s=1.0,
            )
            gateway, sock, ctrl, bridge, proxy_url, u_srv, c_srv = await self._start_gateway(
                NetworkProfile(mode=NetworkMode.BUILT_IN_EGRESS, limits=limits), tmp
            )
            try:
                # 1. Malformed proxy request rejected with 400
                r_sock, w_sock = await asyncio.open_unix_connection(sock)
                w_sock.write(b"INVALID_LINE\r\n\r\n")
                await w_sock.drain()
                bad_resp = await r_sock.read(512)
                self.assertIn(b"400 Bad Request", bad_resp)
                w_sock.close()

                # 2. Per-host concurrency limit (1) rejects second concurrent connection with 429
                with patch.object(egress_gateway, "_target", return_value=(f"http://host.fixture.test:{port}/", "127.0.0.2", port)), \
                     patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=lambda u, **kw: u), \
                     patch("src.net.limited_http.validate_public_http_url", side_effect=lambda u, **kw: u):
                    first_task = asyncio.create_task(bounded_get(
                        f"http://host.fixture.test:{port}/", timeout_s=3.0, connect_timeout_s=1.0,
                        read_timeout_s=3.0, max_response_bytes=8192, max_decompressed_bytes=8192, proxy_url=proxy_url
                    ))
                    await asyncio.sleep(0.08)
                    second = await bounded_get(
                        f"http://host.fixture.test:{port}/", timeout_s=2.0, connect_timeout_s=1.0,
                        read_timeout_s=2.0, max_response_bytes=8192, max_decompressed_bytes=8192, proxy_url=proxy_url
                    )
                    self.assertEqual(second.failure, FailureKind.LIMIT_EXCEEDED)
                    gate.set()
                    first = await first_task
                    self.assertIsNone(first.failure)

                    # 3. Aggregate byte limit exhausted after 1024 bytes -> health ok=False and 503 limit_exceeded
                    for _ in range(12):
                        resp = await bounded_get(
                            f"http://host.fixture.test:{port}/", timeout_s=2.0, connect_timeout_s=1.0,
                            read_timeout_s=2.0, max_response_bytes=8192, max_decompressed_bytes=8192, proxy_url=proxy_url
                        )
                        if resp.failure == FailureKind.LIMIT_EXCEEDED:
                            break
                    self.assertEqual(resp.failure, FailureKind.LIMIT_EXCEEDED)
                    health = await query_egress_control("health", control_socket=ctrl)
                    self.assertFalse(health["ok"])
                    self.assertGreaterEqual(health["resource_limit_violations"], 2)

                # 4. Graceful shutdown drains and rejects new requests with 503 draining
                await gateway.shutdown()
                r_sock2, w_sock2 = await asyncio.open_unix_connection(sock)
                w_sock2.write(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
                await w_sock2.drain()
                drain_resp = await r_sock2.read(512)
                self.assertIn(b"503 Service Unavailable", drain_resp)
                self.assertIn(b"draining", drain_resp)
                w_sock2.close()
            finally:
                for s in (srv, bridge, u_srv, c_srv):
                    s.close()
                    await s.wait_closed()

    async def test_authorized_upstream_pinned_ip_isolates_credentials_and_blocks_private_targets(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            cert, _, tls_ctx = _generate_leaf_cert(tmp, "upstream.fixture.test")
            origin_headers: list[dict[str, str]] = []

            async def origin(r: asyncio.StreamReader, w: asyncio.StreamWriter):
                raw = await r.readuntil(b"\r\n\r\n")
                hdrs = {}
                for line in raw.decode("latin1").split("\r\n")[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        hdrs[k.strip().lower()] = v.strip()
                origin_headers.append(hdrs)
                body = (b"<html><body><p>" + b"Reached through authorized pinned-IP upstream proxy. " * 15 + b"</p></body></html>")
                w.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
                await w.drain()
                w.close()

            http_origin = await asyncio.start_server(origin, "127.0.0.2", 0)
            https_origin = await asyncio.start_server(origin, "127.0.0.2", 0, ssl=tls_ctx)
            http_port = http_origin.sockets[0].getsockname()[1]
            https_port = https_origin.sockets[0].getsockname()[1]

            upstream_cfg = UpstreamProxyConfig.from_raw(
                "http://127.0.0.1:1",  # placeholder replaced below
                username="admin",
                password="super-secret-upstream-token",
            )
            upstream = _UpstreamProxyFixture(expected_auth=upstream_cfg.basic_auth_header())
            await upstream.start()

            profile = NetworkProfile.from_env(
                {
                    "CRAWLER_NETWORK_MODE": "authorized_upstream",
                    "CRAWLER_UPSTREAM_PROXY_URL": f"http://127.0.0.1:{upstream.port}",
                    "CRAWLER_UPSTREAM_PROXY_POLICY": "pinned_ip",
                    "CRAWLER_UPSTREAM_PROXY_ACKNOWLEDGED": "1",
                    "CRAWLER_UPSTREAM_PROXY_USERNAME": "admin",
                    "CRAWLER_UPSTREAM_PROXY_PASSWORD": "super-secret-upstream-token",
                }
            )
            gateway, _, ctrl, bridge, proxy_url, u_srv, c_srv = await self._start_gateway(profile, tmp)

            def pinned_fixture_target(method: str, value: str):
                from urllib.parse import urlsplit
                url = f"https://{value}/" if method == "CONNECT" else value
                parts = urlsplit(url)
                if parts.hostname == "upstream.fixture.test":
                    return url, "127.0.0.2", parts.port or (443 if parts.scheme == "https" else 80)
                return egress_gateway.resolve_public_target(url)

            try:
                with patch.object(egress_gateway, "_target", side_effect=pinned_fixture_target), \
                     patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=lambda u, **kw: u), \
                     patch("src.net.limited_http.validate_public_http_url", side_effect=lambda u, **kw: u), \
                     patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)}):
                    res_http = await http_fast_fetch(f"http://upstream.fixture.test:{http_port}/page", proxy_url=proxy_url)
                    self.assertTrue(res_http.success, res_http.error)
                    res_https = await http_fast_fetch(f"https://upstream.fixture.test:{https_port}/page", proxy_url=proxy_url)
                    self.assertTrue(res_https.success, res_https.error)

                    # Upstream received PINNED IP (127.0.0.2), NOT unpinned hostname!
                    self.assertTrue(any(f"127.0.0.2:{http_port}" in t for _, t, _ in upstream.requests))
                    self.assertTrue(any(m == "CONNECT" and t == f"127.0.0.2:{https_port}" for m, t, _ in upstream.requests))

                    # Origin NEVER received Proxy-Authorization!
                    for hdrs in origin_headers:
                        self.assertNotIn("proxy-authorization", hdrs)

                    # Prohibited private destination is blocked BEFORE reaching upstream!
                    before_upstream = len(upstream.requests)
                    denied = await http_fast_fetch("http://127.0.0.1:5432/secret", proxy_url=proxy_url)
                    self.assertFalse(denied.success)
                    self.assertEqual(denied.failure_kind, FailureKind.POLICY_DENIED)
                    self.assertEqual(len(upstream.requests), before_upstream)

                    # Health never leaks upstream URL or secret
                    health_json = json.dumps(await query_egress_control("health", control_socket=ctrl))
                    self.assertNotIn("super-secret-upstream-token", health_json)
                    self.assertNotIn("admin", health_json)
                    self.assertNotIn(str(upstream.port), health_json)
            finally:
                await gateway.shutdown()
                await upstream.stop()
                for srv in (http_origin, https_origin, bridge, u_srv, c_srv):
                    srv.close()
                    await srv.wait_closed()

    async def test_global_exhaustion_slow_timeout_oversized_redirect_and_restart_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            gate = asyncio.Event()

            async def fixture_origin(r: asyncio.StreamReader, w: asyncio.StreamWriter):
                try:
                    raw = await r.readuntil(b"\r\n\r\n")
                    path = raw.split(b" ")[1].split(b"?")[0]
                    if path == b"/hold":
                        await gate.wait()
                    elif path == b"/redirect_private":
                        w.write(b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:5432/\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                        await w.drain()
                        return
                    elif path == b"/stall":
                        w.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 50000\r\n\r\npartial")
                        await w.drain()
                        await asyncio.sleep(2.0)
                        return
                    elif path == b"/huge":
                        body = b"<html><body>" + b"X" * 20_000 + b"</body></html>"
                        w.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
                        await w.drain()
                        return
                    body = b"<html><body><p>" + b"Gateway recovery OK. " * 30 + b"</p></body></html>"
                    w.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
                    await w.drain()
                except (asyncio.IncompleteReadError, OSError):
                    pass
                finally:
                    w.close()

            srv = await asyncio.start_server(fixture_origin, "127.0.0.2", 0)
            port = srv.sockets[0].getsockname()[1]

            limits = EgressLimits(
                max_connections=1,
                max_host_connections=1,
                header_timeout_s=0.5,
                connect_timeout_s=1.0,
                idle_timeout_s=0.25,
                connection_timeout_s=2.0,
                max_connection_bytes=4096,
                max_aggregate_bytes=1_000_000,
                shutdown_grace_s=0.5,
            )
            gateway, sock, ctrl, bridge, proxy_url, u_srv, c_srv = await self._start_gateway(
                NetworkProfile(mode=NetworkMode.BUILT_IN_EGRESS, limits=limits), tmp
            )

            def target_fn(method, value):
                from urllib.parse import urlsplit
                parts = urlsplit(value)
                if parts.hostname == "fixture.example":
                    return value, "127.0.0.2", port
                return egress_gateway.resolve_public_target(value)

            try:
                with patch.object(egress_gateway, "_target", side_effect=target_fn), \
                     patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=lambda u, **kw: u), \
                     patch("src.net.limited_http.validate_public_http_url", side_effect=lambda u, **kw: u):
                    # 1. Global max_connections=1 blocks second connection with 503 limit_exceeded, then recovers
                    held = asyncio.create_task(bounded_get(
                        f"http://fixture.example:{port}/hold", timeout_s=3.0, connect_timeout_s=1.0,
                        read_timeout_s=3.0, max_response_bytes=8192, max_decompressed_bytes=8192, proxy_url=proxy_url
                    ))
                    await asyncio.sleep(0.08)
                    rejected = await bounded_get(
                        f"http://fixture.example:{port}/ok", timeout_s=2.0, connect_timeout_s=1.0,
                        read_timeout_s=2.0, max_response_bytes=8192, max_decompressed_bytes=8192, proxy_url=proxy_url
                    )
                    self.assertEqual(rejected.failure, FailureKind.LIMIT_EXCEEDED)
                    gate.set()
                    self.assertIsNone((await held).failure)

                    # 2. Private redirect blocked
                    redir = await http_fast_fetch(f"http://fixture.example:{port}/redirect_private", proxy_url=proxy_url)
                    self.assertEqual(redir.failure_kind, FailureKind.POLICY_DENIED)

                    # 3. Slow stall times out cleanly
                    stalled = await bounded_get(
                        f"http://fixture.example:{port}/stall", timeout_s=2.0, connect_timeout_s=1.0,
                        read_timeout_s=2.0, max_response_bytes=8192, max_decompressed_bytes=8192, proxy_url=proxy_url
                    )
                    self.assertIsNotNone(stalled.failure)

                    # 4. Oversized connection transfer aborted
                    oversized = await bounded_get(
                        f"http://fixture.example:{port}/huge", timeout_s=2.0, connect_timeout_s=1.0,
                        read_timeout_s=2.0, max_response_bytes=50_000, max_decompressed_bytes=50_000, proxy_url=proxy_url
                    )
                    self.assertIsNotNone(oversized.failure)

                    # 5. Gateway termination and restart recovery on same socket path
                    await gateway.shutdown()
                    u_srv.close()
                    c_srv.close()
                    await u_srv.wait_closed()
                    await c_srv.wait_closed()
                    Path(sock).unlink(missing_ok=True)
                    Path(ctrl).unlink(missing_ok=True)

                    restarted_gw = EgressGateway(NetworkProfile(mode=NetworkMode.BUILT_IN_EGRESS, limits=limits))
                    u_srv2 = await asyncio.start_unix_server(restarted_gw.handle_client, path=sock)
                    c_srv2 = await asyncio.start_unix_server(restarted_gw.handle_control, path=ctrl)
                    try:
                        recovered = await http_fast_fetch(f"http://fixture.example:{port}/ok", proxy_url=proxy_url)
                        self.assertTrue(recovered.success, recovered.error)
                        health = await query_egress_control("health", control_socket=ctrl)
                        self.assertTrue(health["ok"])
                    finally:
                        await restarted_gw.shutdown()
                        u_srv2.close()
                        c_srv2.close()
                        await u_srv2.wait_closed()
                        await c_srv2.wait_closed()
            finally:
                bridge.close()
                srv.close()
                await bridge.wait_closed()
                await srv.wait_closed()

    async def test_isolated_service_health_includes_egress_without_secrets(self):
        from types import SimpleNamespace
        from src.scraping.isolated_service import _dispatch

        with tempfile.TemporaryDirectory() as folder:
            ctrl = str(Path(folder) / "control.sock")
            sock = str(Path(folder) / "gateway.sock")
            profile = NetworkProfile.from_env(
                {
                    "CRAWLER_NETWORK_MODE": "authorized_upstream",
                    "CRAWLER_UPSTREAM_PROXY_URL": "http://127.0.0.1:9999",
                    "CRAWLER_UPSTREAM_PROXY_POLICY": "pinned_ip",
                    "CRAWLER_UPSTREAM_PROXY_ACKNOWLEDGED": "1",
                    "CRAWLER_UPSTREAM_PROXY_USERNAME": "hidden-user",
                    "CRAWLER_UPSTREAM_PROXY_PASSWORD": "hidden-password",
                }
            )
            gateway = EgressGateway(profile)
            c_srv = await asyncio.start_unix_server(gateway.handle_control, path=ctrl)
            u_srv = await asyncio.start_unix_server(gateway.handle_client, path=sock)
            fake_fetcher = SimpleNamespace(
                mode="legacy",
                transfer_budget=SimpleNamespace(exhausted=False),
                registry=SimpleNamespace(health=lambda: ()),
                browser=SimpleNamespace(_fetcher=SimpleNamespace(_browser=None), health=lambda: SimpleNamespace(available=True)),
            )
            try:
                with patch.dict(os.environ, {"CRAWLER_EGRESS_CONTROL_SOCKET": ctrl}), \
                     patch("src.scraping.isolated_service.EGRESS_SOCKET", sock):
                    res = await _dispatch({"op": "health"}, fake_fetcher)
                self.assertTrue(res["ok"])
                self.assertEqual(res["egress"]["network_mode"], "authorized_upstream")
                serialized = json.dumps(res)
                self.assertNotIn("hidden-password", serialized)
                self.assertNotIn("hidden-user", serialized)
                self.assertNotIn("9999", serialized)
            finally:
                await gateway.shutdown()
                c_srv.close()
                u_srv.close()
                await c_srv.wait_closed()
                await u_srv.wait_closed()


if __name__ == "__main__":
    unittest.main()

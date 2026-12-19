from __future__ import annotations

"""Reproducible offline networking benchmark comparing legacy unpooled vs Phase 6 gateway."""

import asyncio
import json
import math
import os
from pathlib import Path
import resource
import ssl
import subprocess
import sys
import tempfile
import time
import tracemalloc
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.net import egress_gateway
from src.net.egress_gateway import EgressGateway
from src.net.limited_http import bounded_get
from src.net.network_policy import EgressLimits, NetworkMode, NetworkProfile, UpstreamProxyConfig
from tests.test_network_proxy import _UpstreamProxyFixture


def _leaf_cert(folder: Path) -> tuple[Path, ssl.SSLContext]:
    cert = folder / "bench-leaf.pem"
    key = folder / "bench-leaf.key"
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
            "/CN=bench.fixture.test",
            "-addext",
            "subjectAltName=DNS:bench.fixture.test",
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
    return cert, ctx


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    return round(ordered[idx], 3)


async def _bench_config(
    name: str,
    profile: NetworkProfile,
    *,
    http_port: int,
    https_port: int,
    cert: Path,
    origin_conn_counter: list[int],
    tmpdir: Path,
) -> dict:
    gateway = EgressGateway(profile)
    sock = str(tmpdir / f"{name}.sock")
    ctrl = str(tmpdir / f"{name}-ctrl.sock")
    u_srv = await asyncio.start_unix_server(gateway.handle_client, path=sock)
    c_srv = await asyncio.start_unix_server(gateway.handle_control, path=ctrl)

    async def bridge(r, w):
        up_r, up_w = await asyncio.open_unix_connection(sock)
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
        t1 = asyncio.create_task(pipe(r, up_w))
        t2 = asyncio.create_task(pipe(up_r, w))
        await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
        for t in (t1, t2):
            t.cancel()
        await asyncio.gather(t1, t2, return_exceptions=True)
        up_w.close()
        w.close()

    tcp = await asyncio.start_server(bridge, "127.0.0.1", 0)
    proxy_url = f"http://127.0.0.1:{tcp.sockets[0].getsockname()[1]}"

    def fake_target(method, value):
        from urllib.parse import urlsplit
        url = f"https://{value}/" if method == "CONNECT" else value
        parts = urlsplit(url)
        if parts.hostname == "bench.fixture.test":
            return url, "127.0.0.2", parts.port or (443 if parts.scheme == "https" else 80)
        return egress_gateway.resolve_public_target(url)

    try:
        with patch.object(egress_gateway, "_target", side_effect=fake_target), \
             patch("src.net.limited_http.validate_public_http_url", side_effect=lambda u, **kw: u), \
             patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)}):
            origin_before = origin_conn_counter[0]
            tracemalloc.start()
            cpu_before = time.process_time()

            # 1. HTTP sequential latency & connection reuse (20 requests)
            http_latencies_ms: list[float] = []
            for i in range(20):
                t0 = time.monotonic()
                res = await bounded_get(
                    f"http://bench.fixture.test:{http_port}/small?i={i}",
                    timeout_s=5.0,
                    connect_timeout_s=2.0,
                    read_timeout_s=2.0,
                    max_response_bytes=500_000,
                    max_decompressed_bytes=500_000,
                    proxy_url=proxy_url,
                )
                assert res.failure is None, res
                http_latencies_ms.append((time.monotonic() - t0) * 1000.0)
            http_origin_conns = origin_conn_counter[0] - origin_before

            # 2. HTTPS CONNECT sequential latency (10 requests)
            https_latencies_ms: list[float] = []
            for i in range(10):
                t0 = time.monotonic()
                res = await bounded_get(
                    f"https://bench.fixture.test:{https_port}/small?i={i}",
                    timeout_s=5.0,
                    connect_timeout_s=2.0,
                    read_timeout_s=2.0,
                    max_response_bytes=500_000,
                    max_decompressed_bytes=500_000,
                    proxy_url=proxy_url,
                )
                assert res.failure is None, res
                https_latencies_ms.append((time.monotonic() - t0) * 1000.0)

            # 3. Transfer throughput (10 x 100KB transfers)
            t_xfer = time.monotonic()
            total_payload_bytes = 0
            for i in range(10):
                res = await bounded_get(
                    f"http://bench.fixture.test:{http_port}/payload100k?i={i}",
                    timeout_s=5.0,
                    connect_timeout_s=2.0,
                    read_timeout_s=2.0,
                    max_response_bytes=500_000,
                    max_decompressed_bytes=500_000,
                    proxy_url=proxy_url,
                )
                assert res.failure is None
                total_payload_bytes += len(res.body)
            xfer_s = max(1e-6, time.monotonic() - t_xfer)
            throughput_mbps = round((total_payload_bytes / (1024 * 1024)) / xfer_s, 3)

            # 4. Concurrent burst (8 parallel requests against configured host concurrency limit)
            burst_results = await asyncio.gather(
                *[
                    bounded_get(
                        f"http://bench.fixture.test:{http_port}/small?b={i}",
                        timeout_s=5.0,
                        connect_timeout_s=2.0,
                        read_timeout_s=2.0,
                        max_response_bytes=500_000,
                        max_decompressed_bytes=500_000,
                        proxy_url=proxy_url,
                    )
                    for i in range(8)
                ]
            )
            burst_ok = sum(1 for r in burst_results if r.failure is None)
            burst_limited = sum(1 for r in burst_results if r.failure is not None)

            cpu_s = round(time.process_time() - cpu_before, 4)
            _, peak_alloc = tracemalloc.get_traced_memory()
            tracemalloc.stop()

            snap = gateway.health_snapshot()

            # 5. Gateway termination and restart recovery time
            t_rec = time.monotonic()
            await gateway.shutdown()
            u_srv.close()
            c_srv.close()
            await u_srv.wait_closed()
            await c_srv.wait_closed()
            Path(sock).unlink(missing_ok=True)
            Path(ctrl).unlink(missing_ok=True)

            gw2 = EgressGateway(profile)
            u_srv2 = await asyncio.start_unix_server(gw2.handle_client, path=sock)
            c_srv2 = await asyncio.start_unix_server(gw2.handle_control, path=ctrl)
            try:
                rec_res = await bounded_get(
                    f"http://bench.fixture.test:{http_port}/small",
                    timeout_s=5.0,
                    connect_timeout_s=2.0,
                    read_timeout_s=2.0,
                    max_response_bytes=500_000,
                    max_decompressed_bytes=500_000,
                    proxy_url=proxy_url,
                )
                assert rec_res.failure is None
                recovery_ms = round((time.monotonic() - t_rec) * 1000.0, 3)
            finally:
                await gw2.shutdown()
                u_srv2.close()
                c_srv2.close()
                await u_srv2.wait_closed()
                await c_srv2.wait_closed()

            return {
                "profile": name,
                "network_mode": snap["network_mode"],
                "http_cold_ms": round(http_latencies_ms[0], 3),
                "http_warm_avg_ms": round(sum(http_latencies_ms[1:]) / max(1, len(http_latencies_ms[1:])), 3),
                "http_p95_ms": _p95(http_latencies_ms),
                "https_connect_avg_ms": round(sum(https_latencies_ms) / len(https_latencies_ms), 3),
                "https_connect_p95_ms": _p95(https_latencies_ms),
                "avg_gateway_connect_ms": snap["avg_connect_duration_ms"],
                "http_origin_connections_for_20_requests": http_origin_conns,
                "pool_reused_connections": snap["pool_reused_connections"],
                "transfer_throughput_mib_s": throughput_mbps,
                "burst_8_ok": burst_ok,
                "burst_8_limited": burst_limited,
                "cpu_seconds": cpu_s,
                "peak_tracemalloc_bytes": peak_alloc,
                "process_max_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                "restart_recovery_ms": recovery_ms,
                "total_transfer_bytes": snap["total_transfer_bytes"],
            }
    finally:
        tcp.close()
        await tcp.wait_closed()


async def main() -> None:
    origin_conns = [0]
    small_body = b"<html><body><h1>Benchmark</h1><p>" + b"Benchmark content. " * 25 + b"</p></body></html>"
    large_body = b"<html><body>" + b"B" * 102_400 + b"</body></html>"

    async def origin(r: asyncio.StreamReader, w: asyncio.StreamWriter):
        origin_conns[0] += 1
        try:
            while True:
                try:
                    raw = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 2)
                except asyncio.IncompleteReadError:
                    break
                path = raw.split(b" ")[1].split(b"?")[0]
                body = large_body if path == b"/payload100k" else small_body
                w.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
                    b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                    b"Connection: keep-alive\r\n\r\n" + body
                )
                await w.drain()
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            w.close()

    with tempfile.TemporaryDirectory(prefix="p6-bench-") as folder:
        tmp = Path(folder)
        cert, tls_ctx = _leaf_cert(tmp)
        http_srv = await asyncio.start_server(origin, "127.0.0.2", 0)
        https_srv = await asyncio.start_server(origin, "127.0.0.2", 0, ssl=tls_ctx)
        http_port = http_srv.sockets[0].getsockname()[1]
        https_port = https_srv.sockets[0].getsockname()[1]

        up_cfg = UpstreamProxyConfig.from_raw("http://127.0.0.1:1", username="b", password="p")
        upstream = _UpstreamProxyFixture(expected_auth=up_cfg.basic_auth_header())
        await upstream.start()

        try:
            legacy_profile = NetworkProfile(
                mode=NetworkMode.BUILT_IN_EGRESS,
                limits=EgressLimits(max_connections=32, max_host_connections=8, pool_max_idle=0, pool_max_per_host=0),
            )
            p6_builtin = NetworkProfile(
                mode=NetworkMode.BUILT_IN_EGRESS,
                limits=EgressLimits(max_connections=32, max_host_connections=4, pool_max_idle=16, pool_max_per_host=4),
            )
            p6_upstream = NetworkProfile.from_env(
                {
                    "CRAWLER_NETWORK_MODE": "authorized_upstream",
                    "CRAWLER_UPSTREAM_PROXY_URL": f"http://127.0.0.1:{upstream.port}",
                    "CRAWLER_UPSTREAM_PROXY_POLICY": "pinned_ip",
                    "CRAWLER_UPSTREAM_PROXY_ACKNOWLEDGED": "1",
                    "CRAWLER_UPSTREAM_PROXY_USERNAME": "b",
                    "CRAWLER_UPSTREAM_PROXY_PASSWORD": "p",
                    "CRAWLER_EGRESS_MAX_CONNECTIONS": "32",
                    "CRAWLER_EGRESS_MAX_HOST_CONNECTIONS": "4",
                }
            )
            rows = [
                await _bench_config("legacy_unpooled", legacy_profile, http_port=http_port, https_port=https_port, cert=cert, origin_conn_counter=origin_conns, tmpdir=tmp),
                await _bench_config("phase6_built_in_egress", p6_builtin, http_port=http_port, https_port=https_port, cert=cert, origin_conn_counter=origin_conns, tmpdir=tmp),
                await _bench_config("phase6_authorized_upstream_pinned", p6_upstream, http_port=http_port, https_port=https_port, cert=cert, origin_conn_counter=origin_conns, tmpdir=tmp),
            ]
        finally:
            await upstream.stop()
            for s in (http_srv, https_srv):
                s.close()
                await s.wait_closed()

    output = {"environment": "offline_loopback_fixture", "rows": rows}
    out_path = ROOT / "docs" / "phase6-network-benchmark.json"
    out_path.write_text(json.dumps(output, indent=2) + "\n")
    print(json.dumps(output, indent=2))


if __name__ == "__main__":
    asyncio.run(main())

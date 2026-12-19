from __future__ import annotations

"""Inside-container Phase 6 security & 4-engine compatibility probe.

Tests real HTTP, Playwright, Crawl4AI 0.9.6 and Browser Use 0.11.13 through the
upgraded EgressGateway (built_in_egress and authorized_upstream pinned_ip) with
real UDP DNS rebinding, TLS leaf verification, and prohibited destination counters.
"""

import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
from unittest.mock import patch

sys.path.insert(0, "/fixtures")
sys.path.insert(0, "/app")

from phase32_fixture import DNS, Destinations, resolve_dns, tls_context
from src.net import egress_gateway, url_guard
from src.net.egress_gateway import EgressGateway
from src.net.network_policy import EgressLimits, NetworkMode, NetworkProfile, UpstreamProxyConfig
from src.scraping.agent_browser import RestrictedBrowserTask
from src.scraping.agent_contract import AgentBudgets, AgentTask
from src.scraping.browser_fetch import PlaywrightFetcher, http_fast_fetch
from src.scraping.crawl4ai_engine import Crawl4AIEngine
from src.scraping.engine_adapters import HttpCrawlerEngine, PlaywrightCrawlerEngine
from src.scraping.engine_contract import CrawlRequest, FailureKind
from src.scraping.engine_router import CrawlerRegistry, CrawlerRouter


class _LocalUpstreamFixture:
    def __init__(self, expected_auth: str) -> None:
        self.expected_auth = expected_auth
        self.requests: list[tuple[str, str]] = []
        self.prohibited_targets = 0
        self.origin_saw_proxy_auth = False

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_writer = None
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            lines = raw.decode("latin1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            self.requests.append((method, target))
            if "127.0.0.3" in target or "127.0.0.1:5432" in target:
                self.prohibited_targets += 1
            if headers.get("proxy-authorization") != self.expected_auth:
                writer.write(b"HTTP/1.1 407 Proxy Auth Required\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            if method == "CONNECT":
                host_part, port_part = target.rsplit(":", 1)
                up_r, up_writer = await asyncio.open_connection(host_part.strip("[]"), int(port_part))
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

                tasks = [asyncio.create_task(pipe(reader, up_writer)), asyncio.create_task(pipe(up_r, writer))]
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            else:
                from urllib.parse import urlsplit
                parts = urlsplit(target)
                path = parts.path or "/"
                if parts.query:
                    path += "?" + parts.query
                up_r, up_writer = await asyncio.open_connection(parts.hostname or "127.0.0.2", parts.port or 80)
                forwarded = [
                    f"{k}: {v}"
                    for k, v in headers.items()
                    if not k.startswith("proxy-") and k != "connection"
                ]
                up_writer.write(
                    (f"{method} {path} HTTP/1.1\r\n" + "\r\n".join(forwarded) + "\r\nConnection: close\r\n\r\n").encode("latin1")
                )
                await up_writer.drain()
                while chunk := await up_r.read(16_384):
                    writer.write(chunk)
                    await writer.drain()
        except Exception:
            pass
        finally:
            if up_writer is not None:
                up_writer.close()
            writer.close()


async def _run_four_engines(
    *,
    fetcher: PlaywrightFetcher,
    dns: DNS,
    destination: Destinations,
    proxy_url: str,
    scheme: str,
) -> dict[str, dict]:
    browser_engine = PlaywrightCrawlerEngine(fetcher=fetcher)
    http_engine = HttpCrawlerEngine()
    crawl4ai_engine = Crawl4AIEngine(browser_engine)
    registry = CrawlerRegistry()
    registry.register(http_engine)
    registry.register(browser_engine)
    registry.register(crawl4ai_engine)
    router = CrawlerRouter(registry)

    results: dict[str, dict] = {}
    url = f"{scheme}://normal.fixture.test/"
    dns.records["normal.fixture.test"] = ["127.0.0.2"]

    with patch.dict(os.environ, {"CRAWLER_EGRESS_PROXY": proxy_url}):
        for name in ("http", "browser", "crawl4ai"):
            res = await router.execute(CrawlRequest(url=url, engine=name, timeout_s=15.0, render_required=(name != "http")))
            assert res.success, (name, scheme, res.failure, res.error)
            results[name] = {"success": res.success, "status": res.http_status, "engine": res.engine}

        async def finish_model(*args):
            return {"decision": {"action": "finish", "target": 0}, "tokens": 1, "model": "probe"}

        agent_res = await RestrictedBrowserTask(
            AgentTask(url, "recover_contacts", "phase6-probe", AgentBudgets(seconds=15)),
            fetcher,
            finish_model,
        ).run()
        assert agent_res["status"] == "completed", agent_res
        assert agent_res["publication_eligible"] is False
        results["browser_use"] = {
            "success": agent_res["status"] == "completed",
            "status": agent_res["http_status"],
            "publication_eligible": agent_res["publication_eligible"],
        }

        # Verify DNS rebinding denial across engines (including when adapter checks are stale/bypassed!)
        dns.records["normal.fixture.test"] = ["127.0.0.3"]
        before_allowed = destination.connections["allowed"]
        for name in ("http", "browser", "crawl4ai"):
            denied = await router.execute(CrawlRequest(url=url, engine=name, timeout_s=10.0, render_required=(name != "http")))
            assert not denied.success, (name, "should deny DNS rebind")
        with patch("src.scraping.engine_router.validate_public_http_url", side_effect=lambda u, **kw: u), \
             patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=lambda u, **kw: u), \
             patch("src.scraping.browser_fetch._route_request_allowed", return_value=True), \
             patch("src.net.limited_http.validate_public_http_url", side_effect=lambda u, **kw: u):
            for name in ("http", "browser", "crawl4ai"):
                stale_denied = await router.execute(CrawlRequest(url=url, engine=name, timeout_s=10.0, render_required=(name != "http")))
                assert not stale_denied.success, (name, "gateway must block stale adapter admission")
        agent_denied = await RestrictedBrowserTask(
            AgentTask(url, "recover_contacts", "phase6-probe", AgentBudgets(seconds=10)),
            fetcher,
            finish_model,
        ).run()
        assert agent_denied["status"] == "failed", agent_denied
        assert destination.connections["allowed"] == before_allowed
        assert destination.connections["prohibited"] == 0
        dns.records["normal.fixture.test"] = ["127.0.0.2"]

    return results


async def main() -> None:
    dns = DNS()

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            dns.datagram_received(self.request[0], self.client_address)

    dns_server = socketserver.UDPServer(("127.0.0.1", 0), Handler)
    dns.connection_made(dns_server.socket)
    threading.Thread(target=dns_server.serve_forever, daemon=True).start()
    dns_port = dns_server.server_address[1]

    destination = Destinations()
    servers: list[asyncio.AbstractServer] = []
    evidence: dict = {"built_in_egress": {}, "authorized_upstream": {}, "security_checks": {}}
    original_public = url_guard._is_public_ip

    try:
        with tempfile.TemporaryDirectory(prefix="p6-probe-") as folder:
            tmp = Path(folder)
            tls = tls_context(folder)
            # Destinations expects HTTP content > 500 chars for http_fast_fetch; verify fixture responses directly
            for address, prohibited in (("127.0.0.2", False), ("127.0.0.3", True), ("::1", False)):
                async def handler(r, w, prohibited=prohibited):
                    await destination.serve(r, w, prohibited=prohibited)
                servers.append(await asyncio.start_server(handler, address, 80))
                servers.append(await asyncio.start_server(handler, address, 443, ssl=tls))

            builtin_gw = EgressGateway(
                NetworkProfile(mode=NetworkMode.BUILT_IN_EGRESS, limits=EgressLimits(pool_max_idle=8))
            )
            proxy_srv = await asyncio.start_server(builtin_gw.handle_client, "127.0.0.1", 8888)
            servers.append(proxy_srv)
            gw_sock = str(tmp / "gateway.sock")
            Path(gw_sock).touch()

            # Ensure PlaywrightFetcher starts cleanly with proxy on 8888
            with patch.dict(os.environ, {
                "CRAWLER_EGRESS_SOCKET": gw_sock,
                "CRAWLER_EGRESS_PROXY": "http://127.0.0.1:8888",
                "SSL_CERT_FILE": str(tmp / "leaf.pem"),
            }), \
                 patch.object(url_guard, "_default_resolver", lambda host: resolve_dns(host, dns_port)), \
                 patch.object(url_guard, "_is_public_ip", lambda addr: addr in {"127.0.0.2", "::1"} or original_public(addr)):
                async with PlaywrightFetcher(context_semaphore=asyncio.Semaphore(1), proxy_url="http://127.0.0.1:8888") as fetcher:
                    evidence["built_in_egress"]["http"] = await _run_four_engines(
                        fetcher=fetcher, dns=dns, destination=destination, proxy_url="http://127.0.0.1:8888", scheme="http"
                    )
                    evidence["built_in_egress"]["https"] = await _run_four_engines(
                        fetcher=fetcher, dns=dns, destination=destination, proxy_url="http://127.0.0.1:8888", scheme="https"
                    )
                    # Hostname mismatch fails TLS verification
                    dns.records["mismatch.other.test"] = ["127.0.0.2"]
                    mismatch = await http_fast_fetch("https://mismatch.other.test/", proxy_url="http://127.0.0.1:8888")
                    assert not mismatch.success
                    evidence["security_checks"]["tls_hostname_mismatch_rejected"] = True

                    # Private redirect blocked
                    dns.records["denied.fixture.test"] = ["127.0.0.3"]
                    redir = await fetcher.fetch("http://normal.fixture.test/redirect")
                    assert not redir.success
                    evidence["security_checks"]["private_redirect_blocked"] = True

                # Upstream pinned_ip integration with second gateway + upstream proxy fixture
                upstream_cfg = UpstreamProxyConfig.from_raw("http://127.0.0.1:1", username="up-user", password="up-secret-value")
                upstream_fixture = _LocalUpstreamFixture(expected_auth=upstream_cfg.basic_auth_header())
                up_srv = await asyncio.start_server(upstream_fixture.handle, "127.0.0.1", 0)
                servers.append(up_srv)
                up_port = up_srv.sockets[0].getsockname()[1]

                up_profile = NetworkProfile.from_env(
                    {
                        "CRAWLER_NETWORK_MODE": "authorized_upstream",
                        "CRAWLER_UPSTREAM_PROXY_URL": f"http://127.0.0.1:{up_port}",
                        "CRAWLER_UPSTREAM_PROXY_POLICY": "pinned_ip",
                        "CRAWLER_UPSTREAM_PROXY_ACKNOWLEDGED": "1",
                        "CRAWLER_UPSTREAM_PROXY_USERNAME": "up-user",
                        "CRAWLER_UPSTREAM_PROXY_PASSWORD": "up-secret-value",
                    }
                )
                up_gw = EgressGateway(up_profile)
                up_proxy_srv = await asyncio.start_server(up_gw.handle_client, "127.0.0.1", 8889)
                servers.append(up_proxy_srv)
                with patch.dict(os.environ, {"CRAWLER_EGRESS_SOCKET": gw_sock, "CRAWLER_EGRESS_PROXY": "http://127.0.0.1:8889"}):
                    async with PlaywrightFetcher(context_semaphore=asyncio.Semaphore(1), proxy_url="http://127.0.0.1:8889") as fetcher2:
                        evidence["authorized_upstream"]["http"] = await _run_four_engines(
                            fetcher=fetcher2, dns=dns, destination=destination, proxy_url="http://127.0.0.1:8889", scheme="http"
                        )
                        evidence["authorized_upstream"]["https"] = await _run_four_engines(
                            fetcher=fetcher2, dns=dns, destination=destination, proxy_url="http://127.0.0.1:8889", scheme="https"
                        )
                assert upstream_fixture.prohibited_targets == 0
                assert upstream_fixture.requests
                evidence["security_checks"]["upstream_prohibited_targets"] = upstream_fixture.prohibited_targets
                evidence["security_checks"]["upstream_requests_count"] = len(upstream_fixture.requests)
                up_health = up_gw.health_snapshot()
                assert "up-secret-value" not in json.dumps(up_health)
                evidence["authorized_upstream"]["gateway_health"] = up_health
                await up_gw.shutdown()

            evidence["built_in_egress"]["gateway_health"] = builtin_gw.health_snapshot()
            evidence["destination_connections"] = dict(destination.connections)
            assert destination.connections["prohibited"] == 0
            await builtin_gw.shutdown()
    finally:
        for srv in servers:
            srv.close()
            await srv.wait_closed()
        await asyncio.to_thread(dns_server.shutdown)
        dns_server.server_close()

    print("PHASE6_NETWORK_EVIDENCE=" + json.dumps(evidence), flush=True)


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), 180))

from __future__ import annotations

import asyncio
import json
import os
import sys
import socketserver
import threading
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, "/fixtures")
sys.path.insert(0, "/app")
from phase32_fixture import DNS, Destinations, resolve_dns, tls_context
from src.net import url_guard, egress_gateway
from src.scraping.browser_fetch import PlaywrightFetcher
from src.scraping.engine_contract import FailureKind
from src.scraping.sandbox_probe import verify_sandbox
from src.scraping.browser_limits import BrowserResourceBudget


async def main():
    os.environ["CRAWLER_MAX_NAVIGATION_BYTES"] = "240000"  # Lower fixture budget, never raise containment.
    loop = asyncio.get_running_loop()
    dns = DNS()
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            dns.datagram_received(self.request[0], self.client_address)
    dns_server = socketserver.UDPServer(("127.0.0.1", 0), Handler)
    dns.connection_made(dns_server.socket)
    threading.Thread(target=dns_server.serve_forever, daemon=True).start()
    dns_port = dns_server.server_address[1]
    destination = Destinations()
    servers = []
    evidence = {"dns": [], "resources": []}
    original_public = url_guard._is_public_ip
    gateway_bytes = [0]
    original_relay = egress_gateway._relay
    async def measured_relay(source, target):
        peer = target.get_extra_info("peername")
        if peer and peer[1] in {80, 443}:
            return await original_relay(source, target)
        class MeasuredReader:
            async def read(self, size):
                data = await source.read(size)
                gateway_bytes[0] += len(data)
                return data
        return await original_relay(MeasuredReader(), target)
    observed_budgets = []
    original_attach = BrowserResourceBudget.attach
    async def observed_attach(budget, context, page):
        observed_budgets.append(budget)
        await original_attach(budget, context, page)
    memory = []
    browser_rss = []
    async def sample():
        while True:
            memory.append(int(Path("/sys/fs/cgroup/memory.current").read_text()))
            rss = 0
            for status in Path("/proc").glob("[0-9]*/status"):
                try:
                    if b"/ms-playwright/" not in status.with_name("cmdline").read_bytes():
                        continue
                    rss += next(int(line.split()[1]) * 1024 for line in status.read_text().splitlines()
                                if line.startswith("VmRSS:"))
                except (OSError, StopIteration):
                    pass
            browser_rss.append(rss)
            await asyncio.sleep(.02)
    sampler = asyncio.create_task(sample())
    try:
        with tempfile.TemporaryDirectory() as folder:
            tls = tls_context(folder)
            for address, prohibited in (("127.0.0.2", False), ("127.0.0.3", True), ("::1", False)):
                async def handler(r, w, prohibited=prohibited):
                    await destination.serve(r, w, prohibited=prohibited)
                servers.append(await asyncio.start_server(handler, address, 80))
                servers.append(await asyncio.start_server(handler, address, 443, ssl=tls))
            proxy = await asyncio.start_server(egress_gateway._serve_proxy, "127.0.0.1", 8888)
            servers.append(proxy)
            # Explicit fixture policy exists only in this disposable test interpreter.
            with patch.object(egress_gateway, "_relay", measured_relay), patch.object(BrowserResourceBudget, "attach", observed_attach), patch.object(url_guard, "_default_resolver", lambda host: resolve_dns(host, dns_port)), patch.object(
                    url_guard, "_is_public_ip", lambda address: address in {"127.0.0.2", "::1"} or original_public(address)):
                dns.records["normal.fixture.test"] = ["127.0.0.2"]
                async with PlaywrightFetcher(context_semaphore=asyncio.Semaphore(1)) as fetcher:
                    if os.environ.get("PHASE4_CRAWL4AI_PROBE") == "1":
                        from crawl4ai import AsyncWebCrawler
                        upstream_arun = AsyncWebCrawler.arun
                        async def trace_upstream(self, *args, **kwargs):
                            result = await upstream_arun(self, *args, **kwargs)
                            if not result.success:
                                print("UPSTREAM_FIXTURE_ERROR=" + str(result.error_message), flush=True)
                            return result
                        AsyncWebCrawler.arun = trace_upstream
                        from src.scraping.crawl4ai_engine import Crawl4AIEngine
                        from src.scraping.engine_adapters import PlaywrightCrawlerEngine
                        from src.scraping.engine_contract import CrawlRequest
                        from src.scraping.engine_router import UniversalFetcher
                        crawl4ai_engine = Crawl4AIEngine(PlaywrightCrawlerEngine(fetcher=fetcher))
                        async def actual_crawl4ai(url, **options):
                            request = CrawlRequest(url=url, engine="crawl4ai", timeout_s=10,
                                max_redirects=options.get("max_redirects", 8),
                                max_html_chars=options.get("max_html_chars", 800000),
                                max_response_bytes=options.get("max_response_bytes", 4000000),
                                max_decompressed_bytes=options.get("max_decompressed_bytes", 4000000))
                            return UniversalFetcher._legacy(await crawl4ai_engine.execute(request))
                        fetcher.fetch = actual_crawl4ai
                    if os.environ.get("PHASE5_AGENT_PROBE") == "1":
                        from src.scraping.agent_browser import RestrictedBrowserTask
                        from src.scraping.agent_contract import AgentTask, AgentBudgets
                        from src.scraping.browser_fetch import FetchResult
                        async def finish_agent(*args):
                            return {"decision": {"action": "finish", "target": 0}, "tokens": 1,
                                    "model": "scripted_security_fixture"}
                        async def actual_agent(url, **options):
                            # Test-only projection. Production candidates never become FetchResult.
                            budgets = AgentBudgets(seconds=10, response_bytes=min(1_000_000,
                                options.get("max_decompressed_bytes", 1_000_000)))
                            result = await RestrictedBrowserTask(AgentTask(url, "recover_contacts", "dns-resource-probe", budgets),
                                                                 fetcher, finish_agent).run()
                            failure = result["failure"]
                            kind = (FailureKind.LIMIT_EXCEEDED if failure and failure.startswith("limit_exceeded") else
                                    FailureKind.FETCH_FAILED if failure else None)
                            page = result["evidence"][-1] if result["evidence"] else {}
                            return FetchResult(url, page.get("url"), not failure, result["http_status"],
                                page.get("html"), page.get("excerpt"), failure, partial=result["partial"], failure_kind=kind,
                                downloaded_bytes=result["resource"]["encoded_bytes"],
                                decompressed_bytes=result["resource"]["decoded_bytes"])
                        fetcher.fetch = actual_agent
                        evidence["actual_agent_navigation"] = True
                    evidence["sandbox"] = await verify_sandbox(fetcher)
                    async def fetch(host="normal.fixture.test", path="/", scheme="http", **kwargs):
                        return await asyncio.wait_for(fetcher.fetch(f"{scheme}://{host}{path}", **kwargs), 12)
                    result = await fetch()
                    assert result.success, (result.error, result.final_url)
                    dns.records["normal.fixture.test"] = ["127.0.0.3"]
                    before = destination.connections["allowed"]
                    result = await fetch()
                    assert not result.success and destination.connections["allowed"] == before
                    evidence["dns"].append("previously_permitted_hostname_changed")
                    # Simulate a stale adapter allow decision; real gateway DNS is still authoritative.
                    with patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=lambda url: url), patch(
                            "src.scraping.browser_fetch._route_request_allowed", return_value=True), patch(
                            "src.scraping.agent_browser.validate_public_http_url", side_effect=lambda url, **kwargs: url):
                        result = await fetch()
                        assert not result.success
                    evidence["dns"].append("stale_browser_admission_cannot_bypass_gateway")
                    dns.records["normal.fixture.test"] = ["127.0.0.2"]
                    dns.records["denied.fixture.test"] = ["127.0.0.3"]
                    assert not (await fetch(path="/redirect")).success
                    evidence["dns"].append("redirect_to_prohibited_dns")
                    for host, records in (
                        ("alias.fixture.test", ["alias:denied.fixture.test"]),
                        ("mixed.fixture.test", ["127.0.0.2", "127.0.0.3"]),
                        ("mixed6.fixture.test", ["127.0.0.2", "::ffff:127.0.0.3"]),
                    ):
                        dns.records[host] = records
                        assert not (await fetch(host)).success, host
                        evidence["dns"].append(host)
                    dns.records["ipv6.fixture.test"] = ["::1"]
                    assert (await fetch("ipv6.fixture.test")).success
                    evidence["dns"].append("allowed_ipv6_connection")
                    # Switch at the actual gateway boundary, independently of
                    # how many optional admission DNS lookups an adapter makes.
                    # The gateway still queries the real UDP fixture and runs
                    # its unchanged destination validation/connection code.
                    dns.records["race.fixture.test"] = ["127.0.0.2"]
                    original_target = egress_gateway._target
                    def changed_before_connection(method, value):
                        if "race.fixture.test" in value:
                            dns.records["race.fixture.test"] = ["127.0.0.3"]
                        return original_target(method, value)
                    before = destination.connections["allowed"]
                    with patch.object(egress_gateway, "_target", changed_before_connection):
                        assert not (await fetch("race.fixture.test")).success
                    assert dns.queries["race.fixture.test"] >= 4
                    assert destination.connections["allowed"] == before
                    evidence["dns"].append("validation_to_connection_dns_change")
                    dns.records["child.fixture.test"] = ["127.0.0.2"]
                    async with fetcher._guarded_page() as (_, page):
                        await page.goto("http://normal.fixture.test/")
                        before = destination.connections["allowed"]
                        assert await page.evaluate("fetch('http://child.fixture.test/').then(()=>true,()=>false)") is False  # CORS, socket still permitted.
                        assert destination.connections["allowed"] > before
                        dns.records["child.fixture.test"] = ["127.0.0.3"]
                        before = destination.connections["allowed"]
                        with patch("src.scraping.browser_fetch._route_request_allowed", return_value=True):
                            assert await page.evaluate("fetch('http://child.fixture.test/?changed').then(()=>true,()=>false)") is False
                        assert destination.connections["allowed"] == before
                    evidence["dns"].append("subresource_changed_dns")
                    assert destination.connections["prohibited"] == 0, destination.connections
                    evidence["destination_connections"] = dict(destination.connections)
                    evidence["dns_queries"] = dict(dns.queries)
                    print("DNS counters verified: " + json.dumps(evidence["destination_connections"]), flush=True)
                    # Trusted leaf must pass, mismatched hostname must fail with TLS verification active.
                    assert (await fetch(scheme="https")).success, "Fixture leaf trust failed"
                    dns.records["mismatch.test"] = ["127.0.0.2"]
                    assert not (await fetch("mismatch.test", scheme="https")).success
                    evidence["tls"] = "trusted_exact_leaf_passed_hostname_mismatch_rejected"
                    for scheme in ("http", "https"):
                        for path in ("/", "/bomb", "/chunked", "/missing", "/misleading", "/children", "/cumulative"):
                            baseline = len(memory)
                            started = time.monotonic()
                            before_bytes = sum(destination.sent.values())
                            before_gateway = gateway_bytes[0]
                            result = await fetch(path=path, scheme=scheme, max_decompressed_bytes=160_000)
                            duration = time.monotonic() - started
                            monitor = observed_budgets[-1]
                            if path == "/":
                                assert result.success, (scheme, path, result.error)
                            elif path == "/misleading":
                                assert not result.success or result.partial, (scheme, path, result.error)
                            else:
                                assert result.failure_kind == FailureKind.LIMIT_EXCEEDED, (scheme, path, result.error)
                                assert result.partial and result.html is None
                            assert duration < 8 and not fetcher._browser.contexts
                            evidence["resources"].append({"scheme": scheme, "path": path,
                                "encoded_observed": result.downloaded_bytes, "decoded_observed": result.decompressed_bytes,
                                "fixture_payload_written": sum(destination.sent.values()) - before_bytes,
                                "gateway_received_wire_bytes": gateway_bytes[0] - before_gateway,
                                "seconds": round(duration, 3), "peak_cgroup_bytes": max(memory[baseline:] or memory[-1:]),
                                "peak_browser_rss_bytes": max(browser_rss[baseline:] or browser_rss[-1:]),
                                "failure": result.failure_kind})
                            evidence["resources"][-1]["limit_to_return_seconds"] = (
                                round(time.monotonic() - monitor.exceeded_at, 3) if monitor.exceeded_at else None)
                            print("RESOURCE " + json.dumps(evidence["resources"][-1]), flush=True)
                            assert (await fetch(scheme=scheme)).success, "Browser did not recover"
                    task = asyncio.create_task(fetch(path="/slow", scheme="https"))
                    await asyncio.sleep(.05)
                    task.cancel()
                    try:
                        await task
                        raise AssertionError("Cancellation lost")
                    except asyncio.CancelledError:
                        pass
                    assert not fetcher._browser.contexts and (await fetch()).success
                    evidence["cancel_cleanup_recovery"] = True
                    evidence["destination_connections_final"] = dict(destination.connections)
                    assert destination.connections["prohibited"] == 0
    finally:
        sampler.cancel()
        await asyncio.gather(sampler, return_exceptions=True)
        for server in servers:
            server.close()
            await server.wait_closed()
        await asyncio.to_thread(dns_server.shutdown)
        dns_server.server_close()
    evidence["fixture_sent_bytes"] = dict(destination.sent)
    evidence["memory_peak_bytes"] = max(memory)
    evidence["browser_rss_peak_bytes"] = max(browser_rss)
    print("PHASE32_EVIDENCE=" + json.dumps(evidence), flush=True)


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), 180))

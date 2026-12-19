from __future__ import annotations

import asyncio
import base64
from dataclasses import asdict
import json
import os
from pathlib import Path
import resource
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, "/app")
from src.net import url_guard, egress_gateway
from src.scraping.engine_adapters import HttpCrawlerEngine, PlaywrightCrawlerEngine
from src.scraping.crawl4ai_engine import Crawl4AIEngine
from src.scraping.engine_contract import CrawlRequest, FailureKind
from src.scraping.engine_router import UniversalFetcher
from src.scraping.focused_crawler import FocusedCrawler
from src.scraping.page_cache import PageCache
from src.contact.extractor import extract_contact_signals
from src.fingerprinting.detector import TechnologyDetector, build_site_evidence
from src.seo.site_audit import audit_site
from src.scoring import ScoringInputs, score_site_lead
from src.opportunities import detect_opportunities

BASE = "http://normal.fixture.test"


def cgroup_cpu():
    return int(dict(line.split() for line in Path("/sys/fs/cgroup/cpu.stat").read_text().splitlines())["usage_usec"]) / 1_000_000


def business_page(path):
    head = '<html><head><title>Fixture Plumbing | Austin</title><meta name="generator" content="WordPress 6.7"><meta name="description" content="Reliable local plumbing service in Austin with repairs and installations for homes and businesses."></head><body>'
    contact = '<a href="mailto:hello@normal.fixture.test">Email</a><a href="tel:+15125550123">Call</a>'
    schema = '<script type="application/ld+json">' + json.dumps({"@context": "https://schema.org", "@type": "LocalBusiness", "name": "Fixture Plumbing", "email": "hello@normal.fixture.test", "telephone": "+15125550123"}) + '</script>'
    text = '<h1>Fixture Plumbing</h1><p>' + 'Local plumbing repairs, maintenance and installation in Austin. ' * 30 + '</p>'
    if path == "/js":
        encoded = base64.b64encode((text + contact).encode()).decode()
        return head + '<div id="target"></div><script>setTimeout(()=>document.getElementById("target").innerHTML=atob("' + encoded + '"),20)</script></body></html>'
    if path == "/contact":
        return head + text + contact + '<form action="/send"><input name="email"></form></body></html>'
    return head + text + schema + contact + '<a href="/contact">Contact</a><a href="/services">Services</a><a href="/about">About</a></body></html>'


async def main():
    samples = []
    accepted = [0]
    sent = [0]
    async def server(reader, writer):
        accepted[0] += 1
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            path = request.split(b" ")[1].decode().split("?")[0]
            code, extra = 200, b""
            if path == "/redirect":
                code, extra = 302, b"Location: /static\r\n"
                body = b""
            elif path == "/denied":
                code, body = 403, b"Access denied"
            elif path == "/empty":
                body = b""
            elif path == "/malformed":
                body = ("<html><body><h1>Malformed fixture<p>" + "Recoverable business content " * 30).encode()
            elif path == "/oversized":
                body = b"<html><body>" + b"x" * 5_000_000 + b"</body></html>"
            elif path == "/timeout":
                await asyncio.sleep(5)
                body = business_page(path).encode()
            else:
                body = business_page(path).encode()
            writer.write(f"HTTP/1.1 {code} Fixture\r\n".encode() + extra + b"Content-Type: text/html\r\nConnection: close\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n")
            for index in range(0, len(body), 8192):
                piece = body[index:index + 8192]
                writer.write(piece)
                await writer.drain()
                sent[0] += len(piece)
                if len(body) > 1_000_000:
                    await asyncio.sleep(.001)
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
    fixture = await asyncio.start_server(server, "127.0.0.2", 80)
    proxy = await asyncio.start_server(egress_gateway._serve_proxy, "127.0.0.1", 8888)
    async def sample_memory():
        while True:
            samples.append(int(Path("/sys/fs/cgroup/memory.current").read_text()))
            await asyncio.sleep(.02)
    sampler = asyncio.create_task(sample_memory())
    original_public = url_guard._is_public_ip
    results = {"rows": [], "focused": {}, "startup_seconds": {}, "crawl4ai_actual_execution": True}
    try:
        with patch.object(url_guard, "_default_resolver", return_value=["127.0.0.2"]), patch.object(
                url_guard, "_is_public_ip", lambda address: address == "127.0.0.2" or original_public(address)):
            browser = PlaywrightCrawlerEngine(context_semaphore=asyncio.Semaphore(1))
            http = HttpCrawlerEngine()
            crawl4ai = Crawl4AIEngine(browser)
            for engine in (http, browser, crawl4ai):
                started = time.monotonic()
                if hasattr(engine, "start"):
                    await engine.start()
                results["startup_seconds"][engine.name] = round(time.monotonic() - started, 4)
            # All engines run serially under one existing browser process and unchanged cgroups.
            for engine in (http, browser, crawl4ai):
                for path in ("/static", "/js", "/contact", "/jsonld", "/redirect", "/empty", "/malformed", "/denied", "/oversized", "/timeout"):
                    start = time.monotonic()
                    cpu = resource.getrusage(resource.RUSAGE_SELF)
                    before_cpu = cpu.ru_utime + cpu.ru_stime
                    before_container_cpu = cgroup_cpu()
                    sample_start, before_bytes = len(samples), sent[0]
                    deadline = 2 if path == "/timeout" else 10
                    request = CrawlRequest(BASE + path, engine=engine.name, timeout_s=deadline,
                                           max_response_bytes=200000, max_decompressed_bytes=200000)
                    try:
                        response = await asyncio.wait_for(engine.execute(request), deadline + .5)
                    except asyncio.TimeoutError:
                        response = None
                    cpu = resource.getrusage(resource.RUSAGE_SELF)
                    row = {"engine": engine.name, "fixture": path, "seconds": round(time.monotonic() - start, 4),
                        "driver_cpu_seconds": round(cpu.ru_utime + cpu.ru_stime - before_cpu, 4),
                        "cgroup_cpu_seconds": round(cgroup_cpu() - before_container_cpu, 4),
                        "peak_cgroup_bytes": max(samples[sample_start:] or samples[-1:]),
                        "fixture_payload_bytes_written": sent[0] - before_bytes,
                        "success": bool(response and response.success and not response.partial),
                        "failure": response.failure if response else "timeout",
                        "http_status": response.http_status if response else None,
                        "html_chars": len(response.html or "") if response else 0,
                        "content_chars": len(response.content or "") if response else 0,
                        "encoded_observed": response.downloaded_bytes if response else None,
                        "decoded_observed": response.decompressed_bytes if response else None,
                        "markdown_chars": len(response.markdown or "") if response else 0}
                    if row["success"]:
                        contacts = extract_contact_signals(response.html, response.final_url)
                        row["email"] = contacts.email
                        row["phone"] = contacts.phone
                        detection = TechnologyDetector().detect(build_site_evidence(response.html), site_url=response.final_url)
                        row["technologies"] = sorted(item.name for item in detection.detections)
                        seo = audit_site([SimpleNamespace(url=response.final_url, html=response.html, text=response.content)], response.final_url)
                        row["seo_score"] = seo.site_score
                    if path in {"/denied", "/oversized", "/timeout", "/empty"}:
                        assert not row["success"], row
                    if path == "/denied" and engine.name == "crawl4ai":
                        assert response.http_status == 403 and response.final_url == BASE + path, row
                    if path in {"/static", "/contact", "/jsonld", "/redirect", "/malformed"}:
                        assert row["success"], row
                    if path in {"/static", "/contact", "/jsonld"}:
                        assert row["email"] == "hello@normal.fixture.test" and row["phone"] == "+15125550123", row
                    if path == "/js" and engine.name in {"browser", "crawl4ai"}:
                        assert row["success"] and row["email"] == "hello@normal.fixture.test", row
                    if engine.name == "crawl4ai" and row["success"]:
                        assert response.engine_version == "0.9.6" and response.markdown, row
                    results["rows"].append(row)
                    print("BENCH " + json.dumps(row), flush=True)
                class Facade:
                    async def fetch(self, url):
                        return UniversalFetcher._legacy(await engine.execute(CrawlRequest(url, engine=engine.name)))
                    fetch_fast = fetch
                with tempfile.TemporaryDirectory() as folder:
                    focused = await FocusedCrawler(max_pages=3, cache=PageCache(Path(folder))).crawl(Facade(), BASE + "/static")
                assert focused.ok and any("/contact" in page.url for page in focused.pages)
                seo = audit_site(focused.pages, BASE + "/static")
                detections = TechnologyDetector().detect(build_site_evidence(focused.pages[0].html), site_url=BASE)
                inputs = ScoringInputs(website_url=BASE, business_name="Fixture Plumbing", fetch_ok=True,
                    extracted={"business_name": "Fixture Plumbing", "email": "hello@normal.fixture.test", "phone": "+15125550123"},
                    detections=[asdict(item) for item in detections.detections], seo_audit=asdict(seo))
                score = score_site_lead(inputs)
                opportunities = detect_opportunities(inputs)
                results["focused"][engine.name] = {"pages": len(focused.pages), "contact": asdict(focused.contact_signals),
                    "seo_score": seo.site_score, "score": score.final_score, "opportunities": len(opportunities.opportunities)}
            static = [row for row in results["rows"] if row["fixture"] == "/static"]
            assert len({row["seo_score"] for row in static}) == 1
            assert all("WordPress" in row["technologies"] for row in static)
            assert len({item["score"] for item in results["focused"].values()}) == 1
            for engine in (browser, crawl4ai):
                task = asyncio.create_task(engine.execute(CrawlRequest(BASE + "/timeout", timeout_s=4)))
                await asyncio.sleep(.05)
                task.cancel()
                try:
                    await task
                    raise AssertionError("Cancellation lost")
                except asyncio.CancelledError:
                    pass
                assert not browser._fetcher._browser.contexts
                session = await browser._fetcher._browser.new_browser_cdp_session()
                try:
                    await asyncio.wait_for(session.send("Browser.crash"), 2)
                except Exception:
                    pass
                await asyncio.sleep(.2)
                assert (await engine.execute(CrawlRequest(BASE + "/static"))).success
            with tempfile.TemporaryDirectory() as folder:
                shot = await browser.screenshot(BASE + "/static", folder + "/shot.png")
                assert shot and not shot.error and Path(folder + "/shot.png").exists()
                results["native_visual_screenshot_bytes"] = Path(folder + "/shot.png").stat().st_size
            results["cancellation_cleanup_crash_recovery"] = True
            await browser.close()
    finally:
        sampler.cancel()
        await asyncio.gather(sampler, return_exceptions=True)
        fixture.close()
        proxy.close()
        await fixture.wait_closed()
        await proxy.wait_closed()
    results["peak_cgroup_bytes"] = max(samples)
    print("PHASE4_BENCHMARK=" + json.dumps(results, default=str), flush=True)


asyncio.run(asyncio.wait_for(main(), 180))

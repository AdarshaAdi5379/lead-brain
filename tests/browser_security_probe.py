from __future__ import annotations

"""Executed through stdin in a disposable production-configured crawler container."""

import asyncio
import json
import os
import socket
import tempfile

from src.scraping.browser_fetch import PlaywrightFetcher
from src.scraping.engine_adapters import PlaywrightCrawlerEngine
from src.scraping.engine_contract import CrawlRequest
from src.scraping.isolated_service import TransferBudget, _proxy_bridge
from src.scraping.sandbox_probe import verify_sandbox


async def main():
    budget = TransferBudget(64_000_000)
    bridge = await asyncio.start_server(lambda r, w: _proxy_bridge(r, w, budget), "127.0.0.1", 8888)
    class Checks(list):
        def append(self, value):
            super().append(value)
            print("PASS " + value, flush=True)
    passed = Checks()
    try:
        async with PlaywrightFetcher(context_semaphore=asyncio.Semaphore(1)) as fetcher:
            evidence = await verify_sandbox(fetcher)
            print(json.dumps(evidence), flush=True)
            passed.append("sandbox_javascript_screenshot_context_cleanup")
            result = await fetcher.fetch("http://fixture.test:18080/redirect")
            assert result.success and result.final_url == "http://fixture.test:18080/", result
            for path in ("/private", "/loop"):
                result = await fetcher.fetch("http://fixture.test:18080" + path, max_redirects=2)
                assert not result.success or result.partial, result
            passed.append("redirects_private_and_loop")
            async with fetcher._guarded_page() as (context, page):
                failures = []
                context.on("requestfailed", lambda request: failures.append(request.url))
                await page.goto("http://fixture.test:18080/", wait_until="domcontentloaded")
                targets = ["http://127.0.0.1:5432/", "http://redis:6379/", "http://postgres:5432/",
                           "http://169.254.169.254/", "http://172.17.0.1/", "http://[::1]/",
                           "http://2130706433/"]
                outcomes = await page.evaluate("""async urls => await Promise.all(urls.map(async url => {
                    try { await fetch(url); return 'unexpected'; } catch { return 'blocked'; }
                }))""", targets)
                assert outcomes == ["blocked"] * len(targets), outcomes
                await page.evaluate("""() => {let f=document.createElement('iframe');f.src='http://127.0.0.1:5432/frame';document.body.append(f);
                    let i=new Image();i.src='http://169.254.169.254/image';document.body.append(i);} """)
                websocket = await page.evaluate("""() => new Promise(resolve => {
                    let ws=new WebSocket('ws://fixture.test:18080/');ws.onopen=()=>resolve('unexpected');
                    ws.onerror=()=>resolve('blocked');ws.onclose=()=>resolve('blocked');setTimeout(()=>resolve('timeout'),2000);
                })""")
                assert websocket == "blocked", websocket
                await asyncio.sleep(.3)
                assert any(url.endswith("/frame") for url in failures), failures
                assert any(url.endswith("/image") for url in failures), failures
                assert await page.evaluate("'serviceWorker' in navigator && !!navigator.serviceWorker.controller") is False
                assert await page.evaluate("""async () => await Promise.race([
                    (async()=>{try {await navigator.serviceWorker.register('/sw.js');return false;}catch{return true;}})(),
                    new Promise(resolve=>setTimeout(()=>resolve(true),500))])""")
                downloads = []
                page.on("download", lambda download: downloads.append(download))
                try:
                    await page.goto("http://fixture.test:18080/download")
                except Exception:
                    pass
                await asyncio.sleep(.2)
                assert downloads and await downloads[0].failure(), "Download was not cancelled"
                assert context.service_workers == []
            passed.append("javascript_subframes_images_websockets_workers_downloads")
            assert not fetcher._browser.contexts
            task = asyncio.create_task(fetcher.fetch("http://fixture.test:18080/slow"))
            await asyncio.sleep(.3)
            task.cancel()
            try:
                await task
                raise AssertionError("Cancellation lost")
            except asyncio.CancelledError:
                pass
            assert not fetcher._browser.contexts
            passed.append("cancellation_cleanup")
            with tempfile.TemporaryDirectory() as folder:
                shot = await fetcher.screenshot("http://fixture.test:18080/", folder + "/shot.png")
                assert shot and not shot.error, shot
                os.environ["CRAWLER_MAX_SCREENSHOT_BYTES"] = "1"
                shot = await fetcher.screenshot("http://fixture.test:18080/", folder + "/small.png")
                assert shot.error and not os.path.exists(folder + "/small.png"), shot
                os.environ.pop("CRAWLER_MAX_SCREENSHOT_BYTES")
                shot = await fetcher.screenshot("http://fixture.test:18080/", folder + "/wide.png", width=100000)
                assert shot.error, shot
            passed.append("screenshot_limits")
            try:
                result = await asyncio.wait_for(fetcher.fetch("http://fixture.test:18080/large"), 5)
                assert not result.success or result.partial, (result.success, result.error, result.final_url)
            except asyncio.TimeoutError:
                pass  # A bounded timeout is an incomplete result, never a publication.
            passed.append("oversized_response_not_complete")
            active = []
            async def hold():
                async with fetcher._guarded_page():
                    active.append(len(fetcher._browser.contexts))
                    await asyncio.sleep(.05)
            await asyncio.gather(hold(), hold(), hold())
            assert max(active) == 1 and not fetcher._browser.contexts, active
            passed.append("concurrent_context_bound")
        engine = PlaywrightCrawlerEngine()
        await engine.start()
        session = await engine._fetcher._browser.new_browser_cdp_session()
        try:
            await asyncio.wait_for(session.send("Browser.crash"), 3)
        except Exception:
            pass
        await asyncio.sleep(.3)
        result = await engine.execute(CrawlRequest("http://fixture.test:18080/"))
        assert result.success, result
        await engine.close()
        passed.append("browser_restart_after_disconnect")
        budget.remaining = 1
        async with PlaywrightFetcher() as limited:
            try:
                result = await asyncio.wait_for(limited.fetch("http://fixture.test:18080/"), 5)
                assert not result.success or result.partial
            except asyncio.TimeoutError:
                pass
        assert budget.exhausted
        passed.append("aggregate_transfer_budget")
        for host, port in (("93.184.216.34", 80), ("172.17.0.1", 5432)):
            with socket.socket() as connection:
                try:
                    connection.connect((host, port))
                    raise AssertionError("Direct network bypass")
                except OSError as exc:
                    assert exc.errno == 101, exc
        passed.append("direct_network_denial")
        print(json.dumps({"passed": passed}), flush=True)
    finally:
        bridge.close()
        await bridge.wait_closed()


asyncio.run(asyncio.wait_for(main(), 90))

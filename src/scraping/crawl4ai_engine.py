from __future__ import annotations

"""Optional real Crawl4AI strategy operating only on Lead-Brain-owned pages.

Pinned upstream compatibility bridge: no upstream browser launch or pooled context.
"""

import asyncio
from datetime import datetime, timezone
import importlib.metadata
import os
import tempfile
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

from src.net.url_guard import UnsafeUrlError, validate_public_http_url
from src.scraping.browser_fetch import _extract_visible_text
from src.scraping.browser_limits import BrowserResourceBudget
from src.scraping.engine_contract import CrawlRequest, CrawlResponse, EngineHealth, FailureKind

VERSION = "0.9.6"
ATTRIBUTION = ("This product includes software developed by UncleCode (https://x.com/unclecode) "
               "as part of the Crawl4AI project (https://github.com/unclecode/crawl4ai).")


class Crawl4AIEngine:
    name = "crawl4ai"
    capabilities = frozenset({"html", "browser", "javascript", "markdown", "redirect_validation"})

    def __init__(self, browser):
        self.browser = browser
        self.unavailable_reason = None

    def health(self):
        reason = self.unavailable_reason or self.browser.unavailable_reason
        if os.environ.get("CRAWLER_EGRESS_MODE") != "isolated":
            reason = "Crawl4AI requires the isolated crawler service"
        try:
            installed = importlib.metadata.version("crawl4ai")
            if installed != VERSION:
                reason = f"Expected crawl4ai=={VERSION}; rebuild the optional image"
        except importlib.metadata.PackageNotFoundError:
            reason = "Optional dependency missing; build deploy/Dockerfile.crawl4ai"
        return EngineHealth(self.name, reason is None, self.capabilities, reason)

    async def start(self):
        health = self.health()
        if not health.available:
            raise RuntimeError(health.reason)
        from crawl4ai import AsyncWebCrawler  # actual installed library, lazy in isolated image
        await self.browser.start()

    async def close(self):
        pass  # The registry owns the shared browser; each request owns its context.

    async def execute(self, request: CrawlRequest) -> CrawlResponse:
        started = time.monotonic()
        budget = BrowserResourceBudget(encoded=request.max_response_bytes, decoded=request.max_decompressed_bytes,
            navigation=int(os.environ.get("CRAWLER_MAX_NAVIGATION_BYTES", "16000000")))
        def failed(kind, message, *, final_url=None, http_status=None):
            return CrawlResponse(request.url, final_url, http_status, None, None, None, None, None,
                self.name, VERSION, budget.encoded or None, time.monotonic() - started,
                failure=kind, error=message, partial=kind in {FailureKind.LIMIT_EXCEEDED, FailureKind.TIMEOUT},
                downloaded_bytes=budget.encoded or None, decompressed_bytes=budget.decoded or None)
        if not self.health().available:
            return failed(FailureKind.UNAVAILABLE, self.health().reason)
        try:
            await asyncio.to_thread(validate_public_http_url, request.url)
            await self.start()
            from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
            from crawl4ai.async_crawler_strategy import AsyncPlaywrightCrawlerStrategy
            from crawl4ai.async_logger import AsyncLogger

            async with asyncio.timeout(request.timeout_s):
                async with self.browser._fetcher._guarded_page(max_redirects=request.max_redirects,
                        resource_budget=budget) as (context, page):
                    responses = []
                    def observed(response):
                        if response.request.is_navigation_request() and response.frame == page.main_frame:
                            responses.append(response)
                    page.on("response", observed)
                    config = BrowserConfig(headless=True, ignore_https_errors=False, accept_downloads=False,
                        use_managed_browser=False, use_persistent_context=False, enable_stealth=False)

                    class OwnedPageStrategy(AsyncPlaywrightCrawlerStrategy):
                        async def start(self):
                            return None
                        async def close(self):
                            return None

                    async def get_page(**kwargs):
                        return page, context
                    async def release_page(_page):
                        return None
                    strategy = OwnedPageStrategy(browser_config=config, logger=AsyncLogger(verbose=False))
                    strategy.browser_manager = SimpleNamespace(get_page=get_page, release_page_with_context=release_page)
                    async def bound_html(current_page, **kwargs):
                        if budget.reason:
                            raise RuntimeError("Browser resource limit")
                        size = await current_page.evaluate("document.documentElement ? document.documentElement.outerHTML.length : 0")
                        if size > request.max_html_chars:
                            budget.reason = "rendered_html_chars"
                            raise RuntimeError("Rendered HTML limit")
                        return current_page
                    strategy.set_hook("before_retrieve_html", bound_html)
                    # Fixed configuration only: no schema, customer JS, hooks, proxy, LLM, evasion or deep crawl.
                    run = CrawlerRunConfig(cache_mode=CacheMode.BYPASS, wait_until="networkidle",
                        page_timeout=int(request.timeout_s * 1000), delay_before_return_html=0,
                        check_robots_txt=False, fetch_ssl_certificate=False, process_iframes=False,
                        flatten_shadow_dom=False, remove_overlay_elements=False, simulate_user=False,
                        override_navigator=False, magic=False, capture_network_requests=False,
                        screenshot=False, pdf=False, verbose=False)
                    with tempfile.TemporaryDirectory(prefix="lead-crawl4ai-") as folder:
                        async with AsyncWebCrawler(crawler_strategy=strategy, config=config,
                                base_directory=folder, logger=AsyncLogger(verbose=False)) as crawler:
                            result = await crawler.arun(url=request.url, config=run)
                    if budget.reason:
                        return failed(FailureKind.LIMIT_EXCEEDED, "Browser resource limit: " + budget.reason)
                    final = result.redirected_url or page.url
                    if urlsplit(final).scheme not in {"http", "https"}:
                        return failed(FailureKind.POLICY_DENIED, "Browser navigation denied")
                    await asyncio.to_thread(validate_public_http_url, final)
                    status = responses[-1].status if responses else result.status_code
                    raw_headers = dict(result.response_headers or {})
                    if responses:
                        try:
                            raw_headers = {**raw_headers, **dict(responses[-1].headers)}
                        except Exception:
                            pass
                    egress_err = str(raw_headers.get("x-lead-egress-error") or "").strip().lower()
                    if egress_err == "policy_denied":
                        return failed(FailureKind.POLICY_DENIED, "Egress gateway denied destination", final_url=final, http_status=status)
                    if egress_err == "limit_exceeded":
                        return failed(FailureKind.LIMIT_EXCEEDED, "Egress resource limit exceeded", final_url=final, http_status=status)
                    if egress_err == "timeout":
                        return failed(FailureKind.TIMEOUT, "Egress gateway timeout", final_url=final, http_status=status)
                    if egress_err in {"connect_failed", "draining"}:
                        return failed(FailureKind.TRANSIENT, "Egress proxy transient error", final_url=final, http_status=status)
                    if egress_err == "malformed":
                        return failed(FailureKind.MALFORMED, "Malformed proxy request", final_url=final, http_status=status)
                    if status is not None and status >= 400:
                        if status in {502, 503, 504} and "Blocked by anti-bot protection" not in (result.error_message or ""):
                            return failed(FailureKind.TRANSIENT, f"Transient upstream HTTP {status}", final_url=final, http_status=status)
                        return failed(FailureKind.ACCESS_DENIED, "Website access denied", final_url=final, http_status=status)
                    if not result.success and "Blocked by anti-bot protection" in (result.error_message or ""):
                        return failed(FailureKind.ACCESS_DENIED, "Crawl4AI reported website access restriction", final_url=final, http_status=status)
                    if not result.success or not responses:
                        return failed(FailureKind.FETCH_FAILED, "Crawl4AI navigation or processing failed")
                    if await asyncio.wait_for(responses[-1].finished(), 5):
                        return failed(FailureKind.FETCH_FAILED, "Incomplete browser response")
                    html = result.html
                    if not html or not html.strip() or (len(html.strip()) < 500 and len(_extract_visible_text(html).strip()) < 50):
                        return failed(FailureKind.FETCH_FAILED, "Empty HTML")
                    if len(html) > request.max_html_chars or len(html.encode()) > request.max_response_bytes:
                        return failed(FailureKind.LIMIT_EXCEEDED, "HTML output limit")
                    markdown = str(result.markdown) if result.markdown is not None else None
                    if markdown is not None and len(markdown) > request.max_html_chars:
                        return failed(FailureKind.LIMIT_EXCEEDED, "Markdown output limit")
                    headers = dict(result.response_headers or {})
                    return CrawlResponse(request.url, final, status, html, _extract_visible_text(html),
                        tuple(response.url for response in responses[:-1]), headers.get("content-type"),
                        datetime.now(timezone.utc), self.name, VERSION, budget.encoded or None,
                        time.monotonic() - started, headers=headers, markdown=markdown,
                        downloaded_bytes=budget.encoded or None, decompressed_bytes=budget.decoded or None,
                        provenance={"transport": "lead_brain_guarded_chromium", "strategy": "AsyncPlaywrightCrawlerStrategy",
                                    "attribution": ATTRIBUTION, "cache": "bypassed"})
        except UnsafeUrlError:
            return failed(FailureKind.POLICY_DENIED, "Destination policy denied")
        except asyncio.TimeoutError:
            return failed(FailureKind.LIMIT_EXCEEDED if budget.reason else FailureKind.TIMEOUT,
                          "Browser resource limit" if budget.reason else "Crawl4AI deadline exceeded")
        except asyncio.CancelledError:
            raise
        except Exception:
            return failed(FailureKind.LIMIT_EXCEEDED if budget.reason else FailureKind.FETCH_FAILED,
                          "Browser resource limit" if budget.reason else "Crawl4AI execution failed")

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.scraping.browser_fetch import FetchResult, http_fast_fetch
from src.scraping.browser_fetch import PlaywrightFetcher
from src.scraping.engine_adapters import HttpCrawlerEngine, PlaywrightCrawlerEngine
from src.scraping.engine_contract import CrawlRequest, CrawlResponse, EngineHealth, FailureKind
from src.scraping.engine_router import CrawlerRegistry, CrawlerRouter, EngineUnavailableError, UniversalFetcher
from src.services.pipeline_service import _maybe_playwright_fetcher
from workers.pipeline import WorkerRuntime
from workers.pipeline import _process_one_seed
from workers.pipeline import _checked_fetcher
from workers.credits import TransientWorkerError
from src.url_loader import SeedRow


def _resolver(host: str) -> list[str]:
    return ["93.184.216.34"]


def _response(request: CrawlRequest, name: str, failure=None) -> CrawlResponse:
    return CrawlResponse(request.url, request.url, 200, "<html>ok</html>" if failure is None else None,
                         "ok" if failure is None else None, (), "text/html", None,
                         name, "test", 15, 0.001, failure=failure)


class _Engine:
    capabilities = frozenset({"html", "http"})

    def __init__(self, name: str, failure=None, *, delay=0.0):
        self.name = name
        self.failure = failure
        self.delay = delay
        self.calls = 0
        self.closed = False

    def health(self):
        return EngineHealth(self.name, True, self.capabilities)

    async def execute(self, request):
        self.calls += 1
        await asyncio.sleep(self.delay)
        return _response(request, self.name, self.failure)

    async def close(self):
        self.closed = True


class CrawlerRouterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.http = _Engine("http")
        self.browser = _Engine("browser")
        self.browser.capabilities = frozenset({"html", "browser", "screenshot"})
        self.registry = CrawlerRegistry()
        self.registry.register(self.http)
        self.registry.register(self.browser)
        self.router = CrawlerRouter(self.registry, resolver=_resolver)

    async def test_default_and_capability_selection(self):
        self.assertEqual((await self.router.execute(CrawlRequest("https://example.com"))).engine, "http")
        self.assertEqual((await self.router.execute(CrawlRequest("https://example.com", render_required=True))).engine, "browser")
        self.assertEqual((await self.router.execute(CrawlRequest("https://example.com", screenshot_required=True))).engine, "browser")
        self.assertEqual(self.http.calls, 1)
        self.assertEqual(self.browser.calls, 2)

    async def test_explicit_selection_and_disabled_engine(self):
        result = await self.router.execute(CrawlRequest("https://example.com", engine="browser"))
        self.assertEqual(result.engine, "browser")
        self.registry.disabled = frozenset({"browser"})
        result = await self.router.execute(CrawlRequest("https://example.com", engine="browser"))
        self.assertEqual(result.failure, FailureKind.UNAVAILABLE)
        self.assertIn("Disabled", self.registry.health()[1].reason)
        with self.assertRaisesRegex(EngineUnavailableError, "Unknown"):
            self.registry.get("missing")

    async def test_bounded_fallback_and_access_denial(self):
        self.http.failure = FailureKind.FETCH_FAILED
        result = await self.router.execute(CrawlRequest("https://example.com"), allow_fallback=True)
        self.assertEqual(result.engine, "browser")
        self.assertEqual((self.http.calls, self.browser.calls), (1, 1))
        self.http.failure = FailureKind.ACCESS_DENIED
        result = await self.router.execute(CrawlRequest("https://example.com"), allow_fallback=True)
        self.assertEqual(result.failure, FailureKind.ACCESS_DENIED)
        self.assertEqual(self.browser.calls, 1)

    async def test_policy_denial_prevents_any_transport(self):
        result = await self.router.execute(CrawlRequest("http://127.0.0.1/"), allow_fallback=True)
        self.assertEqual(result.failure, FailureKind.POLICY_DENIED)
        self.assertEqual((self.http.calls, self.browser.calls), (0, 0))
        result = await self.router.execute(CrawlRequest("https://example.com", proxy={"url": "http://proxy"}))
        self.assertEqual(result.failure, FailureKind.UNSUPPORTED)

    async def test_unsafe_final_url_fences_result(self):
        async def unsafe(request):
            result = _response(request, "http")
            return CrawlResponse(**{**result.__dict__, "final_url": "http://127.0.0.1/private"})

        self.http.execute = unsafe
        result = await self.router.execute(CrawlRequest("https://example.com"), allow_fallback=True)
        self.assertEqual(result.failure, FailureKind.POLICY_DENIED)
        self.assertEqual(self.browser.calls, 0)

    async def test_cancellation_and_deadline(self):
        event = asyncio.Event()
        event.set()
        result = await self.router.execute(CrawlRequest("https://example.com", cancellation=event))
        self.assertEqual(result.failure, FailureKind.CANCELLED)
        self.http.delay = 1.0
        result = await self.router.execute(CrawlRequest("https://example.com", timeout_s=0.01))
        self.assertEqual(result.failure, FailureKind.TIMEOUT)
        self.assertEqual(self.browser.calls, 0)

    async def test_resource_cleanup(self):
        await self.registry.close()
        self.assertTrue(self.http.closed)
        self.assertTrue(self.browser.closed)


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_http_denial_does_not_request_browser_fallback(self):
        from src.net.limited_http import LimitedResponse
        with patch("src.net.limited_http.bounded_get", return_value=LimitedResponse(
                403, {"content-type": "text/html"}, b"", 100, 0)), \
             patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=lambda url, **kwargs: url):
            result = await http_fast_fetch("https://example.com")
        self.assertIsNotNone(result)
        self.assertFalse(result.success)
        self.assertEqual(result.status, 403)

    async def test_http_adapter_normalizes_raw_html_and_metadata(self):
        fetch = FetchResult("https://example.com", "https://example.com/home", True, 200,
                            "<html><a href='mailto:a@example.com'>contact</a></html>", "contact",
                            None, headers={"content-type": "text/html"}, redirects=("https://example.com/home",))
        with patch("src.scraping.engine_adapters.http_fast_fetch", return_value=fetch), \
             patch("src.scraping.browser_fetch._CurlAsyncSession", object()):
            result = await HttpCrawlerEngine().execute(CrawlRequest("https://example.com"))
        self.assertTrue(result.success)
        self.assertIn("mailto", result.html)
        self.assertEqual(result.content_type, "text/html")
        self.assertEqual(result.redirects, ("https://example.com/home",))
        self.assertIsNotNone(result.fetched_at)

    async def test_http_adapter_uses_stdlib_without_optional_dependency(self):
        with patch("src.scraping.browser_fetch._CurlAsyncSession", None):
            self.assertTrue(HttpCrawlerEngine().health().available)

    async def test_browser_adapter_and_screenshot(self):
        class FakeFetcher:
            async def fetch(self, url):
                return FetchResult(url, url, True, 200, "<html>hello</html>", "hello", None)

            async def screenshot(self, url, path):
                return type("Shot", (), {"error": None})()

        engine = PlaywrightCrawlerEngine(fetcher=FakeFetcher())
        with tempfile.TemporaryDirectory() as temp:
            path = str(Path(temp) / "shot.png")
            result = await engine.execute(CrawlRequest("https://example.com", screenshot_required=True, screenshot_path=path))
            self.assertEqual(result.screenshot_refs, (path,))
            self.assertEqual(result.engine, "browser")
            self.assertTrue(result.success)
        await engine.close()

    async def test_http_only_does_not_start_browser(self):
        with patch("src.scraping.engine_adapters.PlaywrightFetcher", side_effect=AssertionError("browser started")), \
             patch("src.scraping.browser_fetch._CurlAsyncSession", object()):
            async with UniversalFetcher(engine="http", resolver=_resolver):
                pass

    async def test_oversize_response_rejected(self):
        fetch = FetchResult("https://example.com", "https://example.com", True, 200, "x" * 100, "", None)
        with patch("src.scraping.engine_adapters.http_fast_fetch", return_value=fetch), \
             patch("src.scraping.browser_fetch._CurlAsyncSession", object()):
            result = await HttpCrawlerEngine().execute(CrawlRequest("https://example.com", max_response_bytes=50))
        self.assertEqual(result.failure, FailureKind.LIMIT_EXCEEDED)
        self.assertIsNone(result.html)

    async def test_access_denial_never_becomes_successful_html(self):
        fetch = FetchResult("https://example.com", "https://example.com", True, 403,
                            "<html>Forbidden</html>", "Forbidden", None)
        with patch("src.scraping.engine_adapters.http_fast_fetch", return_value=fetch), \
             patch("src.scraping.browser_fetch._CurlAsyncSession", object()):
            result = await HttpCrawlerEngine().execute(CrawlRequest("https://example.com"))
        self.assertEqual(result.failure, FailureKind.ACCESS_DENIED)
        self.assertFalse(result.success)

    async def test_crashed_browser_is_restarted_before_next_fetch(self):
        class FakeBrowser:
            def is_connected(self):
                return False

        class FakeFetcher:
            _browser = FakeBrowser()
            closed = False
            opened = False

            async def __aenter__(self):
                self.opened = True
                return self

            async def __aexit__(self, *args):
                self.closed = True

        old = FakeFetcher()
        replacement = FakeFetcher()
        engine = PlaywrightCrawlerEngine()
        engine._fetcher = old
        engine._started = True
        with patch("src.scraping.engine_adapters.PlaywrightFetcher", return_value=replacement):
            await engine.start()
        self.assertTrue(old.closed)
        self.assertTrue(replacement.opened)

    async def test_browser_route_blocks_redirect_budget_and_websocket(self):
        class FakeContext:
            route_handler = None
            ws_handler = None

            async def route(self, pattern, handler):
                self.route_handler = handler

            async def route_web_socket(self, pattern, handler):
                self.ws_handler = handler

        class FakeRoute:
            aborted = False

            def __init__(self):
                first = SimpleNamespace(redirected_from=None)
                self.request = SimpleNamespace(redirected_from=first, url="https://example.com")

            async def abort(self):
                self.aborted = True

        class FakeWs:
            closed = False

            async def close(self):
                self.closed = True

        context = FakeContext()
        await PlaywrightFetcher()._install_route_guard(context, max_redirects=0)
        route = FakeRoute()
        await context.route_handler(route)
        self.assertTrue(route.aborted)
        ws = FakeWs()
        await context.ws_handler(ws)
        self.assertTrue(ws.closed)


class IntegrationWiringTests(unittest.TestCase):
    def test_local_http_mode(self):
        with patch.dict("os.environ", {"CRAWLER_ENGINE": "http"}):
            self.assertIsInstance(_maybe_playwright_fetcher(), UniversalFetcher)

    def test_worker_default_fetcher_uses_router(self):
        from unittest.mock import Mock
        runtime = Mock(spec=WorkerRuntime)
        runtime.fetcher_factory = None
        runtime.browser_semaphore = asyncio.Semaphore(2)
        runtime.url_resolver = _resolver
        self.assertIsInstance(WorkerRuntime.make_fetcher(runtime), UniversalFetcher)


class DurablePublicationCompletenessTests(unittest.IsolatedAsyncioTestCase):
    async def _process(self, fetch: FetchResult, audits=None):
        async def fetch_fast(url):
            return fetch

        seed = SeedRow("Acme", "plumber", "https://example.com", "Austin", "TX")
        runtime = SimpleNamespace(url_resolver=_resolver)
        mock_audits = patch("workers.pipeline.run_audits_for_seed", return_value=audits)
        with patch("workers.pipeline.validate_worker_url", return_value=(True, None)), mock_audits:
            return await _process_one_seed(
                runtime, workspace_id="tenant", run_id=1, seed=seed,
                fetcher=SimpleNamespace(fetch_fast=fetch_fast), crawler=object(),
                db_lock=asyncio.Lock(), publish=lambda **kwargs: self.fail("partial result published"),
            )

    async def test_salvaged_homepage_cannot_replace_publication(self):
        fetch = FetchResult("https://example.com", "https://example.com", True, None,
                            "<html>partial</html>", "partial", None, partial=True)
        with self.assertRaisesRegex(TransientWorkerError, "Homepage fetch incomplete"):
            await self._process(fetch)

    async def test_resource_limit_never_reaches_publication(self):
        fetch = FetchResult("https://example.com", None, False, None, None, None,
                            "Browser resource limit", partial=True, failure_kind=FailureKind.LIMIT_EXCEEDED)
        result = await self._process(fetch)
        self.assertEqual(result[:2], (False, False))
        self.assertEqual(result[2:5], (0.0, 0, 0))

    async def test_isolated_transport_outage_keeps_seed_retryable(self):
        fetch = FetchResult("https://example.com", None, False, None, None, None,
                            "Isolated crawler unavailable", failure_kind=FailureKind.UNAVAILABLE)
        with self.assertRaisesRegex(TransientWorkerError, "seed remains retryable"):
            await self._process(fetch)

    async def test_isolated_crawler_startup_outage_keeps_job_retryable(self):
        class OfflineFetcher:
            async def __aenter__(self):
                raise RuntimeError("socket missing")

        runtime = SimpleNamespace(make_fetcher=lambda: OfflineFetcher())
        with self.assertRaisesRegex(TransientWorkerError, "service unavailable"):
            async with _checked_fetcher(runtime):
                self.fail("unavailable crawler entered")

    async def test_failed_selected_page_cannot_replace_publication(self):
        fetch = FetchResult("https://example.com", "https://example.com", True, 200,
                            "<html>ok</html>", "ok", None)
        crawl = SimpleNamespace(ok=True, metadata=SimpleNamespace(failed_pages=1))
        audits = (object(), None, crawl, object(), None, None, None)
        with self.assertRaisesRegex(TransientWorkerError, "Selected crawl pages failed"):
            await self._process(fetch, audits)


if __name__ == "__main__":
    unittest.main()

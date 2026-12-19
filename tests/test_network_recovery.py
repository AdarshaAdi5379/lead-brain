from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import unittest
from unittest.mock import AsyncMock, patch

from src.net.limited_http import LimitedResponse
from src.net.recovery import (
    HostCircuitBreaker,
    HostThrottle,
    NetworkRecoveryConfig,
    compute_backoff_delay,
    parse_retry_after,
)
from src.scraping.browser_fetch import FetchResult, PlaywrightFetcher, http_fast_fetch
from src.scraping.crawl4ai_engine import Crawl4AIEngine
from src.scraping.engine_contract import CrawlRequest, CrawlResponse, EngineHealth, FailureKind
from src.scraping.engine_router import CrawlerRegistry, CrawlerRouter


def _resolver(host: str) -> list[str]:
    return ["93.184.216.34"]


class _ScriptedEngine:
    capabilities = frozenset({"html", "http"})

    def __init__(self, name: str, responses: list[CrawlResponse]) -> None:
        self.name = name
        self._responses = list(responses)
        self.calls = 0

    def health(self) -> EngineHealth:
        return EngineHealth(self.name, True, self.capabilities)

    async def execute(self, request: CrawlRequest) -> CrawlResponse:
        self.calls += 1
        idx = min(self.calls - 1, len(self._responses) - 1)
        return self._responses[idx]

    async def close(self) -> None:
        return None


def _resp(
    url: str,
    *,
    engine: str = "http",
    status: int | None = 200,
    failure: FailureKind | None = None,
    headers: dict[str, str] | None = None,
) -> CrawlResponse:
    return CrawlResponse(
        requested_url=url,
        final_url=url if failure is None else None,
        http_status=status,
        html="<html><body>ok</body></html>" if failure is None else None,
        content="ok" if failure is None else None,
        redirects=(),
        content_type="text/html",
        fetched_at=None,
        engine=engine,
        engine_version="test",
        response_bytes=32 if failure is None else None,
        duration_s=0.001,
        failure=failure,
        headers=headers,
    )


class NetworkRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_retry_after_delta_and_http_date(self):
        self.assertEqual(parse_retry_after("3", max_seconds=10.0), 3.0)
        self.assertEqual(parse_retry_after("999", max_seconds=10.0), 10.0)
        self.assertIsNone(parse_retry_after("nonsense"))
        now = 1_700_000_000.0
        dt = datetime.fromtimestamp(now + 4.0, tz=timezone.utc)
        parsed = parse_retry_after(format_datetime(dt), now=now, max_seconds=10.0)
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed, 4.0, delta=0.5)

    def test_compute_backoff_honors_retry_after_floor(self):
        cfg = NetworkRecoveryConfig(backoff_base_s=0.1, backoff_max_s=2.0, max_retry_after_s=5.0)
        self.assertAlmostEqual(compute_backoff_delay(0, config=cfg), 0.1)
        self.assertAlmostEqual(compute_backoff_delay(1, config=cfg), 0.2)
        self.assertAlmostEqual(compute_backoff_delay(0, config=cfg, retry_after_header="1"), 1.0)

    async def test_transient_failures_retry_with_retry_after_and_succeed(self):
        url = "https://example.com/page"
        engine = _ScriptedEngine(
            "http",
            [
                _resp(url, status=503, failure=FailureKind.TRANSIENT, headers={"Retry-After": "0"}),
                _resp(url, status=200, failure=None),
            ],
        )
        registry = CrawlerRegistry()
        registry.register(engine)
        cfg = NetworkRecoveryConfig(max_retries=2, backoff_base_s=0.01, backoff_max_s=0.05)
        router = CrawlerRouter(registry, resolver=_resolver, recovery_config=cfg)
        result = await router.execute(CrawlRequest(url, timeout_s=2.0))
        self.assertTrue(result.success)
        self.assertEqual(engine.calls, 2)

    async def test_access_denied_and_policy_denied_never_retry_or_fallback(self):
        for status, kind in ((403, FailureKind.ACCESS_DENIED), (429, FailureKind.ACCESS_DENIED), (403, FailureKind.POLICY_DENIED)):
            with self.subTest(status=status, kind=kind):
                url = "https://example.com/blocked"
                http_engine = _ScriptedEngine(
                    "http",
                    [_resp(url, status=status, failure=kind, headers={"Retry-After": "1"})],
                )
                browser_engine = _ScriptedEngine("browser", [_resp(url, engine="browser")])
                browser_engine.capabilities = frozenset({"html", "browser", "screenshot"})
                registry = CrawlerRegistry()
                registry.register(http_engine)
                registry.register(browser_engine)
                cfg = NetworkRecoveryConfig(max_retries=2, backoff_base_s=0.01)
                router = CrawlerRouter(registry, resolver=_resolver, recovery_config=cfg)
                result = await router.execute(CrawlRequest(url, timeout_s=2.0), allow_fallback=True)
                self.assertEqual(result.failure, kind)
                self.assertEqual(http_engine.calls, 1)
                self.assertEqual(browser_engine.calls, 0)

    async def test_circuit_breaker_opens_after_repeated_transient_failures_not_403(self):
        url = "https://flaky.example/page"
        engine = _ScriptedEngine("http", [_resp(url, status=503, failure=FailureKind.TRANSIENT)])
        registry = CrawlerRegistry()
        registry.register(engine)
        cfg = NetworkRecoveryConfig(max_retries=0, circuit_breaker_threshold=2, circuit_breaker_reset_s=30.0)
        router = CrawlerRouter(registry, resolver=_resolver, recovery_config=cfg)
        r1 = await router.execute(CrawlRequest(url))
        r2 = await router.execute(CrawlRequest(url))
        r3 = await router.execute(CrawlRequest(url))
        self.assertEqual((r1.failure, r2.failure, r3.failure), (FailureKind.TRANSIENT, FailureKind.TRANSIENT, FailureKind.UNAVAILABLE))
        self.assertEqual(engine.calls, 2)

        # 403 ACCESS_DENIED must never trip transient circuit breaker
        auth_url = "https://denied.example/page"
        denied_engine = _ScriptedEngine("http", [_resp(auth_url, status=403, failure=FailureKind.ACCESS_DENIED)])
        reg2 = CrawlerRegistry()
        reg2.register(denied_engine)
        router2 = CrawlerRouter(reg2, resolver=_resolver, recovery_config=cfg)
        for _ in range(3):
            res = await router2.execute(CrawlRequest(auth_url))
            self.assertEqual(res.failure, FailureKind.ACCESS_DENIED)
        self.assertEqual(denied_engine.calls, 3)

    async def test_cancellation_during_retry_backoff_or_throttle(self):
        url = "https://slow-retry.example/"
        engine = _ScriptedEngine("http", [_resp(url, status=503, failure=FailureKind.TRANSIENT)])
        registry = CrawlerRegistry()
        registry.register(engine)
        cfg = NetworkRecoveryConfig(max_retries=2, backoff_base_s=5.0, backoff_max_s=5.0)
        router = CrawlerRouter(registry, resolver=_resolver, recovery_config=cfg)
        cancel = asyncio.Event()
        task = asyncio.create_task(router.execute(CrawlRequest(url, timeout_s=10.0, cancellation=cancel)))
        await asyncio.sleep(0.05)
        cancel.set()
        result = await task
        self.assertEqual(result.failure, FailureKind.CANCELLED)
        self.assertEqual(engine.calls, 1)

    async def test_http_fast_fetch_classifies_challenge_503_as_access_denied_and_plain_503_as_transient(self):
        challenge_body = b"<html><body>Just a moment... cf-browser-verification</body></html>"
        with patch("src.net.limited_http.bounded_get", return_value=LimitedResponse(
                503, {"content-type": "text/html"}, challenge_body, 100, len(challenge_body))), \
             patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=lambda u, **kw: u):
            res_challenge = await http_fast_fetch("https://example.com")
        self.assertEqual(res_challenge.failure_kind, FailureKind.ACCESS_DENIED)

        plain_body = b"<html><body>Temporary overload</body></html>"
        with patch("src.net.limited_http.bounded_get", return_value=LimitedResponse(
                503, {"content-type": "text/html", "retry-after": "2"}, plain_body, 100, len(plain_body))), \
             patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=lambda u, **kw: u):
            res_transient = await http_fast_fetch("https://example.com")
        self.assertEqual(res_transient.failure_kind, FailureKind.TRANSIENT)
        self.assertEqual(res_transient.headers.get("retry-after"), "2")

    async def test_host_throttle_spacing_and_deadline_guard(self):
        throttle = HostThrottle(min_interval_s=0.08, max_retry_after_s=5.0)
        self.assertTrue(await throttle.acquire("https://host.example/1", deadline_s=1.0))
        throttle.record_retry_after("https://host.example/1", 2.0)
        # Cooldown of ~2s exceeds a 0.2s deadline -> fails immediately without stalling
        self.assertFalse(await throttle.acquire("https://host.example/2", deadline_s=0.2))

    async def test_playwright_fetcher_maps_egress_error_headers(self):
        from contextlib import asynccontextmanager
        from unittest.mock import MagicMock

        for err_code, expected_kind in (
            ("policy_denied", FailureKind.POLICY_DENIED),
            ("limit_exceeded", FailureKind.LIMIT_EXCEEDED),
            ("timeout", FailureKind.TIMEOUT),
            ("connect_failed", FailureKind.TRANSIENT),
        ):
            with self.subTest(err_code=err_code):
                fetcher = PlaywrightFetcher()
                fetcher._browser = object()
                page = MagicMock()
                page.url = "https://example.com/"
                resp = MagicMock()
                resp.status = 403 if err_code == "policy_denied" else 503
                resp.headers = {"x-lead-egress-error": err_code}
                page.goto = AsyncMock(return_value=resp)

                @asynccontextmanager
                async def guarded(**kwargs):
                    yield MagicMock(), page

                with patch.object(fetcher, "_guarded_page", guarded), \
                     patch("src.scraping.browser_fetch.validate_public_http_url", return_value="https://example.com/"):
                    result = await fetcher.fetch("https://example.com/")
                self.assertFalse(result.success)
                self.assertEqual(result.failure_kind, expected_kind)


if __name__ == "__main__":
    unittest.main()

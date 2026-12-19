from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Callable, Optional

from src.net.recovery import (
    HostCircuitBreaker,
    HostThrottle,
    NetworkRecoveryConfig,
    compute_backoff_delay,
    is_retryable_failure,
    parse_retry_after,
    wait_with_cancellation,
)
from src.net.url_guard import Resolver, UnsafeUrlError, validate_public_http_url
from src.scraping.browser_fetch import FetchResult
from src.scraping.crawl_profile import AdaptiveSettings, CrawlProfile, CrawlProfileName, resolve_crawl_profile
from src.scraping.engine_adapters import HttpCrawlerEngine, PlaywrightCrawlerEngine
from src.scraping.remote_engine import IsolatedCrawlerEngine, RemoteCrawl4AIEngine
from src.scraping.engine_contract import CrawlRequest, CrawlResponse, CrawlerEngine, EngineHealth, FailureKind
from src.scraping.page_cache import PageCache
from src.settings import HTTP_FAST_PATH_ENABLED
from src import settings as crawler_settings

if TYPE_CHECKING:
    from src.scraping.adaptive_telemetry import AdaptiveExecutionResult, AdaptiveExecutionTrace
    from src.scraping.focused_crawler import FocusedCrawler

LOG = logging.getLogger("lead.crawler_router")


class EngineUnavailableError(ValueError):
    pass


class CrawlerRegistry:
    def __init__(self, *, disabled: frozenset[str] = frozenset()) -> None:
        self._engines: dict[str, CrawlerEngine] = {}
        self.disabled = disabled

    def register(self, engine: CrawlerEngine) -> None:
        if engine.name in self._engines:
            raise ValueError(f"Crawler engine already registered: {engine.name}")
        self._engines[engine.name] = engine

    def health(self) -> tuple[EngineHealth, ...]:
        return tuple(
            replace(engine.health(), available=False, reason="Disabled by configuration")
            if name in self.disabled else engine.health()
            for name, engine in self._engines.items()
        )

    def get(self, name: str) -> CrawlerEngine:
        engine = self._engines.get(name)
        if engine is None:
            raise EngineUnavailableError(f"Unknown crawler engine: {name}")
        if name in self.disabled:
            raise EngineUnavailableError(f"Crawler engine disabled: {name}")
        health = engine.health()
        if not health.available:
            raise EngineUnavailableError(f"Crawler engine unavailable: {name}: {health.reason}")
        return engine

    async def close(self) -> None:
        for engine in self._engines.values():
            await engine.close()


def default_registry(*, browser: Optional[PlaywrightCrawlerEngine] = None,
                     disabled: Optional[frozenset[str]] = None) -> CrawlerRegistry:
    if disabled is None:
        disabled = frozenset(s.strip() for s in os.environ.get("CRAWLER_DISABLED_ENGINES", "").split(",") if s.strip())
    registry = CrawlerRegistry(disabled=disabled)
    registry.register(HttpCrawlerEngine())
    selected_browser = browser or PlaywrightCrawlerEngine()
    registry.register(selected_browser)
    registry.register(IsolatedCrawlerEngine())
    from src.scraping.agent_browser import AgentBrowserCapability
    registry.register(AgentBrowserCapability())
    if os.environ.get("CRAWLER_EGRESS_MODE") == "isolated":
        from src.scraping.crawl4ai_engine import Crawl4AIEngine
        registry.register(Crawl4AIEngine(selected_browser))
    else:
        registry.register(RemoteCrawl4AIEngine())
    return registry


def _failure(request: CrawlRequest, kind: FailureKind, error: str, *, engine: str = "router", duration: float = 0.0) -> CrawlResponse:
    return CrawlResponse(request.url, None, None, None, None, None, None, None,
                         engine, None, None, duration, failure=kind, error=error)


class CrawlerRouter:
    def __init__(self, registry: CrawlerRegistry, *, resolver: Optional[Resolver] = None,
                 telemetry: Optional[Callable[[CrawlResponse], None]] = None,
                 recovery_config: Optional[NetworkRecoveryConfig] = None,
                 throttle: Optional[HostThrottle] = None,
                 circuit_breaker: Optional[HostCircuitBreaker] = None) -> None:
        self.registry = registry
        self.resolver = resolver
        self.telemetry = telemetry
        self.recovery_config = recovery_config or NetworkRecoveryConfig.from_env()
        self.throttle = throttle or HostThrottle(
            min_interval_s=self.recovery_config.host_min_interval_s,
            max_retry_after_s=self.recovery_config.max_retry_after_s,
        )
        self.circuit_breaker = circuit_breaker or HostCircuitBreaker(
            threshold=self.recovery_config.circuit_breaker_threshold,
            reset_s=self.recovery_config.circuit_breaker_reset_s,
        )

    async def execute(self, request: CrawlRequest, *, allow_fallback: bool = False) -> CrawlResponse:
        started = time.monotonic()
        if request.cancellation is not None and request.cancellation.is_set():
            return _failure(request, FailureKind.CANCELLED, "Crawl cancelled")
        if (request.timeout_s <= 0 or request.max_response_bytes <= 0 or request.max_decompressed_bytes <= 0
                or request.connect_timeout_s <= 0 or request.read_timeout_s <= 0
                or request.max_html_chars <= 0 or request.max_redirects < 0):
            return _failure(request, FailureKind.UNSUPPORTED, "Invalid crawl budget")
        if request.network_policy not in {"public_http", "isolated"} or request.proxy is not None:
            return _failure(request, FailureKind.UNSUPPORTED, "Network policy or proxy is not configured")
        if request.network_policy == "isolated" and request.engine not in {"isolated", "crawl4ai"}:
            return _failure(request, FailureKind.POLICY_DENIED, "Isolated policy requires isolated engine")
        try:
            await asyncio.to_thread(validate_public_http_url, request.url, resolver=self.resolver)
        except UnsafeUrlError as exc:
            return _failure(request, FailureKind.POLICY_DENIED, str(exc))

        required = set(request.required_capabilities) | {"html"}
        if request.render_required:
            required.add("browser")
        if request.screenshot_required:
            required.add("screenshot")
        primary = request.engine or ("browser" if request.render_required or request.screenshot_required else "http")
        if not self.circuit_breaker.allow(request.url):
            return _failure(
                request,
                FailureKind.UNAVAILABLE,
                "Host circuit open due to repeated transient failures",
                engine=primary,
                duration=time.monotonic() - started,
            )
        names = [primary]
        if allow_fallback and request.engine is None and primary == "http":
            names.append("browser")
        last: Optional[CrawlResponse] = None
        for name in names[:2]:
            if request.cancellation is not None and request.cancellation.is_set():
                return _failure(request, FailureKind.CANCELLED, "Crawl cancelled", duration=time.monotonic() - started)
            try:
                engine = self.registry.get(name)
            except EngineUnavailableError as exc:
                last = _failure(request, FailureKind.UNAVAILABLE, str(exc), engine=name)
                continue
            if not required.issubset(engine.capabilities):
                last = _failure(request, FailureKind.UNSUPPORTED,
                                f"Engine {name} lacks capabilities: {sorted(required - engine.capabilities)}", engine=name)
                continue

            max_attempts = 1 + max(0, int(self.recovery_config.max_retries))
            result: Optional[CrawlResponse] = None
            for attempt in range(max_attempts):
                remaining = request.timeout_s - (time.monotonic() - started)
                if remaining <= 0:
                    return _failure(request, FailureKind.TIMEOUT, "Crawl deadline exceeded", engine=name)
                try:
                    acquired = await self.throttle.acquire(
                        request.url,
                        deadline_s=remaining,
                        cancellation=request.cancellation,
                    )
                except asyncio.CancelledError:
                    if request.cancellation is not None and request.cancellation.is_set():
                        return _failure(request, FailureKind.CANCELLED, "Crawl cancelled", engine=name)
                    raise
                if not acquired:
                    return _failure(request, FailureKind.TIMEOUT, "Host throttle cooldown exceeds deadline", engine=name)

                remaining = request.timeout_s - (time.monotonic() - started)
                if remaining <= 0:
                    return _failure(request, FailureKind.TIMEOUT, "Crawl deadline exceeded", engine=name)
                task = asyncio.create_task(engine.execute(replace(request, timeout_s=remaining)))
                cancel_task = asyncio.create_task(request.cancellation.wait()) if request.cancellation is not None else None
                try:
                    if cancel_task is None:
                        result = await asyncio.wait_for(task, remaining)
                    else:
                        done, _ = await asyncio.wait({task, cancel_task}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
                        if cancel_task in done:
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                            return _failure(request, FailureKind.CANCELLED, "Crawl cancelled", engine=name)
                        if task not in done:
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                            return _failure(request, FailureKind.TIMEOUT, "Crawl deadline exceeded", engine=name)
                        result = task.result()
                except asyncio.TimeoutError:
                    result = _failure(request, FailureKind.TIMEOUT, "Crawl deadline exceeded", engine=name)
                except asyncio.CancelledError:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    raise
                except Exception as exc:
                    result = _failure(request, FailureKind.TRANSIENT, str(exc), engine=name)
                finally:
                    if cancel_task is not None:
                        cancel_task.cancel()
                        await asyncio.gather(cancel_task, return_exceptions=True)

                if result.final_url:
                    try:
                        await asyncio.to_thread(validate_public_http_url, result.final_url, resolver=self.resolver)
                    except UnsafeUrlError as exc:
                        result = _failure(request, FailureKind.POLICY_DENIED, f"Unsafe redirect target: {exc}", engine=name)

                resp_headers = {str(k).lower(): str(v) for k, v in (result.headers or {}).items()}
                retry_after_header = resp_headers.get("retry-after")
                if result.http_status in {429, 503} and retry_after_header:
                    ra = parse_retry_after(retry_after_header, max_seconds=self.recovery_config.max_retry_after_s)
                    if ra is not None:
                        self.throttle.record_retry_after(request.url, ra)

                if self.telemetry is not None:
                    self.telemetry(result)
                LOG.info("crawl engine=%s attempt=%d failure=%s downloaded_bytes=%s decoded_bytes=%s duration_ms=%d redirects=%s",
                         result.engine, attempt + 1, result.failure.value if result.failure else "none",
                         result.downloaded_bytes, result.decompressed_bytes,
                         round(result.duration_s * 1000),
                         len(result.redirects) if result.redirects is not None else "unknown")

                if result.success or (result.http_status == 304 and result.failure is None):
                    self.circuit_breaker.record_success(request.url)
                    if attempt > 0:
                        result = replace(result, provenance={**(result.provenance or {}), "attempts": str(attempt + 1)})
                    break
                if result.failure in {FailureKind.POLICY_DENIED, FailureKind.ACCESS_DENIED, FailureKind.CANCELLED, FailureKind.LIMIT_EXCEEDED, FailureKind.MALFORMED}:
                    break
                if is_retryable_failure(result.failure):
                    self.circuit_breaker.record_transient_failure(request.url)
                    if attempt + 1 < max_attempts:
                        delay = compute_backoff_delay(
                            attempt,
                            config=self.recovery_config,
                            retry_after_header=retry_after_header,
                        )
                        remaining_after = request.timeout_s - (time.monotonic() - started)
                        if delay < remaining_after:
                            try:
                                await wait_with_cancellation(delay, request.cancellation)
                            except asyncio.CancelledError:
                                if request.cancellation is not None and request.cancellation.is_set():
                                    return _failure(request, FailureKind.CANCELLED, "Crawl cancelled", engine=name)
                                raise
                            continue
                elif result.failure in {FailureKind.UNAVAILABLE, FailureKind.TIMEOUT}:
                    self.circuit_breaker.record_transient_failure(request.url)
                break

            assert result is not None
            if attempt > 0 and "attempts" not in (result.provenance or {}):
                result = replace(result, provenance={**(result.provenance or {}), "attempts": str(attempt + 1)})
            last = result
            if result.success or result.failure not in {FailureKind.UNAVAILABLE, FailureKind.FETCH_FAILED}:
                break
        return last or _failure(request, FailureKind.UNAVAILABLE, "No crawler engine available")

    async def execute_adaptive(
        self,
        url: str,
        *,
        profile: Optional[str | CrawlProfileName | CrawlProfile] = None,
        business_name: Optional[str] = None,
        required_capabilities: frozenset[str] = frozenset(),
        render_required: bool = False,
        screenshot_required: bool = False,
        screenshot_path: Optional[str] = None,
        no_crawl: bool = False,
        workspace_id: Optional[str] = None,
        cache: Optional[PageCache] = None,
        crawler: Optional[FocusedCrawler] = None,
        cancellation: Optional[asyncio.Event] = None,
        use_isolated_rpc: bool = False,
        isolated_engines: Optional[dict[str, frozenset[str]]] = None,
        agent_runner=None,
        business_checker=None,
    ) -> AdaptiveExecutionResult:
        """Execute one seed through the adaptive multi-engine selection policy."""
        from src.scraping.adaptive_crawler import run_adaptive_crawl

        return await run_adaptive_crawl(
            self,
            url=url,
            profile=profile,
            business_name=business_name,
            required_capabilities=required_capabilities,
            render_required=render_required,
            screenshot_required=screenshot_required,
            screenshot_path=screenshot_path,
            no_crawl=no_crawl,
            workspace_id=workspace_id,
            cache=cache,
            crawler=crawler,
            cancellation=cancellation,
            use_isolated_rpc=use_isolated_rpc,
            isolated_engines=isolated_engines,
            agent_runner=agent_runner,
            business_checker=business_checker,
        )


class UniversalFetcher:
    """Existing FetchResult interface backed by the shared crawler router."""

    def __init__(self, *, engine: Optional[str] = None,
                 context_semaphore: Optional[asyncio.Semaphore] = None,
                 resolver: Optional[Resolver] = None,
                 proxy_url: Optional[str] = None,
                 adaptive: Optional[bool] = None,
                 crawl_profile: Optional[str | CrawlProfileName | CrawlProfile] = None) -> None:
        configured = (engine or os.environ.get("CRAWLER_ENGINE", "legacy")).strip().lower()
        if configured not in {"legacy", "http", "browser", "isolated", "crawl4ai", "adaptive"}:
            raise EngineUnavailableError(f"Unknown crawler engine: {configured}")
        settings_adaptive = AdaptiveSettings.from_env(profile=crawl_profile)
        self.mode = configured
        self.adaptive = bool(adaptive) if adaptive is not None else (configured == "adaptive" or settings_adaptive.enabled)
        self.crawl_profile = resolve_crawl_profile(crawl_profile) if crawl_profile is not None else settings_adaptive.profile
        self.last_adaptive_trace: Optional[AdaptiveExecutionTrace] = None
        self.browser = PlaywrightCrawlerEngine(context_semaphore=context_semaphore, proxy_url=proxy_url)
        self.registry = default_registry(browser=self.browser)
        self.router = CrawlerRouter(self.registry, resolver=resolver)

    def last_adaptive_summary(self) -> Optional[dict[str, object]]:
        if self.last_adaptive_trace is None:
            return None
        return self.last_adaptive_trace.compact_summary()

    def network_health(self) -> dict[str, object]:
        engine_items = [
            {"engine": h.engine, "available": h.available, "reason": h.reason}
            for h in self.registry.health()
        ]
        isolated_health = getattr(self.registry._engines.get("isolated"), "last_health", None)
        egress = isolated_health.get("egress") if isinstance(isolated_health, dict) else None
        return {
            "crawler_engine": self.mode,
            "network_mode": (egress or {}).get("network_mode") or os.environ.get("CRAWLER_NETWORK_MODE", "built_in_egress"),
            "egress": egress,
            "engines": engine_items,
            "adaptive": {
                "enabled": self.adaptive,
                "profile": self.crawl_profile.name.value,
                "last_trace": self.last_adaptive_summary(),
            },
        }

    async def __aenter__(self) -> "UniversalFetcher":
        if self.mode == "isolated" or (self.mode == "crawl4ai" and os.environ.get("CRAWLER_EGRESS_MODE") != "isolated"):
            engine = self.registry.get(self.mode)
            await engine.check_health()
        elif self.mode == "adaptive":
            # Adaptive mode launches Playwright lazily only when promoted by classification.
            self.registry.get("http")
        elif self.mode != "http":
            self.registry.get("browser")
            if not self.adaptive:
                await self.browser.start()
            if self.mode == "crawl4ai":
                await self.registry.get("crawl4ai").start()
        else:
            self.registry.get("http")
        return self

    async def crawl_adaptive(
        self,
        url: str,
        *,
        profile: Optional[str | CrawlProfileName | CrawlProfile] = None,
        business_name: Optional[str] = None,
        required_capabilities: frozenset[str] = frozenset(),
        render_required: bool = False,
        screenshot_required: bool = False,
        screenshot_path: Optional[str] = None,
        no_crawl: bool = False,
        workspace_id: Optional[str] = None,
        cache: Optional[PageCache] = None,
        crawler: Optional[FocusedCrawler] = None,
        cancellation: Optional[asyncio.Event] = None,
        agent_runner=None,
        business_checker=None,
    ) -> AdaptiveExecutionResult:
        resolved = resolve_crawl_profile(profile) if profile is not None else self.crawl_profile
        use_iso = self.mode == "isolated"
        res = await self.router.execute_adaptive(
            url,
            profile=resolved,
            business_name=business_name,
            required_capabilities=required_capabilities,
            render_required=render_required,
            screenshot_required=screenshot_required,
            screenshot_path=screenshot_path,
            no_crawl=no_crawl,
            workspace_id=workspace_id,
            cache=cache,
            crawler=crawler,
            cancellation=cancellation,
            use_isolated_rpc=use_iso,
            agent_runner=agent_runner,
            business_checker=business_checker,
        )
        self.last_adaptive_trace = res.trace
        return res

    async def fetch_conditional(
        self,
        url: str,
        *,
        if_none_match: Optional[str] = None,
        if_modified_since: Optional[str] = None,
    ) -> FetchResult:
        selected = "isolated" if self.mode == "isolated" else "http"
        return self._legacy(
            await self.request(
                self._request(
                    url,
                    purpose="internal_page",
                    engine=selected,
                    render_required=False,
                    network_policy="isolated" if selected == "isolated" else "public_http",
                    if_none_match=if_none_match,
                    if_modified_since=if_modified_since,
                )
            )
        )

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.registry.close()

    async def request(self, request: CrawlRequest, *, allow_fallback: bool = False) -> CrawlResponse:
        return await self.router.execute(request, allow_fallback=allow_fallback)

    @staticmethod
    def _request(url: str, **kwargs) -> CrawlRequest:
        return CrawlRequest(
            url=url,
            timeout_s=crawler_settings.CRAWLER_REQUEST_TIMEOUT_S,
            connect_timeout_s=crawler_settings.CRAWLER_CONNECT_TIMEOUT_S,
            read_timeout_s=crawler_settings.CRAWLER_READ_TIMEOUT_S,
            max_response_bytes=crawler_settings.CRAWLER_MAX_RESPONSE_BYTES,
            max_decompressed_bytes=crawler_settings.CRAWLER_MAX_DECOMPRESSED_BYTES,
            max_html_chars=crawler_settings.CRAWLER_MAX_HTML_CHARS,
            max_redirects=crawler_settings.CRAWLER_MAX_REDIRECTS,
            **kwargs,
        )

    @staticmethod
    def _legacy(response: CrawlResponse) -> FetchResult:
        return FetchResult(response.requested_url, response.final_url, response.success,
                           response.http_status, response.html, response.content,
                           response.error, headers=dict(response.headers) if response.headers else None,
                           cookies=list(response.cookies) if response.cookies else None,
                           redirects=response.redirects, partial=response.partial,
                           failure_kind=response.failure, downloaded_bytes=response.downloaded_bytes,
                           decompressed_bytes=response.decompressed_bytes)

    async def fetch(self, url: str) -> FetchResult:
        selected = self.mode if self.mode in {"http", "isolated", "crawl4ai"} else "browser"
        return self._legacy(await self.request(self._request(url, engine=selected,
                                                             render_required=selected != "http",
                                                             network_policy="isolated" if selected in {"isolated", "crawl4ai"} else "public_http")))

    async def fetch_fast(self, url: str) -> FetchResult:
        if self.mode in {"browser", "crawl4ai"} or (self.mode == "legacy" and not HTTP_FAST_PATH_ENABLED):
            return await self.fetch(url)
        if self.mode == "http":
            return await self.fetch(url)
        if self.mode == "isolated":
            return self._legacy(await self.request(self._request(url, purpose="internal_page",
                                                                 engine="isolated", network_policy="isolated")))
        return self._legacy(await self.request(self._request(url, purpose="internal_page"), allow_fallback=True))

    async def screenshot(self, *args, **kwargs):
        if self.mode == "http":
            return None
        if self.mode == "isolated" or (self.mode == "crawl4ai" and os.environ.get("CRAWLER_EGRESS_MODE") != "isolated"):
            return await self.registry.get(self.mode).screenshot(*args, **kwargs)
        return await self.browser.screenshot(*args, **kwargs)

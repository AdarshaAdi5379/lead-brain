from __future__ import annotations

import asyncio
import importlib.metadata
import time
from datetime import datetime, timezone
from typing import Any, Optional

from src.scraping.browser_fetch import FetchResult, PlaywrightFetcher, http_fast_fetch, _browser_candidates
from src.scraping import browser_fetch
from src.scraping.engine_contract import CrawlRequest, CrawlResponse, EngineHealth, FailureKind
from src.settings import BROWSER_ENGINE


def _version(package: str) -> Optional[str]:
    try:
        return importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        return None


def _normalized(request: CrawlRequest, result: Optional[FetchResult], *,
                engine: str, version: Optional[str], started: float,
                missing: Optional[FailureKind] = None) -> CrawlResponse:
    if result is None:
        return CrawlResponse(request.url, None, None, None, None, None, None,
                             None, engine, version, None, time.monotonic() - started,
                             failure=missing or FailureKind.FETCH_FAILED,
                             error="No usable HTML response")
    failure = result.failure_kind
    if failure is None and result.status == 304 and result.success:
        return CrawlResponse(
            requested_url=request.url, final_url=result.final_url, http_status=304,
            html=None, content=None, redirects=result.redirects,
            content_type=(result.headers or {}).get("content-type"),
            fetched_at=datetime.now(timezone.utc),
            engine=engine, engine_version=version,
            response_bytes=result.downloaded_bytes,
            duration_s=time.monotonic() - started, failure=None, error=None, partial=False,
            provenance={"transport": engine, "purpose": request.purpose, "not_modified": "true"},
            headers=result.headers,
            cookies=tuple(result.cookies) if result.cookies else None,
            downloaded_bytes=result.downloaded_bytes, decompressed_bytes=0,
        )
    if failure is None and result.status in (401, 403, 429, 451, 465):
        failure = FailureKind.ACCESS_DENIED
    elif failure is None and not result.success:
        if result.error and "Access denied" in result.error:
            failure = FailureKind.ACCESS_DENIED
        elif result.error and ("Unsafe" in result.error or "private" in result.error):
            failure = FailureKind.POLICY_DENIED
        else:
            failure = FailureKind.FETCH_FAILED
    html = result.html
    observed_html_bytes = len(html.encode("utf-8")) if html is not None else None
    content_length = (result.headers or {}).get("content-length")
    response_bytes = result.downloaded_bytes if result.downloaded_bytes is not None else (
        int(content_length) if content_length and content_length.isdigit() else None)
    if observed_html_bytes is not None and observed_html_bytes > request.max_response_bytes:
        failure = FailureKind.LIMIT_EXCEEDED
        html = None
    if html is not None and len(html) > request.max_html_chars:
        failure = FailureKind.LIMIT_EXCEEDED
        html = None
    headers = result.headers or {}
    if result.redirects is not None and len(result.redirects) > request.max_redirects:
        failure = FailureKind.LIMIT_EXCEEDED
        html = None
    return CrawlResponse(
        requested_url=request.url, final_url=result.final_url, http_status=result.status,
        html=html, content=result.text, redirects=result.redirects,
        content_type=headers.get("content-type"), fetched_at=datetime.now(timezone.utc),
        engine=engine, engine_version=version, response_bytes=response_bytes,
        duration_s=time.monotonic() - started, failure=failure,
        error=(result.error or failure.value) if failure else None,
        partial=result.partial or bool(result.html and not result.success),
        provenance={"transport": engine, "purpose": request.purpose,
                    "stored_html_bytes": str(observed_html_bytes) if observed_html_bytes is not None else "unknown",
                    "deterministic_interactions": str(getattr(result, "deterministic_interactions", 0))},
        headers=result.headers, cookies=tuple(result.cookies) if result.cookies else None,
        downloaded_bytes=result.downloaded_bytes, decompressed_bytes=result.decompressed_bytes,
    )


class HttpCrawlerEngine:
    name = "http"
    capabilities = frozenset({"html", "http", "redirect_validation"})

    def health(self) -> EngineHealth:
        return EngineHealth(self.name, True, self.capabilities)

    async def execute(self, request: CrawlRequest) -> CrawlResponse:
        started = time.monotonic()
        kwargs: dict[str, Any] = {
            "timeout_s": request.timeout_s,
            "max_html_chars": request.max_html_chars,
            "max_redirects": request.max_redirects,
            "max_response_bytes": request.max_response_bytes,
            "max_decompressed_bytes": request.max_decompressed_bytes,
            "connect_timeout_s": request.connect_timeout_s,
            "read_timeout_s": request.read_timeout_s,
            "if_none_match": request.if_none_match,
            "if_modified_since": request.if_modified_since,
        }
        if request.engine == "http":
            kwargs["return_on_render_needed"] = False
        result = await http_fast_fetch(request.url, **kwargs)
        return _normalized(request, result, engine=self.name,
                           version=None, started=started)

    async def close(self) -> None:
        return None


class PlaywrightCrawlerEngine:
    name = "browser"
    capabilities = frozenset({"html", "browser", "javascript", "screenshot", "redirect_validation"})

    def __init__(self, fetcher: Optional[Any] = None, *, context_semaphore: Optional[asyncio.Semaphore] = None,
                 proxy_url: Optional[str] = None) -> None:
        self._fetcher = fetcher
        self._owned = fetcher is None
        self._context_semaphore = context_semaphore
        self._proxy_url = proxy_url
        self._started = False
        self.managed_lifecycle = False
        self.unavailable_reason: Optional[str] = None
        self._lock = asyncio.Lock()

    def health(self) -> EngineHealth:
        if self.unavailable_reason:
            return EngineHealth(self.name, False, self.capabilities, self.unavailable_reason)
        available = self._fetcher is not None or bool(_browser_candidates(BROWSER_ENGINE))
        return EngineHealth(self.name, available, self.capabilities,
                            None if available else "Playwright/Patchright is not installed")

    async def start(self) -> None:
        async with self._lock:
            if self._started:
                browser = getattr(self._fetcher, "_browser", None)
                connected = getattr(browser, "is_connected", None)
                if not self._owned or not callable(connected) or connected():
                    return
                if self.managed_lifecycle:
                    raise RuntimeError("Disconnected Chromium requires sandbox preflight")
                try:
                    await self._fetcher.__aexit__(None, None, None)
                except Exception:
                    pass
                self._fetcher = None
                self._started = False
            if self._fetcher is None:
                self._fetcher = PlaywrightFetcher(context_semaphore=self._context_semaphore, proxy_url=self._proxy_url)
            if self._owned:
                await self._fetcher.__aenter__()
            self._started = True

    async def execute(self, request: CrawlRequest) -> CrawlResponse:
        started = time.monotonic()
        if request.screenshot_required and not request.screenshot_path:
            return CrawlResponse(request.url, None, None, None, None, None, None,
                                 None, self.name, _version("playwright"), None,
                                 time.monotonic()-started, failure=FailureKind.UNSUPPORTED,
                                 error="screenshot_path required")
        await self.start()
        if isinstance(self._fetcher, PlaywrightFetcher):
            result = await self._fetcher.fetch(
                request.url,
                max_redirects=request.max_redirects,
                max_html_chars=request.max_html_chars,
                max_response_bytes=request.max_response_bytes,
                max_decompressed_bytes=request.max_decompressed_bytes,
                deterministic_interaction=bool(getattr(request, "deterministic_interaction", False)),
            )
        else:
            result = await self._fetcher.fetch(request.url)
        package = getattr(self._fetcher, "_engine_name", None) or "playwright"
        normalized = _normalized(request, result, engine=self.name,
                                 version=_version(package), started=started)
        if request.screenshot_required and normalized.success:
            shot = await self._fetcher.screenshot(request.url, request.screenshot_path)
            if shot is None or shot.error:
                return CrawlResponse(**{**normalized.__dict__, "partial": True,
                                        "failure": FailureKind.FETCH_FAILED,
                                        "error": shot.error if shot else "Screenshot failed"})
            return CrawlResponse(**{**normalized.__dict__, "screenshot_refs": (request.screenshot_path,)})
        return normalized

    async def screenshot(self, *args: Any, **kwargs: Any) -> Any:
        await self.start()
        return await self._fetcher.screenshot(*args, **kwargs)

    async def close(self) -> None:
        async with self._lock:
            if self._started and self._owned:
                try:
                    await self._fetcher.__aexit__(None, None, None)
                finally:
                    self._started = False
                    self._fetcher = None

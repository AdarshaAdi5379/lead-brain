from __future__ import annotations

import asyncio
import os
import re
import time
import zlib
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, AsyncIterator, Optional
from urllib.parse import urljoin, urlsplit

from src.net.network_policy import NetworkConfigError, validate_local_proxy_url
from src.net.url_guard import ALLOWED_SCHEMES, UnsafeUrlError, validate_public_http_url
from src.scraping.engine_contract import FailureKind
from src.scraping.browser_limits import BrowserResourceBudget
from src.settings import BROWSER_ENGINE, HTTP_FAST_PATH_ENABLED

try:
    from curl_cffi.requests import AsyncSession as _CurlAsyncSession  # type: ignore
    from curl_cffi.const import CurlOpt  # type: ignore
except Exception:  # pragma: no cover
    _CurlAsyncSession = None  # type: ignore
    CurlOpt = None  # type: ignore

try:
    from selectolax.lexbor import LexborHTMLParser  # type: ignore
except Exception:  # pragma: no cover
    LexborHTMLParser = None  # type: ignore

# Schemes that never open a network connection and are harmless as embedded
# subresources (inline images/fonts/iframes). Everything else that is not
# http(s) is aborted at the routing layer.
_NON_NETWORK_REQUEST_SCHEMES = frozenset({"data", "blob", "about"})


def _route_request_allowed(url: str, host_cache: dict[str, bool]) -> bool:
    """Trust-boundary check for Playwright route interception (sync, off-loop).

    Runs in an executor for every request Chromium makes, including redirect
    hops and frame navigations: a page must not be able to send the browser to
    ``file://``, localhost, or private/internal IPs.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    scheme = (parts.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        return scheme in _NON_NETWORK_REQUEST_SCHEMES

    # Deliberately re-resolve every request. A cached allow decision is unsafe
    # when the hostname's DNS answer changes between browser requests.
    try:
        validate_public_http_url(url)
    except UnsafeUrlError:
        return False
    return True


@dataclass(frozen=True)
class FetchResult:
    url: str
    final_url: Optional[str]
    success: bool
    status: Optional[int]
    html: Optional[str]
    text: Optional[str]
    error: Optional[str]
    headers: Optional[dict[str, str]] = None
    cookies: Optional[list[dict]] = None
    redirects: Optional[tuple[str, ...]] = None
    partial: bool = False
    failure_kind: Optional[FailureKind] = None
    downloaded_bytes: Optional[int] = None
    decompressed_bytes: Optional[int] = None
    deterministic_interactions: int = 0


@dataclass(frozen=True)
class ScreenshotResult:
    url: str
    final_url: Optional[str]
    width: int
    height: int
    full_page: bool
    probe: dict
    error: Optional[str] = None


def _limit_chars(value: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    return value[:max_chars]


# Bound only inside the isolated service after a policy-approved HTTP fetch.
document_snapshot: ContextVar[tuple[str, bytes] | None] = ContextVar("document_snapshot", default=None)

_CHALLENGE_MARKERS = (
    "cf-browser-verification",
    "just a moment...",
    "attention required! | cloudflare",
    "enable javascript and cookies to continue",
    "please turn javascript on",
    "checking your browser before accessing",
)
_SPA_SHELL_MARKERS = ('id="root"', 'id="app"', "id='root'", "id='app'", "data-reactroot")
_HTTP_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_HEAVY_ASSET_RESOURCE_TYPES = frozenset({"image", "media", "font"})
_COMPACT_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_COMPACT_STYLE_RE = re.compile(r"<style\b[^>]*>.*?</style>", re.I | re.S)
_COMPACT_SVG_RE = re.compile(r"<svg\b[^>]*>.*?</svg>", re.I | re.S)
_COMPACT_SCRIPT_RE = re.compile(
    r"<script\b(?![^>]*\btype\s*=\s*['\"]?application/ld\+json\b)[^>]*>.*?</script>",
    re.I | re.S,
)


def _compact_oversized_html(html: str, max_chars: int) -> str:
    """Strip inline comments/CSS/SVG/non-JSON-LD scripts when raw HTML exceeds max_chars."""
    if not html or len(html) <= max_chars:
        return html
    compacted = _COMPACT_COMMENT_RE.sub("", html)
    compacted = _COMPACT_STYLE_RE.sub("", compacted)
    compacted = _COMPACT_SVG_RE.sub("", compacted)
    compacted = _COMPACT_SCRIPT_RE.sub("", compacted)
    return compacted


def _extract_visible_text(html: str) -> str:
    if not html:
        return ""
    if LexborHTMLParser is not None:
        tree = LexborHTMLParser(html)
        tree.strip_tags(["script", "style", "noscript", "svg", "template", "iframe"])
        if tree.body is not None:
            return tree.body.text(separator="\n").strip()
        return tree.text(separator="\n").strip()
    return ""


def _needs_browser_render(status: Optional[int], html: str, visible_text: str) -> bool:
    """Whether an HTTP response looks blocked or JS-dependent and needs Chromium."""
    if status is None or status in {401, 403, 429, 451, 465, 503}:
        return True
    if status >= 400:
        return False
    lowered = (html or "").lower()
    if any(marker in lowered for marker in _CHALLENGE_MARKERS):
        return True
    if len(visible_text.strip()) < 120:
        if any(marker in lowered for marker in _SPA_SHELL_MARKERS) or len((html or "").strip()) < 500:
            return True
    return False


async def http_fast_fetch(
    url: str,
    *,
    timeout_s: float = 15.0,
    max_html_chars: int = 800_000,
    max_text_chars: int = 120_000,
    max_redirects: int = 8,
    max_response_bytes: int = 4_000_000,
    max_decompressed_bytes: int = 4_000_000,
    connect_timeout_s: float = 5.0,
    read_timeout_s: float = 10.0,
    proxy_url: Optional[str] = None,
    if_none_match: Optional[str] = None,
    if_modified_since: Optional[str] = None,
    return_on_render_needed: bool = True,
) -> Optional[FetchResult]:
    """Bounded HTTP/1.1 fetch; return None only when rendering is needed."""
    from src.net.limited_http import bounded_get

    if min(timeout_s, max_html_chars, max_response_bytes, max_decompressed_bytes,
           connect_timeout_s, read_timeout_s) <= 0 or max_redirects < 0:
        return FetchResult(url, None, False, None, None, None, "Invalid HTTP budget",
                           failure_kind=FailureKind.UNSUPPORTED)
    proxy_url = proxy_url or os.environ.get("CRAWLER_EGRESS_PROXY")
    if os.environ.get("CRAWLER_EGRESS_MODE") == "isolated" and not proxy_url:
        return FetchResult(url, None, False, None, None, None, "Isolated egress proxy unavailable",
                           failure_kind=FailureKind.UNAVAILABLE)
    if proxy_url:
        try:
            proxy_url = validate_local_proxy_url(proxy_url)
        except NetworkConfigError as exc:
            return FetchResult(url, None, False, None, None, None, str(exc),
                               failure_kind=FailureKind.POLICY_DENIED)
    try:
        current = validate_public_http_url(url, resolve_dns=False)
    except UnsafeUrlError as exc:
        return FetchResult(url, None, False, None, None, None, str(exc),
                           failure_kind=FailureKind.POLICY_DENIED)
    redirects: list[str] = []
    downloaded = 0
    started = time.monotonic()
    for _ in range(max_redirects + 1):
        remaining = timeout_s - (time.monotonic() - started)
        if remaining <= 0:
            return FetchResult(url, None, False, None, None, None, "HTTP deadline exceeded",
                               failure_kind=FailureKind.TIMEOUT, downloaded_bytes=downloaded)
        response = await bounded_get(
            current, timeout_s=remaining, connect_timeout_s=min(connect_timeout_s, remaining),
            read_timeout_s=min(read_timeout_s, remaining),
            max_response_bytes=max_response_bytes - downloaded,
            max_decompressed_bytes=max_decompressed_bytes,
            proxy_url=proxy_url,
            if_none_match=if_none_match,
            if_modified_since=if_modified_since,
        )
        downloaded += response.downloaded_bytes
        if response.failure is not None:
            return FetchResult(url, None, False, response.status, None, None,
                               response.error, headers=response.headers,
                               redirects=tuple(redirects), failure_kind=response.failure,
                               downloaded_bytes=downloaded,
                               decompressed_bytes=response.decompressed_bytes)
        if response.status == 304:
            return FetchResult(url, current, True, 304, None, None, None,
                               headers=response.headers, redirects=tuple(redirects),
                               downloaded_bytes=downloaded, decompressed_bytes=0)
        if response.status in _HTTP_REDIRECT_CODES:
            if len(redirects) >= max_redirects:
                return FetchResult(url, None, False, response.status, None, None,
                                   "Redirect budget exceeded", redirects=tuple(redirects),
                                   failure_kind=FailureKind.LIMIT_EXCEEDED,
                                   downloaded_bytes=downloaded)
            location = (response.headers.get("location") or "").strip()
            if not location:
                return FetchResult(url, None, False, response.status, None, None,
                                   "Redirect without Location", failure_kind=FailureKind.MALFORMED,
                                   downloaded_bytes=downloaded)
            target = urljoin(current, location)
            try:
                current = validate_public_http_url(target, resolve_dns=False)
            except UnsafeUrlError as exc:
                return FetchResult(url, None, False, response.status, None, None,
                                   f"Unsafe redirect blocked: {exc}",
                                   failure_kind=FailureKind.POLICY_DENIED,
                                   downloaded_bytes=downloaded)
            redirects.append(current)
            continue
        html = response.body.decode("utf-8", errors="replace")
        if len(html) > max_html_chars:
            html = _compact_oversized_html(html, max_html_chars)
        if len(html) > max_html_chars:
            return FetchResult(url, current, False, response.status, None, None,
                               "HTML size limit exceeded", failure_kind=FailureKind.LIMIT_EXCEEDED,
                               downloaded_bytes=downloaded,
                               decompressed_bytes=response.decompressed_bytes,
                               redirects=tuple(redirects))
        visible = _extract_visible_text(html)[:max_text_chars]
        lowered_html = html.lower()
        if (
            response.status in (401, 403, 429, 451, 465)
            or any(marker in lowered_html for marker in _CHALLENGE_MARKERS)
            or (response.status >= 400 and "<title>access denied</title>" in lowered_html)
        ):
            return FetchResult(url, current, False, response.status, html or None,
                               visible or None, "Access denied or challenge page",
                               headers=response.headers, redirects=tuple(redirects),
                               failure_kind=FailureKind.ACCESS_DENIED,
                               downloaded_bytes=downloaded,
                               decompressed_bytes=response.decompressed_bytes)
        if response.status in (502, 503, 504):
            return FetchResult(url, current, False, response.status, html or None,
                               visible or None, f"Transient upstream HTTP {response.status}",
                               headers=response.headers, redirects=tuple(redirects),
                               failure_kind=FailureKind.TRANSIENT,
                               downloaded_bytes=downloaded,
                               decompressed_bytes=response.decompressed_bytes)
        if response.status >= 400:
            return FetchResult(url, current, False, response.status, html or None,
                               visible or None, f"HTTP {response.status}",
                               headers=response.headers, redirects=tuple(redirects),
                               failure_kind=FailureKind.FETCH_FAILED,
                               downloaded_bytes=downloaded,
                               decompressed_bytes=response.decompressed_bytes)
        if return_on_render_needed:
            if _needs_browser_render(response.status, html, visible):
                return None
            if len(visible.strip()) <= 50 and len(html.strip()) <= 500:
                return None
        return FetchResult(url, current, True, response.status, html or None,
                           visible or None, None, headers=response.headers,
                           redirects=tuple(redirects), downloaded_bytes=downloaded,
                           decompressed_bytes=response.decompressed_bytes)
    return FetchResult(url, None, False, None, None, None, "Redirect budget exceeded",
                       failure_kind=FailureKind.LIMIT_EXCEEDED, downloaded_bytes=downloaded)


@asynccontextmanager
async def _navigation_completion(page):
    """Track the exact navigation request, including events fired before goto returns."""
    if not type(page).__module__.startswith("patchright.") or document_snapshot.get() is not None:
        yield None
        return
    # Patchright Response.finished() leaves a target-close task after a successful request.
    completed = {}
    changed = asyncio.Event()

    def record(request, success):
        if request.is_navigation_request():
            completed[request] = success
            changed.set()

    def finished(request):
        record(request, True)

    def failed(request):
        record(request, False)

    async def wait(request):
        while request not in completed:
            changed.clear()
            await changed.wait()
        return completed[request]

    page.on("requestfinished", finished)
    page.on("requestfailed", failed)
    try:
        yield wait
    finally:
        page.remove_listener("requestfailed", failed)
        page.remove_listener("requestfinished", finished)


def _browser_candidates(engine: str) -> list[tuple[str, object]]:
    candidates: list[tuple[str, object]] = []
    if engine in ("auto", "patchright"):
        try:
            from patchright.async_api import async_playwright as pr_async  # type: ignore

            candidates.append(("patchright", pr_async))
        except Exception:
            pass
    if engine in ("auto", "playwright") or not candidates:
        try:
            from playwright.async_api import async_playwright as pw_async  # type: ignore

            candidates.append(("playwright", pw_async))
        except Exception:
            pass
    return candidates


class PlaywrightFetcher:
    """
    Minimal Playwright-based page fetcher for v1.

    Notes:
    - Lazy-imports Playwright so the rest of the codebase can run without it installed.
    - Returns both rendered HTML and visible text, capped by max char limits.
    """

    def __init__(
        self,
        *,
        headless: bool = True,
        timeout_ms: int = 45_000,
        wait_until: str = "networkidle",
        max_html_chars: int = 800_000,
        max_text_chars: int = 120_000,
        max_concurrent_contexts: Optional[int] = None,
        context_semaphore: Optional[asyncio.Semaphore] = None,
        proxy_url: Optional[str] = None,
    ) -> None:
        self._headless = headless
        self._timeout_ms = timeout_ms
        self._wait_until = wait_until
        self._max_html_chars = max_html_chars
        self._max_text_chars = max_text_chars
        self._proxy_url = validate_local_proxy_url(proxy_url) if proxy_url else None
        if context_semaphore is not None:
            self._context_semaphore: Optional[asyncio.Semaphore] = context_semaphore
        elif max_concurrent_contexts is not None and int(max_concurrent_contexts) > 0:
            self._context_semaphore = asyncio.Semaphore(int(max_concurrent_contexts))
        else:
            self._context_semaphore = None

        self._playwright = None
        self._browser = None
        self._engine_name: Optional[str] = None
        self.contexts_created = 0

    @asynccontextmanager
    async def _guarded_page(
        self,
        *,
        viewport: Optional[dict[str, int]] = None,
        device_scale_factor: Optional[int] = None,
        max_redirects: int = 8,
        resource_budget: Optional[BrowserResourceBudget] = None,
        block_heavy_assets: bool = False,
    ) -> AsyncIterator[tuple]:
        """Acquire a concurrency-bounded Chromium context + guarded page."""
        sem_cm = self._context_semaphore if self._context_semaphore is not None else nullcontext()
        async with sem_cm:
            kwargs: dict[str, object] = {}
            if viewport is not None:
                kwargs["viewport"] = viewport
            if device_scale_factor is not None:
                kwargs["device_scale_factor"] = device_scale_factor
            context = None
            page = None
            context_task = asyncio.create_task(
                self._browser.new_context(service_workers="block", accept_downloads=False, **kwargs)
            )
            try:
                creation_cancel: Optional[asyncio.CancelledError] = None
                while not context_task.done():
                    try:
                        await asyncio.shield(context_task)
                    except asyncio.CancelledError as exc:
                        creation_cancel = exc
                context = context_task.result()
                self.contexts_created += 1
                if creation_cancel is not None:
                    raise creation_cancel
                await self._install_route_guard(
                    context,
                    max_redirects=max_redirects,
                    block_heavy_assets=block_heavy_assets,
                )
                snapshot = document_snapshot.get()
                if snapshot is not None:
                    # Both Playwright and Crawl4AI use this owned context. No
                    # secondary network requests or unverified redirects.
                    await context.set_offline(True)
                    async def snapshot_route(route):
                        if route.request.url == snapshot[0] and route.request.is_navigation_request():
                            await route.fulfill(status=200, content_type="text/html", body=snapshot[1])
                        else:
                            await route.abort()
                    await context.route("**/*", snapshot_route)
                page = await context.new_page()
                if resource_budget is None:
                    resource_budget = BrowserResourceBudget(
                        encoded=int(os.environ.get("CRAWLER_MAX_RESPONSE_BYTES", "4000000")),
                        decoded=int(os.environ.get("CRAWLER_MAX_DECOMPRESSED_BYTES", "4000000")),
                        navigation=int(os.environ.get("CRAWLER_MAX_NAVIGATION_BYTES", "16000000")))
                await resource_budget.attach(context, page)
                yield context, page
            finally:
                if context is not None:
                    async def release_context():
                        try:
                            if page is not None:
                                await page.close()
                        finally:
                            try:
                                await context.close()
                            finally:
                                if resource_budget is not None:
                                    await resource_budget.finish()
                    # EOF, a task deadline and worker shutdown can cancel the same
                    # operation more than once. Never release the context semaphore
                    # while a second cancellation has interrupted resource cleanup.
                    closing = asyncio.create_task(release_context())
                    cancellation = None
                    while not closing.done():
                        try:
                            await asyncio.shield(closing)
                        except asyncio.CancelledError as exc:
                            cancellation = exc
                    try:
                        closing.result()
                    finally:
                        if cancellation is not None:
                            raise cancellation

    async def __aenter__(self) -> "PlaywrightFetcher":
        candidates = _browser_candidates(BROWSER_ENGINE)
        if not candidates:
            raise RuntimeError(
                "Neither Patchright nor Playwright is installed. "
                "Install with `pip install patchright` and `patchright install chromium`."
            )

        last_exc: Optional[BaseException] = None
        for _name, starter in candidates:
            pw_instance = None
            try:
                pw_instance = await starter().start()
                isolated = os.environ.get("CRAWLER_EGRESS_MODE") == "isolated"
                if isolated and not os.path.exists(os.environ.get("CRAWLER_EGRESS_SOCKET", "/run/egress/gateway.sock")):
                    raise RuntimeError("Isolated egress gateway unavailable")
                resolved_proxy = self._proxy_url
                if isolated:
                    resolved_proxy = validate_local_proxy_url(
                        resolved_proxy or os.environ.get("CRAWLER_EGRESS_PROXY", "http://127.0.0.1:8888")
                    )
                elif resolved_proxy is None and os.environ.get("CRAWLER_EGRESS_PROXY"):
                    resolved_proxy = validate_local_proxy_url(os.environ["CRAWLER_EGRESS_PROXY"])
                browser = await pw_instance.chromium.launch(
                    headless=self._headless,
                    chromium_sandbox=isolated,
                    # The isolated Chromium image is version-pinned. Component
                    # downloads must not compete with the gateway transfer cap.
                    **({"args": ["--disable-component-update"]} if isolated else {}),
                    **({"channel": "chromium"} if isolated else {}),
                    proxy={"server": resolved_proxy} if resolved_proxy else None,
                )
                self._playwright = pw_instance
                self._browser = browser
                self._engine_name = _name
                return self
            except Exception as exc:
                last_exc = exc
                if pw_instance is not None:
                    try:
                        await pw_instance.stop()
                    except Exception:
                        pass
        raise RuntimeError(f"Could not launch Chromium browser: {last_exc}") from last_exc

    async def __aexit__(self, exc_type, exc, tb) -> None:
        try:
            if self._browser is not None:
                await self._browser.close()
        finally:
            self._browser = None
            if self._playwright is not None:
                await self._playwright.stop()
                self._playwright = None

    async def _install_route_guard(
        self,
        context,
        *,
        max_redirects: int = 8,
        block_heavy_assets: bool = False,
    ) -> None:
        """Abort any requested URL that fails the public-URL trust boundary.

        Chromium routes every request (documents, redirect hop destinations,
        frames, subresources) through this handler, so a malicious site cannot
        bounce the browser to file://, localhost, link-local or RFC1918 targets.

        Known limitation (documented, accepted): a classic TOCTOU DNS-rebinding
        race between our validation and Chromium's own connect cannot be fully
        closed without proxying all browser traffic; this resolves the hostname
        at request time and validates every returned address instead.
        """
        host_cache: dict[str, bool] = {}

        async def _guard(route) -> None:
            try:
                if block_heavy_assets:
                    rtype = str(getattr(route.request, "resource_type", "") or "").lower()
                    if rtype in _HEAVY_ASSET_RESOURCE_TYPES:
                        await route.abort()
                        return
                previous = route.request.redirected_from
                redirects = 0
                while previous is not None:
                    redirects += 1
                    previous = previous.redirected_from
                if redirects > max_redirects:
                    await route.abort()
                    return
                ok = await asyncio.get_running_loop().run_in_executor(
                    None, _route_request_allowed, route.request.url, host_cache
                )
            except Exception:
                ok = False
            try:
                if ok:
                    await route.continue_()
                else:
                    await route.abort()
            except Exception:  # pragma: no cover - page/route already gone
                pass

        await context.route("**/*", _guard)
        if hasattr(context, "route_web_socket"):
            async def _block_websocket(socket_route) -> None:
                await socket_route.close()

            await context.route_web_socket("**/*", _block_websocket)

    async def fetch_fast(self, url: str) -> FetchResult:
        """Try TLS-impersonated HTTP first when enabled, falling back to Chromium."""
        if HTTP_FAST_PATH_ENABLED:
            fast = await http_fast_fetch(
                url,
                timeout_s=min(20.0, self._timeout_ms / 1000.0),
                max_html_chars=self._max_html_chars,
                max_text_chars=self._max_text_chars,
            )
            if fast is not None:
                return fast
        return await self.fetch(url)

    async def fetch(self, url: str, *, max_redirects: int = 8,
                    max_html_chars: Optional[int] = None,
                    max_response_bytes: Optional[int] = None,
                    max_decompressed_bytes: Optional[int] = None,
                    deterministic_interaction: bool = False) -> FetchResult:
        if self._browser is None:
            raise RuntimeError("PlaywrightFetcher must be used as an async context manager")

        # Trust boundary before any navigation: unsafe URLs never reach Chromium.
        try:
            validated_url = validate_public_http_url(url)
        except UnsafeUrlError as exc:
            return FetchResult(
                url=url,
                final_url=None,
                success=False,
                status=None,
                html=None,
                text=None,
                error=str(exc),
            )

        budget = BrowserResourceBudget(
            encoded=max_response_bytes or int(os.environ.get("CRAWLER_MAX_RESPONSE_BYTES", "4000000")),
            decoded=max_decompressed_bytes or int(os.environ.get("CRAWLER_MAX_DECOMPRESSED_BYTES", "4000000")),
            navigation=int(os.environ.get("CRAWLER_MAX_NAVIGATION_BYTES", "16000000")))
        def limited_result():
            return FetchResult(url, None, False, None, None, None,
                               "Browser resource limit: " + str(budget.reason), partial=True,
                               failure_kind=FailureKind.LIMIT_EXCEEDED,
                               downloaded_bytes=budget.encoded or None, decompressed_bytes=budget.decoded)
        async with self._guarded_page(
            max_redirects=max_redirects,
            resource_budget=budget,
            block_heavy_assets=True,
        ) as (context, page), _navigation_completion(page) as completed:
            try:
                if deterministic_interaction and hasattr(context, "add_init_script"):
                    await context.add_init_script(
                        "addEventListener('submit',e=>e.preventDefault(),true);"
                        "HTMLFormElement.prototype.submit=function(){};"
                        "HTMLFormElement.prototype.requestSubmit=function(){};"
                        "window.open=()=>null;"
                    )
                html_limit = min(self._max_html_chars, max_html_chars or self._max_html_chars)
                navigation_incomplete = False
                try:
                    response = await page.goto(
                        validated_url,
                        wait_until=self._wait_until,
                        timeout=self._timeout_ms,
                    )
                except Exception as nav_exc:
                    # If networkidle timed out, check if the DOM already loaded
                    if "networkidle" in str(nav_exc).lower() or "timeout" in str(nav_exc).lower():
                        try:
                            content_check = await page.content()
                            if len(content_check) > 500:
                                response = None
                                navigation_incomplete = True
                            else:
                                raise nav_exc
                        except Exception:
                            raise nav_exc
                    else:
                        raise nav_exc

                status = response.status if response is not None else None
                if budget.reason:
                    return limited_result()
                if urlsplit(page.url).scheme not in ALLOWED_SCHEMES:
                    return FetchResult(url, None, False, status, None, None,
                                       "Browser navigation denied", failure_kind=FailureKind.POLICY_DENIED)
                if status is not None and status >= 400:
                    resp_headers: Optional[dict[str, str]] = None
                    try:
                        resp_headers = dict(response.headers) if response is not None else None
                    except Exception:
                        resp_headers = None
                    egress_err = ((resp_headers or {}).get("x-lead-egress-error") or "").strip().lower()
                    if egress_err == "policy_denied":
                        return FetchResult(url, None, False, status, None, None,
                                           "Egress gateway denied destination",
                                           headers=resp_headers, failure_kind=FailureKind.POLICY_DENIED)
                    if egress_err == "limit_exceeded":
                        return FetchResult(url, None, False, status, None, None,
                                           "Egress resource limit exceeded",
                                           headers=resp_headers, failure_kind=FailureKind.LIMIT_EXCEEDED)
                    if egress_err == "timeout":
                        return FetchResult(url, None, False, status, None, None,
                                           "Egress gateway timeout",
                                           headers=resp_headers, failure_kind=FailureKind.TIMEOUT)
                    if egress_err in {"connect_failed", "draining"}:
                        return FetchResult(url, None, False, status, None, None,
                                           "Egress proxy transient error",
                                           headers=resp_headers, failure_kind=FailureKind.TRANSIENT)
                    if egress_err == "malformed":
                        return FetchResult(url, None, False, status, None, None,
                                           "Malformed proxy request",
                                           headers=resp_headers, failure_kind=FailureKind.MALFORMED)
                    if status in (502, 503, 504):
                        try:
                            lowered_body = (await page.content()).lower()
                        except Exception:
                            lowered_body = ""
                        if any(marker in lowered_body for marker in _CHALLENGE_MARKERS):
                            return FetchResult(url, page.url, False, status, None, None,
                                               "Website challenge page", headers=resp_headers,
                                               failure_kind=FailureKind.ACCESS_DENIED)
                        return FetchResult(url, page.url, False, status, None, None,
                                           f"Transient upstream HTTP {status}", headers=resp_headers,
                                           failure_kind=FailureKind.TRANSIENT)
                    if status in (404, 410):
                        return FetchResult(url, page.url, False, status, None, None,
                                           f"HTTP {status}", headers=resp_headers,
                                           failure_kind=FailureKind.FETCH_FAILED)
                    return FetchResult(url, page.url, False, status, None, None,
                                       "Website access denied", headers=resp_headers,
                                       failure_kind=FailureKind.ACCESS_DENIED)
                # A snapshot is a complete, bounded in-memory response fulfilled
                # by snapshot_route. Patchright's finished() also spawns a close
                # watcher which raises after this offline context is disposed.
                if response is not None and document_snapshot.get() is None:
                    try:
                        if completed is None:
                            completion_error = await asyncio.wait_for(response.finished(), 5)
                        else:
                            completion_error = not await asyncio.wait_for(completed(response.request), 5)
                    except (Exception, asyncio.TimeoutError):
                        completion_error = "Response completion unavailable"
                    if completion_error:
                        return FetchResult(url, page.url, False, status, None, None,
                                           "Incomplete browser response", partial=True,
                                           failure_kind=FailureKind.FETCH_FAILED)
                final_url = page.url
                redirects: Optional[tuple[str, ...]] = None
                if response is not None:
                    chain: list[str] = []
                    try:
                        previous = response.request.redirected_from
                        while previous is not None:
                            chain.append(previous.url)
                            previous = previous.redirected_from
                        redirects = tuple(reversed(chain))
                    except Exception:
                        pass

                interactions_done = 0
                if deterministic_interaction and not budget.reason and hasattr(page, "mouse"):
                    interactions_done = await self._bounded_deterministic_interact(
                        page, budget=budget, html_limit=html_limit
                    )
                    if budget.reason:
                        return limited_result()

                dom_chars = await page.evaluate("() => document.documentElement ? document.documentElement.outerHTML.length : 0")
                if dom_chars > html_limit:
                    return FetchResult(url, final_url, False, status, None, None,
                                       "Rendered HTML size limit exceeded",
                                       failure_kind=FailureKind.LIMIT_EXCEEDED)
                html = await page.content()
                # Visible text (best-effort). On some sites, this can throw; treat as optional.
                try:
                    text = await page.evaluate("() => document.body ? document.body.innerText : ''")
                except Exception:
                    text = ""

                html_limited = _limit_chars(html, html_limit) if html else ""
                text_limited = _limit_chars(text or "", self._max_text_chars)

                # Basic blocked/empty detection: success if we got meaningful content.
                meaningful = len(text_limited.strip()) > 50 or len(html_limited.strip()) > 500

                headers: dict[str, str] | None = None
                cookies: list[dict] | None = None
                try:
                    if response is not None:
                        headers = dict(response.headers)
                except Exception:  # pragma: no cover - best effort
                    headers = None
                try:
                    cookies = await context.cookies()
                except Exception:  # pragma: no cover - best effort
                    cookies = None

                return FetchResult(
                    url=url,
                    final_url=final_url,
                    success=meaningful,
                    status=status,
                    html=html_limited or None,
                    text=text_limited or None,
                    error=None if meaningful else "Empty or blocked page",
                    headers=headers,
                    cookies=cookies,
                    redirects=redirects,
                    partial=navigation_incomplete,
                    failure_kind=FailureKind.FETCH_FAILED if navigation_incomplete else None,
                    downloaded_bytes=budget.encoded,
                    decompressed_bytes=budget.decoded,
                    deterministic_interactions=interactions_done,
                )
            except Exception as exc:
                if budget.reason:
                    return limited_result()
                # Salvage partial content if page loaded but timed out or threw
                try:
                    if urlsplit(page.url).scheme not in ALLOWED_SCHEMES:
                        return FetchResult(url, None, False, None, None, None,
                                           "Browser navigation denied", failure_kind=FailureKind.POLICY_DENIED)
                    html_limit = min(self._max_html_chars, max_html_chars or self._max_html_chars)
                    dom_chars = await page.evaluate("() => document.documentElement ? document.documentElement.outerHTML.length : 0")
                    if dom_chars > html_limit:
                        return FetchResult(url, page.url or url, False, None, None, None,
                                           "Rendered HTML size limit exceeded",
                                           failure_kind=FailureKind.LIMIT_EXCEEDED)
                    html = await page.content()
                    try:
                        text = await page.evaluate("() => document.body ? document.body.innerText : ''")
                    except Exception:
                        text = ""
                    html_limited = _limit_chars(html, html_limit) if html else ""
                    text_limited = _limit_chars(text or "", self._max_text_chars)
                    if len(text_limited.strip()) > 50 or len(html_limited.strip()) > 500:
                        return FetchResult(
                            url=url,
                            final_url=page.url or url,
                            success=True,
                            status=None,
                            html=html_limited,
                            text=text_limited,
                            error=None,
                            partial=True,
                            failure_kind=FailureKind.FETCH_FAILED,
                        )
                except Exception:
                    pass

                return FetchResult(
                    url=url,
                    final_url=None,
                    success=False,
                    status=None,
                    html=None,
                    text=None,
                    error=str(exc),
                )

    async def _bounded_deterministic_interact(
        self,
        page: Any,
        *,
        budget: BrowserResourceBudget,
        html_limit: int,
    ) -> int:
        """Scroll and toggle safe visible non-form disclosures without LLM inference."""
        interactions = 0
        try:
            scrollable = await page.evaluate(
                "() => document.documentElement ? document.documentElement.scrollHeight > window.innerHeight + 100 : false"
            )
            if scrollable and not budget.reason:
                for _ in range(2):
                    await page.mouse.wheel(0, 650)
                    interactions += 1
                    await asyncio.sleep(0.2)
                    if budget.reason:
                        return interactions
        except Exception:
            pass

        selector = "summary,button[aria-expanded='false'],button[role='tab'][aria-selected='false'],[role='tab'][aria-controls]"
        try:
            controls = await page.locator(selector).evaluate_all(
                """els => els.slice(0, 20).map((e, index) => ({
                    index,
                    visible: !!(e.getClientRects().length),
                    in_form: !!(e.form || e.closest('form')),
                    tag: e.tagName.toLowerCase(),
                    expanded: e.getAttribute('aria-expanded'),
                    selected: e.getAttribute('aria-selected'),
                    role: e.getAttribute('role'),
                    text: (e.innerText || e.getAttribute('aria-label') || '').slice(0, 80)
                }))"""
            )
        except Exception:
            controls = []

        clicked = 0
        for item in controls or ():
            if budget.reason or clicked >= 2:
                break
            if not item.get("visible") or item.get("in_form"):
                continue
            label = str(item.get("text") or "").lower()
            if any(bad in label for bad in ("login", "log in", "sign in", "logout", "checkout", "delete", "purchase", "submit", "unsubscribe")):
                continue
            is_disclosure = (
                item.get("tag") == "summary"
                or item.get("expanded") == "false"
                or (item.get("role") == "tab" and item.get("selected") != "true")
            )
            if not is_disclosure:
                continue
            try:
                loc = page.locator(selector).nth(int(item["index"]))
                await loc.click(timeout=1500, no_wait_after=True)
                interactions += 1
                clicked += 1
                await asyncio.sleep(0.2)
                dom_len = await page.evaluate("() => document.documentElement ? document.documentElement.outerHTML.length : 0")
                if dom_len > html_limit:
                    break
            except Exception:
                continue
        if interactions > 0 and not budget.reason:
            try:
                await page.wait_for_load_state("networkidle", timeout=800)
            except Exception:
                pass
        return interactions

    async def screenshot(
        self,
        url: str,
        output_path: str,
        *,
        width: int = 1365,
        height: int = 900,
        max_full_height: int = 12_000,
        timeout_ms: int = 20_000,
    ) -> Optional[ScreenshotResult]:
        """
        Capture a rendered screenshot at a fixed viewport size.

        Navigates with wait_until="load" (shorter timeout than fetch), runs a
        lightweight JS probe (viewport, overflow, CTA counts, body background),
        then saves a full-page PNG when the page is not taller than
        max_full_height, otherwise a viewport-only PNG. Returns None on any
        failure so the visual audit never breaks the pipeline.
        """
        if self._browser is None:
            raise RuntimeError("PlaywrightFetcher must be used as an async context manager")
        max_width = int(os.environ.get("CRAWLER_MAX_SCREENSHOT_WIDTH", "1920"))
        max_height = int(os.environ.get("CRAWLER_MAX_SCREENSHOT_HEIGHT", "12000"))
        if width > max_width or height > max_height or max_full_height > max_height:
            return ScreenshotResult(url, None, width, height, False, {}, "Screenshot dimensions exceed limit")

        # Trust boundary before any navigation: unsafe URLs never reach Chromium.
        try:
            validated_url = validate_public_http_url(url)
        except UnsafeUrlError as exc:
            return ScreenshotResult(
                url=url,
                final_url=None,
                width=width,
                height=height,
                full_page=False,
                probe={},
                error=str(exc),
            )

        screenshot_budget = BrowserResourceBudget(
            encoded=int(os.environ.get("CRAWLER_MAX_RESPONSE_BYTES", "4000000")),
            decoded=int(os.environ.get("CRAWLER_MAX_DECOMPRESSED_BYTES", "4000000")),
            navigation=int(os.environ.get("CRAWLER_MAX_NAVIGATION_BYTES", "16000000")))
        async with self._guarded_page(
            viewport={"width": width, "height": height},
            device_scale_factor=1,
            resource_budget=screenshot_budget,
        ) as (_context, page):
            try:
                captured = await self._capture_screenshot_on_page(
                    page,
                    url=url,
                    validated_url=validated_url,
                    output_path=output_path,
                    width=width,
                    height=height,
                    max_full_height=max_full_height,
                    timeout_ms=timeout_ms,
                )
                if screenshot_budget.reason:
                    raise RuntimeError("Browser resource limit: " + screenshot_budget.reason)
                return self._bounded_screenshot_result(captured, output_path)
            except Exception as exc:
                if screenshot_budget.reason:
                    from pathlib import Path
                    Path(output_path).unlink(missing_ok=True)
                    return ScreenshotResult(url, None, width, height, False, {},
                                            "Browser resource limit: " + screenshot_budget.reason)
                # If load timed out, try capturing a viewport screenshot anyway
                try:
                    await page.screenshot(
                        path=output_path,
                        clip={"x": 0, "y": 0, "width": width, "height": height},
                    )
                    return self._bounded_screenshot_result(ScreenshotResult(
                        url=url,
                        final_url=page.url or url,
                        width=width,
                        height=height,
                        full_page=False,
                        probe={},
                        error=None,
                    ), output_path)
                except Exception:
                    pass

                return ScreenshotResult(
                    url=url,
                    final_url=None,
                    width=width,
                    height=height,
                    full_page=False,
                    probe={},
                    error=str(exc),
                )

    @staticmethod
    def _bounded_screenshot_result(result: ScreenshotResult, output_path: str) -> ScreenshotResult:
        cap = int(os.environ.get("CRAWLER_MAX_SCREENSHOT_BYTES", "3000000"))
        try:
            if os.path.getsize(output_path) <= cap:
                return result
            os.unlink(output_path)
        except OSError:
            return result
        return ScreenshotResult(result.url, result.final_url, result.width, result.height,
                                result.full_page, result.probe, "Screenshot byte limit exceeded")

    async def _capture_screenshot_on_page(
        self,
        page: Any,
        *,
        url: str,
        validated_url: str,
        output_path: str,
        width: int,
        height: int,
        max_full_height: int,
        timeout_ms: int,
    ) -> ScreenshotResult:
            final_url = page.url

            probe: dict = {}
            try:
                probe = await page.evaluate(
                    """() => {
                        const w = window;
                        const doc = document.documentElement;
                        const body = document.body;
                        const bgOf = (el) => el ? w.getComputedStyle(el).backgroundColor : '';
                        const bodyBg = bgOf(body) || bgOf(doc) || '';
                        const parseRgb = (str) => {
                            const m = (str || '').match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?\\)/i);
                            if (!m) return null;
                            const a = m[4] === undefined ? 1 : parseFloat(m[4]);
                            return [parseInt(m[1], 10), parseInt(m[2], 10), parseInt(m[3], 10), a];
                        };
                        const relLum = (rgb) => {
                            const lin = rgb.slice(0, 3).map((v) => {
                                const c = v / 255;
                                return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
                            });
                            return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2];
                        };
                        const resolvedBg = (el) => {
                            let cur = el;
                            while (cur && cur.nodeType === 1) {
                                const rgba = parseRgb(w.getComputedStyle(cur).backgroundColor);
                                if (rgba && rgba[3] > 0.2) return rgba;
                                cur = cur.parentElement;
                            }
                            return [255, 255, 255, 1];
                        };
                        const cta = Array.from(doc.querySelectorAll('button, a')).filter((el) => {
                            const cls = (el.className && String(el.className)) || '';
                            const txt = (el.textContent || '').trim().toLowerCase();
                            return /btn|cta|button/i.test(cls)
                                || /(get started|start|book|contact|call|quote|learn more|schedule|order|buy|request)/i.test(txt);
                        }).length;
                        const brokenImages = Array.from(doc.querySelectorAll('img')).filter((img) => {
                            const src = img.currentSrc || img.getAttribute('src') || '';
                            if (!src || src.startsWith('data:')) return false;
                            const st = w.getComputedStyle(img);
                            if (st.display === 'none' || st.visibility === 'hidden') return false;
                            return img.complete && img.naturalWidth === 0;
                        }).length;
                        const bodyFontRaw = body ? parseFloat(w.getComputedStyle(body).fontSize) : NaN;
                        const bodyFontPx = Number.isFinite(bodyFontRaw) ? Math.round(bodyFontRaw * 10) / 10 : null;
                        let lowContrastText = 0;
                        const textSample = Array.from(doc.querySelectorAll('p, a, h1, h2, h3, button, li')).slice(0, 24);
                        for (const el of textSample) {
                            if (!(el.textContent || '').trim()) continue;
                            const st = w.getComputedStyle(el);
                            if (st.display === 'none' || st.visibility === 'hidden') continue;
                            const fg = parseRgb(st.color);
                            if (!fg || fg[3] < 0.2) continue;
                            const bg = resolvedBg(el);
                            const l1 = relLum(fg);
                            const l2 = relLum(bg);
                            const ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
                            if (ratio < 4.5) lowContrastText += 1;
                        }
                        return {
                            inner_width: w.innerWidth,
                            inner_height: w.innerHeight,
                            scroll_width: doc.scrollWidth,
                            scroll_height: doc.scrollHeight,
                            horizontal_overflow: doc.scrollWidth > w.innerWidth + 1,
                            cta_count: cta,
                            tel_links: doc.querySelectorAll('a[href^="tel:"]').length,
                            mailto_links: doc.querySelectorAll('a[href^="mailto:"]').length,
                            body_bg: bodyBg,
                            broken_images: brokenImages,
                            body_font_px: bodyFontPx,
                            low_contrast_text: lowContrastText,
                        };
                    }"""
                )
            except Exception:
                probe = {}

            scroll_height = int(probe.get("scroll_height") or 0)
            full_page = scroll_height <= max_full_height

            if full_page:
                await page.screenshot(path=output_path, full_page=True)
            else:
                await page.screenshot(path=output_path, clip={"x": 0, "y": 0, "width": width, "height": height})

            return ScreenshotResult(
                url=url,
                final_url=final_url,
                width=width,
                height=height,
                full_page=full_page,
                probe=probe,
            )


def fetch_page_sync(
    url: str,
    *,
    headless: bool = True,
    timeout_ms: int = 45_000,
    wait_until: str = "networkidle",
    max_html_chars: int = 800_000,
    max_text_chars: int = 120_000,
) -> FetchResult:
    async def _run() -> FetchResult:
        async with PlaywrightFetcher(
            headless=headless,
            timeout_ms=timeout_ms,
            wait_until=wait_until,
            max_html_chars=max_html_chars,
            max_text_chars=max_text_chars,
        ) as fetcher:
            return await fetcher.fetch(url)

    return asyncio.run(_run())


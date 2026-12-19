from __future__ import annotations

"""Adaptive multi-engine execution coordinator invoked by CrawlerRouter / UniversalFetcher."""

import asyncio
from dataclasses import replace
import logging
from pathlib import Path
import time
from typing import Any, Callable, Optional
from urllib.parse import urlsplit, urlunsplit

from src.contact import ContactSignals, extract_contact_signals
from src.net.url_guard import UnsafeUrlError, validate_public_http_url
from src.scraping.adaptive_telemetry import AdaptiveExecutionResult, AdaptiveExecutionTrace
from src.scraping.agent_contract import AgentBudgets, AgentTask, AgentTaskType
from src.scraping.browser_fetch import FetchResult, _extract_visible_text
from src.scraping.crawl_profile import CrawlProfile, CrawlProfileName, resolve_crawl_profile
from src.scraping.engine_contract import CrawlRequest, CrawlResponse, FailureKind
from src.scraping.evidence_sufficiency import (
    EvidenceAssessment,
    EvidenceState,
    assess_evidence_sufficiency,
)
from src.scraping.execution_budget import SharedExecutionBudget
from src.scraping.focused_crawler import FocusedCrawler, PageRecord, compact_html_for_audit
from src.scraping.link_extractor import extract_internal_links, normalize_page_url
from src.scraping.page_cache import PageCache
from src.scraping.site_classifier import (
    SiteClassification,
    WebsiteClassificationReport,
    classify_website,
    detect_parked_or_retired_site,
    is_retired_host,
)
from src.settings import CRAWL_CACHE_DIR, CRAWL_CACHE_FILE, SEO_PAGE_HTML_MAX_CHARS

LOG = logging.getLogger("lead.adaptive_crawler")


def _to_fetch_result(response: CrawlResponse) -> FetchResult:
    det_count = 0
    raw_det = (response.provenance or {}).get("deterministic_interactions")
    if raw_det is not None:
        try:
            det_count = int(raw_det)
        except (TypeError, ValueError):
            det_count = 0
    return FetchResult(
        url=response.requested_url,
        final_url=response.final_url,
        success=bool(response.success or (response.http_status == 304 and response.failure is None)),
        status=response.http_status,
        html=response.html,
        text=response.content,
        error=response.error,
        headers=dict(response.headers) if response.headers else None,
        cookies=list(response.cookies) if response.cookies else None,
        redirects=response.redirects,
        partial=response.partial,
        failure_kind=response.failure,
        downloaded_bytes=response.downloaded_bytes,
        decompressed_bytes=response.decompressed_bytes,
        deterministic_interactions=det_count,
    )


def _select_browser_engine(
    *,
    available_engines: dict[str, frozenset[str]],
    profile: CrawlProfile,
    required_capabilities: frozenset[str],
    screenshot_requested: bool,
) -> Optional[str]:
    """Choose Playwright vs Crawl4AI deterministically from capability needs and availability."""
    if not profile.allow_browser:
        return None
    markdown_wanted = "markdown" in required_capabilities
    if markdown_wanted and not screenshot_requested and profile.allow_crawl4ai and "crawl4ai" in available_engines:
        return "crawl4ai"
    if "browser" in available_engines:
        return "browser"
    if profile.allow_crawl4ai and "crawl4ai" in available_engines and not screenshot_requested:
        return "crawl4ai"
    return None


def _response_has_header(headers: Optional[dict[str, str]], key: str) -> Optional[str]:
    if not headers:
        return None
    for k, v in headers.items():
        if str(k).lower() == key.lower():
            return str(v)
    return None


def _derive_outcome_quality(
    *,
    classification: WebsiteClassificationReport,
    failure: Optional[FailureKind],
    home_ok: bool,
    stale_cache_only: bool,
    budget_exhausted: Optional[str],
    stop_reason: str,
) -> str:
    if failure == FailureKind.POLICY_DENIED or stop_reason == "policy_denied":
        return "policy_denied"
    if (
        failure == FailureKind.ACCESS_DENIED
        or classification.classification == SiteClassification.ACCESS_RESTRICTED
        or stop_reason == "access_denied"
    ):
        return "access_denied"
    if not home_ok:
        if classification.classification == SiteClassification.TEMPORARILY_UNAVAILABLE or failure in {
            FailureKind.TRANSIENT,
            FailureKind.TIMEOUT,
            FailureKind.UNAVAILABLE,
        }:
            return "unavailable"
        if failure in {FailureKind.LIMIT_EXCEEDED} or budget_exhausted:
            return "partial"
        return "unavailable"
    if stale_cache_only:
        return "stale"
    if budget_exhausted or stop_reason in {"budget_exhausted", "duration_budget_exhausted", "byte_budget_exhausted"}:
        return "partial"
    if classification.classification in {SiteClassification.PARTIAL_OR_MALFORMED, SiteClassification.JS_DEPENDENT}:
        # If stayed on HTTP for a JS shell (e.g. Fast profile), result is partial, not complete.
        return "partial"
    return "complete"


async def run_adaptive_crawl(
    router: Any,
    *,
    url: str,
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
    agent_runner: Optional[Callable[..., Any]] = None,
    business_checker: Optional[Callable[[str, str, str], tuple[bool, Optional[str]]]] = None,
) -> AdaptiveExecutionResult:
    """Execute one seed URL through Lead-Brain's adaptive multi-engine policy."""
    resolved_profile = resolve_crawl_profile(profile)
    budget = SharedExecutionBudget(resolved_profile)
    effective_cache = cache or (
        getattr(crawler, "_cache", None) if crawler is not None else PageCache(CRAWL_CACHE_DIR, CRAWL_CACHE_FILE)
    )
    normalized_home_url = normalize_page_url(url) or url.strip()

    # Determine available engines cleanly for local or isolated-RPC topologies.
    available: dict[str, frozenset[str]] = {}
    if use_isolated_rpc:
        if isolated_engines is not None:
            available = dict(isolated_engines)
        else:
            iso_engine = router.registry._engines.get("isolated")
            last_health = getattr(iso_engine, "last_health", None)
            if isinstance(last_health, dict):
                for item in last_health.get("engines") or ():
                    if isinstance(item, dict) and item.get("available"):
                        available[str(item["engine"])] = frozenset(item.get("capabilities") or ())
            if not available:
                available["http"] = frozenset({"html", "http", "redirect_validation"})
    else:
        for h in router.registry.health():
            if h.available:
                available[h.engine] = h.capabilities

    promotion_reasons: list[str] = []
    engines_used: list[str] = []
    cache_hits = 0
    cache_stale_hits = 0
    cache_misses = 0
    revalidated_304 = 0
    det_interactions_total = 0
    markdown_output: Optional[str] = None
    stale_cache_only = False
    agent_candidates: list[dict[str, Any]] = []
    agent_contact: Optional[ContactSignals] = None
    agent_escalated = False

    def _record_engine(name: str) -> None:
        if name and name not in engines_used:
            engines_used.append(name)

    async def _dispatch_one(
        target_url: str,
        *,
        engine_name: str,
        purpose: str = "homepage",
        if_none_match: Optional[str] = None,
        if_modified_since: Optional[str] = None,
        deterministic_interaction: bool = False,
        want_screenshot: bool = False,
        count_as_page: bool = False,
    ) -> CrawlResponse:
        is_browser = engine_name in {"browser", "crawl4ai"}
        limits = budget.request_limits(is_browser=is_browser)
        dispatch_engine = "isolated" if use_isolated_rpc else engine_name
        # When talking over isolated RPC, request_engine carries the target sub-engine inside IsolatedCrawlerEngine.
        req_engine_field = engine_name if use_isolated_rpc else engine_name
        req = CrawlRequest(
            url=target_url,
            timeout_s=limits["timeout_s"],
            max_response_bytes=limits["max_response_bytes"],
            max_decompressed_bytes=limits["max_decompressed_bytes"],
            max_html_chars=limits["max_html_chars"],
            max_redirects=limits["max_redirects"],
            render_required=is_browser,
            screenshot_required=want_screenshot,
            screenshot_path=screenshot_path if want_screenshot else None,
            purpose=purpose,
            cancellation=cancellation,
            network_policy="isolated" if use_isolated_rpc else "public_http",
            required_capabilities=required_capabilities if is_browser else frozenset(),
            engine=req_engine_field,
            if_none_match=if_none_match,
            if_modified_since=if_modified_since,
            deterministic_interaction=deterministic_interaction,
        )
        async def _invoke_raw() -> CrawlResponse:
            if use_isolated_rpc:
                iso = router.registry.get("isolated")
                try:
                    await asyncio.to_thread(validate_public_http_url, target_url, resolver=router.resolver)
                except UnsafeUrlError as exc:
                    return CrawlResponse(
                        target_url, None, None, None, None, None, None, None,
                        engine_name, None, None, 0.0, failure=FailureKind.POLICY_DENIED, error=str(exc),
                    )
                remaining = max(0.05, min(req.timeout_s, budget.remaining_time_s()))
                try:
                    iso_resp = await asyncio.wait_for(iso.execute(req), timeout=remaining + 1.0)
                except asyncio.TimeoutError:
                    return CrawlResponse(
                        target_url, None, None, None, None, None, None, None,
                        engine_name, None, None, 0.0, failure=FailureKind.TIMEOUT, error="Crawl deadline exceeded",
                    )
                if iso_resp.final_url:
                    try:
                        await asyncio.to_thread(validate_public_http_url, iso_resp.final_url, resolver=router.resolver)
                    except UnsafeUrlError as exc:
                        return CrawlResponse(
                            target_url, None, None, None, None, None, None, None,
                            engine_name, None, None, iso_resp.duration_s, failure=FailureKind.POLICY_DENIED,
                            error=f"Unsafe redirect target: {exc}",
                        )
                return iso_resp
            return await router.execute(req, allow_fallback=False)

        if cancellation is None:
            resp = await _invoke_raw()
        elif cancellation.is_set():
            resp = CrawlResponse(
                target_url, None, None, None, None, None, None, None,
                engine_name, None, None, 0.0, failure=FailureKind.CANCELLED, error="Crawl cancelled",
            )
        else:
            req_task = asyncio.create_task(_invoke_raw())
            cancel_task = asyncio.create_task(cancellation.wait())
            done, _ = await asyncio.wait({req_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED)
            if cancel_task in done and req_task not in done:
                req_task.cancel()
                await asyncio.gather(req_task, return_exceptions=True)
                resp = CrawlResponse(
                    target_url, None, None, None, None, None, None, None,
                    engine_name, None, None, 0.0, failure=FailureKind.CANCELLED, error="Crawl cancelled",
                )
            else:
                cancel_task.cancel()
                await asyncio.gather(cancel_task, return_exceptions=True)
                resp = req_task.result()

        budget.record_response(resp, count_as_page=count_as_page)
        attempts_str = (resp.provenance or {}).get("attempts")
        if attempts_str and str(attempts_str).isdigit() and int(attempts_str) > 1:
            for _ in range(int(attempts_str) - 1):
                budget.record_retry()
        if want_screenshot and resp.screenshot_refs:
            budget.record_screenshot(len(resp.screenshot_refs))
        _record_engine(resp.engine or engine_name)
        return resp

    # 1. Policy check before reading cache (cached items never bypass policy).
    try:
        await asyncio.to_thread(validate_public_http_url, url, resolver=router.resolver)
    except UnsafeUrlError as exc:
        effective_cache.invalidate(normalized_home_url, workspace_id=workspace_id)
        failed_fetch = FetchResult(url, None, False, None, None, None, str(exc), failure_kind=FailureKind.POLICY_DENIED)
        diag = classify_website(failure=FailureKind.POLICY_DENIED, cache_state="miss")
        suff = assess_evidence_sufficiency(
            website_url=url, fetch_ok=False, fetch_failed=True, business_name=business_name,
            visual_required=screenshot_required and resolved_profile.allow_visual_audit,
        )
        snap = budget.snapshot()
        trace = AdaptiveExecutionTrace(
            crawl_profile=resolved_profile.name.value,
            initial_engine="http",
            website_classification=diag.classification.value,
            classification_reasons=diag.reasons,
            engine_promotion_reasons=(),
            engines_used=(),
            evidence_sufficiency=suff.to_dict(),
            cache_hits=0, cache_stale_hits=0, cache_misses=0, revalidated_304=0,
            pages_attempted=0, pages_inspected=0, failed_pages=1,
            network_transfer_bytes=0, decompressed_bytes=0,
            execution_duration_s=snap.elapsed_s,
            deterministic_interactions=0, agent_actions=0, agent_model_calls=0, agent_tokens=0,
            agent_escalated=False, agent_candidate_only=False,
            resource_limit_events=snap.resource_limit_events,
            stop_reason="policy_denied", outcome_quality="policy_denied",
        )
        return AdaptiveExecutionResult(failed_fetch, None, diag, suff, snap, trace, failure=FailureKind.POLICY_DENIED)

    if cancellation is not None and cancellation.is_set():
        cancel_fetch = FetchResult(url, None, False, None, None, None, "Crawl cancelled", failure_kind=FailureKind.CANCELLED)
        diag = classify_website(failure=FailureKind.CANCELLED, cache_state="miss")
        suff = assess_evidence_sufficiency(website_url=url, fetch_ok=False, fetch_failed=True, business_name=business_name)
        snap = budget.snapshot(reason_override="cancelled")
        trace = AdaptiveExecutionTrace(
            crawl_profile=resolved_profile.name.value,
            initial_engine="http",
            website_classification=diag.classification.value,
            classification_reasons=diag.reasons,
            engine_promotion_reasons=(), engines_used=(),
            evidence_sufficiency=suff.to_dict(),
            cache_hits=0, cache_stale_hits=0, cache_misses=0, revalidated_304=0,
            pages_attempted=0, pages_inspected=0, failed_pages=1,
            network_transfer_bytes=0, decompressed_bytes=0, execution_duration_s=snap.elapsed_s,
            deterministic_interactions=0, agent_actions=0, agent_model_calls=0, agent_tokens=0,
            agent_escalated=False, agent_candidate_only=False,
            resource_limit_events=snap.resource_limit_events,
            stop_reason="cancelled", outcome_quality="unavailable",
        )
        return AdaptiveExecutionResult(cancel_fetch, None, diag, suff, snap, trace, failure=FailureKind.CANCELLED)

    # 2. Check homepage cache freshness & optional HTTP validators.
    home_lookup = effective_cache.lookup(
        normalized_home_url,
        max_age_s=resolved_profile.cache_freshness_s,
        workspace_id=workspace_id,
    )
    home_resp: Optional[CrawlResponse] = None
    home_fetch: Optional[FetchResult] = None
    initial_engine = "http"

    if home_lookup.is_fresh and home_lookup.html and not screenshot_required and "markdown" not in required_capabilities and not render_required:
        cache_hits += 1
        _record_engine("cache")
        initial_engine = "cache"
        budget.pages_inspected += 1
        cached_headers = {
            k: v
            for k, v in (
                ("etag", home_lookup.etag),
                ("last-modified", home_lookup.last_modified),
                ("content-type", home_lookup.content_type),
            )
            if v
        }
        home_fetch = FetchResult(
            url=url,
            final_url=home_lookup.final_url or url,
            success=True,
            status=200,
            html=home_lookup.html,
            text=home_lookup.text or _extract_visible_text(home_lookup.html),
            error=None,
            headers=cached_headers or None,
            downloaded_bytes=0,
            decompressed_bytes=0,
        )
        cache_state = "hit_fresh"
    else:
        if home_lookup.status == "stale":
            cache_stale_hits += 1
            cache_state = "stale"
        else:
            cache_misses += 1
            cache_state = "miss"

        if not budget.can_run_http():
            home_fetch = FetchResult(
                url, None, False, None, None, None,
                "Execution budget exhausted before homepage fetch",
                failure_kind=FailureKind.LIMIT_EXCEEDED,
            )
            home_resp = CrawlResponse(
                url, None, None, None, None, None, None, None, "http", None, None, 0.0,
                failure=FailureKind.LIMIT_EXCEEDED, error=home_fetch.error,
            )
        else:
            home_resp = await _dispatch_one(
                url,
                engine_name="http",
                purpose="homepage",
                if_none_match=home_lookup.etag if (home_lookup.is_stale and resolved_profile.use_conditional_requests) else None,
                if_modified_since=home_lookup.last_modified if (home_lookup.is_stale and resolved_profile.use_conditional_requests) else None,
                count_as_page=True,
            )
            if home_resp.http_status == 304 and home_resp.failure is None and home_lookup.is_stale:
                revalidated_304 += 1
                effective_cache.refresh_revalidated(
                    normalized_home_url,
                    etag=_response_has_header(dict(home_resp.headers) if home_resp.headers else None, "etag") or home_lookup.etag,
                    last_modified=_response_has_header(dict(home_resp.headers) if home_resp.headers else None, "last-modified") or home_lookup.last_modified,
                    workspace_id=workspace_id,
                )
                home_fetch = FetchResult(
                    url=url,
                    final_url=home_lookup.final_url or url,
                    success=True,
                    status=304,
                    html=home_lookup.html,
                    text=home_lookup.text,
                    error=None,
                    headers=dict(home_resp.headers) if home_resp.headers else None,
                    downloaded_bytes=home_resp.downloaded_bytes,
                    decompressed_bytes=0,
                )
                cache_state = "revalidated_304"
            else:
                home_fetch = _to_fetch_result(home_resp)

                # Bounded, respectful technical recovery for non-restricted failures:
                # 1) HTTP port-80 connection error -> try HTTPS once.
                # 2) Bare apex DNS/TLS/connect error -> try www.<host> once.
                # 3) Stale directory deep-link 404 -> try origin root "/" once.
                if (
                    home_fetch is not None
                    and not home_fetch.success
                    and home_fetch.failure_kind in {FailureKind.FETCH_FAILED, FailureKind.TRANSIENT, FailureKind.POLICY_DENIED}
                    and budget.can_run_http()
                    and not is_retired_host(home_fetch.final_url or url)
                    and not detect_parked_or_retired_site(
                        url=url,
                        final_url=home_fetch.final_url,
                        http_status=home_fetch.status,
                        html=home_fetch.html,
                        visible_text=home_fetch.text,
                    )
                ):
                    parts = urlsplit(home_fetch.final_url or url)
                    recovery_url: Optional[str] = None
                    recovery_reason = ""
                    if home_fetch.status is None and parts.scheme.lower() == "http" and parts.netloc:
                        recovery_url = urlunsplit(("https", parts.netloc, parts.path or "/", parts.query, ""))
                        recovery_reason = "http_scheme_upgrade_to_https"
                    elif (
                        home_fetch.status is None
                        and parts.hostname
                        and not parts.hostname.lower().startswith("www.")
                        and "." in parts.hostname
                        and (
                            home_fetch.failure_kind in {FailureKind.FETCH_FAILED, FailureKind.TRANSIENT}
                            or "dns" in (home_fetch.error or "").lower()
                            or "egress gateway denied" in (home_fetch.error or "").lower()
                        )
                    ):
                        www_netloc = f"www.{parts.netloc}"
                        recovery_url = urlunsplit((parts.scheme or "https", www_netloc, parts.path or "/", parts.query, ""))
                        recovery_reason = "bare_apex_www_fallback"
                    elif home_fetch.status == 404 and (parts.path or "/") not in {"", "/"} and parts.netloc:
                        recovery_url = urlunsplit((parts.scheme, parts.netloc, "/", "", ""))
                        recovery_reason = "stale_deep_link_404_root_fallback"

                    if recovery_url and recovery_url != url:
                        rec_resp = await _dispatch_one(
                            recovery_url,
                            engine_name="http",
                            purpose="homepage",
                            count_as_page=True,
                        )
                        rec_fetch = _to_fetch_result(rec_resp)
                        if rec_fetch.success:
                            promotion_reasons.append(f"http_recover:{recovery_reason}")
                            home_resp = rec_resp
                            home_fetch = rec_fetch

    # 3. Classify homepage observable signals before deciding browser promotion.
    assert home_fetch is not None
    home_html = home_fetch.html or ""
    final_home = home_fetch.final_url or url
    home_contact = extract_contact_signals(home_html, final_home, page_label="HOME") if home_html else ContactSignals()
    home_links = extract_internal_links(home_html, final_home) if home_html else []
    missing_core = not (home_contact.email or home_contact.phone)

    diag = classify_website(
        url=url,
        final_url=final_home,
        http_status=home_fetch.status,
        failure=home_fetch.failure_kind,
        content_type=(home_resp.content_type if home_resp else None),
        headers=home_fetch.headers,
        html=home_html,
        visible_text=home_fetch.text,
        partial=home_fetch.partial,
        has_json_ld=bool(home_contact.address or home_contact.postal_code or home_contact.owner_name),
        has_contact_info=bool(home_contact.email or home_contact.phone or home_contact.facebook_url or home_contact.contact_page_url),
        internal_link_count=len(home_links),
        render_required=render_required,
        markdown_requested="markdown" in required_capabilities,
        screenshot_requested=screenshot_required and resolved_profile.allow_visual_audit,
        has_missing_target_evidence=missing_core,
        cache_state=cache_state,
    )

    # 3b. Early website-to-business mismatch check before wasting browser/subpage budget.
    if home_fetch.success and home_html and business_checker is not None:
        matched, mismatch_reason = business_checker(final_home, home_html, home_fetch.text or "")
        if not matched:
            home_fetch = replace(
                home_fetch,
                success=False,
                html=None,
                text=None,
                error=mismatch_reason or "Listed website appears unrelated to this business",
                failure_kind=FailureKind.FETCH_FAILED,
            )
            home_html = ""
            home_contact = ContactSignals()
            home_links = []
            diag = WebsiteClassificationReport(
                classification=SiteClassification.PARTIAL_OR_MALFORMED,
                reasons=(f"business_mismatch:{home_fetch.error}",),
                recommended_action="stop_mismatched",
                has_js_framework_hint=diag.has_js_framework_hint,
                has_meaningful_content=False,
                has_json_ld=diag.has_json_ld,
                has_structured_metadata=diag.has_structured_metadata,
                has_contact_info=False,
                has_interactive_controls=False,
                internal_link_count=0,
                cache_state=cache_state,
            )

    # 4. Conditional Playwright / Crawl4AI promotion only when classification justifies it.
    # For SSR pages that already have meaningful text and internal links (e.g. /contact),
    # inspect subpages over HTTP before paying for Chromium on optional interactive hints.
    defer_interaction_to_subpages = (
        diag.classification == SiteClassification.INTERACTION_REQUIRED
        and home_fetch.success
        and diag.has_meaningful_content
        and len(home_links) > 0
        and not no_crawl
        and resolved_profile.max_pages > 1
        and not render_required
        and not (screenshot_required and resolved_profile.allow_visual_audit)
    )
    needs_browser = (
        diag.recommended_action in {
            "escalate_browser",
            "escalate_crawl4ai",
            "consider_agent",
        }
        and not defer_interaction_to_subpages
    )
    if needs_browser and budget.can_run_browser():
        target_browser = _select_browser_engine(
            available_engines=available,
            profile=resolved_profile,
            required_capabilities=required_capabilities,
            screenshot_requested=screenshot_required and resolved_profile.allow_visual_audit,
        )
        if target_browser is not None:
            prev_home_resp = home_resp
            prev_home_fetch = home_fetch
            prev_diag = diag
            want_det = (
                resolved_profile.allow_deterministic_interaction
                and diag.has_interactive_controls
                and missing_core
            )
            reason = f"http->{target_browser}:{diag.reasons[0] if diag.reasons else diag.classification.value}"
            promotion_reasons.append(reason)
            budget.record_promotion(reason)
            browser_resp = await _dispatch_one(
                url,
                engine_name=target_browser,
                purpose="homepage",
                deterministic_interaction=want_det and target_browser == "browser",
                want_screenshot=screenshot_required and resolved_profile.allow_visual_audit and target_browser == "browser",
                count_as_page=not home_fetch.success,
            )
            if browser_resp.markdown:
                markdown_output = browser_resp.markdown
            browser_fetch = _to_fetch_result(browser_resp)
            det_interactions_total += browser_fetch.deterministic_interactions
            # If HTTP already yielded substantial SSR HTML and browser promotion was only
            # for optional interactive contact lookup, preserve the valid HTTP homepage
            # rather than failing the whole site on a browser timeout or asset limit.
            keep_http_fallback = (
                not browser_fetch.success
                and prev_home_fetch.success
                and prev_diag.classification == SiteClassification.INTERACTION_REQUIRED
                and prev_diag.has_meaningful_content
                and browser_fetch.failure_kind in {
                    FailureKind.TIMEOUT,
                    FailureKind.TRANSIENT,
                    FailureKind.UNAVAILABLE,
                    FailureKind.LIMIT_EXCEEDED,
                    FailureKind.FETCH_FAILED,
                }
            )
            if keep_http_fallback:
                home_resp = prev_home_resp
                home_fetch = prev_home_fetch
                diag = replace(prev_diag, classification=SiteClassification.STATIC_SERVER_RENDERED, recommended_action="stay_http")
                budget.record_limit_event("browser_promotion_timeout_kept_http")
            else:
                home_resp = browser_resp
                home_fetch = browser_fetch
                home_html = home_fetch.html or ""
                final_home = home_fetch.final_url or url
                home_contact = extract_contact_signals(home_html, final_home, page_label="HOME") if home_html else ContactSignals()
                home_links = extract_internal_links(home_html, final_home) if home_html else []
                missing_core = not (home_contact.email or home_contact.phone)
                diag = classify_website(
                    url=url,
                    final_url=final_home,
                    http_status=home_fetch.status,
                    failure=home_fetch.failure_kind,
                    content_type=browser_resp.content_type,
                    headers=home_fetch.headers,
                    html=home_html,
                    visible_text=home_fetch.text,
                    partial=home_fetch.partial,
                    has_json_ld=bool(home_contact.address or home_contact.postal_code or home_contact.owner_name),
                    has_contact_info=bool(home_contact.email or home_contact.phone or home_contact.facebook_url or home_contact.contact_page_url),
                    internal_link_count=len(home_links),
                    render_required=False,
                    markdown_requested=False,
                    screenshot_requested=False,
                    has_missing_target_evidence=missing_core,
                    cache_state=cache_state,
                )
        else:
            budget.record_limit_event("browser_engine_unavailable")

    if diag.recommended_action == "stop_parked":
        parked_reason = (
            detect_parked_or_retired_site(
                url=url,
                final_url=final_home,
                http_status=home_fetch.status,
                html=home_html,
                visible_text=home_fetch.text,
            )
            or "Domain parked or expired"
        )
        home_fetch = replace(
            home_fetch,
            success=False,
            html=None,
            text=None,
            error=parked_reason,
            failure_kind=FailureKind.FETCH_FAILED,
        )
        home_html = ""
        home_contact = ContactSignals()
        home_links = []

    # Cache fresh successful live homepage observation (never overwrite fresh cache hits with empty headers).
    bounded_home_html = compact_html_for_audit(home_html, max_chars=SEO_PAGE_HTML_MAX_CHARS) if home_html else ""
    if home_fetch.success and not home_fetch.partial and home_html and home_fetch.status not in {304} and cache_state != "hit_fresh":
        effective_cache.put(
            normalized_home_url,
            (home_fetch.text or _extract_visible_text(home_html))[:resolved_profile.max_html_chars],
            html=bounded_home_html,
            etag=_response_has_header(home_fetch.headers, "etag"),
            last_modified=_response_has_header(home_fetch.headers, "last-modified"),
            final_url=final_home,
            http_status=home_fetch.status,
            content_type=(home_resp.content_type if home_resp else None),
            workspace_id=workspace_id,
            ok=True,
            partial=False,
        )

    # Assess sufficiency on homepage before inspecting internal links.
    home_record = PageRecord(
        url=final_home,
        label="HOME",
        title="",
        text=(home_fetch.text or _extract_visible_text(home_html)) if home_html else "",
        html=bounded_home_html,
        contact=home_contact,
    ) if home_fetch.success and home_html else None

    initial_suff = assess_evidence_sufficiency(
        website_url=final_home,
        fetch_ok=home_fetch.success,
        fetch_failed=not home_fetch.success,
        business_name=business_name,
        pages=(home_record,) if home_record else (),
        contact=home_contact,
        internal_links_available=len(home_links),
        unvisited_priority_links=len(home_links),
        visual_required=screenshot_required and resolved_profile.allow_visual_audit,
        stale_cache_only=stale_cache_only,
    )

    # 5. Adaptive internal multi-page crawl (shared cumulative budget).
    crawl_result = None
    if home_fetch.failure_kind == FailureKind.CANCELLED or (cancellation is not None and cancellation.is_set()):
        stop_reason = "cancelled"
    elif diag.classification in {
        SiteClassification.ACCESS_RESTRICTED,
        SiteClassification.TEMPORARILY_UNAVAILABLE,
        SiteClassification.PARTIAL_OR_MALFORMED,
    }:
        stop_reason = diag.recommended_action
    else:
        stop_reason = "completed"

    if (
        not no_crawl
        and home_fetch.success
        and resolved_profile.max_pages > 1
        and budget.remaining_pages() > 0
        and diag.classification not in {SiteClassification.ACCESS_RESTRICTED, SiteClassification.TEMPORARILY_UNAVAILABLE}
    ):
        async def _adaptive_page_fetch(
            page_url: str,
            *,
            if_none_match: Optional[str] = None,
            if_modified_since: Optional[str] = None,
        ) -> FetchResult:
            if cancellation is not None and cancellation.is_set():
                return FetchResult(page_url, None, False, None, None, None, "Crawl cancelled", failure_kind=FailureKind.CANCELLED)
            if budget.exhausted_reason() or not budget.can_run_http():
                return FetchResult(page_url, None, False, None, None, None, "Execution budget exhausted", failure_kind=FailureKind.LIMIT_EXCEEDED)

            resp = await _dispatch_one(
                page_url,
                engine_name="http",
                purpose="internal_page",
                if_none_match=if_none_match,
                if_modified_since=if_modified_since,
                count_as_page=True,
            )
            fr = _to_fetch_result(resp)
            if fr.status == 304 and fr.success:
                return fr
            sub_html = fr.html or ""
            sub_contact = extract_contact_signals(sub_html, page_url, page_label="SUBPAGE") if sub_html else ContactSignals()
            sub_missing = not (sub_contact.email or sub_contact.phone or home_contact.email or home_contact.phone)
            sub_diag = classify_website(
                http_status=fr.status,
                failure=fr.failure_kind,
                content_type=resp.content_type,
                headers=fr.headers,
                html=sub_html,
                visible_text=fr.text,
                partial=fr.partial,
                has_json_ld=bool(sub_contact.address or sub_contact.postal_code or sub_contact.owner_name),
                has_contact_info=bool(sub_contact.email or sub_contact.phone or sub_contact.contact_page_url),
                has_missing_target_evidence=sub_missing,
            )
            sub_needs_browser = (
                sub_diag.recommended_action in {"escalate_browser", "escalate_crawl4ai", "consider_agent"}
                and not (
                    sub_diag.classification == SiteClassification.INTERACTION_REQUIRED
                    and fr.success
                    and sub_diag.has_meaningful_content
                )
            )
            if sub_needs_browser and budget.can_run_browser():
                sub_browser = _select_browser_engine(
                    available_engines=available,
                    profile=resolved_profile,
                    required_capabilities=required_capabilities,
                    screenshot_requested=False,
                )
                if sub_browser is not None:
                    promotion_reasons.append(f"internal->{sub_browser}:{sub_diag.classification.value}")
                    budget.record_promotion(f"internal->{sub_browser}")
                    br_resp = await _dispatch_one(
                        page_url,
                        engine_name=sub_browser,
                        purpose="internal_page",
                        deterministic_interaction=resolved_profile.allow_deterministic_interaction and sub_diag.has_interactive_controls and sub_browser == "browser",
                        count_as_page=not fr.success,
                    )
                    br_fr = _to_fetch_result(br_resp)
                    nonlocal det_interactions_total
                    det_interactions_total += br_fr.deterministic_interactions
                    if not br_fr.success and fr.success and sub_diag.has_meaningful_content:
                        budget.record_limit_event("subpage_browser_failed_kept_http")
                        return fr
                    return br_fr
            return fr

        active_crawler = crawler or FocusedCrawler(
            max_pages=resolved_profile.max_pages,
            cache=effective_cache,
            cache_ttl_s=resolved_profile.cache_freshness_s,
            workspace_id=workspace_id,
            stop_when_sufficient=resolved_profile.stop_when_sufficient,
            conditional_requests=resolved_profile.use_conditional_requests,
        )
        crawl_result = await active_crawler.crawl(
            None,
            url,
            home_fetch=home_fetch,
            budget=budget,
            cancellation=cancellation,
            missing_categories=initial_suff.recommended_page_categories,
            stop_when_sufficient=resolved_profile.stop_when_sufficient,
            cache_ttl_s=resolved_profile.cache_freshness_s,
            workspace_id=workspace_id,
            conditional_requests=resolved_profile.use_conditional_requests,
            security_validator=lambda u: validate_public_http_url(u, resolver=router.resolver),
            fetch_page_fn=_adaptive_page_fetch,
            budget_tracked_by_fetcher=True,
            home_from_cache=(cache_state == "hit_fresh"),
        )
        if crawl_result.metadata is not None:
            cache_hits += crawl_result.metadata.cache_hits
            cache_stale_hits += crawl_result.metadata.cache_stale_hits
            cache_misses += crawl_result.metadata.cache_misses
            revalidated_304 += crawl_result.metadata.revalidated_304
            stop_reason = crawl_result.metadata.stop_reason

    final_pages = crawl_result.pages if (crawl_result and crawl_result.ok) else ((home_record,) if home_record else ())
    final_contact = (
        crawl_result.contact_signals
        if (crawl_result and crawl_result.ok)
        else home_contact
    )
    post_crawl_suff = assess_evidence_sufficiency(
        website_url=final_home,
        fetch_ok=home_fetch.success,
        fetch_failed=not home_fetch.success,
        business_name=business_name,
        pages=final_pages,
        contact=final_contact,
        internal_links_available=len(home_links),
        visual_required=screenshot_required and resolved_profile.allow_visual_audit,
        stale_cache_only=stale_cache_only,
    )

    # 6. Targeted Browser Use escalation ONLY when deterministic render/interaction + crawl still miss required evidence.
    need_agent_target = post_crawl_suff.agent_observation_target
    already_scrolled_with_contacts = (
        need_agent_target == "services"
        and det_interactions_total > 0
        and post_crawl_suff.email == EvidenceState.OBSERVED
        and post_crawl_suff.phone == EvidenceState.OBSERVED
    )
    if (
        home_fetch.success
        and not post_crawl_suff.overall_sufficient
        and need_agent_target is not None
        and not already_scrolled_with_contacts
        and budget.can_run_agent()
        and (diag.has_interactive_controls or post_crawl_suff.email == EvidenceState.NOT_OBSERVED or post_crawl_suff.phone == EvidenceState.NOT_OBSERVED)
        and diag.classification not in {SiteClassification.ACCESS_RESTRICTED, SiteClassification.TEMPORARILY_UNAVAILABLE}
        and (cancellation is None or not cancellation.is_set())
    ):
        task_type = (
            AgentTaskType.SERVICES
            if need_agent_target == "services"
            else (
                AgentTaskType.CONTACT
                if need_agent_target in {"email", "phone"}
                else AgentTaskType.OBSERVATION
            )
        )
        obs_key = need_agent_target if task_type == AgentTaskType.OBSERVATION else None
        rem_time = max(1.0, min(45.0, budget.remaining_time_s()))
        rem_bytes = max(50_000, min(4_000_000, budget.remaining_bytes()))
        agent_budgets = AgentBudgets(
            actions=max(1, min(12, resolved_profile.max_agent_actions - budget.agent_actions)),
            model_calls=max(1, min(12, resolved_profile.max_agent_model_calls - budget.model_calls)),
            seconds=rem_time,
            pages=max(1, min(5, max(1, budget.remaining_pages() or 1))),
            network_bytes=rem_bytes,
            response_bytes=min(1_000_000, resolved_profile.max_response_bytes, rem_bytes),
            tokens=max(256, min(48_000, resolved_profile.max_agent_tokens - budget.model_tokens)),
        )
        task = AgentTask(
            url=final_home,
            task_type=task_type,
            workspace_id=workspace_id or "adaptive-local",
            budgets=agent_budgets,
            observation_key=obs_key,
        )
        runner = agent_runner
        if runner is None and use_isolated_rpc and "browser_use" in available:
            from src.scraping.agent_client import run_agent_task
            async def _iso_agent_runner(ag_task: AgentTask) -> dict[str, Any]:
                return await run_agent_task(ag_task)
            runner = _iso_agent_runner
        if runner is not None:
            promotion_reasons.append(f"escalate->browser_use:{need_agent_target}")
            budget.record_promotion(f"browser_use:{need_agent_target}")
            try:
                res = await runner(task)
                agent_escalated = True
                _record_engine("browser_use")
                budget.record_agent(res)
                if res.get("status") == "completed" and not res.get("partial") and res.get("evidence"):
                    merged_agent_sigs: list[ContactSignals] = []
                    for page in res.get("evidence", []):
                        raw_html = str(page.get("html") or "")
                        page_url = str(page.get("url") or final_home)
                        sigs = extract_contact_signals(raw_html, page_url)
                        merged_agent_sigs.append(sigs)
                        agent_candidates.append(
                            {
                                "url": page_url,
                                "observed_at": page.get("observed_at"),
                                "candidate": True,
                                "publication_eligible": False,
                                "phone": sigs.phone,
                                "email": sigs.email,
                            }
                        )
                    if merged_agent_sigs:
                        from src.contact.schema import merge_contact_signals
                        agent_contact = merge_contact_signals(merged_agent_sigs)
                elif res.get("failure"):
                    budget.record_limit_event(f"agent:{res['failure']}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # If local inference is unavailable, keep non-agent intelligence cleanly without paid API fallback.
                budget.record_limit_event(f"agent_unavailable:{type(exc).__name__}")
        else:
            budget.record_limit_event("agent_runner_unavailable")

    snap = budget.snapshot()
    failure_out = home_fetch.failure_kind if not home_fetch.success else None
    quality = _derive_outcome_quality(
        classification=diag,
        failure=failure_out,
        home_ok=home_fetch.success,
        stale_cache_only=stale_cache_only,
        budget_exhausted=snap.exhausted_reason,
        stop_reason=stop_reason,
    )
    pages_attempted = (
        crawl_result.metadata.attempted_pages
        if (crawl_result and crawl_result.metadata is not None)
        else (1 if snap.http_requests + snap.browser_navigations > 0 else 0)
    )
    failed_pages = (
        crawl_result.metadata.failed_pages
        if (crawl_result and crawl_result.metadata is not None)
        else (0 if home_fetch.success else 1)
    )
    trace = AdaptiveExecutionTrace(
        crawl_profile=resolved_profile.name.value,
        initial_engine=initial_engine,
        website_classification=diag.classification.value,
        classification_reasons=diag.reasons,
        engine_promotion_reasons=tuple(promotion_reasons),
        engines_used=tuple(engines_used),
        evidence_sufficiency=post_crawl_suff.to_dict(),
        cache_hits=cache_hits,
        cache_stale_hits=cache_stale_hits,
        cache_misses=cache_misses,
        revalidated_304=revalidated_304,
        pages_attempted=pages_attempted,
        pages_inspected=snap.pages_inspected,
        failed_pages=failed_pages,
        network_transfer_bytes=snap.downloaded_bytes,
        decompressed_bytes=snap.decompressed_bytes,
        execution_duration_s=snap.elapsed_s,
        deterministic_interactions=det_interactions_total,
        agent_actions=snap.agent_actions,
        agent_model_calls=snap.model_calls,
        agent_tokens=snap.model_tokens,
        agent_escalated=agent_escalated,
        agent_candidate_only=True if agent_candidates else False,
        resource_limit_events=snap.resource_limit_events,
        stop_reason=stop_reason,
        outcome_quality=quality,
    )
    return AdaptiveExecutionResult(
        home_fetch=home_fetch,
        crawl=crawl_result,
        classification=diag,
        sufficiency=post_crawl_suff,
        budget=snap,
        trace=trace,
        agent_candidates=tuple(agent_candidates),
        agent_contact_signals=agent_contact,
        markdown=markdown_output,
        failure=failure_out,
    )

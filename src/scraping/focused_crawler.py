from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import re
import time
from typing import Any, Callable, Optional, Sequence

from src.contact import ContactSignals, extract_contact_signals, merge_contact_signals
from src.net.url_guard import UnsafeUrlError, validate_public_http_url
from src.scraping.browser_fetch import FetchResult
from src.scraping.content_extractor import extract_contact_clues, parse_page
from src.scraping.content_merger import Section, merge_sections, trim_text
from src.scraping.engine_contract import FailureKind
from src.scraping.evidence_sufficiency import assess_evidence_sufficiency
from src.scraping.execution_budget import SharedExecutionBudget
from src.scraping.link_extractor import Link, extract_internal_links, normalize_page_url
from src.scraping.page_cache import PageCache, content_hash
from src.scraping.page_ranker import (
    find_contact_links,
    label_for_link,
    select_pages,
    select_pages_adaptive,
)
from src.settings import (
    CRAWL_CACHE_CONDITIONAL_REQUESTS,
    CRAWL_CACHE_DIR,
    CRAWL_CACHE_FILE,
    CRAWL_CACHE_FRESHNESS_SECONDS,
    MAX_CRAWL_DEPTH,
    MAX_CRAWL_PAGES,
    MAX_PAGE_CHARACTERS,
    SEO_PAGE_HTML_MAX_CHARS,
)

logger = logging.getLogger("lead.crawl")


@dataclass(frozen=True)
class CrawlMetadata:
    visited_pages: int  # pages fetched over the network (homepage included)
    selected_pages: int  # extra pages chosen by the ranker
    skipped_pages: int  # links filtered as boilerplate / low priority
    page_count: int  # pages included in the merged document
    failed_pages: int  # selected pages that could not be fetched
    total_characters: int  # characters in the merged document
    crawl_duration: float  # seconds
    cached_pages: int  # pages reused from the page cache without a fetch
    content_hash: str  # sha256 of the merged document
    attempted_pages: int = 0
    cache_hits: int = 0
    cache_stale_hits: int = 0
    cache_misses: int = 0
    revalidated_304: int = 0
    stop_reason: str = "completed"
    attempted_urls: tuple[str, ...] = ()
    failed_urls: tuple[str, ...] = ()
    downloaded_bytes: int = 0


@dataclass(frozen=True)
class PageRecord:
    url: str
    label: str
    title: str
    text: str
    html: str = ""
    contact: ContactSignals = ContactSignals()
    from_cache: bool = False
    cache_status: str = "fetched"
    observed_at: Optional[str] = None
    fetched_at: Optional[str] = None


@dataclass(frozen=True)
class CrawlResult:
    url: str
    ok: bool
    error: Optional[str]
    merged_text: str
    contact_clues: tuple[str, ...]
    pages: tuple[PageRecord, ...]
    content_hash: str
    metadata: Optional[CrawlMetadata]
    contact_signals: ContactSignals = ContactSignals()
    stop_reason: str = "completed"

    def __bool__(self) -> bool:
        return self.ok


def _empty_crawl(url: str, error: str, *, stop_reason: str = "homepage_failed") -> CrawlResult:
    return CrawlResult(
        url=url,
        ok=False,
        error=error,
        merged_text="",
        contact_clues=(),
        pages=(),
        content_hash="",
        metadata=None,
        contact_signals=ContactSignals(),
        stop_reason=stop_reason,
    )


def _header_value(headers: Optional[dict[str, str]], key: str) -> Optional[str]:
    if not headers:
        return None
    for k, v in headers.items():
        if str(k).lower() == key.lower():
            return str(v)
    return None


_NON_LD_SCRIPT_RE = re.compile(
    r"<script\b(?![^>]*\btype\s*=\s*['\"]?application/ld\+json\b)[^>]*>.*?</script>",
    re.I | re.S,
)
_STYLE_BLOCK_RE = re.compile(r"<style\b[^>]*>.*?</style>", re.I | re.S)
_SVG_BLOCK_RE = re.compile(r"<svg\b[^>]*>.*?</svg>", re.I | re.S)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


def compact_html_for_audit(html: str, *, max_chars: int = SEO_PAGE_HTML_MAX_CHARS) -> str:
    """Bound raw HTML for SEO/contact storage while keeping <head>, JSON-LD, and <body> intact.

    Large CMS pages (Elementor/WP/Angular) often carry >150 KB of inline CSS/JS
    before <body>. Stripping non-JSON-LD <script>, <style>, <svg>, and comments
    only when the document exceeds ``max_chars`` prevents silently truncating
    visible body content and headings.
    """
    raw = html or ""
    if len(raw) <= max_chars:
        return raw
    compacted = _STYLE_BLOCK_RE.sub("", raw)
    compacted = _NON_LD_SCRIPT_RE.sub("", compacted)
    compacted = _SVG_BLOCK_RE.sub("", compacted)
    compacted = _HTML_COMMENT_RE.sub("", compacted)
    if len(compacted) <= max_chars:
        return compacted
    return compacted[:max_chars]


class FocusedCrawler:
    """Audits only the most relevant pages of a single business website.

    Exact homepage + at most ``max_pages - 1`` ranked internal pages, never
    recursing. Deterministic rules choose the pages, with workspace-aware
    cache freshness, conditional HTTP revalidation, shared budgets, and
    early stopping when evidence suffices.
    """

    def __init__(
        self,
        *,
        max_pages: int = MAX_CRAWL_PAGES,
        max_depth: int = MAX_CRAWL_DEPTH,
        max_page_characters: int = MAX_PAGE_CHARACTERS,
        cache: Optional[PageCache] = None,
        cache_ttl_s: Optional[float] = CRAWL_CACHE_FRESHNESS_SECONDS,
        workspace_id: Optional[str] = None,
        stop_when_sufficient: bool = False,
        conditional_requests: bool = CRAWL_CACHE_CONDITIONAL_REQUESTS,
    ) -> None:
        self._max_pages = max(1, int(max_pages))
        self._max_depth = max(1, int(max_depth))
        self._max_page_characters = max(1, int(max_page_characters))
        self._cache = cache or PageCache(CRAWL_CACHE_DIR, CRAWL_CACHE_FILE)
        self._cache_ttl_s = cache_ttl_s
        self._workspace_id = workspace_id
        self._stop_when_sufficient = bool(stop_when_sufficient)
        self._conditional_requests = bool(conditional_requests)

    async def crawl(
        self,
        fetcher: Any,
        home_url: str,
        *,
        home_fetch: Optional[FetchResult] = None,
        budget: Optional[SharedExecutionBudget] = None,
        cancellation: Optional[asyncio.Event] = None,
        missing_categories: Sequence[str] = (),
        stop_when_sufficient: Optional[bool] = None,
        cache_ttl_s: Optional[float] = None,
        workspace_id: Optional[str] = None,
        conditional_requests: Optional[bool] = None,
        security_validator: Optional[Callable[[str], Any]] = None,
        fetch_page_fn: Optional[Callable[..., Any]] = None,
        budget_tracked_by_fetcher: bool = False,
        home_from_cache: bool = False,
    ) -> CrawlResult:
        started = time.monotonic()
        home_url = (home_url or "").strip()
        if cancellation is not None and cancellation.is_set():
            return _empty_crawl(home_url, "Crawl cancelled", stop_reason="cancelled")

        resolved_stop = self._stop_when_sufficient if stop_when_sufficient is None else bool(stop_when_sufficient)
        resolved_ttl = self._cache_ttl_s if cache_ttl_s is None else cache_ttl_s
        resolved_ws = self._workspace_id if workspace_id is None else workspace_id
        resolved_cond = self._conditional_requests if conditional_requests is None else bool(conditional_requests)

        home_fetch = home_fetch or await fetcher.fetch(home_url)
        if home_fetch is None or not home_fetch.success:
            logger.warning("Homepage failed to load: %s — %s", home_url, getattr(home_fetch, "error", "None returned"))
            fk = getattr(home_fetch, "failure_kind", None)
            reason = fk.value if fk is not None else "homepage_failed"
            return _empty_crawl(home_url, getattr(home_fetch, "error", None) or "Homepage failed", stop_reason=reason)

        final_home_url = home_fetch.final_url or home_url
        logger.info("Homepage loaded: %s", final_home_url)
        home_html = home_fetch.html or ""

        links = extract_internal_links(home_html, final_home_url)
        logger.info("Found %d internal links", len(links))

        effective_max_pages = (
            min(self._max_pages, budget.profile.max_pages)
            if budget is not None
            else self._max_pages
        )
        ranked_pages = max(0, effective_max_pages - 1)
        if missing_categories:
            selection = select_pages_adaptive(
                links, max_pages=ranked_pages, missing_categories=tuple(missing_categories)
            )
        else:
            selection = select_pages(links, max_pages=ranked_pages)
        selected = list(self._exclude_homepage(selection.selected, final_home_url))

        # Preserve the guaranteed reserved contact-page slot first.
        contact_links = self._exclude_homepage(find_contact_links(links), final_home_url)
        contact_link = contact_links[0] if contact_links else None
        contact_url: Optional[str] = None
        if contact_link is not None and effective_max_pages > 1 and ranked_pages > 0:
            if contact_link.url not in {link.url for link in selected}:
                if len(selected) >= ranked_pages:
                    selected.pop()
                selected.append(contact_link)
            selected = [link for link in selected if link.url != contact_link.url]
            selected.insert(0, contact_link)
            contact_url = contact_link.url
        logger.info("Ranked links")
        logger.info("Selected: %s", ", ".join(label_for_link(l) for l in selected) or "(none)")

        home_contact = extract_contact_signals(home_html, final_home_url, page_label="HOME")
        home_content = parse_page(home_html, final_home_url)

        sections: list[Section] = []
        records: list[PageRecord] = []
        clues = list(extract_contact_clues(home_html, final_home_url))

        visited = 0
        cached_pages = 0
        cache_hits = 0
        cache_stale_hits = 0
        cache_misses = 0
        revalidated_304 = 0
        attempted_urls: list[str] = [final_home_url]
        failed: list[str] = []
        total_dl_bytes = int(getattr(home_fetch, "downloaded_bytes", None) or 0)
        stop_reason = "completed"

        if home_content.text.strip():
            home_text = trim_text(home_content.text, max_chars=self._max_page_characters)
            sections.append(Section(label="HOME", url=final_home_url, text=home_text))
            records.append(
                PageRecord(
                    url=final_home_url,
                    label="HOME",
                    title=home_content.title,
                    text=home_text,
                    html=self._bounded_html(home_html),
                    contact=home_contact,
                    from_cache=home_from_cache,
                    cache_status="cached" if home_from_cache else "fetched",
                )
            )
            # Store homepage observation only when fetched live (never overwrite fresh/revalidated cache timestamps or ETags).
            if not home_from_cache and getattr(home_fetch, "status", None) != 304:
                self._cache.put(
                    normalize_page_url(final_home_url) or final_home_url,
                    home_text,
                    html=self._bounded_html(home_html),
                    etag=_header_value(getattr(home_fetch, "headers", None), "etag"),
                    last_modified=_header_value(getattr(home_fetch, "headers", None), "last-modified"),
                    final_url=final_home_url,
                    http_status=getattr(home_fetch, "status", None),
                    content_type=_header_value(getattr(home_fetch, "headers", None), "content-type"),
                    workspace_id=resolved_ws,
                    ok=True,
                    partial=bool(getattr(home_fetch, "partial", False)),
                )

        def _sufficiency_now() -> bool:
            merged_contact = merge_contact_signals(record.contact for record in records)
            assessment = assess_evidence_sufficiency(
                website_url=final_home_url,
                fetch_ok=True,
                pages=records,
                contact=merged_contact,
                internal_links_available=len(links),
                unvisited_priority_links=max(0, len(selected) - max(0, len(records) - 1)),
            )
            return assessment.overall_sufficient

        if resolved_stop and records and _sufficiency_now():
            stop_reason = "evidence_sufficient"
            selected = []

        consecutive_no_evidence = 0

        for link in selected:
            if cancellation is not None and cancellation.is_set():
                stop_reason = "cancelled"
                break
            if budget is not None:
                budget_err = budget.exhausted_reason()
                if budget_err:
                    stop_reason = budget_err
                    break
            if len(records) >= effective_max_pages:
                stop_reason = "page_budget_exhausted"
                break

            label = label_for_link(link)
            lookup = self._cache.lookup(
                link.url,
                max_age_s=resolved_ttl,
                workspace_id=resolved_ws,
            )

            # Cached content must never bypass current URL/security policy.
            try:
                if security_validator is not None:
                    security_validator(link.url)
                else:
                    validate_public_http_url(link.url, resolve_dns=False)
            except (UnsafeUrlError, ValueError) as exc:
                self._cache.invalidate(link.url, workspace_id=resolved_ws)
                failed.append(link.url)
                stop_reason = "policy_denied"
                logger.warning("Cached/selected link rejected by security policy: %s (%s)", link.url, exc)
                break

            page_title = ""
            page_url = link.url
            page_html = ""
            page_text = ""
            page_contact = ContactSignals()
            from_cache = False
            cache_state = lookup.status
            obs_at = lookup.observed_at
            fetched_at = lookup.fetched_at

            if lookup.is_fresh:
                cached_pages += 1
                cache_hits += 1
                page_text = lookup.text or ""
                page_url = lookup.final_url or link.url
                page_html = lookup.html or ""
                page_contact = (
                    extract_contact_signals(page_html, page_url, page_label=label)
                    if page_html
                    else ContactSignals()
                )
                clues.extend(extract_contact_clues(page_text, link.url))
                from_cache = True
            else:
                if lookup.status == "stale":
                    cache_stale_hits += 1
                else:
                    cache_misses += 1

                target_url = getattr(link, "fetch_url", "") or link.url
                attempted_urls.append(link.url)
                if_none_match = lookup.etag if (lookup.is_stale and resolved_cond) else None
                if_modified_since = lookup.last_modified if (lookup.is_stale and resolved_cond) else None

                if fetch_page_fn is not None:
                    page_fetch = await fetch_page_fn(
                        target_url,
                        if_none_match=if_none_match,
                        if_modified_since=if_modified_since,
                    )
                else:
                    cond_fn = getattr(fetcher, "fetch_conditional", None)
                    if callable(cond_fn) and (if_none_match or if_modified_since):
                        page_fetch = await cond_fn(
                            target_url,
                            if_none_match=if_none_match,
                            if_modified_since=if_modified_since,
                        )
                    else:
                        fast_fn = getattr(fetcher, "fetch_fast", None)
                        page_fetch = (
                            await fast_fn(target_url)
                            if callable(fast_fn)
                            else await fetcher.fetch(target_url)
                        )

                if page_fetch is None:
                    failed.append(link.url)
                    logger.warning("Page returned empty/None result: %s", link.url)
                    continue
                dl_chunk = int(getattr(page_fetch, "downloaded_bytes", None) or 0)
                if dl_chunk > 0:
                    total_dl_bytes += dl_chunk
                if budget is not None and not budget_tracked_by_fetcher:
                    budget.record_fetch_result(page_fetch, is_browser=False, count_as_page=bool(page_fetch.success))

                if getattr(page_fetch, "status", None) == 304 and getattr(page_fetch, "success", False) and lookup.is_stale:
                    revalidated_304 += 1
                    cached_pages += 1
                    visited += 1
                    resp_headers = getattr(page_fetch, "headers", None)
                    self._cache.refresh_revalidated(
                        link.url,
                        etag=_header_value(resp_headers, "etag") or lookup.etag,
                        last_modified=_header_value(resp_headers, "last-modified") or lookup.last_modified,
                        workspace_id=resolved_ws,
                    )
                    page_text = lookup.text or ""
                    page_html = lookup.html or ""
                    page_url = lookup.final_url or link.url
                    page_contact = (
                        extract_contact_signals(page_html, page_url, page_label=label)
                        if page_html
                        else ContactSignals()
                    )
                    clues.extend(extract_contact_clues(page_text, link.url))
                    from_cache = True
                    cache_state = "revalidated_304"
                elif not page_fetch.success:
                    failed.append(link.url)
                    logger.warning("Page failed to load: %s — %s", link.url, page_fetch.error)
                    fk = getattr(page_fetch, "failure_kind", None)
                    if fk in {FailureKind.POLICY_DENIED, FailureKind.ACCESS_DENIED}:
                        if fk == FailureKind.POLICY_DENIED:
                            self._cache.invalidate(link.url, workspace_id=resolved_ws)
                        stop_reason = fk.value
                        break
                    if fk == FailureKind.LIMIT_EXCEEDED:
                        stop_reason = "budget_exhausted"
                        break
                    continue
                else:
                    visited += 1
                    page_url = page_fetch.final_url or link.url
                    page_contact = extract_contact_signals(
                        page_fetch.html or "", page_url, page_label=label
                    )
                    page_content = parse_page(page_fetch.html or "", page_url)
                    page_text = page_content.text
                    page_title = page_content.title
                    page_html = self._bounded_html(page_fetch.html or "")
                    clues.extend(extract_contact_clues(page_fetch.html or "", page_url))
                    resp_headers = getattr(page_fetch, "headers", None)
                    self._cache.put(
                        link.url,
                        page_text,
                        html=page_html,
                        etag=_header_value(resp_headers, "etag"),
                        last_modified=_header_value(resp_headers, "last-modified"),
                        final_url=page_url,
                        http_status=getattr(page_fetch, "status", None),
                        content_type=_header_value(resp_headers, "content-type"),
                        workspace_id=resolved_ws,
                        ok=not bool(getattr(page_fetch, "partial", False)),
                        partial=bool(getattr(page_fetch, "partial", False)),
                    )
                    cache_state = "fetched"

            if not page_text.strip():
                logger.info("Skipping empty page: %s", link.url)
                consecutive_no_evidence += 1
                if resolved_stop and consecutive_no_evidence >= 2:
                    stop_reason = "diminishing_returns"
                    break
                continue

            before_emails = {c.value.lower() for r in records for c in r.contact.email_candidates}
            before_phones = {c.value for r in records for c in r.contact.phone_candidates}
            trimmed = trim_text(page_text, max_chars=self._max_page_characters)
            sections.append(Section(label=label, url=page_url, text=trimmed))
            records.append(
                PageRecord(
                    url=page_url,
                    label=label,
                    title=page_title,
                    text=trimmed,
                    html=page_html,
                    contact=page_contact,
                    from_cache=from_cache,
                    cache_status=cache_state,
                    observed_at=obs_at,
                    fetched_at=fetched_at,
                )
            )

            new_emails = {c.value.lower() for c in page_contact.email_candidates} - before_emails
            new_phones = {c.value for c in page_contact.phone_candidates} - before_phones
            has_new = bool(new_emails or new_phones or page_contact.address or len(trimmed.strip()) >= 80)
            if has_new:
                consecutive_no_evidence = 0
            else:
                consecutive_no_evidence += 1

            if resolved_stop:
                if _sufficiency_now():
                    stop_reason = "evidence_sufficient"
                    break
                if consecutive_no_evidence >= 2:
                    stop_reason = "diminishing_returns"
                    break

        unique_clues = self._dedupe_clues(clues)
        if unique_clues:
            sections.append(Section(label="CONTACT", url="", text="\n".join(unique_clues)))

        merged_text = merge_sections(sections)
        visited += 1  # homepage
        logger.info("Visited %d pages (stop_reason=%s)", visited, stop_reason)
        logger.info("Merged %s characters", len(merged_text))

        email_values = sorted(
            {candidate.value.lower() for record in records for candidate in record.contact.email_candidates}
        )
        phone_values = sorted(
            {candidate.value for record in records for candidate in record.contact.phone_candidates}
        )
        used_sources = sorted(
            {
                candidate.source
                for record in records
                for candidate in (*record.contact.email_candidates, *record.contact.phone_candidates)
            }
        )
        contact_line = f"; contact page: {contact_url}" if contact_url else ""
        logger.info(
            "Crawl result: %d pages, %d emails, %d phones, sources=%s%s",
            visited,
            len(email_values),
            len(phone_values),
            ",".join(used_sources) or "none",
            contact_line,
        )

        metadata = CrawlMetadata(
            visited_pages=visited,
            selected_pages=len(selected),
            skipped_pages=len(selection.skipped),
            page_count=len(records),
            failed_pages=len(failed),
            total_characters=len(merged_text),
            crawl_duration=time.monotonic() - started,
            cached_pages=cached_pages,
            content_hash=content_hash(merged_text),
            attempted_pages=len(attempted_urls),
            cache_hits=cache_hits,
            cache_stale_hits=cache_stale_hits,
            cache_misses=cache_misses,
            revalidated_304=revalidated_304,
            stop_reason=stop_reason,
            attempted_urls=tuple(attempted_urls),
            failed_urls=tuple(failed),
            downloaded_bytes=total_dl_bytes,
        )
        return CrawlResult(
            url=final_home_url,
            ok=True,
            error=None,
            merged_text=merged_text,
            contact_clues=tuple(unique_clues),
            pages=tuple(records),
            content_hash=metadata.content_hash,
            metadata=metadata,
            contact_signals=merge_contact_signals(record.contact for record in records),
            stop_reason=stop_reason,
        )

    @staticmethod
    def _bounded_html(html: str) -> str:
        """Cap the raw HTML retained for the SEO audit (memory + disk bound)."""
        return compact_html_for_audit(html, max_chars=SEO_PAGE_HTML_MAX_CHARS)

    @staticmethod
    def _exclude_homepage(links: list[Link], home_url: str) -> list[Link]:
        home_key = normalize_page_url(home_url)
        return [link for link in links if normalize_page_url(link.url) != home_key]

    @staticmethod
    def _dedupe_clues(clues: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for line in clues:
            key = line.lower()
            if key not in seen:
                seen.add(key)
                out.append(line)
        return out


async def _crawl_one(url: str, max_pages: int) -> CrawlResult:
    from src.scraping.browser_fetch import PlaywrightFetcher

    crawler = FocusedCrawler(max_pages=max(1, int(max_pages)))
    async with PlaywrightFetcher() as fetcher:
        return await crawler.crawl(fetcher, url)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Focused crawler smoke test (v2).")
    parser.add_argument("url", help="Homepage URL to crawl (e.g. https://example.com)")
    parser.add_argument(
        "--pages",
        type=int,
        default=MAX_CRAWL_PAGES,
        help=f"Max pages to visit including the homepage (default {MAX_CRAWL_PAGES})",
    )
    args = parser.parse_args()

    result = asyncio.run(_crawl_one(args.url, args.pages))
    if not result.ok:
        print(f"crawl failed: {result.error}")
        return
    print(f"--- merged ({len(result.merged_text)} chars) ---")
    print(result.merged_text[:2000], "…" if len(result.merged_text) > 2000 else "")
    print(f"--- metadata: {result.metadata!r}")


if __name__ == "__main__":
    main()

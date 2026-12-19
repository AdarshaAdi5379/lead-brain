"""Verified serious website opportunity detection reusing SEO, contact, visual, and crawler checks.

Only qualifies objective, verified high-impact defects:
- HTTPS failures (plain-HTTP-only site, HTTPS downgrade, or active mixed content)
- Verified broken booking/contact functionality (plain-HTTP personal-data form,
  broken placeholder contact links, or verified 404/410/5xx booking/contact targets)
- Severe mobile usability failures (missing viewport + fixed desktop layout / frameset /
  verified mobile horizontal overflow, or Flash-dependent homepage)
- Broken essential navigation (verified 404/410/5xx on primary nav internal pages)
- Significant performance problems (verified multi-MB uncompressed HTML bloat or
  confirmed severe persistent TTFB)

Minor SEO nits and unsupported assumptions are strictly excluded. Never submits
forms or triggers real bookings.
"""
from __future__ import annotations

import re
import time
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from src.scraping.browser_fetch import FetchResult
from src.seo.parser import extract_evidence

_BOOKING_OR_CONTACT_RE = re.compile(
    r"\b(?:book(?:\s+now|\s+online|\s+appointment)?|appointments?|schedule|contact(?:\s+us)?|get\s+a\s+quote|request\s+(?:quote|service|estimate))\b",
    re.I,
)
_ESSENTIAL_NAV_RE = re.compile(
    r"\b(?:services?|about(?:\s+us)?|pricing|prices|menu|hours|locations?|contact(?:\s+us)?|book(?:\s+now|\s+online)?|appointments?|schedule)\b",
    re.I,
)
_PLACEHOLDER_EMAILS = frozenset({
    "example@example.com",
    "test@test.com",
    "your@email.com",
    "email@example.com",
    "name@example.com",
    "info@example.com",
    "user@example.com",
    "you@yourdomain.com",
})
_PLACEHOLDER_PHONES = frozenset({"0000000000", "1111111111", "1234567890", "5555555555", "9999999999"})
_FIXED_WIDTH_RE = re.compile(
    r"(?:^|;)\s*(?:min-)?width\s*:\s*(?:[7-9]\d\d|[1-9]\d{3})px\b", re.I
)
_LARGE_BASE64_RE = re.compile(r"data:image/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=]{100000,}", re.I)

# Conservative thresholds for deterministic severe performance issues.
_SEVERE_HTML_BYTES = 2_500_000
_BLOAT_HTML_BYTES = 1_500_000
_SEVERE_TTFB_SECONDS = 8.0
_CONFIRM_TTFB_SECONDS = 6.0


def _host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().rstrip(".").removeprefix("www.")


def _check_static_booking_contact(soup: BeautifulSoup, url: str) -> tuple[str, str]:
    """Priority 1 static checks: broken or insecure customer booking/contact functionality."""
    for form in soup.find_all("form"):
        action = urljoin(url, str(form.get("action") or ""))
        if action.startswith("http://") and form.select_one(
            'input[type="email"], input[type="tel"], input[type="password"], input[autocomplete="cc-number"]'
        ):
            return "technical_fix", "Customer form submits personal data over plain HTTP"

    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        lower_href = href.lower()
        if lower_href.startswith("mailto:"):
            addr = lower_href[7:].split("?")[0].strip()
            if addr in _PLACEHOLDER_EMAILS:
                return "technical_fix", f"Broken placeholder contact email link ({addr})"
        elif lower_href.startswith("tel:"):
            digits = re.sub(r"\D", "", lower_href[4:])[-10:]
            if digits in _PLACEHOLDER_PHONES:
                return "technical_fix", "Broken placeholder telephone contact link"
    return "", ""


def _check_functional_mixed_content(soup: BeautifulSoup, is_https: bool) -> tuple[str, str]:
    """Only flag functional active mixed content (<script>, <iframe>) that browsers hard-block.

    Mixed-content stylesheets (such as Google Fonts CSS links) alone do not
    qualify as serious customer-facing defects unless measurable functionality
    or usability is broken.
    """
    if not is_https:
        return "", ""
    blocked_functional = 0
    for tag in ("script", "iframe"):
        for el in soup.find_all(tag):
            ref = str(el.get("src") or "").strip()
            if ref.lower().startswith("http://"):
                blocked_functional += 1
    if blocked_functional > 0:
        return (
            "technical_fix",
            f"HTTPS page loads {blocked_functional} blocked insecure HTTP script/iframe resource(s)",
        )
    return "", ""


def _check_mobile_and_performance(
    soup: BeautifulSoup,
    html: str,
    *,
    viewport_present: bool,
    page: Optional[FetchResult] = None,
    visual_probe: Optional[dict[str, Any]] = None,
) -> tuple[str, str]:
    """Priorities 3 & 4 static checks: severe mobile usability and critical HTML bloat."""
    has_media_queries = bool(re.search(r"@media", html, re.I))
    body = soup.body
    if not viewport_present and not has_media_queries:
        if body and re.search(
            r"(?:^|;)\s*(?:min-)?width\s*:\s*(?:9\d\d|[1-9]\d{3})px\b",
            str(body.get("style", "")),
            re.I,
        ):
            return "redesign", "Fixed desktop body of at least 900px without a mobile viewport"
        if (
            body
            and body.select_one('object[type="application/x-shockwave-flash"], embed[src$=".swf"]')
            and len(body.get_text(strip=True)) < 100
        ):
            return "redesign", "Flash-dependent homepage with no substantive text alternative"
        if soup.find("frameset"):
            return "redesign", "Legacy frameset layout without mobile viewport support"
        for el in soup.find_all(["table", "div", "main", "section"], limit=80):
            width_attr = str(el.get("width") or "").strip().rstrip("px")
            style_attr = str(el.get("style") or "")
            if (width_attr.isdigit() and int(width_attr) >= 750) or _FIXED_WIDTH_RE.search(style_attr):
                return (
                    "redesign",
                    "Severe mobile usability issue: fixed desktop layout without viewport or responsive CSS",
                )

    if isinstance(visual_probe, dict) and visual_probe.get("horizontal_overflow") is True:
        return "redesign", "Verified mobile horizontal overflow in rendered viewport"

    raw_bytes = (page.decompressed_bytes if page and page.decompressed_bytes else None) or len(
        html.encode("utf-8", errors="ignore")
    )
    if raw_bytes >= _SEVERE_HTML_BYTES:
        mb = raw_bytes / 1_000_000.0
        return "technical_fix", f"Severe homepage bloat ({mb:.1f} MB uncompressed HTML)"
    if raw_bytes >= _BLOAT_HTML_BYTES and len(_LARGE_BASE64_RE.findall(html)) >= 3:
        mb = raw_bytes / 1_000_000.0
        return "technical_fix", f"Severe homepage bloat ({mb:.1f} MB HTML with large inline images)"

    return "", "No serious issue verified"


def _check_static_serious_issues(
    html: str,
    url: str,
    *,
    page: Optional[FetchResult] = None,
    visual_probe: Optional[dict[str, Any]] = None,
) -> tuple[str, str]:
    """Deterministic static analysis of verified serious defects (no network calls)."""
    soup = BeautifulSoup(html, "html.parser")
    seo = extract_evidence(html, url, is_homepage=True)

    kind, reason = _check_static_booking_contact(soup, url)
    if kind:
        return kind, reason

    kind, reason = _check_functional_mixed_content(soup, seo.is_https)
    if kind:
        return kind, reason

    return _check_mobile_and_performance(
        soup, html, viewport_present=seo.viewport_present, page=page, visual_probe=visual_probe
    )


def _candidate_essential_links(html: str, base_url: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Extract up to 2 booking/contact links and 2 primary-nav internal links for read-only status checks."""
    soup = BeautifulSoup(html, "html.parser")
    base_host = _host_of(base_url)
    booking_links: list[tuple[str, str]] = []
    nav_links: list[tuple[str, str]] = []
    seen: set[str] = {base_url.rstrip("/")}

    def _add(target_list: list[tuple[str, str]], raw_href: str, label: str, *, same_host_only: bool) -> None:
        if not raw_href or raw_href.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
            return
        resolved = urljoin(base_url, raw_href).split("#")[0]
        parts = urlsplit(resolved)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return
        if same_host_only and _host_of(resolved) != base_host:
            return
        norm_url = resolved.rstrip("/")
        if norm_url in seen:
            return
        seen.add(norm_url)
        target_list.append((resolved, label or parts.path or "/"))

    # Prioritize primary nav/header links first, then body CTAs.
    nav_containers = soup.find_all(["nav", "header"])
    for container in nav_containers:
        for anchor in container.find_all("a", href=True):
            label = " ".join(anchor.get_text(" ", strip=True).split())[:60]
            href = str(anchor.get("href") or "").strip()
            combined = f"{label} {urlsplit(href).path}"
            if _BOOKING_OR_CONTACT_RE.search(combined) and len(booking_links) < 2:
                _add(booking_links, href, label, same_host_only=True)
            elif _ESSENTIAL_NAV_RE.search(combined) and len(nav_links) < 2:
                _add(nav_links, href, label, same_host_only=True)

    if len(booking_links) < 2:
        for anchor in soup.find_all("a", href=True, limit=120):
            label = " ".join(anchor.get_text(" ", strip=True).split())[:60]
            href = str(anchor.get("href") or "").strip()
            combined = f"{label} {urlsplit(href).path}"
            if _BOOKING_OR_CONTACT_RE.search(combined):
                _add(booking_links, href, label, same_host_only=True)
                if len(booking_links) >= 2:
                    break

    return booking_links[:2], nav_links[:2]


async def evaluate_serious_opportunities(
    html: str,
    url: str,
    *,
    page: Optional[FetchResult] = None,
    fetch: Optional[Callable[[str], Awaitable[Optional[FetchResult]]]] = None,
    fetch_duration_s: Optional[float] = None,
    visual_probe: Optional[dict[str, Any]] = None,
) -> tuple[str, str]:
    """Evaluate verified serious website opportunities in customer-impact priority order.

    Priority:
      1. Broken booking/contact functionality (forms, placeholder links, 404/410/5xx booking/contact pages)
      2. Inaccessible essential pages & site-wide HTTPS failures (404/410/5xx nav pages, plain-HTTP-only,
         HTTPS downgrade, or blocked functional <script>/<iframe> mixed content — never font-only CSS)
      3. Severe mobile usability failures
      4. Critical performance problems

    Never submits forms or triggers bookings. Only treats definitive HTTP 404/410/5xx
    or verified HTTPS failures (not 403/429/timeouts) as broken functionality.
    """
    soup = BeautifulSoup(html, "html.parser")
    seo = extract_evidence(html, url, is_homepage=True)

    # Priority 1a: Static broken/insecure booking & contact checks.
    kind, reason = _check_static_booking_contact(soup, url)
    if kind:
        return kind, reason

    # Priority 1b & 2a: Read-only verification of booking/contact and essential nav links (max 2 GETs).
    if fetch is not None:
        booking_links, nav_links = _candidate_essential_links(html, url)
        targets: list[tuple[str, str, bool]] = [
            *((link, label, True) for link, label in booking_links[:1]),
            *((link, label, False) for link, label in nav_links[:1]),
        ]
        if not targets and booking_links:
            targets = [(booking_links[0][0], booking_links[0][1], True)]
        for link_url, label, is_booking_or_contact in targets[:2]:
            try:
                sub = await fetch(link_url)
            except Exception:
                continue
            if sub is None or sub.partial:
                continue
            if sub.status in (404, 410) or (sub.status is not None and 500 <= sub.status <= 599):
                path_label = urlsplit(link_url).path or label
                if is_booking_or_contact:
                    return (
                        "technical_fix",
                        f"Broken booking or contact page (HTTP {sub.status} on {path_label})",
                    )
                return (
                    "technical_fix",
                    f"Broken essential navigation link (HTTP {sub.status} on {path_label})",
                )

        # Priority 2b: Site-wide HTTPS failure check when loaded over plain http://.
        parts = urlsplit(url)
        if parts.scheme.lower() == "http" and parts.hostname:
            https_url = parts._replace(scheme="https").geturl()
            try:
                https_page = await fetch(https_url)
            except Exception:
                https_page = None
            if https_page is None:
                return "technical_fix", "Website lacks working HTTPS (plain HTTP only)"
            https_final = (https_page.final_url or https_url).lower()
            if https_final.startswith("http://"):
                return "technical_fix", "HTTPS downgrades to insecure plain HTTP"
            if not https_page.success and https_page.status in (None, 400, 404, 410, 500, 502, 503, 525, 526):
                return "technical_fix", "Website HTTPS endpoint failed or has invalid TLS configuration"

    # Priority 2c: Blocked functional active mixed content (<script> / <iframe> only; excludes CSS/fonts).
    kind, reason = _check_functional_mixed_content(soup, seo.is_https)
    if kind:
        return kind, reason

    # Priority 3 & 4a: Severe mobile usability & critical HTML bloat.
    kind, reason = _check_mobile_and_performance(
        soup, html, viewport_present=seo.viewport_present, page=page, visual_probe=visual_probe
    )
    if kind:
        return kind, reason

    # Priority 4b: Confirmed persistent severe server latency (TTFB >= 8s confirmed by >= 6s recheck).
    if fetch is not None and fetch_duration_s is not None and fetch_duration_s >= _SEVERE_TTFB_SECONDS:
        t0 = time.monotonic()
        try:
            recheck = await fetch(url)
        except Exception:
            recheck = None
        recheck_s = time.monotonic() - t0
        if recheck and recheck.success and recheck_s >= _CONFIRM_TTFB_SECONDS:
            return (
                "technical_fix",
                f"Severe homepage response latency ({fetch_duration_s:.1f}s / {recheck_s:.1f}s)",
            )

    return "", "No serious issue verified"

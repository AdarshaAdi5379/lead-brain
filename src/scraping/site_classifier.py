from __future__ import annotations

"""Deterministic observable website classification without speculative LLM guesses."""

from dataclasses import dataclass
from enum import Enum
import re
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

from src.scraping.browser_fetch import _CHALLENGE_MARKERS, _SPA_SHELL_MARKERS, _extract_visible_text
from src.scraping.engine_contract import FailureKind

_PARKED_DOMAIN_HOSTS = frozenset(
    {
        "forsale.godaddy.com",
        "dan.com",
        "sedo.com",
        "sedoparking.com",
        "afternic.com",
        "hugedomains.com",
        "sav.com",
        "bodis.com",
        "parkingcrew.net",
        "parklogic.com",
        "domainmarket.com",
        "undeveloped.com",
        "above.com",
    }
)

_RETIRED_SITE_SUFFIXES = (".business.site", ".negocio.site")

_PARKED_HTML_MARKERS = (
    "connectyourdomain error | wix.com",
    "looks like this domain isn't connected to a website yet",
    "looks like this domain isn’t connected to a website yet",
    "this domain is for sale",
    "domain is available for purchase",
    "buy this domain",
    "this domain has expired",
    "domain parking",
    "forsale.godaddy.com/forsale/",
)

_GODADDY_LANDER_RE = re.compile(
    r"""window\.location(?:\.href)?\s*=\s*["']/lander["']""",
    re.I,
)


def is_retired_host(url: Optional[str]) -> bool:
    host = (urlsplit(url or "").hostname or "").strip().lower()
    return bool(host) and any(host.endswith(suffix) for suffix in _RETIRED_SITE_SUFFIXES)


def detect_parked_or_retired_site(
    *,
    url: Optional[str] = None,
    final_url: Optional[str] = None,
    http_status: Optional[int] = None,
    html: Optional[str] = None,
    visible_text: Optional[str] = None,
) -> Optional[str]:
    """Return a short sanitized reason when a URL is parked, for-sale, or retired."""
    for candidate in (final_url, url):
        if not candidate:
            continue
        parts = urlsplit(candidate)
        host = (parts.hostname or "").strip().lower()
        path = (parts.path or "").lower()
        if any(host == p or host.endswith("." + p) for p in _PARKED_DOMAIN_HOSTS):
            return "Domain parked or listed for sale"
        if host.endswith("godaddy.com") and "/forsale/" in path:
            return "Domain parked or listed for sale"
        if "/cgi-sys/suspendedpage.cgi" in path:
            return "Website account suspended"

    raw_html = html or ""
    lower_html = raw_html.lower()
    if len(raw_html) <= 1024 and _GODADDY_LANDER_RE.search(raw_html):
        return "Domain parked or listed for sale"

    if is_retired_host(final_url or url) and http_status in {404, 410}:
        return "Retired Google Business site (HTTP 404)"

    if "connectyourdomain error | wix.com" in lower_html or (
        "wix.com" in lower_html and "isn't connected to a website" in lower_html
    ):
        return "Disconnected Wix domain"

    text = (visible_text if visible_text is not None else _extract_visible_text(raw_html)).strip()
    lower_text = text.lower()
    if len(text) <= 400 and any(marker in lower_html or marker in lower_text for marker in _PARKED_HTML_MARKERS):
        return "Domain parked or expired"

    return None


class SiteClassification(str, Enum):
    STATIC_SERVER_RENDERED = "static_server_rendered"
    JS_DEPENDENT = "js_dependent"
    INTERACTION_REQUIRED = "interaction_required"
    TEMPORARILY_UNAVAILABLE = "temporarily_unavailable"
    ACCESS_RESTRICTED = "access_restricted"
    PARTIAL_OR_MALFORMED = "partial_or_malformed"
    UNKNOWN = "unknown"


_FRAMEWORK_HINT_PATTERNS = (
    re.compile(r"__next_data__|_next/static", re.I),
    re.compile(r"__nuxt__|/_nuxt/", re.I),
    re.compile(r"data-reactroot|react-dom|__react", re.I),
    re.compile(r"ng-version=|ng-app=", re.I),
    re.compile(r"wp-content/|wordpress", re.I),
    re.compile(r"id=[\"'](?:app|root)[\"']", re.I),
)

_INTERACTION_CONTROL_PATTERNS = (
    re.compile(r"aria-expanded=[\"']false[\"']", re.I),
    re.compile(r"role=[\"']tab[\"']", re.I),
    re.compile(r"<summary\b", re.I),
    re.compile(r"\bonscroll\s*=|addeventlistener\(\s*[\"']scroll[\"']", re.I),
    re.compile(r"data-lazy|loading=[\"']lazy[\"']|intersectionobserver", re.I),
)

_NOSCRIPT_JS_HINT = re.compile(
    r"you need to enable javascript|enable javascript to run this app|requires javascript",
    re.I,
)


@dataclass(frozen=True)
class WebsiteClassificationReport:
    """Observable website diagnosis used to drive adaptive routing."""

    classification: SiteClassification
    reasons: tuple[str, ...]
    recommended_action: str
    has_js_framework_hint: bool
    has_meaningful_content: bool
    has_json_ld: bool
    has_structured_metadata: bool
    has_contact_info: bool
    has_interactive_controls: bool
    internal_link_count: int
    cache_state: str = "miss"

    def to_dict(self) -> dict[str, Any]:
        return {
            "classification": self.classification.value,
            "reasons": list(self.reasons),
            "recommended_action": self.recommended_action,
            "has_js_framework_hint": self.has_js_framework_hint,
            "has_meaningful_content": self.has_meaningful_content,
            "has_json_ld": self.has_json_ld,
            "has_structured_metadata": self.has_structured_metadata,
            "has_contact_info": self.has_contact_info,
            "has_interactive_controls": self.has_interactive_controls,
            "internal_link_count": self.internal_link_count,
            "cache_state": self.cache_state,
        }


def classify_website(
    *,
    url: Optional[str] = None,
    final_url: Optional[str] = None,
    http_status: Optional[int] = None,
    failure: Optional[FailureKind] = None,
    content_type: Optional[str] = None,
    headers: Optional[Mapping[str, str]] = None,
    html: Optional[str] = None,
    visible_text: Optional[str] = None,
    partial: bool = False,
    has_json_ld: bool = False,
    has_contact_info: bool = False,
    internal_link_count: int = 0,
    render_required: bool = False,
    markdown_requested: bool = False,
    screenshot_requested: bool = False,
    has_missing_target_evidence: bool = False,
    cache_state: str = "miss",
) -> WebsiteClassificationReport:
    """Classify a target deterministically from HTTP, DOM, contact, and capability signals."""
    raw_html = html or ""
    lower_html = raw_html.lower()
    lower_headers = {str(k).lower(): str(v).lower() for k, v in (headers or {}).items()}
    ct = (content_type or lower_headers.get("content-type") or "").lower()
    text = (visible_text if visible_text is not None else _extract_visible_text(raw_html)).strip()

    has_js_framework = any(p.search(raw_html) for p in _FRAMEWORK_HINT_PATTERNS)
    non_form_html = re.sub(r"<form\b.*?</form>", " ", raw_html, flags=re.I | re.S)
    has_interactive = any(p.search(non_form_html) for p in _INTERACTION_CONTROL_PATTERNS)
    detected_json_ld = has_json_ld or ('type="application/ld+json"' in lower_html or "type='application/ld+json'" in lower_html)
    has_meta = "<title" in lower_html or 'name="description"' in lower_html or "property=\"og:" in lower_html
    has_contact = has_contact_info or ("mailto:" in lower_html) or ("tel:" in lower_html)
    meaningful = len(text) >= 120 or (len(text) >= 40 and (has_contact or detected_json_ld or internal_link_count >= 1))

    reasons: list[str] = []

    # 1. Policy & access restrictions are always terminal (no escalation or proxy shift).
    if failure in {FailureKind.POLICY_DENIED, FailureKind.ACCESS_DENIED}:
        reasons.append(f"terminal_{failure.value}")
        return WebsiteClassificationReport(
            classification=SiteClassification.ACCESS_RESTRICTED,
            reasons=tuple(reasons),
            recommended_action="stop_terminal",
            has_js_framework_hint=has_js_framework,
            has_meaningful_content=meaningful,
            has_json_ld=detected_json_ld,
            has_structured_metadata=has_meta,
            has_contact_info=has_contact,
            has_interactive_controls=has_interactive,
            internal_link_count=internal_link_count,
            cache_state=cache_state,
        )

    is_challenge = (
        any(marker in lower_html for marker in _CHALLENGE_MARKERS)
        or lower_headers.get("cf-mitigated") == "challenge"
        or (http_status is not None and http_status >= 400 and "<title>access denied</title>" in lower_html)
    )
    if http_status in {401, 403, 429, 451, 465} or is_challenge:
        if http_status in {401, 403, 429, 451, 465}:
            reasons.append(f"http_status_{http_status}")
        if is_challenge:
            reasons.append("challenge_marker_detected")
        return WebsiteClassificationReport(
            classification=SiteClassification.ACCESS_RESTRICTED,
            reasons=tuple(reasons),
            recommended_action="stop_terminal",
            has_js_framework_hint=has_js_framework,
            has_meaningful_content=meaningful,
            has_json_ld=detected_json_ld,
            has_structured_metadata=has_meta,
            has_contact_info=has_contact,
            has_interactive_controls=has_interactive,
            internal_link_count=internal_link_count,
            cache_state=cache_state,
        )

    # 1b. Parked, for-sale, or permanently retired domains are terminal (never audit as business sites).
    parked_reason = detect_parked_or_retired_site(
        url=url,
        final_url=final_url,
        http_status=http_status,
        html=raw_html,
        visible_text=text,
    )
    if parked_reason:
        reasons.append(f"parked_or_retired:{parked_reason}")
        return WebsiteClassificationReport(
            classification=SiteClassification.PARTIAL_OR_MALFORMED,
            reasons=tuple(reasons),
            recommended_action="stop_parked",
            has_js_framework_hint=has_js_framework,
            has_meaningful_content=False,
            has_json_ld=detected_json_ld,
            has_structured_metadata=has_meta,
            has_contact_info=False,
            has_interactive_controls=False,
            internal_link_count=internal_link_count,
            cache_state=cache_state,
        )

    # 2. Temporary network/origin outages.
    if failure in {FailureKind.TRANSIENT, FailureKind.TIMEOUT, FailureKind.UNAVAILABLE} or http_status in {502, 503, 504}:
        reasons.append(f"transient_{failure.value if failure else http_status}")
        return WebsiteClassificationReport(
            classification=SiteClassification.TEMPORARILY_UNAVAILABLE,
            reasons=tuple(reasons),
            recommended_action="retry_transient",
            has_js_framework_hint=has_js_framework,
            has_meaningful_content=meaningful,
            has_json_ld=detected_json_ld,
            has_structured_metadata=has_meta,
            has_contact_info=has_contact,
            has_interactive_controls=has_interactive,
            internal_link_count=internal_link_count,
            cache_state=cache_state,
        )

    # 3. Partial, malformed, HTTP 404/410, or unsupported non-HTML/truncated responses.
    if http_status in {404, 410}:
        reasons.append(f"http_status_{http_status}")
        return WebsiteClassificationReport(
            classification=SiteClassification.PARTIAL_OR_MALFORMED,
            reasons=tuple(reasons),
            recommended_action="stop_not_found",
            has_js_framework_hint=has_js_framework,
            has_meaningful_content=meaningful,
            has_json_ld=detected_json_ld,
            has_structured_metadata=has_meta,
            has_contact_info=has_contact,
            has_interactive_controls=has_interactive,
            internal_link_count=internal_link_count,
            cache_state=cache_state,
        )

    if failure in {FailureKind.LIMIT_EXCEEDED, FailureKind.MALFORMED} or partial or (ct and "html" not in ct):
        reasons.append(
            f"partial_or_malformed:{failure.value if failure else ('non_html' if ct and 'html' not in ct else 'partial')}"
        )
        return WebsiteClassificationReport(
            classification=SiteClassification.PARTIAL_OR_MALFORMED,
            reasons=tuple(reasons),
            recommended_action="stop_partial",
            has_js_framework_hint=has_js_framework,
            has_meaningful_content=meaningful,
            has_json_ld=detected_json_ld,
            has_structured_metadata=has_meta,
            has_contact_info=has_contact,
            has_interactive_controls=has_interactive,
            internal_link_count=internal_link_count,
            cache_state=cache_state,
        )

    # 4. No usable observation at all.
    if failure is not None and not raw_html.strip():
        reasons.append(f"failure_{failure.value}")
        return WebsiteClassificationReport(
            classification=SiteClassification.UNKNOWN,
            reasons=tuple(reasons),
            recommended_action="escalate_browser" if failure == FailureKind.FETCH_FAILED else "stop_terminal",
            has_js_framework_hint=has_js_framework,
            has_meaningful_content=False,
            has_json_ld=detected_json_ld,
            has_structured_metadata=has_meta,
            has_contact_info=has_contact,
            has_interactive_controls=has_interactive,
            internal_link_count=internal_link_count,
            cache_state=cache_state,
        )

    if not raw_html.strip():
        return WebsiteClassificationReport(
            classification=SiteClassification.UNKNOWN,
            reasons=("empty_document",),
            recommended_action="escalate_browser",
            has_js_framework_hint=False,
            has_meaningful_content=False,
            has_json_ld=False,
            has_structured_metadata=False,
            has_contact_info=False,
            has_interactive_controls=False,
            internal_link_count=0,
            cache_state=cache_state,
        )

    # 5. JS shell vs server-rendered site.
    # Crucial invariant: a JS framework marker alone NEVER triggers escalation if
    # meaningful content or structured/contact SSR evidence is already present.
    spa_shell = any(marker in lower_html for marker in _SPA_SHELL_MARKERS)
    noscript_hint = bool(_NOSCRIPT_JS_HINT.search(raw_html))
    deferred_dom_script = "<script" in lower_html and ("innerhtml" in lower_html or "fetch(" in lower_html or "createroot" in lower_html)
    sparse_dom = len(text) < 120 and not has_contact and not detected_json_ld

    if (spa_shell and sparse_dom) or (noscript_hint and sparse_dom) or (deferred_dom_script and len(text) < 80):
        reasons.append("spa_shell_without_ssr_text")
        action = "escalate_crawl4ai" if markdown_requested else "escalate_browser"
        return WebsiteClassificationReport(
            classification=SiteClassification.JS_DEPENDENT,
            reasons=tuple(reasons),
            recommended_action=action,
            has_js_framework_hint=has_js_framework,
            has_meaningful_content=meaningful,
            has_json_ld=detected_json_ld,
            has_structured_metadata=has_meta,
            has_contact_info=has_contact,
            has_interactive_controls=has_interactive,
            internal_link_count=internal_link_count,
            cache_state=cache_state,
        )

    # 6. Public interaction required (hidden accordion/tab/menu or lazy scroll triggers
    # when target business evidence is still missing from initial HTML).
    if has_interactive and has_missing_target_evidence:
        reasons.append("interactive_controls_with_missing_evidence")
        return WebsiteClassificationReport(
            classification=SiteClassification.INTERACTION_REQUIRED,
            reasons=tuple(reasons),
            recommended_action="consider_agent",
            has_js_framework_hint=has_js_framework,
            has_meaningful_content=meaningful,
            has_json_ld=detected_json_ld,
            has_structured_metadata=has_meta,
            has_contact_info=has_contact,
            has_interactive_controls=True,
            internal_link_count=internal_link_count,
            cache_state=cache_state,
        )

    # 7. Explicit rendering / markdown / screenshot requirements.
    if markdown_requested:
        reasons.append("markdown_capability_requested")
        return WebsiteClassificationReport(
            classification=SiteClassification.STATIC_SERVER_RENDERED,
            reasons=tuple(reasons),
            recommended_action="escalate_crawl4ai",
            has_js_framework_hint=has_js_framework,
            has_meaningful_content=meaningful,
            has_json_ld=detected_json_ld,
            has_structured_metadata=has_meta,
            has_contact_info=has_contact,
            has_interactive_controls=has_interactive,
            internal_link_count=internal_link_count,
            cache_state=cache_state,
        )

    if render_required or screenshot_requested:
        reasons.append("explicit_render_or_screenshot_requested")
        return WebsiteClassificationReport(
            classification=SiteClassification.STATIC_SERVER_RENDERED,
            reasons=tuple(reasons),
            recommended_action="escalate_browser",
            has_js_framework_hint=has_js_framework,
            has_meaningful_content=meaningful,
            has_json_ld=detected_json_ld,
            has_structured_metadata=has_meta,
            has_contact_info=has_contact,
            has_interactive_controls=has_interactive,
            internal_link_count=internal_link_count,
            cache_state=cache_state,
        )

    # 8. Static / SSR rendered page (even when React/WordPress assets are also linked).
    if has_js_framework:
        reasons.append("framework_present_with_ssr_content")
    else:
        reasons.append("static_or_ssr_html")
    if cache_state == "stale":
        reasons.append("stale_cache_observation")

    return WebsiteClassificationReport(
        classification=SiteClassification.STATIC_SERVER_RENDERED,
        reasons=tuple(reasons),
        recommended_action="stay_http",
        has_js_framework_hint=has_js_framework,
        has_meaningful_content=meaningful,
        has_json_ld=detected_json_ld,
        has_structured_metadata=has_meta,
        has_contact_info=has_contact,
        has_interactive_controls=has_interactive,
        internal_link_count=internal_link_count,
        cache_state=cache_state,
    )

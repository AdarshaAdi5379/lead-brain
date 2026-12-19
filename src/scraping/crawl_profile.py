from __future__ import annotations

"""Resource-aware adaptive crawl profiles clamped to global security ceilings."""

import os
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Mapping, Optional

from src import settings as core_settings


class CrawlProfileName(str, Enum):
    FAST = "fast"
    BALANCED = "balanced"
    DEEP = "deep"


@dataclass(frozen=True)
class CrawlProfile:
    """Bounded per-seed execution limits and enabled capabilities for adaptive crawling."""

    name: CrawlProfileName
    allow_browser: bool
    allow_crawl4ai: bool
    allow_agent: bool
    allow_visual_audit: bool
    allow_llm_extraction: bool
    allow_deterministic_interaction: bool
    max_pages: int
    max_http_requests: int
    max_browser_navigations: int
    max_total_bytes: int
    max_response_bytes: int
    max_decompressed_bytes: int
    max_html_chars: int
    max_duration_s: float
    max_screenshots: int
    max_agent_actions: int
    max_agent_model_calls: int
    max_agent_tokens: int
    max_retries: int
    max_redirects: int
    cache_freshness_s: float
    use_conditional_requests: bool
    stop_when_sufficient: bool = True

    def clamped(self) -> "CrawlProfile":
        """Never allow any profile to exceed global hard system security/resource bounds."""
        hard_resp = max(1024, int(core_settings.CRAWLER_MAX_RESPONSE_BYTES))
        hard_decomp = max(1024, int(core_settings.CRAWLER_MAX_DECOMPRESSED_BYTES))
        hard_html = max(1024, int(core_settings.CRAWLER_MAX_HTML_CHARS))
        hard_redir = max(0, int(core_settings.CRAWLER_MAX_REDIRECTS))
        hard_req_timeout = max(5.0, float(core_settings.CRAWLER_REQUEST_TIMEOUT_S))
        return replace(
            self,
            max_response_bytes=min(self.max_response_bytes, hard_resp),
            max_decompressed_bytes=min(self.max_decompressed_bytes, hard_decomp),
            max_html_chars=min(self.max_html_chars, hard_html),
            max_redirects=min(self.max_redirects, hard_redir),
            max_duration_s=min(self.max_duration_s, max(hard_req_timeout, 60.0)),
            max_agent_actions=min(self.max_agent_actions, 12),
            max_agent_model_calls=min(self.max_agent_model_calls, 12),
            max_agent_tokens=min(self.max_agent_tokens, 48_000),
            max_screenshots=min(self.max_screenshots, 5),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name.value,
            "allow_browser": self.allow_browser,
            "allow_crawl4ai": self.allow_crawl4ai,
            "allow_agent": self.allow_agent,
            "allow_visual_audit": self.allow_visual_audit,
            "allow_llm_extraction": self.allow_llm_extraction,
            "allow_deterministic_interaction": self.allow_deterministic_interaction,
            "max_pages": self.max_pages,
            "max_http_requests": self.max_http_requests,
            "max_browser_navigations": self.max_browser_navigations,
            "max_total_bytes": self.max_total_bytes,
            "max_response_bytes": self.max_response_bytes,
            "max_decompressed_bytes": self.max_decompressed_bytes,
            "max_html_chars": self.max_html_chars,
            "max_duration_s": self.max_duration_s,
            "max_screenshots": self.max_screenshots,
            "max_agent_actions": self.max_agent_actions,
            "max_agent_model_calls": self.max_agent_model_calls,
            "max_agent_tokens": self.max_agent_tokens,
            "max_retries": self.max_retries,
            "max_redirects": self.max_redirects,
            "cache_freshness_s": self.cache_freshness_s,
            "use_conditional_requests": self.use_conditional_requests,
            "stop_when_sufficient": self.stop_when_sufficient,
        }


PROFILE_DEFAULTS: dict[CrawlProfileName, CrawlProfile] = {
    CrawlProfileName.FAST: CrawlProfile(
        name=CrawlProfileName.FAST,
        allow_browser=False,
        allow_crawl4ai=False,
        allow_agent=False,
        allow_visual_audit=False,
        allow_llm_extraction=False,
        allow_deterministic_interaction=False,
        max_pages=2,
        max_http_requests=4,
        max_browser_navigations=0,
        max_total_bytes=1_500_000,
        max_response_bytes=750_000,
        max_decompressed_bytes=1_000_000,
        max_html_chars=250_000,
        max_duration_s=12.0,
        max_screenshots=0,
        max_agent_actions=0,
        max_agent_model_calls=0,
        max_agent_tokens=0,
        max_retries=1,
        max_redirects=5,
        cache_freshness_s=86_400.0,
        use_conditional_requests=True,
        stop_when_sufficient=True,
    ),
    CrawlProfileName.BALANCED: CrawlProfile(
        name=CrawlProfileName.BALANCED,
        allow_browser=True,
        allow_crawl4ai=True,
        allow_agent=False,
        allow_visual_audit=True,
        allow_llm_extraction=True,
        allow_deterministic_interaction=True,
        max_pages=5,
        max_http_requests=8,
        max_browser_navigations=3,
        max_total_bytes=8_000_000,
        max_response_bytes=4_000_000,
        max_decompressed_bytes=4_000_000,
        max_html_chars=800_000,
        max_duration_s=45.0,
        max_screenshots=2,
        max_agent_actions=0,
        max_agent_model_calls=0,
        max_agent_tokens=0,
        max_retries=2,
        max_redirects=8,
        cache_freshness_s=86_400.0,
        use_conditional_requests=True,
        stop_when_sufficient=True,
    ),
    CrawlProfileName.DEEP: CrawlProfile(
        name=CrawlProfileName.DEEP,
        allow_browser=True,
        allow_crawl4ai=True,
        allow_agent=True,
        allow_visual_audit=True,
        allow_llm_extraction=True,
        allow_deterministic_interaction=True,
        max_pages=8,
        max_http_requests=14,
        max_browser_navigations=6,
        max_total_bytes=16_000_000,
        max_response_bytes=4_000_000,
        max_decompressed_bytes=4_000_000,
        max_html_chars=800_000,
        max_duration_s=60.0,
        max_screenshots=5,
        max_agent_actions=6,
        max_agent_model_calls=6,
        max_agent_tokens=16_000,
        max_retries=2,
        max_redirects=8,
        cache_freshness_s=86_400.0,
        use_conditional_requests=True,
        stop_when_sufficient=True,
    ),
}


def resolve_crawl_profile(
    profile: Optional[str | CrawlProfileName | CrawlProfile] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    max_pages_override: Optional[int] = None,
    visual_requested: Optional[bool] = None,
    agent_escalation_enabled: Optional[bool] = None,
) -> CrawlProfile:
    """Resolve and clamp a named crawl profile against settings and overrides."""
    if isinstance(profile, CrawlProfile):
        updated = profile
        if max_pages_override is not None:
            updated = replace(updated, max_pages=max(1, min(int(max_pages_override), 12)))
        if visual_requested is not None and updated.name != CrawlProfileName.FAST:
            updated = replace(updated, allow_visual_audit=bool(visual_requested))
        if agent_escalation_enabled is not None and updated.name != CrawlProfileName.FAST and updated.allow_browser:
            flag = bool(agent_escalation_enabled)
            updated = replace(
                updated,
                allow_agent=flag,
                max_agent_actions=6 if flag and updated.max_agent_actions == 0 else (updated.max_agent_actions if flag else 0),
                max_agent_model_calls=6 if flag and updated.max_agent_model_calls == 0 else (updated.max_agent_model_calls if flag else 0),
                max_agent_tokens=16_000 if flag and updated.max_agent_tokens == 0 else (updated.max_agent_tokens if flag else 0),
            )
        return updated.clamped()
    else:
        source = os.environ if env is None else env
        raw_name = (
            profile.value
            if isinstance(profile, CrawlProfileName)
            else (profile or source.get("CRAWLER_PROFILE") or core_settings.CRAWLER_PROFILE or "balanced")
        )
        cleaned = str(raw_name).strip().lower()
        try:
            key = CrawlProfileName(cleaned)
        except ValueError as exc:
            raise ValueError(f"Unsupported crawl profile: {raw_name!r}") from exc
        base = PROFILE_DEFAULTS[key]

    source = os.environ if env is None else env
    raw_fresh = source.get("CRAWL_CACHE_FRESHNESS_SECONDS")
    freshness = (
        max(0.0, float(raw_fresh))
        if raw_fresh is not None and str(raw_fresh).strip()
        else max(0.0, float(core_settings.CRAWL_CACHE_FRESHNESS_SECONDS))
    )
    raw_cond = source.get("CRAWL_CACHE_CONDITIONAL_REQUESTS")
    conditional = (
        str(raw_cond).strip().lower() in {"1", "true", "yes", "on"}
        if raw_cond is not None and str(raw_cond).strip()
        else bool(core_settings.CRAWL_CACHE_CONDITIONAL_REQUESTS)
    )
    raw_det = source.get("CRAWLER_DETERMINISTIC_INTERACTION")
    det_interact = (
        str(raw_det).strip().lower() in {"1", "true", "yes", "on"}
        if raw_det is not None and str(raw_det).strip()
        else bool(core_settings.CRAWLER_DETERMINISTIC_INTERACTION)
    )

    if agent_escalation_enabled is None:
        raw_agent = source.get("CRAWLER_ADAPTIVE_AGENT_ESCALATION")
        if raw_agent is not None and str(raw_agent).strip():
            agent_flag = str(raw_agent).strip().lower() in {"1", "true", "yes", "on"}
        else:
            agent_flag = base.allow_agent or bool(core_settings.CRAWLER_ADAPTIVE_AGENT_ESCALATION)
    else:
        agent_flag = bool(agent_escalation_enabled)

    # Fast profile never permits browser or agent escalation.
    if base.name == CrawlProfileName.FAST:
        agent_flag = False
        det_interact = False
        allow_vis = False
    else:
        allow_vis = base.allow_visual_audit if visual_requested is None else bool(visual_requested)

    pages = base.max_pages
    if max_pages_override is not None:
        pages = max(1, min(int(max_pages_override), 12))

    resolved = replace(
        base,
        max_pages=pages,
        allow_visual_audit=allow_vis,
        allow_deterministic_interaction=det_interact and base.allow_browser,
        allow_agent=agent_flag and base.allow_browser,
        max_agent_actions=6 if agent_flag and base.allow_browser and base.max_agent_actions == 0 else (
            base.max_agent_actions if agent_flag and base.allow_browser else 0
        ),
        max_agent_model_calls=6 if agent_flag and base.allow_browser and base.max_agent_model_calls == 0 else (
            base.max_agent_model_calls if agent_flag and base.allow_browser else 0
        ),
        max_agent_tokens=16_000 if agent_flag and base.allow_browser and base.max_agent_tokens == 0 else (
            base.max_agent_tokens if agent_flag and base.allow_browser else 0
        ),
        cache_freshness_s=freshness,
        use_conditional_requests=conditional,
    )
    return resolved.clamped()


@dataclass(frozen=True)
class AdaptiveSettings:
    """Global opt-in settings for adaptive multi-engine execution."""

    enabled: bool
    profile: CrawlProfile

    @classmethod
    def from_env(
        cls,
        env: Optional[Mapping[str, str]] = None,
        *,
        profile: Optional[str | CrawlProfileName | CrawlProfile] = None,
        max_pages_override: Optional[int] = None,
    ) -> "AdaptiveSettings":
        source = os.environ if env is None else env
        raw_enabled = source.get("CRAWLER_ADAPTIVE_ENABLED")
        enabled = (
            str(raw_enabled).strip().lower() in {"1", "true", "yes", "on"}
            if raw_enabled is not None and str(raw_enabled).strip()
            else bool(core_settings.CRAWLER_ADAPTIVE_ENABLED)
        )
        return cls(
            enabled=enabled,
            profile=resolve_crawl_profile(
                profile,
                env=source,
                max_pages_override=max_pages_override,
            ),
        )

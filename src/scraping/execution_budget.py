from __future__ import annotations

"""Cumulative per-seed execution budget shared across engines and escalations."""

from dataclasses import dataclass
import time
from typing import Any, Optional

from src.scraping.crawl_profile import CrawlProfile
from src.scraping.engine_contract import CrawlResponse


@dataclass(frozen=True)
class BudgetSnapshot:
    http_requests: int
    browser_navigations: int
    downloaded_bytes: int
    decompressed_bytes: int
    pages_inspected: int
    browser_contexts_used: int
    screenshots: int
    agent_actions: int
    model_calls: int
    model_tokens: int
    retries: int
    engine_promotions: int
    elapsed_s: float
    exhausted_reason: Optional[str]
    resource_limit_events: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "http_requests": self.http_requests,
            "browser_navigations": self.browser_navigations,
            "downloaded_bytes": self.downloaded_bytes,
            "decompressed_bytes": self.decompressed_bytes,
            "pages_inspected": self.pages_inspected,
            "browser_contexts_used": self.browser_contexts_used,
            "screenshots": self.screenshots,
            "agent_actions": self.agent_actions,
            "model_calls": self.model_calls,
            "model_tokens": self.model_tokens,
            "retries": self.retries,
            "engine_promotions": self.engine_promotions,
            "elapsed_s": round(self.elapsed_s, 4),
            "exhausted_reason": self.exhausted_reason,
            "resource_limit_events": list(self.resource_limit_events),
        }


class SharedExecutionBudget:
    """Single cumulative budget across HTTP, Playwright, Crawl4AI, and Browser Use."""

    def __init__(self, profile: CrawlProfile) -> None:
        self.profile = profile
        self.started_at = time.monotonic()
        self.http_requests = 0
        self.browser_navigations = 0
        self.downloaded_bytes = 0
        self.decompressed_bytes = 0
        self.pages_inspected = 0
        self.browser_contexts_used = 0
        self.screenshots = 0
        self.agent_actions = 0
        self.model_calls = 0
        self.model_tokens = 0
        self.retries = 0
        self.engine_promotions = 0
        self.resource_limit_events: list[str] = []

    def elapsed_s(self) -> float:
        return max(0.0, time.monotonic() - self.started_at)

    def remaining_time_s(self) -> float:
        return max(0.0, self.profile.max_duration_s - self.elapsed_s())

    def remaining_bytes(self) -> int:
        return max(0, self.profile.max_total_bytes - self.downloaded_bytes)

    def remaining_pages(self) -> int:
        return max(0, self.profile.max_pages - self.pages_inspected)

    def exhausted_reason(self) -> Optional[str]:
        if self.remaining_time_s() <= 0.0:
            return "duration_budget_exhausted"
        if self.remaining_bytes() <= 0:
            return "byte_budget_exhausted"
        if self.pages_inspected >= self.profile.max_pages:
            return "page_budget_exhausted"
        return None

    def can_run_http(self) -> bool:
        return (
            self.remaining_time_s() > 0.05
            and self.remaining_bytes() > 0
            and self.http_requests < self.profile.max_http_requests
        )

    def can_run_browser(self) -> bool:
        return (
            self.profile.allow_browser
            and self.remaining_time_s() > 0.1
            and self.remaining_bytes() > 0
            and self.browser_navigations < self.profile.max_browser_navigations
        )

    def can_take_screenshot(self) -> bool:
        return (
            self.profile.allow_visual_audit
            and self.profile.allow_browser
            and self.screenshots < self.profile.max_screenshots
            and self.remaining_time_s() > 0.5
            and self.remaining_bytes() > 0
        )

    def can_run_agent(self) -> bool:
        return (
            self.profile.allow_agent
            and self.profile.allow_browser
            and self.profile.max_agent_actions > 0
            and self.profile.max_agent_model_calls > 0
            and self.profile.max_agent_tokens > 0
            and self.agent_actions < self.profile.max_agent_actions
            and self.model_calls < self.profile.max_agent_model_calls
            and self.model_tokens < self.profile.max_agent_tokens
            and self.browser_navigations < self.profile.max_browser_navigations
            and self.remaining_time_s() > 1.0
            and self.remaining_bytes() > 0
        )

    def request_limits(self, *, is_browser: bool) -> dict[str, Any]:
        """Return bounded remaining limits for the next CrawlRequest."""
        rem_bytes = max(1, min(self.profile.max_response_bytes, self.remaining_bytes()))
        rem_decomp = max(1, min(self.profile.max_decompressed_bytes, max(rem_bytes, self.profile.max_decompressed_bytes)))
        rem_time = max(0.05, self.remaining_time_s())
        if is_browser:
            rem_time = max(0.05, rem_time)
        return {
            "timeout_s": rem_time,
            "max_response_bytes": rem_bytes,
            "max_decompressed_bytes": rem_decomp,
            "max_html_chars": self.profile.max_html_chars,
            "max_redirects": self.profile.max_redirects,
        }

    def record_response(self, response: CrawlResponse, *, count_as_page: bool = False) -> None:
        eng = (response.engine or "").lower()
        if eng in {"browser", "crawl4ai", "browser_use"}:
            self.browser_navigations += 1
            self.browser_contexts_used += 1
        else:
            self.http_requests += 1
        dl = int(response.downloaded_bytes or response.response_bytes or 0)
        if dl > 0:
            self.downloaded_bytes += dl
        dec = int(response.decompressed_bytes or 0)
        if dec > 0:
            self.decompressed_bytes += dec
        if count_as_page and response.success:
            self.pages_inspected += 1
        if response.failure is not None and response.failure.value == "limit_exceeded":
            self.resource_limit_events.append(f"{eng or 'unknown'}:limit_exceeded")

    def record_fetch_result(self, result: Any, *, is_browser: bool, count_as_page: bool = False) -> None:
        if is_browser:
            self.browser_navigations += 1
            self.browser_contexts_used += 1
        else:
            self.http_requests += 1
        dl = int(getattr(result, "downloaded_bytes", None) or 0)
        if dl > 0:
            self.downloaded_bytes += dl
        dec = int(getattr(result, "decompressed_bytes", None) or 0)
        if dec > 0:
            self.decompressed_bytes += dec
        if count_as_page and getattr(result, "success", False):
            self.pages_inspected += 1
        fk = getattr(result, "failure_kind", None)
        if fk is not None and getattr(fk, "value", fk) == "limit_exceeded":
            self.resource_limit_events.append(f"{'browser' if is_browser else 'http'}:limit_exceeded")

    def record_promotion(self, reason: str) -> None:
        self.engine_promotions += 1
        if reason:
            self.resource_limit_events.append(f"promotion:{reason}")

    def record_retry(self) -> None:
        self.retries += 1

    def record_screenshot(self, count: int = 1) -> None:
        self.screenshots += max(0, count)

    def record_agent(self, agent_result: dict[str, Any]) -> None:
        resource = agent_result.get("resource") or {}
        actions = agent_result.get("actions") or []
        self.agent_actions += len(actions)
        self.model_calls += int(resource.get("model_calls") or 0)
        self.model_tokens += int(resource.get("tokens") or 0)
        dl = int(resource.get("encoded_bytes") or 0)
        dec = int(resource.get("decoded_bytes") or 0)
        if dl > 0:
            self.downloaded_bytes += dl
        if dec > 0:
            self.decompressed_bytes += dec
        self.browser_navigations += max(1, len(agent_result.get("visited_pages") or ()))
        self.browser_contexts_used += 1
        failure = agent_result.get("failure")
        if isinstance(failure, str) and "limit_exceeded" in failure:
            self.resource_limit_events.append(f"browser_use:{failure}")

    def record_limit_event(self, event: str) -> None:
        if event:
            self.resource_limit_events.append(event)

    def snapshot(self, *, reason_override: Optional[str] = None) -> BudgetSnapshot:
        return BudgetSnapshot(
            http_requests=self.http_requests,
            browser_navigations=self.browser_navigations,
            downloaded_bytes=self.downloaded_bytes,
            decompressed_bytes=self.decompressed_bytes,
            pages_inspected=self.pages_inspected,
            browser_contexts_used=self.browser_contexts_used,
            screenshots=self.screenshots,
            agent_actions=self.agent_actions,
            model_calls=self.model_calls,
            model_tokens=self.model_tokens,
            retries=self.retries,
            engine_promotions=self.engine_promotions,
            elapsed_s=self.elapsed_s(),
            exhausted_reason=reason_override or self.exhausted_reason(),
            resource_limit_events=tuple(self.resource_limit_events),
        )

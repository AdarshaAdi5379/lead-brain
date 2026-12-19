from __future__ import annotations

"""Structured routing telemetry and explainability records for adaptive crawling."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

from src.scraping.engine_contract import FailureKind

if TYPE_CHECKING:
    from src.contact.schema import ContactSignals


@dataclass(frozen=True)
class AdaptiveExecutionTrace:
    """Compact, secret-free record explaining every routing decision for one seed."""

    crawl_profile: str
    initial_engine: str
    website_classification: str
    classification_reasons: tuple[str, ...]
    engine_promotion_reasons: tuple[str, ...]
    engines_used: tuple[str, ...]
    evidence_sufficiency: dict[str, Any]
    cache_hits: int
    cache_stale_hits: int
    cache_misses: int
    revalidated_304: int
    pages_attempted: int
    pages_inspected: int
    failed_pages: int
    network_transfer_bytes: int
    decompressed_bytes: int
    execution_duration_s: float
    deterministic_interactions: int
    agent_actions: int
    agent_model_calls: int
    agent_tokens: int
    agent_escalated: bool
    agent_candidate_only: bool
    resource_limit_events: tuple[str, ...]
    stop_reason: str
    outcome_quality: str  # "complete" | "partial" | "stale" | "unavailable" | "policy_denied" | "access_denied"

    def compact_summary(self) -> dict[str, Any]:
        """Return safe summary for API diagnostics, logs, and engine health."""
        return {
            "crawl_profile": self.crawl_profile,
            "initial_engine": self.initial_engine,
            "website_classification": self.website_classification,
            "classification_reasons": list(self.classification_reasons),
            "engine_promotion_reasons": list(self.engine_promotion_reasons),
            "engines_used": list(self.engines_used),
            "evidence_sufficiency": dict(self.evidence_sufficiency),
            "cache_hits": self.cache_hits,
            "cache_stale_hits": self.cache_stale_hits,
            "cache_misses": self.cache_misses,
            "revalidated_304": self.revalidated_304,
            "pages_attempted": self.pages_attempted,
            "pages_inspected": self.pages_inspected,
            "failed_pages": self.failed_pages,
            "network_transfer_bytes": self.network_transfer_bytes,
            "decompressed_bytes": self.decompressed_bytes,
            "execution_duration_s": round(self.execution_duration_s, 4),
            "deterministic_interactions": self.deterministic_interactions,
            "agent_actions": self.agent_actions,
            "agent_model_calls": self.agent_model_calls,
            "agent_tokens": self.agent_tokens,
            "agent_escalated": self.agent_escalated,
            "agent_candidate_only": self.agent_candidate_only,
            "resource_limit_events": list(self.resource_limit_events),
            "stop_reason": self.stop_reason,
            "outcome_quality": self.outcome_quality,
        }


@dataclass(frozen=True)
class AdaptiveExecutionResult:
    """Complete output from executing one seed through the adaptive policy."""

    home_fetch: Any  # FetchResult
    crawl: Any  # Optional[CrawlResult]
    classification: Any  # WebsiteClassificationReport
    sufficiency: Any  # EvidenceAssessment
    budget: Any  # BudgetSnapshot
    trace: AdaptiveExecutionTrace
    agent_candidates: tuple[dict[str, Any], ...] = ()
    agent_contact_signals: Optional[ContactSignals] = None
    markdown: Optional[str] = None
    failure: Optional[FailureKind] = None

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional


@dataclass(frozen=True)
class PlanQuota:
    """Monthly usage limits and LLM cost-guard defaults for a billing tier."""

    tier: str
    monthly_credits: int
    monthly_chat_quota: int
    max_pages_per_site: int
    max_job_llm_cost_usd: float
    bulk_llm_model: str = "openrouter/free"
    discovery_credit_cost: int = 0
    audit_credit_cost: int = 1


PLAN_QUOTAS: dict[str, PlanQuota] = {
    "free": PlanQuota(
        tier="free",
        monthly_credits=25,
        monthly_chat_quota=20,
        max_pages_per_site=3,
        max_job_llm_cost_usd=0.10,
    ),
    "starter": PlanQuota(
        tier="starter",
        monthly_credits=250,
        monthly_chat_quota=200,
        max_pages_per_site=5,
        max_job_llm_cost_usd=0.50,
    ),
    "pro": PlanQuota(
        tier="pro",
        monthly_credits=1000,
        monthly_chat_quota=1000,
        max_pages_per_site=8,
        max_job_llm_cost_usd=2.00,
    ),
    "agency": PlanQuota(
        tier="agency",
        monthly_credits=5000,
        monthly_chat_quota=5000,
        max_pages_per_site=10,
        max_job_llm_cost_usd=10.00,
    ),
}

PLAN_MONTHLY_CREDITS: dict[str, int] = {
    tier: quota.monthly_credits for tier, quota in PLAN_QUOTAS.items()
}


def get_plan_quota(plan_tier: Optional[str]) -> PlanQuota:
    """Return quota configuration for ``plan_tier`` (defaults safely to ``free``)."""
    clean = (plan_tier or "free").strip().lower()
    return PLAN_QUOTAS.get(clean, PLAN_QUOTAS["free"])


def current_month_start(now: Optional[datetime] = None) -> datetime:
    """UTC timestamp for the start of the active calendar billing month."""
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    else:
        ref = ref.astimezone(timezone.utc)
    return ref.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

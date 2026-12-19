from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from src.billing.plans import PLAN_MONTHLY_CREDITS, get_plan_quota

SUPPORTED_BILLING_EVENTS = frozenset(
    {
        "subscription.created",
        "subscription.updated",
        "subscription.canceled",
        "invoice.paid",
    }
)


@dataclass(frozen=True)
class ParsedBillingEvent:
    """Normalized billing event extracted from native, Stripe, or Polar payloads."""

    event_id: str
    event_type: str
    workspace_id: str
    provider: str
    plan_tier: str
    monthly_credits: int
    customer_id: Optional[str] = None
    subscription_id: Optional[str] = None
    grant_credits: bool = False
    has_plan_tier: bool = False


def _first_not_none(*values: Any) -> Any:
    for val in values:
        if val is not None:
            return val
    return None


def parse_billing_webhook(payload: dict[str, Any]) -> ParsedBillingEvent:
    """Normalize flat, Stripe-style, and Polar-style webhook payloads."""
    if not isinstance(payload, dict):
        raise ValueError("Webhook payload must be a JSON object.")

    event_id = str(payload.get("event_id") or payload.get("id") or "").strip()
    raw_type = str(payload.get("type") or "").strip()
    event_type = _normalize_event_type(raw_type)

    data_obj = payload.get("data")
    if isinstance(data_obj, dict) and isinstance(data_obj.get("object"), dict):
        nested = data_obj["object"]
    elif isinstance(data_obj, dict):
        nested = data_obj
    else:
        nested = {}

    metadata = nested.get("metadata") if isinstance(nested.get("metadata"), dict) else {}
    top_meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}

    workspace_id = str(
        payload.get("workspace_id")
        or metadata.get("workspace_id")
        or top_meta.get("workspace_id")
        or ""
    ).strip()
    if not event_id or not event_type or not workspace_id:
        raise ValueError("Webhook event must include event_id, type, and workspace_id.")
    if event_type not in SUPPORTED_BILLING_EVENTS:
        raise ValueError(f"Unsupported billing webhook type: {raw_type!r}")

    raw_plan = _first_not_none(
        payload.get("plan_tier"),
        nested.get("plan_tier"),
        metadata.get("plan_tier"),
        top_meta.get("plan_tier"),
    )
    has_plan_tier = bool(str(raw_plan or "").strip())
    plan_tier = str(raw_plan or "starter").strip().lower()
    if plan_tier not in PLAN_MONTHLY_CREDITS:
        plan_tier = "starter"
        has_plan_tier = False

    raw_credits = _first_not_none(
        payload.get("credits"),
        nested.get("credits"),
        metadata.get("credits"),
        top_meta.get("credits"),
    )
    monthly_credits = (
        max(0, int(raw_credits))
        if raw_credits is not None
        else get_plan_quota(plan_tier).monthly_credits
    )
    provider = str(
        _first_not_none(payload.get("provider"), metadata.get("provider"), "stripe")
    ).strip().lower()

    customer_id = _first_not_none(
        payload.get("customer_id"), nested.get("customer"), nested.get("customer_id")
    )
    subscription_id = _first_not_none(
        payload.get("subscription_id"),
        nested.get("subscription"),
        nested.get("id") if "subscription" in raw_type else None,
    )
    grant_credits = bool(payload.get("grant_credits")) or event_type == "invoice.paid"

    return ParsedBillingEvent(
        event_id=event_id,
        event_type=event_type,
        workspace_id=workspace_id,
        provider=provider or "stripe",
        plan_tier=plan_tier,
        monthly_credits=monthly_credits,
        customer_id=str(customer_id) if customer_id is not None else None,
        subscription_id=str(subscription_id) if subscription_id is not None else None,
        grant_credits=grant_credits,
        has_plan_tier=has_plan_tier,
    )


def _normalize_event_type(raw_type: str) -> str:
    lowered = raw_type.strip().lower()
    aliases = {
        "customer.subscription.created": "subscription.created",
        "customer.subscription.updated": "subscription.updated",
        "customer.subscription.deleted": "subscription.canceled",
        "invoice.payment_succeeded": "invoice.paid",
        "order.paid": "invoice.paid",
    }
    return aliases.get(lowered, lowered)

from __future__ import annotations

import json

from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from src.billing import managed, stripe
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status

from api.schemas import (
    ApiEnvelope,
    BillingCheckoutRequest,
    BillingPortalRequest,
    ok_response,
)
from api.security import (
    AuthContext,
    enforce_webhook_rate_limit,
    get_auth_context,
    require_admin_role,
    verify_hmac_signature,
)
from src.billing.plans import PLAN_MONTHLY_CREDITS, current_month_start, get_plan_quota
from src.billing.webhooks import parse_billing_webhook

router = APIRouter(tags=["billing"])


def _hosted(request, ctx, product):
    if not managed.enabled():
        raise HTTPException(404, "Managed billing disabled")
    container = request.app.state.container
    try:
        url = stripe.session_url(container.repositories.engine, ctx.workspace_id,
                                 product, container.settings.cors_origins[0])
    except stripe.ProviderError as exc:
        raise HTTPException(503, str(exc)) from None
    return ok_response({"portal_url" if product == "portal" else "checkout_url": url})


@router.post("/billing/credits")
def buy_credits(request: Request, ctx: AuthContext = Depends(require_admin_role)):
    return _hosted(request, ctx, "credits")


class Consent(BaseModel):
    origin: str | None


@router.post("/billing/consent")
def consent(body: Consent, request: Request, ctx: AuthContext = Depends(require_admin_role)):
    if not managed.enabled() or not ctx.user_id:
        raise HTTPException(403, "Managed workspace administrator required")
    try:
        managed.set_consent(request.app.state.container.repositories.engine,
                            ctx.workspace_id, ctx.user_id, body.origin)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return ok_response({"origin": body.origin})


@router.get("/billing/summary", response_model=ApiEnvelope[dict[str, Any]])
def get_billing_summary(
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    container = request.app.state.container
    ws_repo = container.repositories.workspaces
    summary = ws_repo.get_billing_summary(ctx.workspace_id)
    quota = get_plan_quota(summary.get("plan_tier"))
    used_chats = container.repositories.chat.count_monthly_assistant_messages(
        ctx.workspace_id, since=current_month_start()
    )

    if managed.enabled():
        data = managed.usage(container.repositories.engine, ctx.workspace_id)
        used_chats = data["chats"]
        summary["managed"] = {
            **data, "origin": managed.origin(), "limits": managed.limits(quota.tier),
            "owner": ctx.role == "owner",
            "can_manage": ctx.role in ("owner", "admin"), "pack": stripe.PACK,
            "plans": PLAN_MONTHLY_CREDITS, "source": container.settings.source_url,
        }
    summary["quotas"] = {
        "monthly_credits": quota.monthly_credits,
        "monthly_chat_quota": quota.monthly_chat_quota,
        "max_pages_per_site": quota.max_pages_per_site,
        "max_job_llm_cost_usd": quota.max_job_llm_cost_usd,
        "bulk_llm_model": quota.bulk_llm_model,
    }
    summary["chat_usage"] = {
        "used": used_chats,
        "limit": quota.monthly_chat_quota,
        "remaining": max(0, quota.monthly_chat_quota - used_chats),
    }
    summary["recent_ledger"] = [
        {
            "id": str(item["id"]),
            "delta": int(item["delta"]),
            "balance_after": int(item["balance_after"]),
            "reason": item["reason"],
            "created_at": item["created_at"].isoformat() if item.get("created_at") else None,
        }
        for item in summary.get("recent_ledger") or []
    ]
    if summary.get("subscription"):
        sub = dict(summary["subscription"])
        sub["id"] = str(sub["id"])
        sub["workspace_id"] = str(sub["workspace_id"])
        for dt_key in ("current_period_start", "current_period_end", "created_at", "updated_at"):
            if sub.get(dt_key) is not None and hasattr(sub[dt_key], "isoformat"):
                sub[dt_key] = sub[dt_key].isoformat()
        summary["subscription"] = sub
    if managed.enabled() and ctx.role not in ("admin", "owner"):
        summary["recent_ledger"] = []
        if summary["subscription"]:
            for key in ("external_customer_id", "external_subscription_id"):
                summary["subscription"].pop(key, None)
    return ok_response(summary)


@router.post("/billing/checkout", response_model=ApiEnvelope[dict[str, Any]])
def create_checkout_session(
    body: BillingCheckoutRequest,
    request: Request,
    ctx: AuthContext = Depends(require_admin_role),
) -> dict[str, Any]:
    settings = request.app.state.container.settings
    if managed.enabled():
        return _hosted(request, ctx, body.plan_tier)
    if settings.environment in {"production", "selfhost"}:
        raise HTTPException(404, "Managed billing disabled")
    credits = PLAN_MONTHLY_CREDITS[body.plan_tier]
    checkout_url = (
        f"{settings.billing_checkout_base_url}"
        f"?workspace_id={ctx.workspace_id}&plan={body.plan_tier}"
    )
    return ok_response(
        {
            "checkout_url": checkout_url,
            "plan_tier": body.plan_tier,
            "monthly_credits": credits,
            "workspace_id": ctx.workspace_id,
        }
    )


@router.post("/billing/portal", response_model=ApiEnvelope[dict[str, Any]])
def create_billing_portal(
    body: BillingPortalRequest,
    request: Request,
    ctx: AuthContext = Depends(require_admin_role),
) -> dict[str, Any]:
    if managed.enabled():
        return _hosted(request, ctx, "portal")
    del body
    settings = request.app.state.container.settings
    if settings.environment in {"production", "selfhost"}:
        raise HTTPException(404, "Managed billing disabled")
    portal_url = f"{settings.billing_portal_base_url}?workspace_id={ctx.workspace_id}"
    return ok_response({"portal_url": portal_url, "workspace_id": ctx.workspace_id})


@router.post(
    "/webhooks/billing",
    response_model=ApiEnvelope[dict[str, Any]],
    dependencies=[Depends(enforce_webhook_rate_limit)],
)
async def handle_billing_webhook(
    request: Request,
    x_billing_signature: Optional[str] = Header(default=None, alias="X-Billing-Signature"),
) -> dict[str, Any]:
    container = request.app.state.container
    if managed.enabled():
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 512_000:
                raise HTTPException(413, "Event too large")
            raw.extend(chunk)
        try:
            event_id = await run_in_threadpool(
                stripe.notify, container.repositories.engine, bytes(raw),
                request.headers.get("stripe-signature"), container.settings.billing_webhook_secret)
        except (ValueError, TypeError, KeyError, AttributeError):
            raise HTTPException(400, "Invalid Stripe event") from None
        return ok_response({"event_id": event_id, "accepted": True})
    if container.settings.environment in {"production", "selfhost"}:
        raise HTTPException(404, "Managed billing disabled")
    raw_body = await request.body()
    verify_hmac_signature(
        raw_body, x_billing_signature, container.settings.billing_webhook_secret
    )
    try:
        raw_payload = json.loads(raw_body.decode("utf-8"))
        event = parse_billing_webhook(raw_payload)
    except (UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc

    ws_repo = container.repositories.workspaces
    try:
        processed = ws_repo.apply_billing_event(
            event.workspace_id,
            event_id=event.event_id,
            event_type=event.event_type,
            provider=event.provider,
            plan_tier=event.plan_tier,
            monthly_credits=(
                PLAN_MONTHLY_CREDITS["free"]
                if event.event_type == "subscription.canceled"
                else event.monthly_credits
            ),
            customer_id=event.customer_id,
            subscription_id=event.subscription_id,
            grant_credits=event.grant_credits,
            update_plan=event.has_plan_tier or bool(event.subscription_id),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc

    return ok_response(
        {
            "event_id": event.event_id,
            "type": event.event_type,
            "processed": True,
            "duplicate": not processed,
        }
    )

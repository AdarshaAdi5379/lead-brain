"""Managed-only entitlements. PostgreSQL serializes admissions across replicas."""
from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

from sqlalchemy import text

from src.billing.plans import get_plan_quota


def enabled():
    return os.getenv("LEADBRAIN_MANAGED") == "1"


class QuotaExceeded(ValueError):
    pass


def origin():
    return os.getenv("AI_REMOTE_ALLOWED_ORIGINS", "").strip().rstrip("/").lower()


def validate_inference():
    from urllib.parse import urlsplit
    target = urlsplit(origin())
    if origin() and (target.scheme != "https" or not target.hostname or target.username
                     or target.password or target.query or target.path or target.fragment
                     or "," in origin() or any(c.isspace() for c in origin())):
        raise RuntimeError("Expected one HTTPS inference origin")
    for selector, allowed, prefix in [
        ("CHAT_LLM_BACKEND", "openai", "CHAT_OPENAI_COMPATIBLE"),
        ("LLM_PROVIDER", "openai-compatible", "LLM")
    ]:
        mode = os.getenv(selector, "none")
        if mode == "none":
            continue
        if (mode != allowed or not origin() or not os.getenv(prefix + "_MODEL")
                or os.getenv(prefix + "_BASE_URL", "").rstrip("/") != origin()+"/v1"):
            raise RuntimeError("Invalid managed AI provider or destination")


def limits(tier):
    quota = get_plan_quota(tier)
    jobs, batch = {"free": (1, 50), "starter": (2, 100), "pro": (4, 250),
                   "agency": (8, 500)}[quota.tier]
    return {"active_jobs": jobs, "batch": batch,
            "chats": quota.monthly_chat_quota, "requests": quota.monthly_chat_quota,
            "concurrency": min(jobs, 3)}


def account(db, workspace):
    db.execute(text("INSERT INTO managed_accounts(workspace_id) VALUES (:w) ON CONFLICT DO NOTHING"),
               {"w": workspace})


def set_consent(engine, workspace, actor, destination):
    if destination is not None and (not origin() or destination != origin()):
        raise ValueError("Provider changed or disabled")
    with engine.begin() as db:
        account(db, workspace)
        db.execute(text("""UPDATE managed_accounts SET consent_origin=:o,
                    consent_actor=:a, consent_at=now() WHERE workspace_id=:w"""),
                   {"w": workspace, "a": actor, "o": destination})


def usage(engine, workspace):
    with engine.connect() as db:
        row = db.execute(text("""
          SELECT coalesce(u.requests,0) AS requests, coalesce(u.chats,0) AS chats,
                 a.consent_origin, a.reconciled_at, a.customer_id IS NOT NULL AS has_customer
          FROM workspaces w LEFT JOIN managed_accounts a ON a.workspace_id=w.id
          LEFT JOIN managed_usage u ON u.workspace_id=w.id
            AND u.month=date_trunc('month', now() AT TIME ZONE 'UTC')::date
          WHERE w.id=:w"""), {"w": workspace}).mappings().one()
        return dict(row)


def reserve(engine, workspace, kind, slots=None):
    # A committed admission is charged even when the provider times out.
    assert kind in ("requests", "chats")
    with engine.begin() as db:
        args = {"w": workspace}
        tier = db.scalar(text("SELECT plan_tier FROM workspaces WHERE id=:w FOR UPDATE"), args)
        caps = limits(tier)
        if kind == "requests":
            permitted = db.scalar(text("""SELECT consent_origin FROM managed_accounts
                         WHERE workspace_id=:w FOR UPDATE"""), args)
            if not origin() or permitted != origin() or slots is None:
                raise QuotaExceeded("Workspace inference disabled")
            for prefix, count in [("global", min(32, int(os.getenv("AI_MAX_CONCURRENCY", "2")))),
                                  (str(workspace), caps["concurrency"])]:
                if not any(slots.scalar(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:k,0))"),
                                        {"k": f"ai:{prefix}:{i}"}) for i in range(count)):
                    raise QuotaExceeded("Inference busy")
        args.update(month=datetime.now(timezone.utc).date().replace(day=1), cap=caps[kind])
        result = db.scalar(text(f"""
            INSERT INTO managed_usage(workspace_id,month,{kind}) VALUES (:w,:month,1)
            ON CONFLICT(workspace_id,month) DO UPDATE SET {kind}=managed_usage.{kind}+1
            WHERE managed_usage.{kind}<:cap RETURNING {kind}"""), args)
        if result is None:
            raise QuotaExceeded("Monthly quota reached")


_scope = ContextVar("managed_inference", default=None)


@contextmanager
def inference_scope(engine, workspace):
    token = _scope.set((engine, workspace))
    try:
        yield
    finally:
        _scope.reset(token)


@contextmanager
def inference_slot():
    if not _scope.get():
        raise QuotaExceeded("Workspace context required")
    engine, workspace = _scope.get()
    # Transaction-scoped locks automatically disappear on disconnect or crash.
    with engine.begin() as slots:
        reserve(engine, workspace, "requests", slots)
        yield

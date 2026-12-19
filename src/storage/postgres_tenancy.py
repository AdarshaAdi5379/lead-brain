from __future__ import annotations

import uuid
from src.billing import managed
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

from sqlalchemy import Engine, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from src.storage.models import (
    ChatMessage,
    ChatSession,
    CreditLedgerEntry,
    Job,
    JobEvent,
    Subscription,
    User,
    Workspace,
    WorkspaceApiKey,
    WorkspaceMember,
)
from src.storage.repositories import ChatRepository, JobRepository, WorkspaceRepository


def coerce_uuid(value: uuid.UUID | str) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _model_dict(row: Any) -> dict[str, Any]:
    return {col.name: getattr(row, col.name) for col in row.__table__.columns}


class PostgresWorkspaceRepository(WorkspaceRepository):
    """PostgreSQL tenancy, user, membership, and atomic credit ledger repository."""

    def __init__(self, session_factory: sessionmaker[Session] | Engine) -> None:
        if isinstance(session_factory, Engine):
            self._session_factory = sessionmaker(bind=session_factory, expire_on_commit=False)
        else:
            self._session_factory = session_factory

    @contextmanager
    def _session(self) -> Iterator[Session]:
        session = self._session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def create_workspace(
        self,
        *,
        name: str,
        slug: str,
        clerk_org_id: Optional[str] = None,
        plan_tier: str = "free",
        credit_balance: int = 0,
    ) -> dict[str, Any]:
        with self._session() as session:
            ws = Workspace(
                name=name.strip(),
                slug=slug.strip(),
                clerk_org_id=clerk_org_id,
                plan_tier=plan_tier,
                credit_balance=int(credit_balance),
            )
            session.add(ws)
            session.flush()
            return _model_dict(ws)

    def get_workspace(self, workspace_id: uuid.UUID | str) -> Optional[dict[str, Any]]:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            ws = session.get(Workspace, ws_uuid)
            return _model_dict(ws) if ws is not None else None

    def get_workspace_by_slug(self, slug: str) -> Optional[dict[str, Any]]:
        with self._session() as session:
            ws = session.execute(
                select(Workspace).where(Workspace.slug == slug.strip())
            ).scalar_one_or_none()
            return _model_dict(ws) if ws is not None else None

    def ensure_workspace(
        self,
        *,
        slug: str,
        name: str,
        clerk_org_id: Optional[str] = None,
    ) -> dict[str, Any]:
        clean_slug = slug.strip()
        with self._session() as session:
            stmt = (
                pg_insert(Workspace)
                .values(
                    id=uuid.uuid4(),
                    name=name.strip(),
                    slug=clean_slug,
                    clerk_org_id=clerk_org_id,
                )
                .on_conflict_do_nothing(index_elements=["slug"])
            )
            session.execute(stmt)
            ws = session.execute(
                select(Workspace).where(Workspace.slug == clean_slug)
            ).scalar_one()
            return _model_dict(ws)

    def upsert_user(
        self,
        *,
        email: str,
        clerk_user_id: Optional[str] = None,
        full_name: Optional[str] = None,
    ) -> dict[str, Any]:
        clean_email = email.strip().lower()
        with self._session() as session:
            stmt = (
                pg_insert(User)
                .values(
                    id=uuid.uuid4(),
                    email=clean_email,
                    clerk_user_id=clerk_user_id,
                    full_name=full_name,
                )
                .on_conflict_do_update(
                    index_elements=["email"],
                    where=(User.clerk_user_id.is_(None) | (User.clerk_user_id == clerk_user_id))
                          if managed.enabled() and clerk_user_id else None,
                    set_={
                        "clerk_user_id": func.coalesce(
                            pg_insert(User).excluded.clerk_user_id,
                            User.clerk_user_id,
                        ),
                        "full_name": func.coalesce(
                            func.nullif(func.btrim(pg_insert(User).excluded.full_name), ""),
                            User.full_name,
                        ),
                        "updated_at": datetime.now(timezone.utc),
                    },
                )
                .returning(User)
            )
            user = session.execute(stmt).scalar_one_or_none()
            if user is None:
                raise ValueError("Email belongs to another identity")
            return _model_dict(user)

    def add_member(
        self,
        workspace_id: uuid.UUID | str,
        user_id: uuid.UUID | str,
        *,
        role: str = "member",
    ) -> dict[str, Any]:
        ws_uuid = coerce_uuid(workspace_id)
        u_uuid = coerce_uuid(user_id)
        with self._session() as session:
            if managed.enabled():
                session.get(Workspace, ws_uuid, with_for_update=True)
                existing = session.scalar(select(WorkspaceMember).where(
                    WorkspaceMember.workspace_id == ws_uuid, WorkspaceMember.user_id == u_uuid))
                if existing:
                    return _model_dict(existing)
                count = session.scalar(select(func.count()).select_from(WorkspaceMember).where(
                    WorkspaceMember.workspace_id == ws_uuid))
                if count >= 50:
                    raise managed.QuotaExceeded("Workspace member limit reached")
            stmt = (
                pg_insert(WorkspaceMember)
                .values(
                    id=uuid.uuid4(),
                    workspace_id=ws_uuid,
                    user_id=u_uuid,
                    role=role,
                )
                .on_conflict_do_update(
                    constraint="ux_workspace_members_ws_user",
                    set_={"role": role},
                )
                .returning(WorkspaceMember)
            )
            member = session.execute(stmt).scalar_one()
            return _model_dict(member)

    def has_ledger_idempotency_key(
        self, workspace_id: uuid.UUID | str, idempotency_key: str
    ) -> bool:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            row = session.execute(
                select(CreditLedgerEntry.id).where(
                    CreditLedgerEntry.workspace_id == ws_uuid,
                    CreditLedgerEntry.idempotency_key == idempotency_key,
                )
            ).scalar_one_or_none()
            return row is not None

    def record_credit_delta(
        self,
        workspace_id: uuid.UUID | str,
        *,
        delta: int,
        reason: str,
        job_id: Optional[uuid.UUID | str] = None,
        idempotency_key: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        ws_uuid = coerce_uuid(workspace_id)
        j_uuid = coerce_uuid(job_id) if job_id is not None else None
        with self._session() as session:
            # Lock the workspace row first so concurrent retries serialize before
            # inspecting idempotency keys and never race into a unique violation.
            ws = session.execute(
                select(Workspace).where(Workspace.id == ws_uuid).with_for_update()
            ).scalar_one()
            if reason == "monthly_free" and ws.plan_tier != "free":
                return {}
            if idempotency_key:
                existing = session.execute(
                    select(CreditLedgerEntry).where(
                        CreditLedgerEntry.workspace_id == ws_uuid,
                        CreditLedgerEntry.idempotency_key == idempotency_key,
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    return _model_dict(existing)

            new_balance = int(ws.credit_balance) + int(delta)
            if new_balance < 0:
                raise ValueError(
                    f"Insufficient credits for workspace {ws_uuid}: "
                    f"balance={ws.credit_balance}, delta={delta}"
                )
            ws.credit_balance = new_balance
            ws.updated_at = datetime.now(timezone.utc)
            entry = CreditLedgerEntry(
                workspace_id=ws_uuid,
                job_id=j_uuid,
                delta=int(delta),
                balance_after=new_balance,
                reason=reason,
                idempotency_key=idempotency_key,
                metadata_json=dict(metadata or {}),
            )
            session.add(entry)
            session.flush()
            return _model_dict(entry)

    def get_membership(
        self, workspace_id: uuid.UUID | str, user_id: uuid.UUID | str
    ) -> Optional[dict[str, Any]]:
        ws_uuid = coerce_uuid(workspace_id)
        u_uuid = coerce_uuid(user_id)
        with self._session() as session:
            row = session.execute(
                select(WorkspaceMember).where(
                    WorkspaceMember.workspace_id == ws_uuid,
                    WorkspaceMember.user_id == u_uuid,
                )
            ).scalar_one_or_none()
            return _model_dict(row) if row is not None else None

    def list_user_workspaces(self, user_id: uuid.UUID | str) -> list[dict[str, Any]]:
        u_uuid = coerce_uuid(user_id)
        with self._session() as session:
            rows = session.execute(
                select(Workspace, WorkspaceMember.role)
                .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
                .where(WorkspaceMember.user_id == u_uuid)
                .order_by(Workspace.created_at.asc())
            ).all()
            return [dict(_model_dict(ws), role=role) for ws, role in rows]

    def list_workspace_members(self, workspace_id: uuid.UUID | str) -> list[dict[str, Any]]:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            rows = session.execute(
                select(User, WorkspaceMember.role, WorkspaceMember.created_at)
                .join(WorkspaceMember, WorkspaceMember.user_id == User.id)
                .where(WorkspaceMember.workspace_id == ws_uuid)
                .order_by(WorkspaceMember.created_at.asc())
            ).all()
            return [
                {
                    "user_id": str(user.id),
                    "email": user.email,
                    "full_name": user.full_name,
                    "role": role,
                    "created_at": created_at,
                }
                for user, role, created_at in rows
            ]

    def create_api_key(
        self,
        workspace_id: uuid.UUID | str,
        *,
        name: str,
        key_prefix: str,
        key_hash: str,
        created_by_user_id: Optional[uuid.UUID | str] = None,
    ) -> dict[str, Any]:
        ws_uuid = coerce_uuid(workspace_id)
        creator = coerce_uuid(created_by_user_id) if created_by_user_id is not None else None
        with self._session() as session:
            if managed.enabled():
                session.get(Workspace, ws_uuid, with_for_update=True)
                count = session.scalar(select(func.count()).select_from(WorkspaceApiKey).where(
                    WorkspaceApiKey.workspace_id == ws_uuid, WorkspaceApiKey.revoked_at.is_(None)))
                if count >= 10:
                    raise managed.QuotaExceeded("Revoke an existing key before adding another")
            row = WorkspaceApiKey(
                workspace_id=ws_uuid,
                created_by_user_id=creator,
                name=name.strip(),
                key_prefix=key_prefix,
                key_hash=key_hash,
            )
            session.add(row)
            session.flush()
            return _model_dict(row)

    def list_api_keys(self, workspace_id: uuid.UUID | str) -> list[dict[str, Any]]:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            rows = session.execute(
                select(WorkspaceApiKey)
                .where(WorkspaceApiKey.workspace_id == ws_uuid)
                .order_by(WorkspaceApiKey.created_at.desc())
            ).scalars()
            return [_model_dict(row) for row in rows]

    def get_api_key_by_hash(self, key_hash: str) -> Optional[dict[str, Any]]:
        with self._session() as session:
            row = session.execute(
                select(WorkspaceApiKey).where(
                    WorkspaceApiKey.key_hash == key_hash,
                    WorkspaceApiKey.revoked_at.is_(None),
                )
            ).scalar_one_or_none()
            return _model_dict(row) if row is not None else None

    def revoke_api_key(
        self, workspace_id: uuid.UUID | str, key_id: uuid.UUID | str
    ) -> bool:
        ws_uuid = coerce_uuid(workspace_id)
        k_uuid = coerce_uuid(key_id)
        with self._session() as session:
            res = session.execute(
                update(WorkspaceApiKey)
                .where(
                    WorkspaceApiKey.id == k_uuid,
                    WorkspaceApiKey.workspace_id == ws_uuid,
                    WorkspaceApiKey.revoked_at.is_(None),
                )
                .values(revoked_at=datetime.now(timezone.utc))
            )
            return bool(res.rowcount and res.rowcount > 0)

    def get_billing_summary(self, workspace_id: uuid.UUID | str) -> dict[str, Any]:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            ws = session.get(Workspace, ws_uuid)
            if ws is None:
                raise ValueError(f"Workspace {ws_uuid} not found")
            sub = session.execute(
                select(Subscription)
                .where(Subscription.workspace_id == ws_uuid)
                .order_by(Subscription.updated_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            ledger = list(
                session.execute(
                    select(CreditLedgerEntry)
                    .where(CreditLedgerEntry.workspace_id == ws_uuid)
                    .order_by(CreditLedgerEntry.created_at.desc())
                    .limit(20)
                ).scalars()
            )
            return {
                "workspace_id": str(ws.id),
                "plan_tier": ws.plan_tier,
                "credit_balance": int(ws.credit_balance),
                "subscription": _model_dict(sub) if sub is not None else None,
                "recent_ledger": [_model_dict(entry) for entry in ledger],
            }

    def upsert_subscription(
        self,
        workspace_id: uuid.UUID | str,
        *,
        provider: str,
        plan_tier: str,
        status: str,
        monthly_credits: int,
        external_customer_id: Optional[str] = None,
        external_subscription_id: Optional[str] = None,
    ) -> dict[str, Any]:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            ws = session.get(Workspace, ws_uuid)
            if ws is None:
                raise ValueError(f"Workspace {ws_uuid} not found")
            ws.plan_tier = plan_tier
            ws.updated_at = datetime.now(timezone.utc)
            existing = None
            if external_subscription_id:
                existing = session.execute(
                    select(Subscription).where(
                        Subscription.external_subscription_id == external_subscription_id
                    )
                ).scalar_one_or_none()
            if existing is not None:
                if existing.workspace_id != ws_uuid:
                    raise ValueError("Subscription belongs to another workspace")
                existing.status = status
                existing.plan_tier = plan_tier
                existing.monthly_credits = int(monthly_credits)
                existing.external_customer_id = external_customer_id or existing.external_customer_id
                existing.updated_at = datetime.now(timezone.utc)
                session.flush()
                return _model_dict(existing)
            sub = Subscription(
                workspace_id=ws_uuid,
                provider=provider,
                external_customer_id=external_customer_id,
                external_subscription_id=external_subscription_id,
                plan_tier=plan_tier,
                status=status,
                monthly_credits=int(monthly_credits),
            )
            session.add(sub)
            session.flush()
            return _model_dict(sub)

    def apply_billing_event(
        self,
        workspace_id: uuid.UUID | str,
        *,
        event_id: str,
        event_type: str,
        provider: str,
        plan_tier: str,
        monthly_credits: int,
        customer_id: Optional[str] = None,
        subscription_id: Optional[str] = None,
        grant_credits: bool = False,
        update_plan: bool = True,
    ) -> bool:
        ws_uuid = coerce_uuid(workspace_id)
        evt_key = f"billing_evt:{event_id}"
        with self._session() as session:
            ws = session.execute(
                select(Workspace).where(Workspace.id == ws_uuid).with_for_update()
            ).scalar_one_or_none()
            if ws is None:
                raise ValueError(f"Workspace {ws_uuid} not found")
            seen = session.execute(
                select(CreditLedgerEntry.id).where(
                    CreditLedgerEntry.workspace_id == ws_uuid,
                    CreditLedgerEntry.idempotency_key == evt_key,
                )
            ).scalar_one_or_none()
            if seen is not None:
                return False

            now = datetime.now(timezone.utc)
            if event_type in ("subscription.created", "subscription.updated", "subscription.canceled") or (
                event_type == "invoice.paid" and update_plan
            ):
                target_tier = "free" if event_type == "subscription.canceled" else plan_tier
                target_status = "canceled" if event_type == "subscription.canceled" else "active"
                target_credits = int(monthly_credits)
                ws.plan_tier = target_tier
                ws.updated_at = now
                existing_sub = None
                if subscription_id:
                    existing_sub = session.execute(
                        select(Subscription).where(
                            Subscription.external_subscription_id == subscription_id
                        )
                    ).scalar_one_or_none()
                if existing_sub is not None:
                    if existing_sub.workspace_id != ws_uuid:
                        raise ValueError("Subscription belongs to another workspace")
                    existing_sub.status = target_status
                    existing_sub.plan_tier = target_tier
                    existing_sub.monthly_credits = target_credits
                    existing_sub.external_customer_id = customer_id or existing_sub.external_customer_id
                    existing_sub.updated_at = now
                else:
                    session.add(
                        Subscription(
                            workspace_id=ws_uuid,
                            provider=provider,
                            external_customer_id=customer_id,
                            external_subscription_id=subscription_id,
                            plan_tier=target_tier,
                            status=target_status,
                            monthly_credits=target_credits,
                        )
                    )

            delta = (
                int(monthly_credits)
                if (
                    (event_type == "invoice.paid" or (event_type in ("subscription.created", "subscription.updated") and grant_credits))
                    and int(monthly_credits) > 0
                )
                else 0
            )
            ws.credit_balance = int(ws.credit_balance) + delta
            ws.updated_at = now
            session.add(
                CreditLedgerEntry(
                    workspace_id=ws_uuid,
                    job_id=None,
                    delta=delta,
                    balance_after=ws.credit_balance,
                    reason="subscription_grant" if delta > 0 else f"webhook:{event_type}",
                    idempotency_key=evt_key,
                    metadata_json={
                        "event_id": event_id,
                        "event_type": event_type,
                        "plan_tier": plan_tier,
                        "provider": provider,
                    },
                )
            )
            session.flush()
            return True


class PostgresJobRepository(JobRepository):
    """Tenant-scoped PostgreSQL job persistence."""

    def __init__(self, session_factory: sessionmaker[Session] | Engine) -> None:
        if isinstance(session_factory, Engine):
            self._session_factory = sessionmaker(bind=session_factory, expire_on_commit=False)
        else:
            self._session_factory = session_factory

    @contextmanager
    def _session(self) -> Iterator[Session]:
        session = self._session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def create_job(
        self,
        workspace_id: uuid.UUID | str,
        *,
        job_type: str,
        params: Optional[dict[str, Any]] = None,
        task_spec: Optional[dict[str, Any]] = None,
        clarification_id: uuid.UUID | None = None,
        total_items: int = 0,
        created_by_user_id: Optional[uuid.UUID | str] = None,
    ) -> dict[str, Any]:
        ws_uuid = coerce_uuid(workspace_id)
        creator = coerce_uuid(created_by_user_id) if created_by_user_id is not None else None
        with self._session() as session:
            if managed.enabled():
                ws = session.get(Workspace, ws_uuid, with_for_update=True)
                caps = managed.limits(ws.plan_tier)
                active = session.scalar(select(func.count()).select_from(Job).where(
                    Job.workspace_id == ws_uuid, Job.status.in_(("queued", "running", "retrying"))))
                if active >= caps["active_jobs"] or total_items > caps["batch"]:
                    raise managed.QuotaExceeded("Workspace job or batch limit reached")
            clarification = None
            if clarification_id:
                clarification = session.scalar(select(Job).where(
                    Job.workspace_id == ws_uuid, Job.id == clarification_id,
                    Job.job_type == "task_clarification", Job.status == "awaiting_user_decision"
                ).with_for_update())
                if clarification is None:
                    raise LookupError("Clarification unavailable")
            job = Job(
                workspace_id=ws_uuid,
                created_by_user_id=creator,
                job_type=job_type,
                status="queued",
                total_items=int(total_items),
                params_json=dict(params or {}),
                task_spec=task_spec,
            )
            session.add(job)
            session.flush()
            if job_type == "task_clarification" or clarification:
                from src.storage.acquisition import release
                if clarification:
                    clarification.params_json = {"resolved_task": str(job.id)}
                    release(session, clarification, {}, "completed", "clarified")
                else:
                    release(session, job, {}, "awaiting_user_decision", "clarification")
            return _model_dict(job)

    def get_job(
        self, workspace_id: uuid.UUID | str, job_id: uuid.UUID | str
    ) -> Optional[dict[str, Any]]:
        ws_uuid = coerce_uuid(workspace_id)
        j_uuid = coerce_uuid(job_id)
        with self._session() as session:
            job = session.execute(
                select(Job).where(Job.id == j_uuid, Job.workspace_id == ws_uuid)
            ).scalar_one_or_none()
            return _model_dict(job) if job is not None else None

    def list_jobs(
        self, workspace_id: uuid.UUID | str, *, limit: int = 50, tasks_only: bool = False,
        lead_jobs_only: bool = False
    ) -> list[dict[str, Any]]:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            query = select(Job).where(Job.workspace_id == ws_uuid)
            if lead_jobs_only:
                query = query.where(Job.job_type.not_in(("task_clarification", "acquire_documents")))
            if tasks_only:
                query = query.where(Job.task_spec.is_not(None))
            rows = session.execute(query.order_by(Job.created_at.desc()).limit(int(limit))).scalars()
            return [_model_dict(row) for row in rows]

    def list_events(self, workspace_id: uuid.UUID | str, job_id: uuid.UUID | str, *,
                    after_id: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        with self._session() as session:
            rows = session.execute(select(JobEvent).where(
                JobEvent.workspace_id == coerce_uuid(workspace_id),
                JobEvent.job_id == coerce_uuid(job_id), JobEvent.id > max(0, int(after_id)),
            ).order_by(JobEvent.id).limit(max(1, min(500, int(limit))))).scalars().all()
            return [dict(row.payload_json, event_id=int(row.id)) for row in rows]

    def resume_discovery(self, workspace_id, job_id, *, action, round, new_percent, location):
        """Only one decision wins, even across tabs, retries and later pauses."""
        ws = coerce_uuid(workspace_id)
        with self._session() as session:
            if managed.enabled():
                workspace = session.get(Workspace, ws, with_for_update=True)
                caps = managed.limits(workspace.plan_tier)
                active = session.scalar(select(func.count()).select_from(Job).where(
                    Job.workspace_id == ws, Job.status.in_(("queued", "running", "retrying"))))
                if active >= caps["active_jobs"]:
                    raise managed.QuotaExceeded("Workspace job limit reached")
            row = session.scalar(select(Job).where(
                Job.workspace_id == ws, Job.id == job_id, Job.job_type == "discover_and_crawl"
            ).with_for_update())
            if not row or row.status != "awaiting_user_decision" or row.params_json.get("round", 0) != round:
                return None
            params = dict(row.params_json)
            if managed.enabled() and params["limit"] > caps["batch"]:
                raise managed.QuotaExceeded("Workspace batch limit reached")
            if action == "ratio":
                if params["mode"] != "mixed" or new_percent is None:
                    raise ValueError("Select a new website percentage for Mixed Leads.")
                params["new_percent"] = new_percent
            if action == "expand":
                if not location or not location.strip():
                    raise ValueError("Specify an additional city.")
                params["location"] = location.strip()
            params.update(round=round + 1, decision=action)
            row.params_json = params
            row.status = "queued"
            row.discovery_status = None
            return {k: v for k, v in params.items() if k != "_screen"}

    def emit_durable_event(self, workspace_id: uuid.UUID | str, job_id: uuid.UUID | str, *,
                           stage: str, status: str, total: Optional[int],
                           processed: Optional[int], failed: Optional[int],
                           message: str, seed_url: Optional[str],
                           business_name: Optional[str], attempt: Optional[int],
                           error: Optional[str], extra: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """Commit progress and its replayable event under the same job-row lock."""
        ws, jid, now = coerce_uuid(workspace_id), coerce_uuid(job_id), datetime.now(timezone.utc)
        with self._session() as session:
            row = session.execute(select(Job).where(
                Job.workspace_id == ws, Job.id == jid
            ).with_for_update()).scalar_one_or_none()
            if row is None:
                return None
            terminal = {"completed", "failed", "canceled"}
            if row.job_type == "acquire_documents" and stage == "extraction":
                if (not extra or extra.get("_lease") != str(row.discovery_claim_token)
                        or not row.discovery_lease_expires_at or row.discovery_lease_expires_at <= now):
                    return {"event_id": None, "status": row.status}
                extra = None
            if row.status == "paused":
                return {"event_id": None, "status": row.status}
            accepting = row.job_type == "acquire_documents" and stage == "accepted"
            if accepting and row.status != "awaiting_user_decision":
                return {"event_id": None, "status": row.status}
            if row.status == "awaiting_user_decision" and status != "canceled" and not accepting:
                return {"event_id": None, "status": row.status}
            if row.status in terminal and status != row.status:
                return {"event_id": None, "status": row.status}
            if row.status in terminal and stage == row.status:
                last = session.execute(select(JobEvent).where(
                    JobEvent.workspace_id == ws, JobEvent.job_id == jid
                ).order_by(JobEvent.id.desc()).limit(1)).scalar_one_or_none()
                if last is not None and last.payload_json.get("stage") == stage:
                    return {"event_id": None, "status": row.status}
            if row.job_type == "acquire_documents" and status in terminal | {"awaiting_user_decision"}:
                row.discovery_status = status
                row.discovery_claim_token = row.discovery_lease_expires_at = None
            row.status = status
            if status == "running" and row.started_at is None:
                row.started_at = now
            elif status in terminal and row.finished_at is None:
                row.finished_at = now
            if total is not None:
                row.total_items = int(total)
            if processed is not None:
                row.processed_items = max(int(row.processed_items), int(processed))
            if failed is not None:
                row.failed_items = max(int(row.failed_items), int(failed))
            if error is not None:
                row.error = error
            payload: dict[str, Any] = {
                "job_id": str(jid), "workspace_id": str(ws), "stage": stage,
                "status": row.status, "total": int(row.total_items),
                "processed": int(row.processed_items), "failed": int(row.failed_items),
                "message": message, "timestamp": now.isoformat(),
            }
            if seed_url is not None:
                payload["seed_url"] = seed_url
            if business_name is not None:
                payload["business_name"] = business_name
            if attempt is not None:
                payload["attempt"] = int(attempt)
            if error is not None:
                payload["error"] = error
            if extra:
                payload["extra"] = dict(extra)
            event = JobEvent(workspace_id=ws, job_id=jid, payload_json=payload, created_at=now)
            session.add(event)
            session.flush()
            return dict(payload, event_id=int(event.id))

    def update_job_progress(
        self,
        workspace_id: uuid.UUID | str,
        job_id: uuid.UUID | str,
        *,
        status: Optional[str] = None,
        total_items: Optional[int] = None,
        processed_items: Optional[int] = None,
        failed_items: Optional[int] = None,
        error: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        ws_uuid = coerce_uuid(workspace_id)
        j_uuid = coerce_uuid(job_id)
        values: dict[str, Any] = {}
        now = datetime.now(timezone.utc)
        if status is not None:
            values["status"] = status
            if status == "running":
                values["started_at"] = now
            elif status in ("completed", "failed", "canceled"):
                values["finished_at"] = now
        if total_items is not None:
            values["total_items"] = int(total_items)
        if processed_items is not None:
            values["processed_items"] = func.greatest(Job.processed_items, int(processed_items))
        if failed_items is not None:
            values["failed_items"] = func.greatest(Job.failed_items, int(failed_items))
        if error is not None:
            values["error"] = error
        with self._session() as session:
            if not values:
                return self.get_job(ws_uuid, j_uuid)
            statement = update(Job).where(Job.id == j_uuid, Job.workspace_id == ws_uuid)
            if status is not None:
                statement = statement.where(
                    (Job.status.notin_(("completed", "failed", "canceled", "awaiting_user_decision"))) | (Job.status == status)
                )
            row = session.execute(statement.values(**values).returning(Job)).scalar_one_or_none()
            if row is None and status is not None:
                row = session.execute(select(Job).where(Job.id == j_uuid, Job.workspace_id == ws_uuid)).scalar_one_or_none()
            return _model_dict(row) if row is not None else None


class PostgresChatRepository(ChatRepository):
    """Tenant-scoped PostgreSQL persistence for grounded AI chat sessions."""

    def __init__(self, session_factory: sessionmaker[Session] | Engine) -> None:
        if isinstance(session_factory, Engine):
            self._session_factory = sessionmaker(bind=session_factory, expire_on_commit=False)
        else:
            self._session_factory = session_factory

    @contextmanager
    def _session(self) -> Iterator[Session]:
        session = self._session_factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def create_session(self, workspace_id: uuid.UUID | str, session_id: str) -> None:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            stmt = (
                pg_insert(ChatSession)
                .values(workspace_id=ws_uuid, session_id=str(session_id))
                .on_conflict_do_nothing(constraint="ux_chat_sessions_ws_session")
            )
            session.execute(stmt)

    def touch_session(self, workspace_id: uuid.UUID | str, session_id: str) -> None:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            session.execute(
                update(ChatSession)
                .where(
                    ChatSession.workspace_id == ws_uuid,
                    ChatSession.session_id == str(session_id),
                )
                .values(updated_at=datetime.now(timezone.utc))
            )

    def append_message(
        self,
        workspace_id: uuid.UUID | str,
        *,
        session_id: str,
        role: str,
        message: str,
        retrieved_lead_ids: Optional[list[int]] = None,
        intent: Optional[str] = None,
    ) -> int:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            entry = ChatMessage(
                workspace_id=ws_uuid,
                session_id=str(session_id),
                role=role,
                message=message,
                retrieved_lead_ids_json=[int(i) for i in (retrieved_lead_ids or [])],
                intent=intent,
            )
            session.add(entry)
            session.flush()
            return int(entry.id)

    def messages_for_session(
        self,
        workspace_id: uuid.UUID | str,
        session_id: str,
        *,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            stmt = select(ChatMessage).where(
                ChatMessage.workspace_id == ws_uuid,
                ChatMessage.session_id == str(session_id),
            )
            if limit is not None:
                rows = list(
                    reversed(
                        list(
                            session.execute(
                                stmt.order_by(ChatMessage.id.desc()).limit(int(limit))
                            ).scalars()
                        )
                    )
                )
            else:
                rows = list(session.execute(stmt.order_by(ChatMessage.id.asc())).scalars())
            result: list[dict[str, Any]] = []
            for row in rows:
                record = _model_dict(row)
                record["retrieved_lead_ids"] = list(record.get("retrieved_lead_ids_json") or [])
                result.append(record)
            return result

    def delete_session(self, workspace_id: uuid.UUID | str, session_id: str) -> int:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            deleted = session.query(ChatMessage).filter(
                ChatMessage.workspace_id == ws_uuid,
                ChatMessage.session_id == str(session_id),
            ).delete(synchronize_session=False)
            session.query(ChatSession).filter(
                ChatSession.workspace_id == ws_uuid,
                ChatSession.session_id == str(session_id),
            ).delete(synchronize_session=False)
            return int(deleted)

    def last_session_id(self, workspace_id: uuid.UUID | str) -> Optional[str]:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            row = session.execute(
                select(ChatSession.session_id)
                .where(ChatSession.workspace_id == ws_uuid)
                .order_by(ChatSession.updated_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            return str(row) if row is not None else None

    def count_monthly_assistant_messages(
        self, workspace_id: uuid.UUID | str, *, since: datetime
    ) -> int:
        ws_uuid = coerce_uuid(workspace_id)
        with self._session() as session:
            count = session.execute(
                select(func.count(ChatMessage.id)).where(
                    ChatMessage.workspace_id == ws_uuid,
                    ChatMessage.role == "assistant",
                    ChatMessage.created_at >= since,
                )
            ).scalar_one()
            return int(count or 0)

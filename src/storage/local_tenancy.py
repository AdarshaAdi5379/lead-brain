from __future__ import annotations

import uuid
from datetime import datetime, timezone
from threading import Lock
from typing import Any, Optional

from src.storage.repositories import JobRepository, WorkspaceRepository


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _uuid(value: uuid.UUID | str) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


class InMemoryWorkspaceRepository(WorkspaceRepository):
    """Thread-safe in-memory workspace/API-key/billing repository for SQLite/test mode."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._workspaces: dict[uuid.UUID, dict[str, Any]] = {}
        self._users: dict[uuid.UUID, dict[str, Any]] = {}
        self._members: dict[tuple[uuid.UUID, uuid.UUID], dict[str, Any]] = {}
        self._ledger: list[dict[str, Any]] = []
        self._api_keys: dict[uuid.UUID, dict[str, Any]] = {}
        self._subscriptions: dict[uuid.UUID, dict[str, Any]] = {}

    def create_workspace(
        self,
        *,
        name: str,
        slug: str,
        clerk_org_id: Optional[str] = None,
        plan_tier: str = "free",
        credit_balance: int = 0,
    ) -> dict[str, Any]:
        clean_slug = slug.strip()
        with self._lock:
            for existing in self._workspaces.values():
                if existing["slug"] == clean_slug:
                    raise ValueError(f"Workspace slug {clean_slug!r} already exists")
            now = _utcnow()
            ws_id = uuid.uuid4()
            record = {
                "id": ws_id,
                "name": name.strip(),
                "slug": clean_slug,
                "clerk_org_id": clerk_org_id,
                "plan_tier": plan_tier,
                "credit_balance": int(credit_balance),
                "created_at": now,
                "updated_at": now,
            }
            self._workspaces[ws_id] = record
            return dict(record)

    def get_workspace(self, workspace_id: uuid.UUID | str) -> Optional[dict[str, Any]]:
        ws_id = _uuid(workspace_id)
        with self._lock:
            row = self._workspaces.get(ws_id)
            return dict(row) if row is not None else None

    def get_workspace_by_slug(self, slug: str) -> Optional[dict[str, Any]]:
        clean = slug.strip()
        with self._lock:
            for row in self._workspaces.values():
                if row["slug"] == clean:
                    return dict(row)
            return None

    def ensure_workspace(
        self,
        *,
        slug: str,
        name: str,
        clerk_org_id: Optional[str] = None,
    ) -> dict[str, Any]:
        existing = self.get_workspace_by_slug(slug)
        if existing is not None:
            return existing
        return self.create_workspace(
            name=name, slug=slug, clerk_org_id=clerk_org_id, credit_balance=100
        )

    def upsert_user(
        self,
        *,
        email: str,
        clerk_user_id: Optional[str] = None,
        full_name: Optional[str] = None,
    ) -> dict[str, Any]:
        clean = email.strip().lower()
        with self._lock:
            now = _utcnow()
            for uid, row in self._users.items():
                if row["email"] == clean:
                    row["clerk_user_id"] = clerk_user_id or row["clerk_user_id"]
                    row["full_name"] = full_name or row["full_name"]
                    row["updated_at"] = now
                    return dict(row)
            uid = uuid.uuid4()
            record = {
                "id": uid,
                "email": clean,
                "clerk_user_id": clerk_user_id,
                "full_name": full_name,
                "created_at": now,
                "updated_at": now,
            }
            self._users[uid] = record
            return dict(record)

    def add_member(
        self,
        workspace_id: uuid.UUID | str,
        user_id: uuid.UUID | str,
        *,
        role: str = "member",
    ) -> dict[str, Any]:
        ws_id = _uuid(workspace_id)
        u_id = _uuid(user_id)
        with self._lock:
            key = (ws_id, u_id)
            if key in self._members:
                self._members[key]["role"] = role
                return dict(self._members[key])
            record = {
                "id": uuid.uuid4(),
                "workspace_id": ws_id,
                "user_id": u_id,
                "role": role,
                "created_at": _utcnow(),
            }
            self._members[key] = record
            return dict(record)

    def get_membership(
        self, workspace_id: uuid.UUID | str, user_id: uuid.UUID | str
    ) -> Optional[dict[str, Any]]:
        key = (_uuid(workspace_id), _uuid(user_id))
        with self._lock:
            row = self._members.get(key)
            return dict(row) if row is not None else None

    def list_user_workspaces(self, user_id: uuid.UUID | str) -> list[dict[str, Any]]:
        u_id = _uuid(user_id)
        with self._lock:
            results: list[dict[str, Any]] = []
            for (ws_id, member_uid), member in self._members.items():
                if member_uid == u_id and ws_id in self._workspaces:
                    results.append(dict(self._workspaces[ws_id], role=member["role"]))
            return results

    def list_workspace_members(self, workspace_id: uuid.UUID | str) -> list[dict[str, Any]]:
        ws_id = _uuid(workspace_id)
        with self._lock:
            results: list[dict[str, Any]] = []
            for (m_ws_id, m_uid), member in self._members.items():
                if m_ws_id != ws_id:
                    continue
                user = self._users.get(m_uid)
                if user is None:
                    continue
                results.append(
                    {
                        "user_id": str(m_uid),
                        "email": user["email"],
                        "full_name": user.get("full_name"),
                        "role": member["role"],
                        "created_at": member["created_at"],
                    }
                )
            return results

    def has_ledger_idempotency_key(
        self, workspace_id: uuid.UUID | str, idempotency_key: str
    ) -> bool:
        ws_id = _uuid(workspace_id)
        with self._lock:
            return any(
                entry["workspace_id"] == ws_id
                and entry["idempotency_key"] == idempotency_key
                for entry in self._ledger
            )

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
        ws_id = _uuid(workspace_id)
        j_id = _uuid(job_id) if job_id is not None else None
        with self._lock:
            if idempotency_key:
                for entry in self._ledger:
                    if (
                        entry["workspace_id"] == ws_id
                        and entry["idempotency_key"] == idempotency_key
                    ):
                        return dict(entry)
            ws = self._workspaces[ws_id]
            new_balance = int(ws["credit_balance"]) + int(delta)
            if new_balance < 0:
                raise ValueError("Insufficient credits")
            ws["credit_balance"] = new_balance
            ws["updated_at"] = _utcnow()
            entry = {
                "id": uuid.uuid4(),
                "workspace_id": ws_id,
                "job_id": j_id,
                "delta": int(delta),
                "balance_after": new_balance,
                "reason": reason,
                "idempotency_key": idempotency_key,
                "metadata_json": dict(metadata or {}),
                "created_at": _utcnow(),
            }
            self._ledger.append(entry)
            return dict(entry)

    def create_api_key(
        self,
        workspace_id: uuid.UUID | str,
        *,
        name: str,
        key_prefix: str,
        key_hash: str,
        created_by_user_id: Optional[uuid.UUID | str] = None,
    ) -> dict[str, Any]:
        ws_id = _uuid(workspace_id)
        creator = _uuid(created_by_user_id) if created_by_user_id is not None else None
        with self._lock:
            kid = uuid.uuid4()
            record = {
                "id": kid,
                "workspace_id": ws_id,
                "created_by_user_id": creator,
                "name": name.strip(),
                "key_prefix": key_prefix,
                "key_hash": key_hash,
                "revoked_at": None,
                "last_used_at": None,
                "created_at": _utcnow(),
            }
            self._api_keys[kid] = record
            return dict(record)

    def list_api_keys(self, workspace_id: uuid.UUID | str) -> list[dict[str, Any]]:
        ws_id = _uuid(workspace_id)
        with self._lock:
            return [
                dict(row)
                for row in self._api_keys.values()
                if row["workspace_id"] == ws_id
            ]

    def get_api_key_by_hash(self, key_hash: str) -> Optional[dict[str, Any]]:
        with self._lock:
            for row in self._api_keys.values():
                if row["key_hash"] == key_hash and row["revoked_at"] is None:
                    return dict(row)
            return None

    def revoke_api_key(
        self, workspace_id: uuid.UUID | str, key_id: uuid.UUID | str
    ) -> bool:
        ws_id = _uuid(workspace_id)
        k_id = _uuid(key_id)
        with self._lock:
            row = self._api_keys.get(k_id)
            if row is None or row["workspace_id"] != ws_id or row["revoked_at"] is not None:
                return False
            row["revoked_at"] = _utcnow()
            return True

    def get_billing_summary(self, workspace_id: uuid.UUID | str) -> dict[str, Any]:
        ws_id = _uuid(workspace_id)
        with self._lock:
            ws = self._workspaces.get(ws_id)
            if ws is None:
                raise ValueError(f"Workspace {ws_id} not found")
            sub = self._subscriptions.get(ws_id)
            ledger = [dict(e) for e in self._ledger if e["workspace_id"] == ws_id][-20:]
            return {
                "workspace_id": str(ws_id),
                "plan_tier": ws["plan_tier"],
                "credit_balance": int(ws["credit_balance"]),
                "subscription": dict(sub) if sub is not None else None,
                "recent_ledger": list(reversed(ledger)),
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
        ws_id = _uuid(workspace_id)
        with self._lock:
            ws = self._workspaces[ws_id]
            ws["plan_tier"] = plan_tier
            ws["updated_at"] = _utcnow()
            now = _utcnow()
            sub = {
                "id": uuid.uuid4(),
                "workspace_id": ws_id,
                "provider": provider,
                "external_customer_id": external_customer_id,
                "external_subscription_id": external_subscription_id,
                "plan_tier": plan_tier,
                "status": status,
                "monthly_credits": int(monthly_credits),
                "current_period_start": now,
                "current_period_end": None,
                "created_at": now,
                "updated_at": now,
            }
            self._subscriptions[ws_id] = sub
            return dict(sub)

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
        ws_id = _uuid(workspace_id)
        evt_key = f"billing_evt:{event_id}"
        with self._lock:
            ws = self._workspaces.get(ws_id)
            if ws is None:
                raise ValueError(f"Workspace {ws_id} not found")
            if any(
                e["workspace_id"] == ws_id and e["idempotency_key"] == evt_key
                for e in self._ledger
            ):
                return False

            now = _utcnow()
            if event_type in ("subscription.created", "subscription.updated", "subscription.canceled") or (
                event_type == "invoice.paid" and update_plan
            ):
                target_tier = "free" if event_type == "subscription.canceled" else plan_tier
                target_status = "canceled" if event_type == "subscription.canceled" else "active"
                ws["plan_tier"] = target_tier
                ws["updated_at"] = now
                self._subscriptions[ws_id] = {
                    "id": uuid.uuid4(),
                    "workspace_id": ws_id,
                    "provider": provider,
                    "external_customer_id": customer_id,
                    "external_subscription_id": subscription_id,
                    "plan_tier": target_tier,
                    "status": target_status,
                    "monthly_credits": int(monthly_credits),
                    "current_period_start": now,
                    "current_period_end": None,
                    "created_at": now,
                    "updated_at": now,
                }

            delta = (
                int(monthly_credits)
                if (
                    (event_type == "invoice.paid" or (event_type in ("subscription.created", "subscription.updated") and grant_credits))
                    and int(monthly_credits) > 0
                )
                else 0
            )
            new_balance = int(ws["credit_balance"]) + delta
            ws["credit_balance"] = new_balance
            ws["updated_at"] = now
            self._ledger.append(
                {
                    "id": uuid.uuid4(),
                    "workspace_id": ws_id,
                    "job_id": None,
                    "delta": delta,
                    "balance_after": new_balance,
                    "reason": "subscription_grant" if delta > 0 else f"webhook:{event_type}",
                    "idempotency_key": evt_key,
                    "metadata_json": {
                        "event_id": event_id,
                        "event_type": event_type,
                        "plan_tier": plan_tier,
                        "provider": provider,
                    },
                    "created_at": now,
                }
            )
            return True


class InMemoryJobRepository(JobRepository):
    """Thread-safe in-memory job repository for SQLite/local test mode."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._jobs: dict[uuid.UUID, dict[str, Any]] = {}

    def create_job(
        self,
        workspace_id: uuid.UUID | str,
        *,
        job_type: str,
        params: Optional[dict[str, Any]] = None,
        task_spec: Optional[dict[str, Any]] = None,
        total_items: int = 0,
        created_by_user_id: Optional[uuid.UUID | str] = None,
    ) -> dict[str, Any]:
        ws_id = _uuid(workspace_id)
        creator = _uuid(created_by_user_id) if created_by_user_id is not None else None
        with self._lock:
            jid = uuid.uuid4()
            record = {
                "id": jid,
                "workspace_id": ws_id,
                "created_by_user_id": creator,
                "job_type": job_type,
                "status": "queued",
                "total_items": int(total_items),
                "processed_items": 0,
                "failed_items": 0,
                "error": None,
                "params_json": dict(params or {}),
                "task_spec": task_spec,
                "created_at": _utcnow(),
                "started_at": None,
                "finished_at": None,
            }
            self._jobs[jid] = record
            return dict(record)

    def get_job(
        self, workspace_id: uuid.UUID | str, job_id: uuid.UUID | str
    ) -> Optional[dict[str, Any]]:
        ws_id = _uuid(workspace_id)
        j_id = _uuid(job_id)
        with self._lock:
            row = self._jobs.get(j_id)
            if row is None or row["workspace_id"] != ws_id:
                return None
            return dict(row)

    def list_jobs(
        self, workspace_id: uuid.UUID | str, *, limit: int = 50, tasks_only: bool = False,
        lead_jobs_only: bool = False
    ) -> list[dict[str, Any]]:
        ws_id = _uuid(workspace_id)
        with self._lock:
            rows = [
                dict(row)
                for row in self._jobs.values()
                if row["workspace_id"] == ws_id and (not tasks_only or row.get("task_spec") is not None)
                and (not lead_jobs_only or row["job_type"] not in ("task_clarification", "acquire_documents"))
            ]
            rows.sort(key=lambda r: r["created_at"], reverse=True)
            return rows[: int(limit)]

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
        ws_id = _uuid(workspace_id)
        j_id = _uuid(job_id)
        with self._lock:
            row = self._jobs.get(j_id)
            if row is None or row["workspace_id"] != ws_id:
                return None
            now = _utcnow()
            if status is not None:
                row["status"] = status
                if status == "running":
                    row["started_at"] = now
                elif status in ("completed", "failed", "canceled"):
                    row["finished_at"] = now
            if total_items is not None:
                row["total_items"] = int(total_items)
            if processed_items is not None:
                row["processed_items"] = int(processed_items)
            if failed_items is not None:
                row["failed_items"] = int(failed_items)
            if error is not None:
                row["error"] = error
            return dict(row)

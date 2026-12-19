from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any, Optional, Sequence

from src.opportunities.base import OpportunityReport
from src.scoring.base import LeadScore
from src.storage.leads import LeadUpsert
from src.storage.runs import RunStats


class WorkspaceRepository(ABC):
    """Multi-tenant workspace, membership, and credit ledger operations."""

    @abstractmethod
    def create_workspace(
        self,
        *,
        name: str,
        slug: str,
        clerk_org_id: Optional[str] = None,
        plan_tier: str = "free",
        credit_balance: int = 0,
    ) -> dict[str, Any]:
        """Create a workspace and return its serialized record."""

    @abstractmethod
    def get_workspace(self, workspace_id: uuid.UUID | str) -> Optional[dict[str, Any]]:
        """Fetch a workspace by UUID."""

    @abstractmethod
    def get_workspace_by_slug(self, slug: str) -> Optional[dict[str, Any]]:
        """Fetch a workspace by unique slug."""

    @abstractmethod
    def ensure_workspace(
        self,
        *,
        slug: str,
        name: str,
        clerk_org_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Return existing workspace by slug or create it atomically."""

    @abstractmethod
    def upsert_user(
        self,
        *,
        email: str,
        clerk_user_id: Optional[str] = None,
        full_name: Optional[str] = None,
    ) -> dict[str, Any]:
        """Create or update a user record."""

    @abstractmethod
    def add_member(
        self,
        workspace_id: uuid.UUID | str,
        user_id: uuid.UUID | str,
        *,
        role: str = "member",
    ) -> dict[str, Any]:
        """Add or update a user's membership in a workspace."""

    @abstractmethod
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
        """Atomically update workspace credit balance and append a ledger entry."""

    @abstractmethod
    def has_ledger_idempotency_key(
        self, workspace_id: uuid.UUID | str, idempotency_key: str
    ) -> bool:
        """Return True if ``idempotency_key`` was already recorded for ``workspace_id``."""

    @abstractmethod
    def get_membership(
        self, workspace_id: uuid.UUID | str, user_id: uuid.UUID | str
    ) -> Optional[dict[str, Any]]:
        """Return membership row for (workspace_id, user_id) or None."""

    @abstractmethod
    def list_user_workspaces(self, user_id: uuid.UUID | str) -> list[dict[str, Any]]:
        """List workspaces a user belongs to (with role)."""

    @abstractmethod
    def list_workspace_members(self, workspace_id: uuid.UUID | str) -> list[dict[str, Any]]:
        """List users belonging to ``workspace_id`` with their role."""

    @abstractmethod
    def create_api_key(
        self,
        workspace_id: uuid.UUID | str,
        *,
        name: str,
        key_prefix: str,
        key_hash: str,
        created_by_user_id: Optional[uuid.UUID | str] = None,
    ) -> dict[str, Any]:
        """Store a hashed workspace API key."""

    @abstractmethod
    def list_api_keys(self, workspace_id: uuid.UUID | str) -> list[dict[str, Any]]:
        """List API keys belonging to ``workspace_id``."""

    @abstractmethod
    def get_api_key_by_hash(self, key_hash: str) -> Optional[dict[str, Any]]:
        """Look up an active (non-revoked) API key by SHA-256 hash."""

    @abstractmethod
    def revoke_api_key(
        self, workspace_id: uuid.UUID | str, key_id: uuid.UUID | str
    ) -> bool:
        """Revoke an API key scoped to ``workspace_id``."""

    @abstractmethod
    def get_billing_summary(self, workspace_id: uuid.UUID | str) -> dict[str, Any]:
        """Return plan tier, credit balance, active subscription, and recent ledger."""

    @abstractmethod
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
        """Create or update a workspace subscription."""

    @abstractmethod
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
        """Atomically apply a billing event once; returns False when already processed."""


class JobRepository(ABC):
    """Tenant-scoped background job tracking."""

    @abstractmethod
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
        """Insert a queued job scoped to ``workspace_id``."""

    @abstractmethod
    def get_job(
        self, workspace_id: uuid.UUID | str, job_id: uuid.UUID | str
    ) -> Optional[dict[str, Any]]:
        """Return a job only when it belongs to ``workspace_id``."""

    @abstractmethod
    def list_jobs(
        self, workspace_id: uuid.UUID | str, *, limit: int = 50, tasks_only: bool = False,
        lead_jobs_only: bool = False
    ) -> list[dict[str, Any]]:
        """List recent jobs for ``workspace_id``."""

    @abstractmethod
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
        """Update job counters/status scoped to ``workspace_id``."""


class LeadRepository(ABC):
    """Tenant-scoped storage contract for leads, audits, scores, and intelligence."""

    def record_observations(self, workspace_id: uuid.UUID | str, lead_id: int,
                            observations: list[dict[str, Any]]) -> None:
        raise NotImplementedError

    def duplicate_candidates(self, workspace_id: uuid.UUID | str, lead_id: int,
                             *, limit: int = 1000) -> list[dict[str, Any]]:
        """Return conservative review suggestions; never merge records."""
        from src.storage.identity import compare_identities
        lead = self.get_lead(workspace_id, lead_id)
        if lead is None:
            return []
        matches = []
        for candidate in self.list_leads(workspace_id, limit=max(1, min(int(limit), 10000))):
            if int(candidate["id"]) == int(lead_id):
                continue
            result = compare_identities(lead, candidate)
            if result["decision"] == "possible_duplicate":
                matches.append({"lead_id": int(candidate["id"]), **result})
        return matches

    @abstractmethod
    def start_run(
        self,
        workspace_id: uuid.UUID | str,
        *,
        job_id: Optional[uuid.UUID | str] = None,
    ) -> int:
        """Create a run row and return its integer ID."""

    @abstractmethod
    def update_run_stats(
        self, workspace_id: uuid.UUID | str, run_id: int, stats: RunStats
    ) -> None:
        """Update processed/ok/failed/cost counters on a run."""

    @abstractmethod
    def complete_run(self, workspace_id: uuid.UUID | str, run_id: int) -> None:
        """Mark a run completed."""

    @abstractmethod
    def upsert_lead(
        self, workspace_id: uuid.UUID | str, lead: LeadUpsert
    ) -> str:
        """Insert or update a lead inside ``workspace_id``; returns the stable business identifier."""

    @abstractmethod
    def get_lead_id_by_business_id(self, workspace_id, business_id: str) -> Optional[int]:
        """Resolve an upsert result within this workspace."""

    @abstractmethod
    def find_business(self, workspace_id, lead: LeadUpsert) -> Optional[str]:
        """Return a unique compatible business identifier if one exists."""

    @abstractmethod
    def get_lead_id_by_url(
        self, workspace_id: uuid.UUID | str, normalized_url: str
    ) -> Optional[int]:
        """Look up a lead ID by normalized URL within ``workspace_id``."""

    @abstractmethod
    def get_lead(
        self, workspace_id: uuid.UUID | str, lead_id: int
    ) -> Optional[dict[str, Any]]:
        """Fetch one lead row scoped to ``workspace_id``."""

    @abstractmethod
    def list_leads(
        self,
        workspace_id: uuid.UUID | str,
        *,
        limit: int = 500,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List lead rows belonging to ``workspace_id``."""

    @abstractmethod
    def update_lead_actions(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        *,
        outreach_sent: bool,
        notes: str,
    ) -> bool:
        """Update outreach status and notes for a lead in ``workspace_id``."""

    @abstractmethod
    def update_crm_fields(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        *,
        status: Optional[str] = None,
        notes: Optional[str] = None,
        last_contacted: Optional[str] = None,
        next_follow_up: Optional[str] = None,
        assigned_to: Optional[str] = None,
        best_contact_method: Optional[str] = None,
    ) -> bool:
        """Update editable CRM columns for a lead in ``workspace_id``."""

    @abstractmethod
    def replace_detections(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        detections: Sequence[Any],
    ) -> None:
        """Replace detected technologies for a lead in ``workspace_id``."""

    @abstractmethod
    def replace_seo_audit(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        site: dict[str, Any],
        pages: list[dict[str, Any]],
    ) -> int:
        """Replace site + page SEO audits for a lead in ``workspace_id``."""

    @abstractmethod
    def replace_visual_audit(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        site: dict[str, Any],
        pages: list[dict[str, Any]],
    ) -> int:
        """Replace site + page visual audits for a lead in ``workspace_id``."""

    @abstractmethod
    def replace_score(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        score: LeadScore,
    ) -> int:
        """Replace deterministic score row for a lead in ``workspace_id``."""

    @abstractmethod
    def replace_opportunities(
        self,
        workspace_id: uuid.UUID | str,
        lead_id: int,
        report: OpportunityReport,
    ) -> int:
        """Replace opportunity rows for a lead in ``workspace_id``."""

    @abstractmethod
    def leads_intelligence(
        self,
        workspace_id: uuid.UUID | str,
        *,
        lead_ids: Optional[Sequence[int]] = None,
        run_id: Optional[int] = None,
    ) -> dict[int, dict[str, Any]]:
        """Return joined intelligence payloads scoped strictly to ``workspace_id``."""

    def lead_intelligence(
        self, workspace_id: uuid.UUID | str, lead_id: int
    ) -> Optional[dict[str, Any]]:
        """Return joined intelligence payload for one lead inside ``workspace_id``."""
        return self.leads_intelligence(workspace_id, lead_ids=[int(lead_id)]).get(
            int(lead_id)
        )

    @abstractmethod
    def query_lead_ids(
        self,
        workspace_id: uuid.UUID | str,
        *,
        page: int = 1,
        limit: int = 50,
        sort_by: str = "final_score",
        sort_dir: str = "desc",
        min_score: int = 0,
        priority: Optional[Sequence[str]] = None,
        category: Optional[Sequence[str]] = None,
        city: Optional[Sequence[str]] = None,
        country: Optional[Sequence[str]] = None,
        job_id: Optional[uuid.UUID | str] = None,
        qualified_only: bool = False,
        platform: Optional[str] = None,
        has_website: Optional[bool] = None,
        search: Optional[str] = None,
        statuses: Optional[Sequence[str]] = None,
        assigned_to: Optional[Sequence[str]] = None,
        geo_bounds: Optional[tuple[Optional[float], Optional[float], Optional[float], Optional[float]]] = None,
    ) -> tuple[list[int], int]:
        """Return paginated matching lead IDs plus total count via SQL."""

    @abstractmethod
    def seo_page_audits(
        self, workspace_id: uuid.UUID | str, seo_audit_id: int
    ) -> list[dict[str, Any]]:
        """Return per-page SEO audit rows scoped to ``workspace_id``."""

    @abstractmethod
    def visual_page_audits(
        self, workspace_id: uuid.UUID | str, visual_audit_id: int
    ) -> list[dict[str, Any]]:
        """Return per-page visual audit rows scoped to ``workspace_id``."""


class ChatRepository(ABC):
    """Tenant-scoped persistence contract for grounded AI chat sessions."""

    @abstractmethod
    def create_session(
        self, workspace_id: uuid.UUID | str, session_id: str
    ) -> None:
        """Ensure a chat session exists inside ``workspace_id``."""

    @abstractmethod
    def touch_session(
        self, workspace_id: uuid.UUID | str, session_id: str
    ) -> None:
        """Update ``updated_at`` for a chat session inside ``workspace_id``."""

    @abstractmethod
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
        """Append one message to a session inside ``workspace_id``."""

    @abstractmethod
    def messages_for_session(
        self,
        workspace_id: uuid.UUID | str,
        session_id: str,
        *,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """List messages for a session inside ``workspace_id``."""

    @abstractmethod
    def delete_session(
        self, workspace_id: uuid.UUID | str, session_id: str
    ) -> int:
        """Delete a chat session and its messages inside ``workspace_id``."""

    @abstractmethod
    def last_session_id(self, workspace_id: uuid.UUID | str) -> Optional[str]:
        """Return the most recently updated session_id inside ``workspace_id``."""

    @abstractmethod
    def count_monthly_assistant_messages(
        self, workspace_id: uuid.UUID | str, *, since: datetime
    ) -> int:
        """Count assistant replies persisted since ``since`` for quota metering."""

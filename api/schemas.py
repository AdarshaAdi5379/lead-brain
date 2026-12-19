from __future__ import annotations

from typing import Any, Generic, Literal, Optional, TypeVar

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

T = TypeVar("T")


class ApiEnvelope(BaseModel, Generic[T]):
    """Standardized response envelope across every API endpoint."""

    success: bool = True
    data: Optional[T] = None
    error: Optional[str] = None
    meta: Optional[dict[str, Any]] = None


def ok_response(
    data: Any, *, meta: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    return {"success": True, "data": data, "error": None, "meta": meta}


def error_response(
    message: str, *, meta: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    return {"success": False, "data": None, "error": message, "meta": meta}


class _StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class WorkspaceSelectRequest(_StrictRequest):
    workspace_id: str = Field(min_length=1, max_length=128)


class ApiKeyCreateRequest(_StrictRequest):
    name: str = Field(min_length=1, max_length=120)


class WorkspaceInviteRequest(_StrictRequest):
    email: str = Field(min_length=3, max_length=320)
    full_name: Optional[str] = Field(default=None, max_length=160)
    role: Literal["admin", "member"] = "member"


class DiscoveryDecision(_StrictRequest):
    action: Literal["continue", "accept", "ratio", "expand"]
    round: int = Field(ge=0)
    new_percent: Optional[int] = Field(default=None, ge=0, le=100)
    location: Optional[str] = Field(default=None, min_length=1, max_length=160)


class DiscoverJobRequest(_StrictRequest):
    mode: Literal["new_website", "mixed", "redesign", "technical_fix", "general"] = "new_website"
    new_percent: Optional[int] = Field(default=None, ge=0, le=100)
    category: str = Field(min_length=1, max_length=120)
    location: str = Field(min_length=1, max_length=160, validation_alias=AliasChoices("location", "city"))
    country: Optional[str] = Field(default=None, min_length=2, max_length=80)
    provider: Literal["auto", "osm", "overture", "google"] = "auto"
    limit: int = Field(default=50, ge=1, le=1000)
    batch_size: Optional[int] = Field(default=None, ge=10, le=200)
    crawl_profile: Optional[Literal["fast", "balanced", "deep"]] = None
    adaptive: Optional[bool] = None


class CrawlUrlsJobRequest(_StrictRequest):
    urls: list[str] = Field(min_length=1, max_length=200)
    max_pages_per_site: int = Field(default=5, ge=1, le=10)
    crawl_profile: Optional[Literal["fast", "balanced", "deep"]] = None
    adaptive: Optional[bool] = None


class EnrichJobRequest(_StrictRequest):
    limit: int = Field(default=100, ge=1, le=500)
    lead_ids: Optional[list[int]] = None


class ReindexJobRequest(_StrictRequest):
    rebuild: bool = True
    refresh_scores: bool = False


class LeadPatchRequest(_StrictRequest):
    outreach_sent: Optional[bool] = None
    notes: Optional[str] = Field(default=None, max_length=5000)


class LeadExportRequest(_StrictRequest):
    min_score: int = Field(default=0, ge=0, le=100)
    priority: Optional[list[str]] = None
    category: Optional[list[str]] = None
    search: Optional[str] = Field(default=None, max_length=200)
    lead_ids: Optional[list[int]] = Field(default=None, max_length=10_000)


class CrmBulkItem(_StrictRequest):
    lead_id: int = Field(ge=1)
    status: Optional[str] = Field(default=None, max_length=64)
    notes: Optional[str] = Field(default=None, max_length=5000)
    last_contacted: Optional[str] = Field(default=None, max_length=64)
    next_follow_up: Optional[str] = Field(default=None, max_length=64)
    assigned_to: Optional[str] = Field(default=None, max_length=160)
    best_contact_method: Optional[str] = Field(default=None, max_length=64)


class CrmBulkPatchRequest(_StrictRequest):
    updates: list[CrmBulkItem] = Field(min_length=1, max_length=500)


class CrmExportRequest(_StrictRequest):
    statuses: list[str] = Field(default_factory=list)
    priorities: list[str] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=list)
    cities: list[str] = Field(default_factory=list)
    assignees: list[str] = Field(default_factory=list)
    search: Optional[str] = Field(default=None, max_length=200)
    sort_by: Literal["final_score", "score", "extracted_at"] = "final_score"
    sort_dir: Literal["asc", "desc"] = "desc"


class SearchRequest(_StrictRequest):
    query: str = Field(min_length=1, max_length=500)
    mode: Literal["hybrid", "semantic", "keyword"] = "hybrid"
    top_k: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)
    filters: dict[str, Any] = Field(default_factory=dict)


class ChatMessageRequest(_StrictRequest):
    message: str = Field(min_length=1, max_length=2000)
    filters: dict[str, Any] = Field(default_factory=dict)
    lead_id: Optional[int] = Field(default=None, ge=1)


class BillingCheckoutRequest(_StrictRequest):
    plan_tier: Literal["starter", "pro", "agency"]
    success_url: Optional[str] = Field(default=None, max_length=500)
    cancel_url: Optional[str] = Field(default=None, max_length=500)


class BillingPortalRequest(_StrictRequest):
    return_url: Optional[str] = Field(default=None, max_length=500)

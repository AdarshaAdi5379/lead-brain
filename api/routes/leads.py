from __future__ import annotations

import csv
import io
import uuid
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from api.routes.artifacts import build_export_payload, resolve_screenshot_url
from api.schemas import ApiEnvelope, LeadExportRequest, LeadPatchRequest, ok_response
from api.security import AuthContext, get_auth_context
from src.website_status import website_status
from src.outreach.context import build_outreach_context
from src.services.export_service import EXPORT_COLUMNS, export_intelligence_record

router = APIRouter(prefix="/leads", tags=["leads"])


def _summary_item(intel: dict[str, Any]) -> dict[str, Any]:
    lead = intel.get("lead") or {}
    score = intel.get("score") or {}
    seo = intel.get("seo") or {}
    visual = intel.get("visual") or {}
    opps = intel.get("opportunities") or []
    techs = intel.get("detections") or []
    assessment = next((row for row in reversed(intel.get("observations") or [])
                       if row.get("field") == "website_assessment" and row.get("verification_status") == "observed"), None)
    social = next((row["value"] for row in reversed(intel.get("observations") or [])
                  if row.get("field") in ("facebook_url", "instagram_url")
                  and row.get("method") == "independent_search" and row.get("verification_status") == "observed"
                  and str(row.get("value")).startswith(("https://instagram.com/", "https://facebook.com/"))), None)
    final_score = score.get("final_score")
    if final_score is None:
        final_score = lead.get("score")
    priority_label = score.get("priority_label") or lead.get("priority")
    return {
        "id": int(lead["id"]),
        "business_name": lead.get("business_name"),
        "website_url": lead.get("website_url"),
        "website_confidence": website_status(lead, intel.get("observations")),
        "source": lead.get("source"),
        "address": lead.get("address"),
        "latitude": lead.get("latitude"),
        "longitude": lead.get("longitude"),
        "phone": lead.get("phone"),
        "verified_social": social,
        "website_assessment": assessment["value"] if assessment else None,
        "assessed_at": assessment.get("observed_at") if assessment else None,
        "enrichment_status": lead.get("enrichment_status"),
        "email": lead.get("email"),
        "city": lead.get("city"),
        "state": lead.get("state"),
        "country": lead.get("country"),
        "category": lead.get("category"),
        "platform": lead.get("platform"),
        "score": lead.get("score"),
        "priority": lead.get("priority"),
        "final_score": final_score,
        "priority_label": priority_label,
        "seo_score": seo.get("site_score"),
        "seo_health": seo.get("overall_health"),
        "visual_score": visual.get("visual_score"),
        "visual_health": visual.get("visual_health_label"),
        "top_opportunity": opps[0].get("label") if opps else None,
        "opportunity_score": max((int(o.get("score") or 0) for o in opps), default=None),
        "technologies": [t.get("technology_name") for t in techs[:5] if t.get("technology_name")],
        "email_source": lead.get("email_source"),
        "email_confidence": lead.get("email_confidence"),
        "phone_source": lead.get("phone_source"),
        "phone_confidence": lead.get("phone_confidence"),
        "visual_weak_mobile": bool((visual.get("pages_with_weak_mobile_signal") or 0) > 0),
        "status": lead.get("status") or "New",
        "outreach_sent": bool(lead.get("outreach_sent")),
        "extracted_at": (
            lead["extracted_at"].isoformat()
            if hasattr(lead.get("extracted_at"), "isoformat")
            else lead.get("extracted_at")
        ),
    }


@router.get("", response_model=ApiEnvelope[list[dict[str, Any]]])
def list_leads(
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
    sort_by: Literal["final_score", "score", "extracted_at"] = "final_score",
    sort_dir: Literal["asc", "desc"] = "desc",
    min_score: int = Query(default=0, ge=0, le=100),
    priority: Optional[str] = None,
    category: Optional[str] = None,
    city: Optional[str] = None,
    country: Optional[str] = None,
    job_id: Optional[str] = None,
    qualified_only: bool = False,
    platform: Optional[str] = None,
    has_website: Optional[bool] = None,
    search: Optional[str] = None,
) -> dict[str, Any]:
    clean_job_id: Optional[str] = None
    if job_id is not None and job_id.strip():
        try:
            clean_job_id = str(uuid.UUID(job_id.strip()))
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="job_id must be a valid UUID.",
            ) from exc
    repo = request.app.state.container.repositories.leads
    paged_ids, total = repo.query_lead_ids(
        ctx.workspace_id,
        page=page,
        limit=limit,
        sort_by=sort_by,
        sort_dir=sort_dir,
        min_score=min_score,
        priority=[priority] if priority else None,
        category=[category] if category else None,
        city=[city] if city else None,
        country=[country] if country else None,
        job_id=clean_job_id,
        qualified_only=qualified_only,
        platform=platform,
        has_website=has_website,
        search=search,
    )
    intel_map = repo.leads_intelligence(ctx.workspace_id, lead_ids=paged_ids) if paged_ids else {}
    paged = [_summary_item(intel_map[lid]) for lid in paged_ids if lid in intel_map]
    return ok_response(paged, meta={"total": total, "page": page, "limit": limit})


@router.get("/{lead_id}/duplicates", response_model=ApiEnvelope[list[dict[str, Any]]])
def get_duplicate_candidates(
    lead_id: int,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    repo = request.app.state.container.repositories.leads
    if repo.get_lead(ctx.workspace_id, lead_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found.")
    return ok_response(repo.duplicate_candidates(ctx.workspace_id, lead_id))


@router.get("/{lead_id}", response_model=ApiEnvelope[dict[str, Any]])
def get_lead_detail(
    lead_id: int,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    container = request.app.state.container
    intel = container.repositories.leads.lead_intelligence(ctx.workspace_id, lead_id)
    if intel is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found.")

    payload = dict(intel)
    payload["lead"] = dict(intel["lead"], website_confidence=website_status(intel["lead"], intel.get("observations")))
    repo = container.repositories.leads
    seo = payload.get("seo")
    if isinstance(seo, dict) and seo.get("id") is not None:
        seo = dict(seo)
        seo["pages"] = repo.seo_page_audits(ctx.workspace_id, int(seo["id"]))
        payload["seo"] = seo
    visual = payload.get("visual")
    if isinstance(visual, dict):
        visual = dict(visual)
        pages = (
            repo.visual_page_audits(ctx.workspace_id, int(visual["id"]))
            if visual.get("id") is not None
            else list(visual.get("pages") or [])
        )
        for page in pages:
            ttl = int(container.settings.artifact_url_ttl_s)
            signing_secret = (
                container.settings.artifact_signing_secret
                or container.settings.auth_jwt_secret
            )
            page["screenshot_url"] = resolve_screenshot_url(
                container.artifact_store,
                page.get("screenshot_path"),
                workspace_id=ctx.workspace_id,
                ttl_s=ttl,
                signing_secret=signing_secret,
            )
            page["mobile_screenshot_url"] = resolve_screenshot_url(
                container.artifact_store,
                page.get("mobile_screenshot_path"),
                workspace_id=ctx.workspace_id,
                ttl_s=ttl,
                signing_secret=signing_secret,
            )
        visual["pages"] = pages
        payload["visual"] = visual
    payload["outreach_context"] = build_outreach_context(intel)
    return ok_response(payload)


@router.patch("/{lead_id}", response_model=ApiEnvelope[dict[str, Any]])
def patch_lead(
    lead_id: int,
    body: LeadPatchRequest,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    repo = request.app.state.container.repositories.leads
    existing = repo.get_lead(ctx.workspace_id, lead_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Lead not found.")
    outreach_sent = (
        body.outreach_sent
        if body.outreach_sent is not None
        else bool(existing.get("outreach_sent"))
    )
    notes = body.notes if body.notes is not None else str(existing.get("notes") or "")
    repo.update_lead_actions(
        ctx.workspace_id, lead_id, outreach_sent=outreach_sent, notes=notes
    )
    updated = repo.get_lead(ctx.workspace_id, lead_id)
    return ok_response(updated)


@router.post("/export", response_model=ApiEnvelope[dict[str, Any]])
def export_leads(
    body: LeadExportRequest,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    container = request.app.state.container
    repo = container.repositories.leads
    if body.lead_ids is not None:
        # Preserve caller order while deduplicating; leads_intelligence enforces workspace isolation.
        seen: set[int] = set()
        matched_ids = [
            int(lid)
            for lid in body.lead_ids
            if isinstance(lid, int) and lid > 0 and not (lid in seen or seen.add(lid))
        ]
    else:
        matched_ids, _total = repo.query_lead_ids(
            ctx.workspace_id,
            page=1,
            limit=10_000,
            min_score=body.min_score,
            priority=body.priority,
            category=body.category,
            search=body.search.strip() if body.search and body.search.strip() else None,
        )
        if _total > len(matched_ids):
            raise HTTPException(status_code=422, detail="Narrow the export to 10,000 leads or fewer.")
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=EXPORT_COLUMNS)
    writer.writeheader()
    count = 0
    for offset in range(0, len(matched_ids), 100):
        batch = matched_ids[offset:offset + 100]
        items = repo.leads_intelligence(ctx.workspace_id, lead_ids=batch)
        for lid in batch:
            if lid in items:
                writer.writerow(export_intelligence_record(items[lid]))
                count += 1

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    key = f"workspaces/{ctx.workspace_id}/exports/leads_{ts}.csv"
    uri = container.artifact_store.save_bytes(
        key, buf.getvalue().encode("utf-8"), content_type="text/csv"
    )
    return ok_response(
        build_export_payload(
            container,
            ctx.workspace_id,
            key=key,
            uri=uri,
            row_count=count,
        )
    )

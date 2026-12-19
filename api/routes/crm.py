from __future__ import annotations

import csv
import io
from datetime import datetime, timezone
from typing import Any, Literal, Optional, Sequence

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from api.routes.artifacts import build_export_payload
from api.schemas import ApiEnvelope, CrmBulkPatchRequest, CrmExportRequest, ok_response
from api.security import AuthContext, get_auth_context
from src.crm.columns import COLUMNS, DEFAULT_STATUS
from src.crm.service import crm_filter_options, filter_crm_rows
from src.outreach.context import build_outreach_context
from src.services.export_service import sanitize_csv_cell

router = APIRouter(prefix="/crm", tags=["crm"])


def _build_crm_rows_from_intel(
    intelligence: dict[int, dict[str, Any]],
    ordered_ids: Optional[Sequence[int]] = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    lead_ids = (
        [int(lid) for lid in ordered_ids if int(lid) in intelligence]
        if ordered_ids is not None
        else sorted(intelligence)
    )
    for lead_id in lead_ids:
        intel = intelligence[lead_id]
        lead = intel.get("lead") or {}
        score = intel.get("score") or {}
        seo = intel.get("seo") or {}
        visual = intel.get("visual") or {}
        opportunities = intel.get("opportunities") or []
        outreach_context = build_outreach_context(intel) or {}
        reachability = outreach_context.get("reachability") or {}

        row: dict[str, Any] = {column: None for column in COLUMNS}
        row["lead_id"] = int(lead_id)
        for key in (
            "business_name", "category", "city", "state", "country",
            "website_url", "phone", "email", "address", "opening_hours",
            "facebook_url", "instagram_url", "linkedin_url", "twitter_url",
            "youtube_url", "whatsapp_url", "contact_page_url",
            "contact_form_url", "google_maps_url", "platform", "notes",
            "last_contacted", "next_follow_up", "assigned_to",
        ):
            row[key] = lead.get(key)
        lead_score = score.get("final_score")
        if lead_score is None:
            lead_score = lead.get("score")
        row["lead_score"] = lead_score
        row["seo_score"] = seo.get("site_score")
        row["visual_score"] = visual.get("visual_score")
        row["opportunity_score"] = (
            max(int(o.get("score") or 0) for o in opportunities) if opportunities else None
        )
        row["priority_label"] = score.get("priority_label") or lead.get("priority")
        row["recommended_outreach_angle"] = score.get("recommended_outreach_angle")
        row["best_contact_method"] = (
            lead.get("best_contact_method") or reachability.get("best_contact_method")
        )
        row["status"] = lead.get("status") or DEFAULT_STATUS
        rows.append(row)
    return rows


@router.get("", response_model=ApiEnvelope[list[dict[str, Any]]])
def get_crm_rows(
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=100, ge=1, le=200),
    sort_by: Literal["final_score", "score", "extracted_at"] = "final_score",
    sort_dir: Literal["asc", "desc"] = "desc",
    status_filter: Optional[list[str]] = Query(default=None, alias="status"),
    priority: Optional[list[str]] = Query(default=None),
    category: Optional[list[str]] = Query(default=None),
    city: Optional[list[str]] = Query(default=None),
    assigned_to: Optional[list[str]] = Query(default=None),
    search: Optional[str] = None,
) -> dict[str, Any]:
    repo = request.app.state.container.repositories.leads
    clean_search = search.strip() if search and search.strip() else None
    matched_ids, total = repo.query_lead_ids(
        ctx.workspace_id,
        page=page,
        limit=limit,
        sort_by=sort_by,
        sort_dir=sort_dir,
        priority=priority,
        category=category,
        city=city,
        statuses=status_filter,
        assigned_to=assigned_to,
        search=clean_search,
    )
    rows = _build_crm_rows_from_intel(
        repo.leads_intelligence(ctx.workspace_id, lead_ids=matched_ids) if matched_ids else {},
        ordered_ids=matched_ids,
    )
    filtered = filter_crm_rows(
        rows,
        status_filter or [],
        priority or [],
        category or [],
        city or [],
        assigned_to or [],
    )
    return ok_response(
        filtered,
        meta={
            "total": int(total),
            "page": page,
            "limit": limit,
            "options": crm_filter_options(rows, default_status=DEFAULT_STATUS),
        },
    )


@router.patch("/bulk", response_model=ApiEnvelope[dict[str, Any]])
def bulk_patch_crm(
    body: CrmBulkPatchRequest,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    repo = request.app.state.container.repositories.leads
    updated = 0
    missing: list[int] = []
    for item in body.updates:
        ok = repo.update_crm_fields(
            ctx.workspace_id,
            item.lead_id,
            status=item.status,
            notes=item.notes,
            last_contacted=item.last_contacted,
            next_follow_up=item.next_follow_up,
            assigned_to=item.assigned_to,
            best_contact_method=item.best_contact_method,
        )
        if ok:
            updated += 1
        else:
            missing.append(item.lead_id)
    if updated == 0 and missing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No matching leads found in workspace for ids: {missing[:10]}",
        )
    return ok_response({"updated": updated, "missing_lead_ids": missing})


@router.post("/export", response_model=ApiEnvelope[dict[str, Any]])
def export_crm(
    body: CrmExportRequest,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    container = request.app.state.container
    repo = container.repositories.leads
    clean_search = body.search.strip() if body.search and body.search.strip() else None
    matched_ids, total = repo.query_lead_ids(
        ctx.workspace_id,
        page=1,
        limit=10_000,
        sort_by=body.sort_by,
        sort_dir=body.sort_dir,
        priority=body.priorities or None,
        category=body.categories or None,
        city=body.cities or None,
        statuses=body.statuses or None,
        assigned_to=body.assignees or None,
        search=clean_search,
    )
    if total > len(matched_ids):
        raise HTTPException(status_code=422, detail="Narrow the export to 10,000 leads or fewer.")
    rows = _build_crm_rows_from_intel(
        repo.leads_intelligence(ctx.workspace_id, lead_ids=matched_ids) if matched_ids else {},
        ordered_ids=matched_ids,
    )
    filtered = filter_crm_rows(
        rows,
        body.statuses,
        body.priorities,
        body.categories,
        body.cities,
        body.assignees,
    )
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=COLUMNS)
    writer.writeheader()
    for row in filtered:
        writer.writerow({k: sanitize_csv_cell(row.get(k)) for k in COLUMNS})

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    key = f"workspaces/{ctx.workspace_id}/exports/crm_{ts}.csv"
    uri = container.artifact_store.save_bytes(
        key, buf.getvalue().encode("utf-8"), content_type="text/csv"
    )
    return ok_response(
        build_export_payload(
            container,
            ctx.workspace_id,
            key=key,
            uri=uri,
            row_count=len(filtered),
        )
    )

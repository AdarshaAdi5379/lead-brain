from __future__ import annotations

import json
import uuid
from typing import Any, Optional, Sequence

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from src.opportunities.base import OpportunityReport
from src.scoring.base import LeadScore
from src.storage.models import (
    BusinessOpportunity,
    IntelligenceObservation,
    Lead,
    LeadScoreRecord,
    LeadTechnology,
    SeoAudit,
    SeoPageAudit,
    VisualAudit,
    VisualPageAudit,
)
from src.storage.scores import DIMENSION_TO_COLUMN, SCORE_COLUMNS
from src.storage.seo import PAGE_FIELDS as SEO_PAGE_FIELDS
from src.storage.seo import SITE_FIELDS as SEO_SITE_FIELDS
from src.storage.visual import PAGE_FIELDS as VISUAL_PAGE_FIELDS
from src.storage.visual import SITE_FIELDS as VISUAL_SITE_FIELDS


def row_to_dict(row: Any) -> dict[str, Any]:
    return {col.name: getattr(row, col.name) for col in row.__table__.columns}


def decode_lead_record(row: Lead) -> dict[str, Any]:
    record = row_to_dict(row)
    record["website_url_normalized"] = record["normalized_url"]
    try:
        record["service_areas"] = json.loads(record.get("service_areas_json") or "[]")
    except (ValueError, TypeError):
        record["service_areas"] = []
    return record


def require_lead_in_workspace(session: Session, ws_uuid: uuid.UUID, lead_id: int) -> None:
    exists = session.execute(
        select(Lead.id).where(Lead.workspace_id == ws_uuid, Lead.id == lead_id)
    ).scalar_one_or_none()
    if exists is None:
        raise ValueError(f"Lead {lead_id} not found in workspace {ws_uuid}")


def replace_detections_tx(
    session: Session, ws_uuid: uuid.UUID, lid: int, detections: Sequence[Any]
) -> None:
    require_lead_in_workspace(session, ws_uuid, lid)
    session.execute(
        delete(LeadTechnology).where(
            LeadTechnology.workspace_id == ws_uuid,
            LeadTechnology.lead_id == lid,
        )
    )
    for detection in detections:
        session.add(
            LeadTechnology(
                workspace_id=ws_uuid,
                lead_id=lid,
                technology_name=str(detection.name),
                category=str(detection.category),
                confidence=int(detection.confidence),
                evidence_json=list(detection.evidence),
            )
        )


def replace_seo_audit_tx(
    session: Session,
    ws_uuid: uuid.UUID,
    lid: int,
    site: dict[str, Any],
    pages: list[dict[str, Any]],
) -> int:
    require_lead_in_workspace(session, ws_uuid, lid)
    session.execute(
        delete(SeoAudit).where(
            SeoAudit.workspace_id == ws_uuid,
            SeoAudit.lead_id == lid,
        )
    )
    site_values = {field: site.get(field, 0) for field in SEO_SITE_FIELDS}
    for field in SEO_SITE_FIELDS:
        if field != "overall_health":
            site_values[field] = (
                int(bool(site_values[field]))
                if field in ("robots_txt_detected", "sitemap_detected")
                else int(site_values.get(field) or 0)
            )
    audit = SeoAudit(
        workspace_id=ws_uuid,
        lead_id=lid,
        site_score=int(site_values.get("site_score") or 0),
        overall_health=str(site_values.get("overall_health") or "Excellent"),
        total_pages_audited=int(site_values.get("total_pages_audited") or 0),
        html_pages=int(site_values.get("html_pages") or 0),
        pages_with_title=int(site_values.get("pages_with_title") or 0),
        pages_with_meta_description=int(site_values.get("pages_with_meta_description") or 0),
        pages_with_h1=int(site_values.get("pages_with_h1") or 0),
        pages_with_multiple_h1=int(site_values.get("pages_with_multiple_h1") or 0),
        pages_with_noindex=int(site_values.get("pages_with_noindex") or 0),
        pages_with_canonical=int(site_values.get("pages_with_canonical") or 0),
        pages_with_json_ld=int(site_values.get("pages_with_json_ld") or 0),
        pages_with_images_missing_alt=int(site_values.get("pages_with_images_missing_alt") or 0),
        pages_with_duplicate_titles=int(site_values.get("pages_with_duplicate_titles") or 0),
        pages_with_duplicate_descriptions=int(site_values.get("pages_with_duplicate_descriptions") or 0),
        pages_with_thin_content=int(site_values.get("pages_with_thin_content") or 0),
        pages_with_mixed_content=int(site_values.get("pages_with_mixed_content") or 0),
        robots_txt_detected=int(site_values.get("robots_txt_detected") or 0),
        sitemap_detected=int(site_values.get("sitemap_detected") or 0),
        severity_summary_json=list(site.get("severity_summary") or []),
        raw_summary_json={k: v for k, v in site.items() if k != "severity_summary"},
    )
    session.add(audit)
    session.flush()
    bool_fields = {
        "html_available", "title_present", "meta_description_present",
        "canonical_present", "robots_meta", "viewport_present",
        "noindex", "nofollow", "json_ld_present", "schema_present",
        "og_title_present", "og_description_present", "twitter_card_present",
    }
    int_fields = {
        "h1_count", "h2_count", "word_count", "image_count",
        "images_missing_alt_count", "internal_link_count", "score",
    }
    for page in pages:
        page_vals = {field: page.get(field) for field in SEO_PAGE_FIELDS}
        issues = page.get("issues", [])
        if isinstance(issues, str):
            issues = json.loads(issues or "[]")
        session.add(
            SeoPageAudit(
                workspace_id=ws_uuid,
                seo_audit_id=int(audit.id),
                issues_json=list(issues),
                **{
                    k: (
                        int(bool(v))
                        if k in bool_fields
                        else (int(v or 0) if k in int_fields else v)
                    )
                    for k, v in page_vals.items()
                },
            )
        )
    return int(audit.id)


def replace_visual_audit_tx(
    session: Session,
    ws_uuid: uuid.UUID,
    lid: int,
    site: dict[str, Any],
    pages: list[dict[str, Any]],
) -> int:
    require_lead_in_workspace(session, ws_uuid, lid)
    session.execute(
        delete(VisualAudit).where(
            VisualAudit.workspace_id == ws_uuid,
            VisualAudit.lead_id == lid,
        )
    )
    site_values = {field: site.get(field, 0) for field in VISUAL_SITE_FIELDS}
    audit = VisualAudit(
        workspace_id=ws_uuid,
        lead_id=lid,
        visual_score=int(site.get("visual_score") or 0),
        visual_health_label=str(site.get("visual_health_label") or "Critical"),
        summary=str(site.get("summary") or ""),
        total_pages_audited=int(site_values.get("total_pages_audited") or 0),
        pages_with_desktop_screenshot=int(site_values.get("pages_with_desktop_screenshot") or 0),
        pages_with_mobile_screenshot=int(site_values.get("pages_with_mobile_screenshot") or 0),
        pages_with_modern_design_signal=int(site_values.get("pages_with_modern_design_signal") or 0),
        pages_with_clutter_signal=int(site_values.get("pages_with_clutter_signal") or 0),
        pages_with_weak_hierarchy_signal=int(site_values.get("pages_with_weak_hierarchy_signal") or 0),
        pages_with_weak_mobile_signal=int(site_values.get("pages_with_weak_mobile_signal") or 0),
        pages_with_weak_cta_signal=int(site_values.get("pages_with_weak_cta_signal") or 0),
        pages_with_strong_brand_signal=int(site_values.get("pages_with_strong_brand_signal") or 0),
        llm_summary=site.get("llm_summary"),
        raw_summary_json={k: v for k, v in site.items() if k != "pages"},
    )
    session.add(audit)
    session.flush()
    for page in pages:
        page_vals = {field: page.get(field) for field in VISUAL_PAGE_FIELDS}
        issues = page.get("issues", page.get("issues_json", []))
        strengths = page.get("strengths", page.get("strengths_json", []))
        evidence = page.get("evidence", page.get("evidence_json", {}))
        if isinstance(issues, str):
            issues = json.loads(issues or "[]")
        if isinstance(strengths, str):
            strengths = json.loads(strengths or "[]")
        if isinstance(evidence, str):
            evidence = json.loads(evidence or "{}")
        session.add(
            VisualPageAudit(
                workspace_id=ws_uuid,
                visual_audit_id=int(audit.id),
                url=str(page_vals.get("url") or ""),
                page_type=page_vals.get("page_type"),
                screenshot_available=int(bool(page_vals.get("screenshot_available"))),
                mobile_screenshot_available=int(bool(page_vals.get("mobile_screenshot_available"))),
                screenshot_path=page_vals.get("screenshot_path"),
                mobile_screenshot_path=page_vals.get("mobile_screenshot_path"),
                screenshot_hash=page_vals.get("screenshot_hash"),
                visual_score=int(page_vals.get("visual_score") or 0),
                layout_quality=int(page_vals.get("layout_quality") or 0),
                readability_quality=int(page_vals.get("readability_quality") or 0),
                branding_quality=int(page_vals.get("branding_quality") or 0),
                mobile_quality=int(page_vals.get("mobile_quality") or 0),
                conversion_quality=int(page_vals.get("conversion_quality") or 0),
                confidence=float(page_vals.get("confidence") or 0.0),
                issues_json=list(issues),
                strengths_json=list(strengths),
                evidence_json=dict(evidence),
            )
        )
    return int(audit.id)


def replace_score_tx(
    session: Session, ws_uuid: uuid.UUID, lid: int, score: LeadScore
) -> int:
    require_lead_in_workspace(session, ws_uuid, lid)
    session.execute(
        delete(LeadScoreRecord).where(
            LeadScoreRecord.workspace_id == ws_uuid,
            LeadScoreRecord.lead_id == lid,
        )
    )
    values: dict[str, Any] = {field: getattr(score, field, 0) for field in SCORE_COLUMNS}
    for dimension, column in DIMENSION_TO_COLUMN.items():
        values[column] = int(score.dimension_scores.get(dimension) or 0)
    rec = LeadScoreRecord(
        workspace_id=ws_uuid,
        lead_id=lid,
        final_score=int(values["final_score"]),
        priority_label=str(values["priority_label"]),
        discovery_quality_score=int(values["discovery_quality_score"]),
        contactability_score=int(values["contactability_score"]),
        technical_health_score=int(values["technical_health_score"]),
        seo_health_score=int(values["seo_health_score"]),
        content_strength_score=int(values["content_strength_score"]),
        trust_professionalism_score=int(values["trust_professionalism_score"]),
        outreach_potential_score=int(values["outreach_potential_score"]),
        visual_presentation_score=int(values["visual_presentation_score"]),
        dimension_reasons_json=dict(score.dimension_reasons),
        top_positive_reasons_json=list(score.top_positive_reasons),
        top_negative_reasons_json=list(score.top_negative_reasons),
        recommended_outreach_angle=score.recommended_outreach_angle,
    )
    session.add(rec)
    session.flush()
    return int(rec.id)


def replace_opportunities_tx(
    session: Session, ws_uuid: uuid.UUID, lid: int, report: OpportunityReport
) -> int:
    require_lead_in_workspace(session, ws_uuid, lid)
    session.execute(
        delete(BusinessOpportunity).where(
            BusinessOpportunity.workspace_id == ws_uuid,
            BusinessOpportunity.lead_id == lid,
        )
    )
    for item in report.opportunities:
        session.add(
            BusinessOpportunity(
                workspace_id=ws_uuid,
                lead_id=lid,
                category=str(item.category),
                label=str(item.label),
                score=int(item.score),
                severity=str(item.severity),
                confidence=int(item.confidence),
                priority=str(report.opportunity_priority),
                business_impact=str(item.business_impact),
                implementation_effort=str(item.implementation_effort),
                recommended_services_json=list(item.recommended_services),
                evidence_json=list(item.evidence),
            )
        )
    return len(report.opportunities)


def load_intelligence_tx(
    session: Session,
    ws_uuid: uuid.UUID,
    *,
    lead_ids: Optional[Sequence[int]] = None,
    run_id: Optional[int] = None,
) -> dict[int, dict[str, Any]]:
    stmt = select(Lead).where(Lead.workspace_id == ws_uuid)
    if lead_ids is not None:
        clean_ids = [int(i) for i in lead_ids]
        if not clean_ids:
            return {}
        stmt = stmt.where(Lead.id.in_(clean_ids))
    elif run_id is not None:
        stmt = stmt.where(Lead.run_id == int(run_id))
    leads = list(session.execute(stmt.order_by(Lead.id.asc())).scalars())
    if not leads:
        return {}
    target_ids = [int(item.id) for item in leads]

    tech_map: dict[int, list[dict[str, Any]]] = {}
    for row in session.execute(
        select(LeadTechnology)
        .where(LeadTechnology.workspace_id == ws_uuid, LeadTechnology.lead_id.in_(target_ids))
        .order_by(LeadTechnology.confidence.desc(), LeadTechnology.technology_name)
    ).scalars():
        d = row_to_dict(row)
        d["evidence"] = list(d.get("evidence_json") or [])
        tech_map.setdefault(int(row.lead_id), []).append(d)

    seo_map: dict[int, dict[str, Any]] = {}
    for row in session.execute(
        select(SeoAudit).where(SeoAudit.workspace_id == ws_uuid, SeoAudit.lead_id.in_(target_ids))
    ).scalars():
        d = row_to_dict(row)
        d["severity_summary"] = list(d.get("severity_summary_json") or [])
        d["raw_summary"] = dict(d.get("raw_summary_json") or {})
        seo_map[int(row.lead_id)] = d

    visual_map: dict[int, dict[str, Any]] = {}
    for row in session.execute(
        select(VisualAudit).where(VisualAudit.workspace_id == ws_uuid, VisualAudit.lead_id.in_(target_ids))
    ).scalars():
        d = row_to_dict(row)
        d["raw_summary"] = dict(d.get("raw_summary_json") or {})
        visual_map[int(row.lead_id)] = d

    score_map: dict[int, dict[str, Any]] = {}
    for row in session.execute(
        select(LeadScoreRecord).where(
            LeadScoreRecord.workspace_id == ws_uuid, LeadScoreRecord.lead_id.in_(target_ids)
        )
    ).scalars():
        d = row_to_dict(row)
        d["dimension_reasons"] = dict(d.get("dimension_reasons_json") or {})
        d["top_positive_reasons"] = list(d.get("top_positive_reasons_json") or [])
        d["top_negative_reasons"] = list(d.get("top_negative_reasons_json") or [])
        score_map[int(row.lead_id)] = d

    opp_map: dict[int, list[dict[str, Any]]] = {}
    for row in session.execute(
        select(BusinessOpportunity)
        .where(
            BusinessOpportunity.workspace_id == ws_uuid,
            BusinessOpportunity.lead_id.in_(target_ids),
        )
        .order_by(
            BusinessOpportunity.lead_id.asc(),
            BusinessOpportunity.score.desc(),
            BusinessOpportunity.confidence.desc(),
            BusinessOpportunity.category,
        )
    ).scalars():
        d = row_to_dict(row)
        d["recommended_services"] = list(d.get("recommended_services_json") or [])
        d["evidence"] = list(d.get("evidence_json") or [])
        d["claim_type"] = "inferred_opportunity"
        opp_map.setdefault(int(row.lead_id), []).append(d)

    observations: dict[int, list[dict[str, Any]]] = {}
    for row in session.execute(
        select(IntelligenceObservation)
        .where(IntelligenceObservation.workspace_id == ws_uuid,
               IntelligenceObservation.lead_id.in_(target_ids))
        .order_by(IntelligenceObservation.id)
    ).scalars():
        observations.setdefault(int(row.lead_id), []).append(row_to_dict(row))
    from src.storage.evidence import observed_changes, project_evidence

    return {
        int(item.id): {
            **project_evidence(decode_lead_record(item), observations.get(int(item.id), [])),
            "detections": tech_map.get(int(item.id), []),
            "seo": seo_map.get(int(item.id)),
            "visual": visual_map.get(int(item.id)),
            "score": score_map.get(int(item.id)),
            "opportunities": opp_map.get(int(item.id), []),
            "observations": observations.get(int(item.id), []),
            "observed_changes": observed_changes(observations.get(int(item.id), [])),
        }
        for item in leads
    }


def load_seo_pages_tx(
    session: Session, ws_uuid: uuid.UUID, seo_audit_id: int
) -> list[dict[str, Any]]:
    rows = session.execute(
        select(SeoPageAudit)
        .where(
            SeoPageAudit.workspace_id == ws_uuid,
            SeoPageAudit.seo_audit_id == int(seo_audit_id),
        )
        .order_by(SeoPageAudit.score.asc(), SeoPageAudit.url)
    ).scalars()
    result: list[dict[str, Any]] = []
    for row in rows:
        d = row_to_dict(row)
        d["issues"] = list(d.get("issues_json") or [])
        result.append(d)
    return result


def load_visual_pages_tx(
    session: Session, ws_uuid: uuid.UUID, visual_audit_id: int
) -> list[dict[str, Any]]:
    rows = session.execute(
        select(VisualPageAudit)
        .where(
            VisualPageAudit.workspace_id == ws_uuid,
            VisualPageAudit.visual_audit_id == int(visual_audit_id),
        )
        .order_by(VisualPageAudit.visual_score.asc(), VisualPageAudit.url)
    ).scalars()
    result: list[dict[str, Any]] = []
    for row in rows:
        d = row_to_dict(row)
        d["issues"] = list(d.get("issues_json") or [])
        d["strengths"] = list(d.get("strengths_json") or [])
        d["evidence"] = dict(d.get("evidence_json") or {})
        result.append(d)
    return result

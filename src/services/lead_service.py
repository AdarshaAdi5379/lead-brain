from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from src.storage.db import init_db
from src.storage.opportunities import opportunities_by_lead as lead_opportunities_by_lead
from src.storage.scores import scores_by_lead as lead_scores_by_lead
from src.storage.seo import audits_by_lead as seo_audits_by_lead
from src.storage.seo import page_audits_for_audit
from src.storage.technologies import detections_by_lead
from src.storage.visual import audits_by_lead as visual_audits_by_lead
from src.storage.visual import page_audits_for_audit as visual_page_audits_for_audit

DISTINCT_LEAD_COLUMNS: frozenset[str] = frozenset(
    {"category", "city", "state", "country", "platform", "priority"}
)


@dataclass(frozen=True)
class LeadRow:
    id: int
    business_name: Optional[str]
    phone: Optional[str]
    email: Optional[str]
    website_url: Optional[str]
    platform: Optional[str]
    complexity: Optional[str]
    load_speed: Optional[str]
    city: Optional[str]
    state: Optional[str]
    category: Optional[str]
    score: Optional[int]
    priority: Optional[str]
    extraction_success: bool
    extracted_at: Optional[str]
    last_error: Optional[str]
    outreach_sent: bool
    outreach_sent_at: Optional[str]
    notes: Optional[str]
    owner_name: Optional[str] = None
    address: Optional[str] = None
    country: Optional[str] = None
    opening_hours: Optional[str] = None
    postal_code: Optional[str] = None
    facebook_url: Optional[str] = None
    instagram_url: Optional[str] = None
    linkedin_url: Optional[str] = None
    twitter_url: Optional[str] = None
    youtube_url: Optional[str] = None
    whatsapp_url: Optional[str] = None
    contact_page_url: Optional[str] = None
    contact_form_url: Optional[str] = None
    google_maps_url: Optional[str] = None
    service_areas: list[str] = field(default_factory=list)
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    enrichment_status: Optional[str] = None
    enrichment_source: Optional[str] = None
    enrichment_confidence: Optional[float] = None


@dataclass(frozen=True)
class LeadFilters:
    min_score: int = 0
    priority: tuple[str, ...] = ()
    sort_by: str = "Final score (high to low)"
    max_rows: int = 500
    tech_categories: tuple[str, ...] = ()
    priority_labels: tuple[str, ...] = ()
    min_final_score: int = 0
    seo_health: tuple[str, ...] = ()
    min_seo_score: int = 0
    visual_health: tuple[str, ...] = ()
    min_visual_score: int = 0
    visual_weak_mobile: bool = False
    visual_clutter: bool = False
    visual_weak_cta: bool = False
    visual_strong_brand: bool = False
    opp_categories: tuple[str, ...] = ()
    min_opp_score: int = 0
    opp_priorities: tuple[str, ...] = ()


@dataclass(frozen=True)
class LeadBundle:
    leads: list[LeadRow]
    tech_by_lead: dict[int, list[dict[str, Any]]]
    seo_by_lead: dict[int, dict[str, Any]]
    visual_by_lead: dict[int, dict[str, Any]]
    score_by_lead: dict[int, dict[str, Any]]
    opp_by_lead: dict[int, list[dict[str, Any]]]


def connect_sqlite(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    return connection


def decode_service_areas(raw_json: object) -> list[str]:
    """Decode the JSON-encoded service areas column into a plain list."""
    if not raw_json:
        return []
    try:
        values = json.loads(str(raw_json))
    except ValueError:
        return []
    if not isinstance(values, list):
        return []
    return [str(value) for value in values if value]


def fetch_leads(connection: sqlite3.Connection) -> list[LeadRow]:
    rows = connection.execute(
        """
        SELECT
          id, business_name, phone, email, website_url,
          platform, complexity, load_speed,
          city, state, category,
          score, priority, extraction_success,
          extracted_at, last_error,
          outreach_sent, outreach_sent_at, notes,
          owner_name, address, country, opening_hours, postal_code,
          facebook_url, instagram_url, linkedin_url, twitter_url, youtube_url,
          whatsapp_url, contact_page_url, contact_form_url, google_maps_url,
          service_areas_json, latitude, longitude,
          enrichment_status, enrichment_source, enrichment_confidence
        FROM leads
        ORDER BY extracted_at DESC
        """
    ).fetchall()
    return [
        LeadRow(
            id=int(row["id"]),
            business_name=row["business_name"],
            phone=row["phone"],
            email=row["email"],
            website_url=row["website_url"],
            platform=row["platform"],
            complexity=row["complexity"],
            load_speed=row["load_speed"],
            city=row["city"],
            state=row["state"],
            category=row["category"],
            score=row["score"],
            priority=row["priority"],
            extraction_success=bool(row["extraction_success"]),
            extracted_at=row["extracted_at"],
            last_error=row["last_error"],
            outreach_sent=bool(row["outreach_sent"]),
            outreach_sent_at=row["outreach_sent_at"],
            notes=row["notes"],
            owner_name=row["owner_name"],
            address=row["address"],
            country=row["country"],
            opening_hours=row["opening_hours"],
            postal_code=row["postal_code"],
            facebook_url=row["facebook_url"],
            instagram_url=row["instagram_url"],
            linkedin_url=row["linkedin_url"],
            twitter_url=row["twitter_url"],
            youtube_url=row["youtube_url"],
            whatsapp_url=row["whatsapp_url"],
            contact_page_url=row["contact_page_url"],
            contact_form_url=row["contact_form_url"],
            google_maps_url=row["google_maps_url"],
            service_areas=decode_service_areas(row["service_areas_json"]),
            latitude=row["latitude"],
            longitude=row["longitude"],
            enrichment_status=row["enrichment_status"],
            enrichment_source=row["enrichment_source"],
            enrichment_confidence=row["enrichment_confidence"],
        )
        for row in rows
    ]


def lead_as_dict(row: LeadRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "business_name": row.business_name,
        "phone": row.phone,
        "email": row.email,
        "website_url": row.website_url,
        "platform": row.platform,
        "complexity": row.complexity,
        "load_speed": row.load_speed,
        "city": row.city,
        "state": row.state,
        "category": row.category,
        "score": row.score,
        "priority": row.priority,
        "extraction_success": row.extraction_success,
        "extracted_at": row.extracted_at,
        "last_error": row.last_error,
        "outreach_sent": row.outreach_sent,
        "outreach_sent_at": row.outreach_sent_at,
        "notes": row.notes,
        "owner_name": row.owner_name,
        "address": row.address,
        "country": row.country,
        "opening_hours": row.opening_hours,
        "postal_code": row.postal_code,
        "facebook_url": row.facebook_url,
        "instagram_url": row.instagram_url,
        "linkedin_url": row.linkedin_url,
        "twitter_url": row.twitter_url,
        "youtube_url": row.youtube_url,
        "whatsapp_url": row.whatsapp_url,
        "contact_page_url": row.contact_page_url,
        "contact_form_url": row.contact_form_url,
        "google_maps_url": row.google_maps_url,
        "service_areas": row.service_areas,
    }


def distinct_values(connection: sqlite3.Connection, column: str) -> list[str]:
    if column not in DISTINCT_LEAD_COLUMNS:
        raise ValueError(f"Unsupported distinct lead column: {column!r}")
    rows = connection.execute(
        f"SELECT DISTINCT {column} FROM leads "
        f"WHERE {column} IS NOT NULL AND {column} != '' ORDER BY 1"
    ).fetchall()
    return [str(row[0]) for row in rows]


def distinct_technologies(connection: sqlite3.Connection) -> list[str]:
    rows = connection.execute(
        "SELECT DISTINCT technology_name FROM technology_detections "
        "WHERE technology_name IS NOT NULL ORDER BY 1"
    ).fetchall()
    return [str(row[0]) for row in rows]


def load_distinct_facets(db_path: Path) -> tuple[dict[str, list[str]], list[str]]:
    with connect_sqlite(db_path) as connection:
        distinct = {
            column: distinct_values(connection, column)
            for column in ("category", "city", "state", "country", "platform")
        }
        technologies = distinct_technologies(connection)
    return distinct, technologies


def load_leads_bundle(db_path: Path) -> LeadBundle:
    with closing(connect_sqlite(db_path)) as connection:
        init_db(connection)
        return LeadBundle(
            leads=fetch_leads(connection),
            tech_by_lead=detections_by_lead(connection),
            seo_by_lead=seo_audits_by_lead(connection),
            visual_by_lead=visual_audits_by_lead(connection),
            score_by_lead=lead_scores_by_lead(connection),
            opp_by_lead=lead_opportunities_by_lead(connection),
        )


def load_seo_page_audits(db_path: Path, audit_id: int) -> list[dict[str, Any]]:
    with connect_sqlite(db_path) as connection:
        return page_audits_for_audit(connection, int(audit_id))


def load_visual_page_audits(db_path: Path, audit_id: int) -> list[dict[str, Any]]:
    with connect_sqlite(db_path) as connection:
        return visual_page_audits_for_audit(connection, int(audit_id))


def lead_label_and_score(bundle: LeadBundle, lead_id: int) -> tuple[str, int]:
    score_row = bundle.score_by_lead.get(lead_id)
    if score_row:
        return (
            str(score_row.get("priority_label") or "Unknown"),
            int(score_row.get("final_score") or 0),
        )
    lead_row = next((r for r in bundle.leads if r.id == lead_id), None)
    return (
        str(lead_row.priority or "Unknown") if lead_row else "Unknown",
        int(lead_row.score or 0) if lead_row else 0,
    )


def opportunity_summary(
    bundle: LeadBundle, lead_id: int
) -> tuple[Optional[str], int, Optional[str]]:
    opportunities = bundle.opp_by_lead.get(lead_id) or []
    top = opportunities[0] if opportunities else None
    if top is None:
        return None, 0, None
    return (
        str(top.get("label") or top.get("category") or ""),
        int(top.get("score") or 0),
        str(top.get("priority") or ""),
    )


def _matches_tech(bundle: LeadBundle, lead_id: int, categories: tuple[str, ...]) -> bool:
    if not categories:
        return True
    detections = bundle.tech_by_lead.get(lead_id, [])
    return bool({d.get("category") for d in detections} & set(categories))


def _matches_seo(bundle: LeadBundle, lead_id: int, filters: LeadFilters) -> bool:
    seo = bundle.seo_by_lead.get(lead_id)
    if not seo:
        return not (filters.seo_health or filters.min_seo_score > 0)
    if filters.seo_health and str(seo.get("overall_health")) not in set(filters.seo_health):
        return False
    return int(seo.get("site_score") or 0) >= filters.min_seo_score


def _matches_visual(bundle: LeadBundle, lead_id: int, filters: LeadFilters) -> bool:
    flags = {
        "pages_with_weak_mobile_signal": filters.visual_weak_mobile,
        "pages_with_clutter_signal": filters.visual_clutter,
        "pages_with_weak_cta_signal": filters.visual_weak_cta,
        "pages_with_strong_brand_signal": filters.visual_strong_brand,
    }
    visual = bundle.visual_by_lead.get(lead_id)
    if not visual:
        return not (
            filters.visual_health or filters.min_visual_score > 0 or any(flags.values())
        )
    if filters.visual_health and str(visual.get("visual_health_label")) not in set(filters.visual_health):
        return False
    if int(visual.get("visual_score") or 0) < filters.min_visual_score:
        return False
    return not any(flag and int(visual.get(col) or 0) == 0 for col, flag in flags.items())


def _matches_opportunity(bundle: LeadBundle, lead_id: int, filters: LeadFilters) -> bool:
    _, top_score, priority = opportunity_summary(bundle, lead_id)
    if filters.opp_categories:
        categories = {str(o.get("category")) for o in bundle.opp_by_lead.get(lead_id, [])}
        if not categories & set(filters.opp_categories):
            return False
    if filters.min_opp_score > 0 and top_score < filters.min_opp_score:
        return False
    if filters.opp_priorities and (not priority or priority not in set(filters.opp_priorities)):
        return False
    return True


def filter_and_sort_leads(bundle: LeadBundle, filters: LeadFilters) -> list[LeadRow]:
    priority_set = set(filters.priority)
    label_set = set(filters.priority_labels)
    filtered = [
        row
        for row in bundle.leads
        if (row.score is not None and row.score >= filters.min_score)
        and (not priority_set or row.priority in priority_set)
        and _matches_tech(bundle, row.id, filters.tech_categories)
        and _matches_seo(bundle, row.id, filters)
        and _matches_visual(bundle, row.id, filters)
        and _matches_opportunity(bundle, row.id, filters)
    ]
    if label_set:
        filtered = [r for r in filtered if lead_label_and_score(bundle, r.id)[0] in label_set]
    if filters.min_final_score > 0:
        filtered = [r for r in filtered if lead_label_and_score(bundle, r.id)[1] >= filters.min_final_score]

    if filters.sort_by == "Most recent":
        ordered = sorted(filtered, key=lambda r: r.extracted_at or "", reverse=True)
    elif filters.sort_by == "Legacy score":
        ordered = sorted(filtered, key=lambda r: r.score or 0, reverse=True)
    else:
        ordered = sorted(filtered, key=lambda r: lead_label_and_score(bundle, r.id)[1], reverse=True)
    return ordered[: filters.max_rows]


def _default_workbook_for_db(db_path: Path) -> Path:
    from src.settings import CRM_WORKBOOK_PATH, DB_PATH

    if Path(db_path).resolve() == DB_PATH.resolve():
        return Path(CRM_WORKBOOK_PATH)
    return Path(db_path).parent / f"{Path(db_path).stem}_crm.xlsx"


def update_lead_actions(
    connection: sqlite3.Connection,
    lead_id: int,
    *,
    outreach_sent: bool,
    notes: str,
    workbook_path: Optional[Path] = None,
) -> None:
    cleaned_notes = (notes or "").strip() or None
    connection.execute(
        """
        UPDATE leads
        SET
          outreach_sent = ?,
          outreach_sent_at = CASE
            WHEN ? = 1 THEN COALESCE(outreach_sent_at, datetime('now'))
            ELSE NULL
          END,
          notes = ?
        WHERE id = ?
        """,
        (
            1 if outreach_sent else 0,
            1 if outreach_sent else 0,
            cleaned_notes,
            int(lead_id),
        ),
    )
    connection.commit()
    # Keep the Excel CRM workbook in sync so the next CRM refresh does not
    # overwrite dashboard notes edits with stale workbook notes (M-10).
    try:
        from src.crm.workbook import read_workbook, write_workbook
        from src.settings import CRM_WORKBOOK_PATH

        wb_path = workbook_path if workbook_path is not None else CRM_WORKBOOK_PATH
        if wb_path.exists():
            rows = read_workbook(wb_path)
            if rows:
                changed = False
                for row in rows:
                    try:
                        row_lid = int(row.get("lead_id"))
                    except (TypeError, ValueError):
                        continue
                    if row_lid == int(lead_id):
                        row["notes"] = cleaned_notes
                        changed = True
                if changed:
                    write_workbook(wb_path, rows)
    except Exception:
        pass


def save_lead_actions(
    db_path: Path,
    lead_id: int,
    *,
    outreach_sent: bool,
    notes: str,
    workbook_path: Optional[Path] = None,
) -> None:
    resolved_wb = workbook_path if workbook_path is not None else _default_workbook_for_db(db_path)
    with connect_sqlite(db_path) as connection:
        update_lead_actions(
            connection,
            lead_id,
            outreach_sent=outreach_sent,
            notes=notes,
            workbook_path=resolved_wb,
        )

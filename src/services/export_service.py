from __future__ import annotations

import csv
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from src.fingerprinting.base import Detection
from src.fingerprinting.detector import FingerprintResult
from src.fingerprinting.report import summary_csv_fields
from src.opportunities.report import csv_fields_from_rows as opportunity_csv_fields_from_rows
from src.scoring.report import csv_fields_from_row as score_csv_fields_from_row
from src.seo.report import csv_fields_from_row
from src.storage.artifacts import ArtifactStore
from src.storage.opportunities import opportunities_for_run as lead_opportunities_for_run
from src.storage.scores import scores_for_run as lead_scores_for_run
from src.storage.seo import audits_for_run as seo_audits_for_run
from src.storage.technologies import detections_for_run
from src.storage.visual import audits_for_run as visual_audits_for_run
from src.visual.report import csv_fields_from_row as visual_csv_fields_from_row

EXPORT_COLUMNS: list[str] = [
    "business_name",
    "phone",
    "email",
    "website_url",
    "website_confidence",
    "platform",
    "complexity",
    "load_speed",
    "city",
    "state",
    "category",
    "score",
    "priority",
    "recommendation",
    "cms",
    "frontend_technology",
    "backend_technology",
    "hosting_cdn",
    "analytics",
    "confidence_summary",
    "extraction_success",
    "last_error",
    "site_seo_score",
    "seo_health",
    "seo_issue_summary",
    "pages_with_missing_title",
    "pages_with_missing_meta_description",
    "pages_with_thin_content",
    "pages_with_duplicate_titles",
    "pages_with_images_missing_alt",
    "final_score",
    "priority_label",
    "discovery_quality_score",
    "contactability_score",
    "technical_health_score",
    "seo_health_score",
    "content_strength_score",
    "trust_professionalism_score",
    "outreach_potential_score",
    "top_positive_reasons",
    "top_negative_reasons",
    "recommended_outreach_angle",
    "opportunity_score",
    "opportunity_priority",
    "top_opportunity",
    "recommended_services",
    "business_impact",
    "implementation_effort",
    "opportunity_count",
    "visual_score",
    "visual_health_label",
    "visual_summary",
    "pages_with_weak_mobile_signal",
    "pages_with_clutter_signal",
    "pages_with_weak_cta_signal",
    "pages_with_strong_brand_signal",
    "pages_with_weak_hierarchy_signal",
    "address",
    "country",
    "opening_hours",
    "owner_name",
    "postal_code",
    "facebook_url",
    "instagram_url",
    "linkedin_url",
    "twitter_url",
    "youtube_url",
    "whatsapp_url",
    "contact_page_url",
    "contact_form_url",
    "google_maps_url",
    "service_areas",
    "enrichment_status",
    "enrichment_source",
    "enrichment_confidence",
    "source",
    "attribution",
]

_DERIVED_DEFAULTS: tuple[str, ...] = (
    "cms",
    "frontend_technology",
    "backend_technology",
    "hosting_cdn",
    "analytics",
    "confidence_summary",
    "site_seo_score",
    "seo_health",
    "seo_issue_summary",
    "pages_with_missing_title",
    "pages_with_missing_meta_description",
    "pages_with_thin_content",
    "pages_with_duplicate_titles",
    "pages_with_images_missing_alt",
    "final_score",
    "priority_label",
    "discovery_quality_score",
    "contactability_score",
    "technical_health_score",
    "seo_health_score",
    "content_strength_score",
    "trust_professionalism_score",
    "outreach_potential_score",
    "top_positive_reasons",
    "top_negative_reasons",
    "recommended_outreach_angle",
    "opportunity_score",
    "opportunity_priority",
    "top_opportunity",
    "recommended_services",
    "business_impact",
    "implementation_effort",
    "opportunity_count",
    "visual_score",
    "visual_health_label",
    "visual_summary",
    "pages_with_weak_mobile_signal",
    "pages_with_clutter_signal",
    "pages_with_weak_cta_signal",
    "pages_with_strong_brand_signal",
    "pages_with_weak_hierarchy_signal",
)


def sanitize_csv_cell(value: Any) -> Any:
    """Neutralize spreadsheet formula-injection payloads in CSV cells."""
    if not isinstance(value, str) or not value:
        return value
    if value[0] in ("=", "@", "\t", "\r", "\n") or (
        value[0].isspace() and value.lstrip().startswith(("=", "@", "+", "-"))
    ):
        return "'" + value
    if value[0] in ("+", "-"):
        # Preserve plain signed numbers and international phones (+1-512-555-0999),
        # while prefixing formula expressions (+cmd|..., -1+1, +SUM(...)).
        if re.fullmatch(r"-\d+(?:\.\d+)?", value):
            return value
        if value[0] == "+" and re.fullmatch(r"\+\d[\d ().-]+", value):
            return value
        return "'" + value
    return value


def write_csv(
    path: Path,
    rows: Sequence[Mapping[str, Any]],
    *,
    fieldnames: Optional[Sequence[str]] = None,
) -> Path:
    """Write rows to a CSV file after sanitizing every cell against formula injection."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        target.write_text("", encoding="utf-8")
        return target

    sanitized_rows = [
        {k: sanitize_csv_cell(v) for k, v in row.items()}
        for row in rows
    ]
    resolved_fields = (
        list(fieldnames)
        if fieldnames is not None
        else sorted({k for row in sanitized_rows for k in row.keys()})
    )
    with target.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=resolved_fields)
        writer.writeheader()
        for row in sanitized_rows:
            writer.writerow({k: row.get(k) for k in resolved_fields})
    return target


def _decode_service_areas_text(raw_json: Any) -> str:
    try:
        areas = json.loads(raw_json or "[]")
        return "; ".join(str(area) for area in areas)
    except ValueError:
        return str(raw_json or "")


def _build_derived_lookups(connection: sqlite3.Connection, run_id: int) -> dict[str, dict[Any, Any]]:
    lead_id_map: dict[int, list[Detection]] = {}
    for row in detections_for_run(connection, run_id):
        lead_id = int(row["lead_id"])
        lead_id_map.setdefault(lead_id, []).append(
            Detection(
                name=row["technology_name"],
                category=row["category"],
                confidence=int(row["confidence"]),
                evidence=tuple(row["evidence"] or []),
            )
        )
    tech_by_lead = {
        lead_id: summary_csv_fields(FingerprintResult(detections=tuple(items), site_url=None))
        for lead_id, items in lead_id_map.items()
    }
    seo_by_lead = {int(row["lead_id"]): row for row in seo_audits_for_run(connection, run_id)}
    score_by_lead = {int(row["lead_id"]): row for row in lead_scores_for_run(connection, run_id)}
    opportunities_by_lead: dict[int, list[dict[str, Any]]] = {}
    for row in lead_opportunities_for_run(connection, run_id):
        opportunities_by_lead.setdefault(int(row["lead_id"]), []).append(row)
    visual_by_lead = {
        int(row["lead_id"]): row for row in visual_audits_for_run(connection, run_id)
    }
    return {
        "tech_by_lead": tech_by_lead,
        "seo_by_lead": seo_by_lead,
        "score_by_lead": score_by_lead,
        "opportunities_by_lead": opportunities_by_lead,
        "visual_by_lead": visual_by_lead,
    }


def _build_export_record(
    row: Mapping[str, Any], lookups: dict[str, dict[Any, Any]]
) -> dict[str, Any]:
    record = dict(row)
    if record.get("osm_id") or str(record.get("source")).lower() in {"osm", "openstreetmap", "nominatim"}:
        record["attribution"] = "© OpenStreetMap contributors, ODbL https://www.openstreetmap.org/copyright"
    record["service_areas"] = _decode_service_areas_text(record.get("service_areas_json"))
    # Recommendation comes from the deterministic score row's
    # recommended_outreach_angle when present; never synthesize the legacy fallback (H-2).
    record["recommendation"] = ""
    record["extraction_success"] = bool(record.get("extraction_success"))
    for column in _DERIVED_DEFAULTS:
        record[column] = ""

    lead_id = record.get("id")
    lead_id = int(lead_id) if lead_id is not None else None
    if lead_id is not None:
        for key, value in lookups["tech_by_lead"].get(lead_id, {}).items():
            record[key] = value
        seo_row = lookups["seo_by_lead"].get(lead_id)
        if seo_row is not None:
            for key, value in csv_fields_from_row(seo_row).items():
                record[key] = value
        score_row = lookups["score_by_lead"].get(lead_id)
        if score_row is not None:
            for key, value in score_csv_fields_from_row(score_row).items():
                record[key] = value
            record["recommendation"] = record["recommended_outreach_angle"]
        opportunity_rows = lookups["opportunities_by_lead"].get(lead_id)
        if opportunity_rows:
            for key, value in opportunity_csv_fields_from_rows(opportunity_rows).items():
                record[key] = value
        visual_row = lookups["visual_by_lead"].get(lead_id)
        if visual_row is not None:
            for key, value in visual_csv_fields_from_row(visual_row).items():
                record[key] = value
    return {k: sanitize_csv_cell(record.get(k)) for k in EXPORT_COLUMNS}


def export_intelligence_record(item: dict[str, Any]) -> dict[str, Any]:
    """Apply the same CSV projections and sanitization to an API intelligence row."""
    from src.website_status import website_status
    lead = dict(item["lead"], website_confidence=website_status(item["lead"], item.get("observations")))
    lid = lead["id"]
    detections = tuple(Detection(name=row["technology_name"], category=row["category"],
                                 confidence=int(row["confidence"]), evidence=tuple(row.get("evidence") or []))
                       for row in item.get("detections") or [])
    tech = summary_csv_fields(FingerprintResult(detections=detections, site_url=None)) if detections else {}
    return _build_export_record({**lead, "service_areas_json": json.dumps(lead.get("service_areas") or [])}, {
        "tech_by_lead": {lid: tech}, "seo_by_lead": {lid: item.get("seo")},
        "score_by_lead": {lid: item.get("score")}, "visual_by_lead": {lid: item.get("visual")},
        "opportunities_by_lead": {lid: item.get("opportunities")},
    })


def export_csv_for_run(
    connection: sqlite3.Connection,
    *,
    run_id: int,
    min_score: int,
    output_dir: Optional[Path] = None,
    artifact_store: Optional[ArtifactStore] = None,
) -> Path:
    """Export leads from ``run_id`` >= ``min_score`` into a sanitized CSV file."""
    exports_dir = Path(output_dir) if output_dir is not None else Path("exports")
    exports_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = exports_dir / f"leads_{ts}.csv"

    rows = connection.execute(
        """
        SELECT
          id, source, osm_id, business_name, phone, email, website_url, website_url_normalized,
          platform, complexity, load_speed,
          city, state, category,
          score, priority,
          extraction_success, last_error,
          address, country, opening_hours, postal_code, owner_name,
          facebook_url, instagram_url, linkedin_url, twitter_url, youtube_url,
          whatsapp_url, contact_page_url, contact_form_url, google_maps_url,
          service_areas_json,
          enrichment_status, enrichment_source, enrichment_confidence
        FROM leads
        WHERE run_id = ? AND (score IS NOT NULL AND score >= ?)
        ORDER BY score DESC, extracted_at DESC
        """,
        (run_id, int(min_score)),
    ).fetchall()

    lookups = _build_derived_lookups(connection, run_id)
    with out_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=EXPORT_COLUMNS)
        writer.writeheader()
        for row in rows:
            from src.website_status import website_status
            record = dict(row)
            observations = [dict(o) for o in connection.execute(
                "SELECT * FROM intelligence_observations WHERE lead_id=? AND field='website_assessment' "
                "AND verification_status='observed' ORDER BY id DESC LIMIT 1", (record["id"],))]
            record["website_confidence"] = website_status(record, observations)
            writer.writerow(_build_export_record(record, lookups))

    if artifact_store is not None:
        artifact_store.save_bytes(
            out_path.name,
            out_path.read_bytes(),
            content_type="text/csv",
        )
    return out_path

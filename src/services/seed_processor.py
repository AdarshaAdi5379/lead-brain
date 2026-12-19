from __future__ import annotations

import logging
import sqlite3
from types import SimpleNamespace
from typing import Any, Callable, Optional

from src import settings as settings_module
from src.contact import ContactSignals, extract_contact_signals_from_crawl
from src.contact.extractor import extract_contact_signals_from_fetch
from src.contact.helpers import google_maps_url as build_google_maps_url
from src.contact.sources import CSV, LLM, OSM, OVERTURE, pick_across_sources
from src.extraction_schema import validate_extracted_lead
from src.fingerprinting.base import PLATFORM_FROM_TECHNOLOGY
from src.fingerprinting.detector import FingerprintResult, TechnologyDetector, build_site_evidence
from src.llm_extraction import extract_lead_from_fetch, extract_lead_from_merged_content
from src.opportunities import detect_opportunities
from src.scoring import ScoringInputs, score_lead, score_site_lead
from src.scraping.focused_crawler import CrawlResult, FocusedCrawler
from src.seo.report import to_llm_text
from src.seo.site_audit import audit_site, probe_well_known
from src.settings import (
    FINGERPRINT_MIN_CONFIDENCE,
    FINGERPRINT_MIN_OVERRIDE_CONFIDENCE,
    SEO_BLEND_WEIGHT,
)
from src.storage.identity import branch_identity
from src.storage.leads import LeadUpsert, upsert_lead
from src.storage.opportunities import replace_opportunities
from src.storage.scores import replace_score as replace_lead_score
from src.storage.seo import replace_audit as replace_seo_audit
from src.storage.technologies import get_lead_id_by_business_id, replace_detections
from src.storage.visual import replace_visual_audit
from src.url_loader import SeedRow
from src.visual import run_visual_audit
from src.visual.config import from_settings as visual_config_from_settings
from src.visual.report import to_llm_text as visual_to_llm_text


def fingerprint_fetch(fetch: Any) -> FingerprintResult:
    """Run the deterministic technology detector over a homepage response."""
    evidence = build_site_evidence(
        html=fetch.html,
        headers=fetch.headers or None,
        cookies=fetch.cookies or None,
    )
    return TechnologyDetector(min_confidence=FINGERPRINT_MIN_CONFIDENCE).detect(
        evidence, site_url=fetch.final_url or fetch.url
    )


def platform_override(fingerprint: FingerprintResult) -> Optional[str]:
    """Highest-confidence platform enum (if confident enough), else None.

    CMS detections (WordPress, Wix, Squarespace, Weebly) take precedence over
    secondary commerce embeds (e.g. Shopify Buy Button on a WordPress site) so
    the overridden platform never contradicts a confident CMS detection (H-12).
    """
    best_cms: Optional[str] = None
    best_cms_conf = 0
    best_any: Optional[str] = None
    best_any_conf = 0
    for detection in fingerprint.detections:
        mapped = PLATFORM_FROM_TECHNOLOGY.get(detection.name)
        if not mapped or detection.confidence < FINGERPRINT_MIN_OVERRIDE_CONFIDENCE:
            continue
        if detection.category == "cms" and detection.confidence > best_cms_conf:
            best_cms, best_cms_conf = mapped, detection.confidence
        if detection.confidence > best_any_conf:
            best_any, best_any_conf = mapped, detection.confidence
    return best_cms or best_any


def tech_banner(fingerprint: Optional[FingerprintResult]) -> Optional[str]:
    """LLM banner text when the detector produced detections (else None)."""
    if fingerprint is None:
        return None
    from src.fingerprinting.report import to_llm_text as fp_to_llm_text

    text = fp_to_llm_text(fingerprint)
    return text if fingerprint.detections else None


def audit_site_for_seed(
    seed: SeedRow,
    fetch: Any,
    crawl: Optional[CrawlResult],
    *,
    probe: Any = None,
) -> Any:
    """Run the deterministic SEO audit over crawl pages, or the homepage only."""
    del seed
    if crawl is not None and crawl.ok and crawl.pages:
        return audit_site(crawl.pages, crawl.url, probe=probe)
    if fetch.success and (fetch.html or "").strip():
        home = SimpleNamespace(
            url=fetch.final_url or fetch.url,
            label="HOME",
            title="",
            text=fetch.text or "",
            html=fetch.html or "",
        )
        return audit_site([home], home.url, probe=probe)
    return None


def crawl_summary(crawl: Optional[CrawlResult]) -> Optional[dict[str, Any]]:
    """Flatten a CrawlResult into the structured dict the scorer consumes."""
    if crawl is None:
        return None
    return {
        "ok": bool(crawl.ok),
        "error": crawl.error,
        "merged_text": crawl.merged_text,
        "contact_clues": list(crawl.contact_clues),
        "social_urls": list(crawl.contact_signals.social_urls),
        "pages": [
            {"url": page.url, "label": page.label, "title": page.title, "text": page.text}
            for page in crawl.pages
        ],
    }


def build_contact_fields(
    seed: SeedRow,
    fetch: Any,
    crawl: Optional[CrawlResult],
    extracted: dict[str, Any],
) -> dict[str, Any]:
    """Merge contact intelligence signals into the lead row fields."""
    del extracted
    signals = ContactSignals()
    try:
        if crawl is not None and crawl.ok:
            signals = extract_contact_signals_from_crawl(crawl, website_url=seed.url)
        elif fetch is not None:
            signals = extract_contact_signals_from_fetch(fetch)
    except Exception as exc:
        logging.getLogger("lead").debug("Contact extraction failed for %s: %s", seed.url, exc)

    return {
        "phone": signals.phone or None,
        "email": signals.email or None,
        "address": signals.address or seed.address or None,
        "country": signals.country or seed.country or None,
        "opening_hours": signals.opening_hours or seed.opening_hours or None,
        "postal_code": signals.postal_code or seed.postal_code or None,
        "owner_name": signals.owner_name,
        "facebook_url": signals.facebook_url,
        "instagram_url": signals.instagram_url,
        "linkedin_url": signals.linkedin_url,
        "twitter_url": signals.twitter_url,
        "youtube_url": signals.youtube_url,
        "whatsapp_url": signals.whatsapp_url,
        "contact_page_url": signals.contact_page_url,
        "contact_form_url": signals.contact_form_url,
        "google_maps_url": signals.google_maps_url
        or build_google_maps_url(seed.latitude, seed.longitude),
        "service_areas": signals.service_areas or None,
        "phone_source": signals.phone_source,
        "email_source": signals.email_source,
        "phone_confidence": signals.phone_confidence,
        "email_confidence": signals.email_confidence,
    }


def visual_page_context(
    seed: SeedRow,
    crawl: Optional[CrawlResult],
    seo_audit: Any,
) -> dict[str, dict[str, Any]]:
    """Map page URL -> text-derived signals for the visual audit."""
    context: dict[str, dict[str, Any]] = {}
    if seo_audit is not None:
        for page in seo_audit.pages:
            context[page.url] = {
                "word_count": int(page.word_count or 0),
                "image_count": int(page.image_count or 0),
            }
    if crawl is not None and crawl.pages:
        for crawl_page in crawl.pages:
            entry = context.setdefault(crawl_page.url, {})
            entry.setdefault("title", crawl_page.title)
            if crawl_page.text:
                entry.setdefault("word_count", len(crawl_page.text.split()))
    if seed.url and seed.url not in context and crawl is not None and crawl.pages:
        context[seed.url] = context.get(crawl.pages[0].url, {})
    return context


def fallback_lead_score(fallback: Any) -> Any:
    """Convert the legacy ScoreResult into a LeadScore for fallback columns."""
    from src.scoring.base import LeadScore

    return LeadScore(
        final_score=fallback.score,
        priority_label=fallback.priority,
        dimension_scores={},
        dimension_reasons={},
        top_positive_reasons=fallback.reasons,
        top_negative_reasons=[],
        recommended_outreach_angle=fallback.recommendation,
    )


def is_inference_failure(extracted: dict[str, Any]) -> bool:
    """Distinguish provider failure from a model reporting blocked page content."""
    error = str(extracted.get("last_error") or "")
    return not extracted.get("extraction_success") and error.startswith(
        ("LLM extraction failed", "Invalid extraction JSON:")
    )


def build_deterministic_extraction(
    seed: SeedRow,
    fetch: Any,
    crawl: Optional[Any],
    *,
    fingerprint: Optional[FingerprintResult] = None,
    override: Optional[str] = None,
) -> dict[str, Any]:
    """Build deterministic extraction payload without LLM inference (Fast / LLM-skipped mode)."""
    contact = build_contact_fields(seed, fetch, crawl, {})
    url = (crawl.url if crawl and getattr(crawl, "ok", False) else None) or getattr(fetch, "final_url", None) or seed.url
    success = bool(fetch and getattr(fetch, "success", False))
    last_error = None if success else (getattr(fetch, "error", None) or "Fetch failed")
    return validate_extracted_lead(
        {
            "url": url,
            "business_name": seed.business_name or None,
            "phone": contact.get("phone"),
            "email": contact.get("email"),
            "platform": override or "unknown",
            "complexity": "unknown",
            "load_speed": "unknown",
            "extraction_success": success,
            "last_error": last_error,
        }
    ).to_dict()


def build_cost_guarded_extraction(seed: SeedRow, url: Optional[str]) -> dict[str, Any]:
    """Deterministic extraction stub returned when a job LLM budget cap is reached."""
    return validate_extracted_lead(
        {
            "url": url,
            "business_name": seed.business_name or None,
            "phone": None,
            "email": None,
            "platform": "unknown",
            "complexity": "unknown",
            "load_speed": "unknown",
            "extraction_success": False,
            "last_error": "LLM extraction skipped: per-job cost cap reached",
        }
    ).to_dict()


def extract_from_fetch(
    seed: SeedRow,
    fetch: Any,
    fingerprint: Optional[FingerprintResult] = None,
    detected_seo_text: Optional[str] = None,
    detected_visual_text: Optional[str] = None,
    model_primary: Optional[str] = None,
) -> dict[str, Any]:
    if not fetch.success:
        return validate_extracted_lead(
            {
                "url": fetch.final_url or fetch.url,
                "business_name": seed.business_name or None,
                "phone": None,
                "email": None,
                "platform": "unknown",
                "complexity": "unknown",
                "load_speed": "unknown",
                "extraction_success": False,
                "last_error": fetch.error or "Fetch failed",
            }
        ).to_dict()

    try:
        result = extract_lead_from_fetch(
            fetch,
            model_primary=model_primary,
            detected_technology_text=tech_banner(fingerprint),
            detected_seo_text=detected_seo_text,
            detected_visual_text=detected_visual_text,
        )
        payload = result.lead.to_dict()
        payload["_usage"] = result.usage
        if not payload.get("business_name"):
            payload["business_name"] = seed.business_name or None
        return payload
    except Exception as exc:
        return validate_extracted_lead(
            {
                "url": fetch.final_url or fetch.url,
                "business_name": seed.business_name or None,
                "phone": None,
                "email": None,
                "platform": "unknown",
                "complexity": "unknown",
                "load_speed": "unknown",
                "extraction_success": False,
                "last_error": f"LLM extraction failed: {exc}",
            }
        ).to_dict()


def extract_from_crawl(
    seed: SeedRow,
    crawl: CrawlResult,
    fingerprint: Optional[FingerprintResult] = None,
    detected_seo_text: Optional[str] = None,
    detected_visual_text: Optional[str] = None,
    model_primary: Optional[str] = None,
) -> dict[str, Any]:
    try:
        result = extract_lead_from_merged_content(
            crawl.merged_text,
            source_url=crawl.url,
            contact_clues=list(crawl.contact_clues),
            model_primary=model_primary,
            detected_technology_text=tech_banner(fingerprint),
            detected_seo_text=detected_seo_text,
            detected_visual_text=detected_visual_text,
        )
        payload = result.lead.to_dict()
        payload["_usage"] = result.usage
        if not payload.get("business_name"):
            payload["business_name"] = seed.business_name or None
        return payload
    except Exception as exc:
        return validate_extracted_lead(
            {
                "url": crawl.url,
                "business_name": seed.business_name or None,
                "phone": None,
                "email": None,
                "platform": "unknown",
                "complexity": "unknown",
                "load_speed": "unknown",
                "extraction_success": False,
                "last_error": f"LLM extraction failed (crawl): {exc}",
            }
        ).to_dict()


def _listing_source(seed: SeedRow) -> str:
    return {"openstreetmap": OSM, "overture": OVERTURE}.get(seed.source, CSV)


def build_no_fetch_lead(seed: SeedRow, *, run_id: int) -> LeadUpsert:
    """Build LeadUpsert for a seed without crawling its site."""
    if getattr(seed, "url_error", None):
        no_fetch_error = seed.url_error or ""
    elif seed.url:
        no_fetch_error = "Playwright unavailable; website not fetched"
    else:
        no_fetch_error = "No website URL provided"

    extracted = validate_extracted_lead(
        {
            "url": seed.url or None,
            "business_name": seed.business_name or None,
            "phone": seed.phone,
            "email": seed.email,
            "platform": "unknown",
            "complexity": "unknown",
            "load_speed": "unknown",
            "extraction_success": False,
            "last_error": no_fetch_error,
        }
    ).to_dict()

    contact = build_contact_fields(seed, fetch=None, crawl=None, extracted=extracted)
    lead = LeadUpsert(
        business_id=seed.business_id, branch_identity=branch_identity(seed),
        website_url=seed.url or None,
        business_name=seed.business_name or None,
        phone=seed.phone,
        email=seed.email,
        phone_source=_listing_source(seed) if seed.phone else None,
        email_source=_listing_source(seed) if seed.email else None,
        platform=extracted.get("platform"),
        complexity=extracted.get("complexity"),
        load_speed=extracted.get("load_speed"),
        city=seed.city or None,
        state=seed.state or None,
        category=seed.category or None,
        extraction_success=False,
        last_error=extracted.get("last_error"),
        run_id=run_id,
        source=seed.source,
        osm_id=seed.osm_id,
        osm_type=seed.osm_type,
        latitude=seed.latitude,
        longitude=seed.longitude,
        address=contact["address"],
        opening_hours=contact["opening_hours"],
        country=contact["country"],
        owner_name=contact["owner_name"],
        postal_code=contact["postal_code"],
        facebook_url=(seed.verified_social if (seed.verified_social or "").startswith("https://facebook.com/")
                      else contact["facebook_url"]),
        instagram_url=(seed.verified_social if (seed.verified_social or "").startswith("https://instagram.com/")
                      else contact["instagram_url"]),
        linkedin_url=contact["linkedin_url"],
        twitter_url=contact["twitter_url"],
        youtube_url=contact["youtube_url"],
        whatsapp_url=contact["whatsapp_url"],
        contact_page_url=contact["contact_page_url"],
        contact_form_url=contact["contact_form_url"],
        google_maps_url=contact["google_maps_url"],
        service_areas=contact["service_areas"],
        enrichment_status=seed.enrichment_status,
        enrichment_source=seed.enrichment_source,
        enrichment_confidence=seed.enrichment_confidence,
        enrichment_last_error=seed.enrichment_last_error,
        enrichment_last_checked_at=seed.enrichment_last_checked_at,
    )
    return lead


def process_seed_no_fetch(connection: sqlite3.Connection, run_id: int, seed: SeedRow) -> None:
    """Persist and deterministically score a seed without crawling its site."""
    lead = build_no_fetch_lead(seed, run_id=run_id)
    try:
        with connection:
            business_id = upsert_lead(connection, lead, commit=False)
            lead_id = get_lead_id_by_business_id(connection, business_id)
            if lead_id is not None:
                stored = dict(connection.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone())
                lead_score, _ = score_publication(stored)
                replace_lead_score(connection, lead_id, lead_score, commit=False)
    except Exception as exc:
        logging.getLogger("lead").debug("Could not persist score for no-website lead: %s", exc)


def _save_site_pages(
    fn: Callable[..., Any],
    connection: sqlite3.Connection,
    lead_id: int,
    site_dict: dict[str, Any],
    *, commit: bool = True,
) -> None:
    page_dicts = site_dict.pop("pages")
    fn(connection, lead_id, site_dict, page_dicts, commit=commit)


def persist_derived_intelligence(
    connection: sqlite3.Connection,
    logger: logging.Logger,
    seed_url: Optional[str],
    *,
    fingerprint: Optional[FingerprintResult],
    seo_audit: Any,
    visual_audit: Any,
    lead_score: Any,
    opportunity_report: Any,
    lead_id: int,
    commit: bool = True,
    strict: bool = False,
) -> None:
    for label, should_run, handler in (
        (
            "detections",
            fingerprint is not None,
            lambda lid: replace_detections(connection, lid, list(fingerprint.detections), commit=commit),  # type: ignore[union-attr]
        ),
        (
            "SEO audit",
            seo_audit is not None,
            lambda lid: _save_site_pages(replace_seo_audit, connection, lid, seo_audit.to_dict(), commit=commit),
        ),
        (
            "visual audit",
            visual_audit is not None,
            lambda lid: _save_site_pages(replace_visual_audit, connection, lid, visual_audit.to_dict(), commit=commit),
        ),
        (
            "score",
            lead_score is not None,
            lambda lid: replace_lead_score(connection, lid, lead_score, commit=commit),
        ),
        (
            "opportunities",
            opportunity_report is not None,
            lambda lid: replace_opportunities(connection, lid, opportunity_report, commit=commit),
        ),
    ):
        if not should_run:
            continue
        try:
            handler(lead_id)
        except Exception as exc:
            if strict:
                raise
            logger.debug("Could not persist %s for %s: %s", label, seed_url, exc)


async def run_audits_for_seed(
    fetcher: Any,
    crawler: Optional[FocusedCrawler],
    logger: logging.Logger,
    seed: SeedRow,
    fetch: Any,
    *,
    no_crawl: bool,
    visual_config: Optional[Any] = None,
    precomputed_crawl: Optional[CrawlResult] = None,
    allow_visual_audit: Optional[bool] = None,
) -> tuple[
    Optional[FingerprintResult],
    Optional[str],
    Optional[CrawlResult],
    Any,
    Optional[str],
    Any,
    Optional[str],
]:
    fingerprint: Optional[FingerprintResult] = None
    override: Optional[str] = None
    try:
        fingerprint = fingerprint_fetch(fetch)
        detected_platform = platform_override(fingerprint)
        if detected_platform and detected_platform != "unknown":
            override = detected_platform
    except Exception as exc:
        logger.debug("Fingerprinting failed for %s: %s", seed.url, exc)

    crawl: Optional[CrawlResult] = precomputed_crawl
    if crawl is None and crawler is not None and not no_crawl and fetch.success:
        try:
            crawl = await crawler.crawl(fetcher, seed.url, home_fetch=fetch)
        except Exception as exc:
            logger.warning("Crawl failed for %s: %s", seed.url, exc)

    seo_audit = None
    seo_text: Optional[str] = None
    try:
        seo_probe = await probe_well_known(fetcher, seed.url) if fetch.success else None
        seo_audit = audit_site_for_seed(seed, fetch, crawl, probe=seo_probe)
        seo_text = to_llm_text(seo_audit) if seo_audit is not None else None
        if seo_audit is not None:
            logger.info(
                "SEO audit for %s: %d/100 (%s, %d pages)",
                seed.url,
                seo_audit.site_score,
                seo_audit.overall_health,
                seo_audit.total_pages_audited,
            )
    except Exception as exc:
        logger.debug("SEO audit failed for %s: %s", seed.url, exc)

    visual_audit = None
    visual_text: Optional[str] = None
    resolved_visual_config = (
        visual_config
        if visual_config is not None
        else visual_config_from_settings(settings_module)
    )
    visual_allowed = resolved_visual_config.enabled if allow_visual_audit is None else (
        resolved_visual_config.enabled and bool(allow_visual_audit)
    )
    try:
        if visual_allowed and fetch.success:
            visual_audit = await run_visual_audit(
                fetcher,
                seed.url,
                crawl_summary(crawl),
                (
                    [d.to_dict() for d in fingerprint.detections]
                    if fingerprint and fingerprint.detections
                    else []
                ),
                resolved_visual_config,
                page_context=visual_page_context(seed, crawl, seo_audit),
            )
            visual_text = visual_to_llm_text(visual_audit) if visual_audit is not None else None
            if visual_audit is not None:
                logger.info(
                    "Visual audit for %s: %d/100 (%s, %d pages)",
                    seed.url,
                    visual_audit.visual_score,
                    visual_audit.visual_health_label,
                    visual_audit.total_pages_audited,
                )
    except Exception as exc:
        logger.debug("Visual audit failed for %s: %s", seed.url, exc)

    return fingerprint, override, crawl, seo_audit, seo_text, visual_audit, visual_text


def build_crawled_lead(run_id: int, seed: SeedRow, fetch: Any,
                       crawl: Optional[CrawlResult], extracted: dict[str, Any]) -> LeadUpsert:
    contact = build_contact_fields(seed, fetch, crawl, extracted)
    phone, phone_source, phone_confidence = pick_across_sources(
        (contact["phone"], contact["phone_source"], contact["phone_confidence"]),
        (extracted.get("phone"), LLM, None),
        (seed.phone, _listing_source(seed), None),
    )
    email, email_source, email_confidence = pick_across_sources(
        (contact["email"], contact["email_source"], contact["email_confidence"]),
        (extracted.get("email"), LLM, None),
        (seed.email, _listing_source(seed), None),
    )
    lead = LeadUpsert(
        business_id=seed.business_id, branch_identity=branch_identity(seed),
        website_url=seed.url,
        business_name=extracted.get("business_name") or seed.business_name or None,
        phone=phone,
        email=email,
        phone_source=phone_source,
        email_source=email_source,
        phone_confidence=phone_confidence,
        email_confidence=email_confidence,
        platform=extracted.get("platform"),
        complexity=extracted.get("complexity"),
        load_speed=extracted.get("load_speed"),
        city=seed.city or None,
        state=seed.state or None,
        category=seed.category or None,
        extraction_success=bool(extracted.get("extraction_success")),
        last_error=extracted.get("last_error"),
        run_id=run_id,
        source=seed.source,
        osm_id=seed.osm_id,
        osm_type=seed.osm_type,
        latitude=seed.latitude,
        longitude=seed.longitude,
        address=contact["address"],
        opening_hours=contact["opening_hours"],
        country=contact["country"],
        owner_name=contact["owner_name"],
        postal_code=contact["postal_code"],
        facebook_url=contact["facebook_url"],
        instagram_url=contact["instagram_url"],
        linkedin_url=contact["linkedin_url"],
        twitter_url=contact["twitter_url"],
        youtube_url=contact["youtube_url"],
        whatsapp_url=contact["whatsapp_url"],
        contact_page_url=contact["contact_page_url"],
        contact_form_url=contact["contact_form_url"],
        google_maps_url=contact["google_maps_url"],
        service_areas=contact["service_areas"],
        enrichment_status=seed.enrichment_status,
        enrichment_source=seed.enrichment_source,
        enrichment_confidence=seed.enrichment_confidence,
        enrichment_last_error=seed.enrichment_last_error,
        enrichment_last_checked_at=seed.enrichment_last_checked_at,
    )
    return lead


def score_publication(lead, fetch=None, crawl=None, extracted=None, fingerprint=None,
                      seo_audit=None, visual_audit=None):
    """Score the merged, resolved lead inside the publication transaction."""
    logger = logging.getLogger("lead")
    scored_extracted = {**(extracted or {}), **lead, "url": lead.get("website_url")}
    signals = ScoringInputs(
        extracted=scored_extracted,
        business_name=lead.get("business_name"), category=lead.get("category"),
        city=lead.get("city"), state=lead.get("state"), address=lead.get("address"),
        source=lead.get("source"), osm_id=lead.get("osm_id"),
        website_url=lead.get("website_url"), fetch_ok=bool(fetch and fetch.success),
        last_error=lead.get("last_error"),
        detections=(
            [d.to_dict() for d in fingerprint.detections]
            if fingerprint and fingerprint.detections
            else None
        ),
        crawl=crawl_summary(crawl),
        seo_audit=seo_audit.to_dict() if seo_audit is not None else None,
        visual_audit=visual_audit.to_dict() if visual_audit is not None else None,
    )
    try:
        lead_score = score_site_lead(signals)
        logger.info("Scored %s: %d/100 (%s)", lead.get("website_url"), lead_score.final_score, lead_score.priority_label)
    except Exception as exc:
        logger.debug("Scoring failed for %s: %s", lead.get("website_url"), exc)
        fallback = score_lead(
            scored_extracted,
            site_seo_score=seo_audit.site_score if seo_audit is not None else None,
            seo_blend_weight=SEO_BLEND_WEIGHT,
        )
        lead_score = fallback_lead_score(fallback)

    opportunity_report = None
    try:
        opportunity_report = detect_opportunities(signals, lead_score=lead_score)
        logger.info(
            "Opportunities for %s: %d (top: %s, %d/100)",
            lead.get("website_url"),
            opportunity_report.opportunity_count,
            opportunity_report.top_opportunity or "none",
            opportunity_report.top_opportunity_score,
        )
    except Exception as exc:
        logger.debug("Opportunity detection failed for %s: %s", lead.get("website_url"), exc)

    return lead_score, opportunity_report

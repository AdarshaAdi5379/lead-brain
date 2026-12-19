from __future__ import annotations

"""Deterministic evidence sufficiency assessment scoped to adaptive crawl control."""

from dataclasses import dataclass
from enum import Enum
import re
from typing import Any, Optional, Sequence
from urllib.parse import urlsplit

from src.contact.schema import ContactSignals


class EvidenceState(str, Enum):
    OBSERVED = "observed"
    NOT_OBSERVED = "not_observed_within_inspected_scope"
    UNKNOWN = "unknown"
    CONFLICTING = "conflicting_evidence"
    STALE = "stale_evidence"
    UNAVAILABLE = "unavailable_due_to_failure"


def _digits(value: str) -> str:
    return re.sub(r"\D", "", value or "")


def _domain_of_email(email: str) -> str:
    parts = (email or "").strip().lower().split("@", 1)
    return parts[1] if len(parts) == 2 else ""


@dataclass(frozen=True)
class EvidenceAssessment:
    """Compact deterministic assessment of what a crawl has established vs still lacks."""

    business_identity: EvidenceState
    website_association: EvidenceState
    phone: EvidenceState
    email: EvidenceState
    address_location: EvidenceState
    services: EvidenceState
    internal_pages: EvidenceState
    seo: EvidenceState
    technologies: EvidenceState
    visual: EvidenceState
    opportunities: EvidenceState
    overall_sufficient: bool
    missing_targets: tuple[str, ...]
    recommended_page_categories: tuple[str, ...]
    agent_observation_target: Optional[str] = None
    conflicting_fields: tuple[str, ...] = ()
    stale_fields: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "business_identity": self.business_identity.value,
            "website_association": self.website_association.value,
            "phone": self.phone.value,
            "email": self.email.value,
            "address_location": self.address_location.value,
            "services": self.services.value,
            "internal_pages": self.internal_pages.value,
            "seo": self.seo.value,
            "technologies": self.technologies.value,
            "visual": self.visual.value,
            "opportunities": self.opportunities.value,
            "overall_sufficient": self.overall_sufficient,
            "missing_targets": list(self.missing_targets),
            "recommended_page_categories": list(self.recommended_page_categories),
            "agent_observation_target": self.agent_observation_target,
            "conflicting_fields": list(self.conflicting_fields),
            "stale_fields": list(self.stale_fields),
        }


def assess_evidence_sufficiency(
    *,
    website_url: Optional[str],
    fetch_ok: bool,
    fetch_failed: bool = False,
    business_name: Optional[str] = None,
    pages: Sequence[Any] = (),
    contact: Optional[ContactSignals] = None,
    internal_links_available: int = 0,
    unvisited_priority_links: int = 0,
    seo_audit: Any = None,
    detections: Sequence[Any] = (),
    visual_audit: Any = None,
    visual_required: bool = False,
    stale_cache_only: bool = False,
) -> EvidenceAssessment:
    """Evaluate deterministically whether inspected scope satisfies crawl objectives.

    Never equates missing contact values with proof that none exist; distinguishes
    ``not_observed_within_inspected_scope``, ``unknown``, ``conflicting_evidence``,
    ``stale_evidence``, and ``unavailable_due_to_failure``.
    """
    sig = contact or ContactSignals()
    stale_fields: list[str] = []
    conflicts: list[str] = []

    if fetch_failed and not pages:
        unavail = EvidenceState.UNAVAILABLE
        return EvidenceAssessment(
            business_identity=EvidenceState.OBSERVED if business_name else EvidenceState.UNKNOWN,
            website_association=unavail,
            phone=unavail,
            email=unavail,
            address_location=unavail,
            services=unavail,
            internal_pages=unavail,
            seo=unavail,
            technologies=unavail,
            visual=unavail if visual_required else EvidenceState.UNKNOWN,
            opportunities=unavail,
            overall_sufficient=False,
            missing_targets=("website_fetch", "phone", "email", "services"),
            recommended_page_categories=(),
            agent_observation_target=None,
        )

    site_host = (urlsplit(website_url or "").hostname or "").lower().removeprefix("www.")
    merged_text = " ".join(str(getattr(p, "text", "") or "") for p in pages).strip()
    html_pages = [p for p in pages if str(getattr(p, "html", "") or "").strip()]
    titles = [str(getattr(p, "title", "") or "").strip() for p in pages if getattr(p, "title", None)]

    # Business identity
    if business_name or titles or sig.owner_name:
        identity_state = EvidenceState.STALE if stale_cache_only else EvidenceState.OBSERVED
    elif pages:
        identity_state = EvidenceState.NOT_OBSERVED
    else:
        identity_state = EvidenceState.UNKNOWN

    # Website association
    website_state = (
        EvidenceState.OBSERVED
        if (website_url and fetch_ok)
        else (EvidenceState.UNAVAILABLE if fetch_failed else EvidenceState.UNKNOWN)
    )

    # Phone candidate conflict check (different normalized 10-digit cores from same priority band)
    distinct_phones = {_digits(c.value)[-10:] for c in (sig.phone_candidates or ()) if len(_digits(c.value)) >= 7}
    if sig.phone:
        if len(distinct_phones) > 2:
            phone_state = EvidenceState.CONFLICTING
            conflicts.append("phone")
        elif stale_cache_only:
            phone_state = EvidenceState.STALE
            stale_fields.append("phone")
        else:
            phone_state = EvidenceState.OBSERVED
    elif pages:
        phone_state = EvidenceState.NOT_OBSERVED
    else:
        phone_state = EvidenceState.UNKNOWN

    # Email candidate conflict check
    email_domains = {_domain_of_email(c.value) for c in (sig.email_candidates or ()) if _domain_of_email(c.value)}
    external_domains = {d for d in email_domains if site_host and d != site_host and not d.endswith("." + site_host)}
    if sig.email:
        if len(email_domains) > 2 or (len(external_domains) >= 2 and not any(d == site_host for d in email_domains)):
            email_state = EvidenceState.CONFLICTING
            conflicts.append("email")
        elif stale_cache_only:
            email_state = EvidenceState.STALE
            stale_fields.append("email")
        else:
            email_state = EvidenceState.OBSERVED
    elif pages:
        email_state = EvidenceState.NOT_OBSERVED
    else:
        email_state = EvidenceState.UNKNOWN

    # Address & location
    if sig.address or sig.postal_code or sig.service_areas or sig.google_maps_url:
        location_state = EvidenceState.STALE if stale_cache_only else EvidenceState.OBSERVED
    elif pages:
        location_state = EvidenceState.NOT_OBSERVED
    else:
        location_state = EvidenceState.UNKNOWN

    # Services description
    has_service_page = any(
        any(tok in str(getattr(p, "label", "") or "").lower() or tok in str(getattr(p, "url", "") or "").lower()
            for tok in ("service", "solution", "product", "menu", "about"))
        for p in pages
    )
    if (len(merged_text) >= 180 and has_service_page) or len(merged_text) >= 350:
        services_state = EvidenceState.STALE if stale_cache_only else EvidenceState.OBSERVED
    elif pages:
        services_state = EvidenceState.NOT_OBSERVED
    else:
        services_state = EvidenceState.UNKNOWN

    # Internal pages
    if len(pages) > 1:
        internal_state = EvidenceState.STALE if stale_cache_only else EvidenceState.OBSERVED
    elif internal_links_available == 0 and pages:
        internal_state = EvidenceState.NOT_OBSERVED
    elif unvisited_priority_links > 0:
        internal_state = EvidenceState.NOT_OBSERVED
    else:
        internal_state = EvidenceState.UNKNOWN

    # SEO / tech / visual / opportunity readiness
    if seo_audit is not None and int(getattr(seo_audit, "html_pages", 0) or 0) > 0:
        seo_state = EvidenceState.STALE if stale_cache_only else EvidenceState.OBSERVED
    elif html_pages:
        seo_state = EvidenceState.OBSERVED
    else:
        seo_state = EvidenceState.NOT_OBSERVED if pages else EvidenceState.UNKNOWN

    if detections or html_pages:
        tech_state = EvidenceState.OBSERVED
    else:
        tech_state = EvidenceState.NOT_OBSERVED if pages else EvidenceState.UNKNOWN

    if not visual_required:
        visual_state = EvidenceState.OBSERVED if visual_audit is not None else EvidenceState.UNKNOWN
    else:
        visual_state = EvidenceState.OBSERVED if visual_audit is not None else EvidenceState.NOT_OBSERVED

    if website_state == EvidenceState.OBSERVED and (seo_state == EvidenceState.OBSERVED or tech_state == EvidenceState.OBSERVED):
        opp_state = EvidenceState.OBSERVED
    elif fetch_failed:
        opp_state = EvidenceState.UNAVAILABLE
    else:
        opp_state = EvidenceState.NOT_OBSERVED if pages else EvidenceState.UNKNOWN

    missing: list[str] = []
    rec_categories: list[str] = []
    agent_target: Optional[str] = None

    has_any_contact = phone_state == EvidenceState.OBSERVED or email_state == EvidenceState.OBSERVED
    if email_state in {EvidenceState.NOT_OBSERVED, EvidenceState.UNKNOWN, EvidenceState.STALE}:
        missing.append("email")
        rec_categories.extend(["contact", "about"])
        agent_target = agent_target or "email"
    if phone_state in {EvidenceState.NOT_OBSERVED, EvidenceState.UNKNOWN, EvidenceState.STALE}:
        missing.append("phone")
        if "contact" not in rec_categories:
            rec_categories.append("contact")
        if not has_any_contact and agent_target is None:
            agent_target = "phone"
    if location_state in {EvidenceState.NOT_OBSERVED, EvidenceState.UNKNOWN}:
        missing.append("address")
        rec_categories.append("locations")
    if services_state in {EvidenceState.NOT_OBSERVED, EvidenceState.UNKNOWN}:
        missing.append("services")
        rec_categories.extend(["services", "about"])
        if agent_target is None:
            agent_target = "services"
    if visual_required and visual_state != EvidenceState.OBSERVED:
        missing.append("visual")

    # Sufficient to stop early when identity + website + SEO/html + core contact & services are observed
    # (or if conflict exists and no contact/location resolution reached yet, keep gathering until resolved).
    contact_satisfied = phone_state == EvidenceState.OBSERVED and email_state == EvidenceState.OBSERVED
    sufficient = (
        website_state == EvidenceState.OBSERVED
        and identity_state == EvidenceState.OBSERVED
        and seo_state == EvidenceState.OBSERVED
        and contact_satisfied
        and services_state == EvidenceState.OBSERVED
        and (not visual_required or visual_state == EvidenceState.OBSERVED)
        and not conflicts
        and not stale_fields
    )

    return EvidenceAssessment(
        business_identity=identity_state,
        website_association=website_state,
        phone=phone_state,
        email=email_state,
        address_location=location_state,
        services=services_state,
        internal_pages=internal_state,
        seo=seo_state,
        technologies=tech_state,
        visual=visual_state,
        opportunities=opp_state,
        overall_sufficient=sufficient,
        missing_targets=tuple(dict.fromkeys(missing)),
        recommended_page_categories=tuple(dict.fromkeys(rec_categories)),
        agent_observation_target=agent_target if not sufficient else None,
        conflicting_fields=tuple(conflicts),
        stale_fields=tuple(stale_fields),
    )

"""Confidence derived from published observations, never from the absence of a URL alone."""
from __future__ import annotations

from urllib.parse import urlsplit

PROFILE = "Only social or directory presence corroborated"
RETIRED = ("Domain parked or listed for sale", "Retired Google Business site (HTTP 404)",
           "Disconnected Wix domain", "Domain parked or expired")


def website_status(lead, observations):
    url = (lead.get("website_url") or "").strip()
    assessment = next((o for o in reversed(observations or [])
                       if o.get("field") == "website_assessment" and o.get("verification_status") == "observed"), None)
    if assessment:
        reason = assessment.get("value")
        if assessment.get("method") == "independent_search" and reason == PROFILE and not url:
            return "probable_absence"
        if assessment.get("method") == "homepage_check":
            source = assessment.get("source_url") or ""
            try:
                domain = urlsplit(source).hostname
                current = urlsplit(url).hostname
            except ValueError:
                return "inconclusive"
            if domain and reason in RETIRED and not url:
                return "strong_absence"
            if domain and domain == current and url == source and reason not in RETIRED and reason != PROFILE and lead.get("enrichment_status") in {"technical_fix", "redesign"}:
                return "confirmed_presence"
    if url and lead.get("extraction_success") and not assessment:
        return "confirmed_presence"
    return "inconclusive"

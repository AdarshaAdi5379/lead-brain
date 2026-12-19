from __future__ import annotations

import sqlite3
from typing import Optional

from src.storage.normalization import normalize_url_for_dedupe


def apply_enrichment_to_existing(
    connection: sqlite3.Connection,
    *,
    business_name: Optional[str],
    city: Optional[str],
    state: Optional[str],
    category: Optional[str],
    website_url: str,
    status: str,
    source: Optional[str],
    confidence: Optional[float],
    last_error: Optional[str],
    checked_at: Optional[str],
    address: Optional[str] = None,
    postal_code: Optional[str] = None,
    country: Optional[str] = None,
) -> None:
    """Only enrich a uniquely identified branch. Never delete a candidate."""
    from src.storage.leads import LeadUpsert, find_business

    with connection:
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")
        business_id = find_business(connection, LeadUpsert(
            website_url=website_url, business_name=business_name, city=city, state=state,
            category=category, address=address, postal_code=postal_code, country=country,
        ))
        if business_id:
            normalized = normalize_url_for_dedupe(website_url)
            connection.execute(
                "UPDATE leads SET website_url = ?, website_url_normalized = ?, "
                "enrichment_status = ?, enrichment_source = ?, enrichment_confidence = ?, "
                "enrichment_last_error = ?, enrichment_last_checked_at = ? "
                "WHERE business_id = ? AND (website_url IS NULL OR website_url_normalized = ?)",
                (website_url, normalized, status, source, confidence, last_error, checked_at,
                 business_id, normalized),
            )

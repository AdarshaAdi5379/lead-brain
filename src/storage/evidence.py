from __future__ import annotations

"""Page-backed observations; no absence is inferred from missing data."""

import hashlib
from collections import defaultdict
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Iterable

from src.contact.sources import source_rank

_EVIDENCE_FIELDS = ("website_url", "business_name", "phone", "email", "address", "service", "technology")


def record_sqlite(connection: Any, lead_id: int, rows: list[dict[str, Any]]) -> None:
    connection.executemany(
        "INSERT INTO intelligence_observations (lead_id, field, value, source_url, observed_at, "
        "content_hash, method, verification_status) VALUES (:lead_id, :field, :value, :source_url, "
        ":observed_at, :content_hash, :method, :verification_status)",
        [{**row, "lead_id": int(lead_id)} for row in rows],
    )
    materialize_sqlite(connection, lead_id)


def observations_from_fetch(fetch: Any, fingerprint: Any = None) -> list[dict[str, Any]]:
    if not fetch or not getattr(fetch, "success", False) or getattr(fetch, "partial", False):
        return []
    from src.contact.extractor import extract_contact_signals_from_fetch
    page = SimpleNamespace(url=getattr(fetch, "final_url", None) or getattr(fetch, "url", ""),
                           html=getattr(fetch, "html", "") or "", text=getattr(fetch, "text", "") or "",
                           contact=extract_contact_signals_from_fetch(fetch), from_cache=False, fetched_at=None)
    return observations_from_crawl(SimpleNamespace(ok=True, pages=(page,)), fingerprint)


def observations_from_crawl(crawl: Any, fingerprint: Any = None) -> list[dict[str, Any]]:
    if crawl is None or not getattr(crawl, "ok", False):
        return []
    rows: list[dict[str, Any]] = []
    pages = getattr(crawl, "pages", ()) or ()
    now = datetime.now(timezone.utc).isoformat()
    for page in pages:
        url = getattr(page, "url", "")
        content = getattr(page, "html", "") or getattr(page, "text", "")
        if not url or not content:
            continue
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        cached = bool(getattr(page, "from_cache", False))
        observed = getattr(page, "fetched_at", None) or (None if cached else now)
        def add(field: str, value: Any, method: str) -> None:
            if value:
                rows.append({"field": field, "value": str(value), "source_url": url,
                             "observed_at": observed, "content_hash": digest,
                             "method": method, "verification_status": "observed"})
        contact = getattr(page, "contact", None)
        if contact:
            for field in ("phone", "email"):
                candidates = getattr(contact, field + "_candidates", ()) or ()
                for candidate in candidates:
                    add(field, candidate.value, candidate.source)
            for field in ("address", "owner_name", "opening_hours", "postal_code", "country",
                          "facebook_url", "instagram_url", "linkedin_url", "contact_page_url"):
                add(field, getattr(contact, field, None), "contact_extractor")
        if page is pages[0]:
            add("website_url", url, "successful_fetch")
            if fingerprint:
                for detection in fingerprint.detections:
                    add("technology", detection.name, "fingerprint")
    return rows


def resolve_observations(observations: Iterable[dict[str, Any]], *, now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """Rank latest independent observations; retain conflicts and unknown dates."""
    now = now or datetime.now(timezone.utc)
    groups: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for row in observations:
        if row.get("verification_status") != "observed" or not row.get("value") or not row.get("field"):
            continue
        groups[str(row["field"])][str(row["value"]).casefold().strip()].append(row)
    resolved = {field: {"status": "unknown", "value": None, "candidates": []}
                for field in _EVIDENCE_FIELDS}
    for field, candidates in groups.items():
        ranked = []
        for values in candidates.values():
            newest = None
            for item in values:
                try:
                    dt = datetime.fromisoformat(str(item.get("observed_at") or "").replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if newest is None or dt > newest:
                        newest = dt
                except ValueError:
                    pass
            age = max(0.0, (now - newest).total_seconds() / 86400) if newest else None
            reliability = max(source_rank(str(v.get("method") or "")) for v in values)
            sources = len({str(v.get("source_url")) for v in values if v.get("source_url")})
            freshness = max(0.0, 30.0 - (age or 0) / 12) if age is not None else 0.0
            score = reliability + freshness + min(20, max(0, sources - 1) * 10)
            method = max(values, key=lambda row: source_rank(row.get("method"))).get("method")
            ranked.append({"value": values[-1]["value"], "method": method, "score": score, "source_count": sources,
                           "last_observed_at": newest.isoformat() if newest else None})
        # Multiple fetches can fall within one database timestamp tick.
        # For equal scores prefer the most recently observed candidate.
        ranked.sort(key=lambda v: v["value"].casefold())
        ranked.sort(key=lambda v: (v["score"], v["last_observed_at"] or ""), reverse=True)
        resolved[field] = {"status": "observed", "value": ranked[0]["value"], "candidates": ranked}
    return resolved


def observed_changes(observations: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compare sets observed on the same source; missing fields imply nothing."""
    grouped: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for row in observations:
        observed = row.get("observed_at")
        if not observed or row.get("verification_status") != "observed":
            continue
        try:
            parsed = datetime.fromisoformat(str(observed).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            stamp = parsed.astimezone(timezone.utc).isoformat()
        except ValueError:
            continue
        if row.get("field") and row.get("source_url") and row.get("value"):
            grouped[(str(row["field"]), str(row["source_url"]))][stamp].add(str(row["value"]))
    changes = []
    for (field, url), timeline in grouped.items():
        previous = None
        for stamp, values in sorted(timeline.items()):
            if previous is not None and values != previous:
                changes.append({"field": field, "source_url": url, "observed_at": stamp,
                                "previous_values": sorted(previous), "observed_values": sorted(values),
                                "status": "observed_difference"})
            previous = values
    return sorted(changes, key=lambda item: (item["observed_at"], item["field"], item["source_url"]))


# Only scalar lead columns may be materialized. Technologies are a set of
# detections, and a missing observation is never a deletion.
_SCALARS = frozenset((
    "business_name", "website_url", "phone", "email", "address", "postal_code",
    "country", "opening_hours", "owner_name", "facebook_url", "instagram_url",
    "linkedin_url", "twitter_url", "youtube_url", "whatsapp_url", "contact_page_url",
    "contact_form_url", "google_maps_url",
))


def project_evidence(lead: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Resolve as of publication so freshness cannot drift away from the stored score."""
    from src.storage.normalization import normalize_url_for_dedupe

    stamp = lead.get("extracted_at")
    try:
        instant = datetime.fromisoformat(str(stamp)) if stamp else None
    except ValueError:
        instant = None
    if instant and not instant.tzinfo:
        instant = instant.replace(tzinfo=timezone.utc)
    resolved = resolve_observations(rows, now=instant)
    fields = {}
    for field in _SCALARS.intersection(resolved):
        winner = resolved[field]
        if winner["status"] != "observed":
            continue
        value = winner["value"]
        fields[field] = value
        if field == "website_url":
            fields["website_url_normalized"] = normalize_url_for_dedupe(value)
            if "normalized_url" in lead:
                fields["normalized_url"] = fields["website_url_normalized"]
        if field in ("phone", "email"):
            source = winner["candidates"][0]["method"]
            fields[field + "_source"] = source
            if lead.get(field) != value or lead.get(field + "_source") != source:
                fields[field + "_confidence"] = None
    return {"lead": {**lead, **fields}, "resolved_evidence": resolved}


def materialize_sqlite(connection: Any, lead_id: int) -> None:
    rows = [dict(row) for row in connection.execute(
        "SELECT * FROM intelligence_observations WHERE lead_id=? ORDER BY id", (lead_id,))]
    if not rows:
        return
    lead = dict(connection.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone())
    projected = project_evidence(lead, rows)["lead"]
    changes = {k: v for k, v in projected.items() if lead[k] != v}
    if changes:
        assignments = ", ".join(f"{key}=?" for key in changes)
        connection.execute(f"UPDATE leads SET {assignments} WHERE id=?", (*changes.values(), lead_id))

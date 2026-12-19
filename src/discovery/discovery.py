from __future__ import annotations

import csv
import inspect
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from src.discovery.base import BusinessCandidate, OverpassUnavailable, ProviderError, get_provider
from src.discovery.models import DiscoveryQuery
from src.discovery.relevance import is_category_relevant
from src.storage.identity import exact_business_dedupe_key
from src.storage.normalization import normalize_url_for_dedupe
from src.url_loader import SeedRow

logger = logging.getLogger("lead.discovery")


def available_providers() -> list[str]:
    from src.discovery.base import available_providers as _available

    return _available()


@dataclass(frozen=True)
class DiscoveredLead:
    """Backward-compatible view of a discovered business (seed + metadata)."""

    seed: SeedRow
    place_id: str
    phone: Optional[str]
    rating: Optional[float]
    user_ratings_total: Optional[int]
    has_website: bool


def _candidate_rating(candidate: BusinessCandidate) -> Optional[float]:
    rating = candidate.raw.get("rating")
    if rating is None:
        return None
    try:
        return float(rating)
    except (TypeError, ValueError):
        return None


def _candidate_ratings_total(candidate: BusinessCandidate) -> Optional[int]:
    value = candidate.raw.get("user_ratings_total")
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _seed_key(seed: SeedRow) -> str:
    """Deterministic dedupe key: normalized URL, else business identity."""
    if seed.url:
        return normalize_url_for_dedupe(seed.url) or ""
    name = (seed.business_name or "").strip().lower()
    city = (seed.city or "").strip().lower()
    state = (seed.state or "").strip().lower()
    identity = "|".join([name, city, state]).strip("|")
    if identity:
        return f"biz:{identity}"
    if seed.osm_id:
        return f"osm:{seed.osm_id}"
    return ""


def _candidate_key(candidate: BusinessCandidate) -> str:
    # A shared website alone does not identify a branch or even one business.
    # Keep conflicting names and locations separate; missing components remain
    # distinct from explicit ones instead of guessing that they agree.
    name = (candidate.business_name or "").strip().casefold()
    city = (candidate.city or "").strip().casefold()
    state = (candidate.state or "").strip().casefold()
    country = (candidate.country or "").strip().casefold()
    address = (candidate.address or "").strip().casefold()
    if candidate.osm_id:
        return f"osm:{candidate.osm_type}:{candidate.osm_id}"
    postal = (candidate.postal_code or "").strip().casefold()
    if candidate.url:
        url = normalize_url_for_dedupe(candidate.url).rstrip("/")
        return "|".join(("url", url, name, city, state, country, address, postal)) if url else ""
    identity = "|".join([name, city, state, country, address, postal]).strip("|")
    if identity:
        return f"biz:{identity}"
    if candidate.osm_id:
        return f"osm:{candidate.osm_id}"
    return ""


def discover_candidates(
    queries: list[DiscoveryQuery],
    *,
    provider: str = "osm",
    radius: Optional[int] = None,
    limit: Optional[int] = None,
    min_rating: Optional[float] = None,
    raise_on_error: bool = False,
    prefer_no_website: bool = False,
) -> list[BusinessCandidate]:
    """Run discovery through a named provider and return unique candidates.

    Batch callers skip failed queries. Single-query workers can request explicit failures.
    ``min_rating`` filters only when the provider exposes ratings, and batch
    de-duplication uses normalized URL, else business identity.
    """
    provider_instance = get_provider(provider)

    results: list[BusinessCandidate] = []
    seen: set[str] = set()
    seen_exact: set[str] = set()
    candidates = 0
    filtered = 0
    deduped = 0

    search_kwargs: dict[str, object] = {"radius": radius, "limit": limit}
    if prefer_no_website:
        try:
            sig = inspect.signature(provider_instance.search)
            if "prefer_no_website" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                search_kwargs["prefer_no_website"] = True
        except (TypeError, ValueError):
            pass

    for query in queries:
        logger.info("Discovery query: category=%r location=%r (provider=%s)",
                    query.category, query.location, provider)
        try:
            found = provider_instance.search(query, **search_kwargs)
        except Exception as exc:
            if raise_on_error:
                if isinstance(exc, OverpassUnavailable):
                    raise ProviderError(
                        "Location found, but OpenStreetMap business lookup (Overpass) is unavailable. "
                        "No websites were crawled. Retry City Discovery later."
                    ) from exc
                raise ProviderError("Check the location or retry the search later.") from exc
            logger.warning(
                "Discovery skipped for category=%r location=%r: %s",
                query.category,
                query.location,
                exc,
            )
            continue

        for candidate in found:
            candidates += 1
            relevant, relevance_reason = is_category_relevant(candidate, query.category)
            if not relevant:
                filtered += 1
                logger.info("Discovery filtered %r: %s", candidate.business_name, relevance_reason)
                continue
            rating = _candidate_rating(candidate)
            if min_rating is not None and rating is not None and rating < min_rating:
                filtered += 1
                continue

            key = _candidate_key(candidate)
            if key and key in seen:
                deduped += 1
                continue
            exact_key = exact_business_dedupe_key(
                business_name=candidate.business_name,
                address=candidate.address,
                phone=candidate.phone,
                url=candidate.url,
                latitude=candidate.latitude,
                longitude=candidate.longitude,
                state=candidate.state,
                country=candidate.country,
            )
            if exact_key and exact_key in seen_exact:
                deduped += 1
                continue
            if key:
                seen.add(key)
            if exact_key:
                seen_exact.add(exact_key)

            results.append(candidate)

    logger.info(
        "Discovery done (provider=%s): candidates=%d filtered=%d deduped=%d passed=%d",
        provider,
        candidates,
        filtered,
        deduped,
        len(results),
    )
    return results


def candidate_to_seed(candidate: BusinessCandidate, query: DiscoveryQuery) -> SeedRow:
    """Convert a provider candidate into the pipeline's seed schema."""
    city, state = _split_location(query.location)
    return SeedRow(
        business_name=candidate.business_name,
        category=candidate.category or query.category,
        url=candidate.url,
        city=candidate.city or city,
        state=candidate.state or state,
        phone=candidate.phone,
        email=candidate.email,
        country=candidate.country or query.country or None,
        osm_id=candidate.osm_id,
        osm_type=candidate.osm_type,
        latitude=candidate.latitude,
        longitude=candidate.longitude,
        address=candidate.address,
        postal_code=candidate.postal_code,
        opening_hours=candidate.opening_hours,
        source=candidate.source,
    )


def discover_to_seeds(
    queries: list[DiscoveryQuery],
    *,
    provider: str = "osm",
    radius: Optional[int] = None,
    limit: Optional[int] = None,
    min_rating: Optional[float] = None,
    raise_on_error: bool = False,
    prefer_no_website: bool = False,
) -> list[SeedRow]:
    """Discover candidates and convert them directly into pipeline seed rows."""
    candidates = discover_candidates(
        queries, provider=provider, radius=radius, limit=limit, min_rating=min_rating,
        raise_on_error=raise_on_error, prefer_no_website=prefer_no_website,
    )
    # Build a per-category query lookup so candidate conversion is deterministic.
    query_by_category: dict[str, DiscoveryQuery] = {}
    for query in queries:
        query_by_category.setdefault(query.category, query)

    seeds: list[SeedRow] = []
    for candidate in candidates:
        query = (queries[0] if len(queries) == 1 else query_by_category.get(candidate.category)) or DiscoveryQuery(
            category=candidate.category, location=""
        )
        seeds.append(candidate_to_seed(candidate, query))
    return seeds


def discover_leads(
    queries: list[DiscoveryQuery],
    *,
    provider: str = "osm",
    radius: Optional[int] = None,
    limit: Optional[int] = None,
    min_rating: Optional[float] = None,
) -> list[DiscoveredLead]:
    """Backward-compatible rich view of discovered businesses."""
    candidates = discover_candidates(
        queries, provider=provider, radius=radius, limit=limit, min_rating=min_rating
    )
    query_by_category: dict[str, DiscoveryQuery] = {}
    for query in queries:
        query_by_category.setdefault(query.category, query)

    leads: list[DiscoveredLead] = []
    for candidate in candidates:
        query = query_by_category.get(candidate.category) or DiscoveryQuery(
            category=candidate.category, location=""
        )
        leads.append(
            DiscoveredLead(
                seed=candidate_to_seed(candidate, query),
                place_id=candidate.osm_id or "",
                phone=candidate.phone,
                rating=_candidate_rating(candidate),
                user_ratings_total=_candidate_ratings_total(candidate),
                has_website=bool(candidate.url),
            )
        )
    return leads


def export_discovery_csv(candidates: list[BusinessCandidate], path: Path) -> None:
    """Write a traceability CSV with the full discovered candidate fields."""
    fieldnames = [
        "business_name",
        "category",
        "url",
        "phone",
        "email",
        "city",
        "state",
        "country",
        "latitude",
        "longitude",
        "address",
        "opening_hours",
        "osm_id",
        "osm_type",
        "source",
    ]
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for candidate in candidates:
            writer.writerow(
                {
                    "business_name": candidate.business_name,
                    "category": candidate.category,
                    "url": candidate.url or "",
                    "phone": candidate.phone or "",
                    "email": candidate.email or "",
                    "city": candidate.city or "",
                    "state": candidate.state or "",
                    "country": candidate.country or "",
                    "latitude": candidate.latitude,
                    "longitude": candidate.longitude,
                    "address": candidate.address or "",
                    "opening_hours": candidate.opening_hours or "",
                    "osm_id": candidate.osm_id or "",
                    "osm_type": candidate.osm_type or "",
                    "source": candidate.source,
                }
            )


def load_discovery_queries_csv(csv_path: Path) -> list[DiscoveryQuery]:
    if not csv_path.exists():
        raise FileNotFoundError(str(csv_path))

    queries: list[DiscoveryQuery] = []
    with csv_path.open("r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            raise ValueError("CSV has no header row")

        for raw_row in reader:
            row = {k.strip().lower(): (v or "").strip() for k, v in raw_row.items() if k}
            category = row.get("category") or row.get("niche") or row.get("service") or ""
            location = row.get("location") or row.get("city") or ""
            if category and location:
                queries.append(DiscoveryQuery(category=category, location=location))

    if not queries:
        raise ValueError("No valid discovery queries found in CSV")

    return queries


def _split_location(location: str) -> tuple[str, str]:
    parts = [p.strip() for p in location.split(",")]
    if len(parts) >= 2:
        return parts[0], parts[-1]
    return location, ""

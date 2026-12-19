"""Overture Maps Places discovery provider (DuckDB GeoParquet, free, no API key)."""

from __future__ import annotations

import inspect
import logging
import math
import re
import threading
from typing import Any, Callable, Optional

from src.discovery._http import HttpBackoff, cache_key
from src.discovery.base import BusinessCandidate, DiscoveryProvider, ProviderError
from src.discovery.cache import DiskCache
from src.discovery.geo import geojson_bbox, is_within_requested_area
from src.discovery.models import DiscoveryQuery
from src.discovery.nominatim import geocode
from src.discovery.relevance import is_category_relevant
from src.enrichment.normalizer import rejected_host
from src.scraping.site_classifier import is_retired_host
from src.storage.identity import exact_business_dedupe_key
from src.settings import (
    DISCOVERY_CACHE_DIR,
    DISCOVERY_POI_CACHE_TTL_HOURS,
    OVERPASS_RADIUS,
    OVERTURE_MIN_CONFIDENCE,
    OVERTURE_PLACES_PARQUET_PATH,
)
from src.net.url_guard import UnsafeUrlError, validate_public_http_url

try:
    import duckdb  # type: ignore
except Exception:  # pragma: no cover
    duckdb = None  # type: ignore

logger = logging.getLogger("lead.discovery.overture")

# Friendly category -> Overture taxonomy primary/basic category hints
# (supports both current Overture 2026+ taxonomy and legacy categories).
OVERTURE_CATEGORY_MAP: dict[str, tuple[str, ...]] = {
    "plumber": ("plumbing", "plumber", "plumbing_service"),
    "electrician": ("electrician", "electrical_service", "electrical"),
    "hvac": ("hvac", "hvac_contractor", "heating_and_air_conditioning"),
    "roofer": ("roofing", "roofing_contractor", "roofer"),
    "roofing": ("roofing", "roofing_contractor", "roofer"),
    "roofing contractor": ("roofing", "roofing_contractor", "roofer"),
    "interior designer": ("interior_design", "interior_designer", "interior_decorator"),
    "interior design": ("interior_design", "interior_designer", "interior_decorator"),
    "painter": ("painting", "painter", "painting_service"),
    "landscaper": ("landscaping", "landscaper", "landscaping_service"),
    "handyman": ("handyman", "home_improvement"),
    "locksmith": ("locksmith",),
    "restaurant": ("restaurant",),
    "cafe": ("cafe", "coffee_shop"),
    "coffee": ("coffee_shop", "cafe"),
    "bakery": ("bakery",),
    "pizza": ("pizza_restaurant",),
    "salon": ("hair_salon", "beauty_salon"),
    "beauty salon": ("beauty_salon",),
    "hair salon": ("hair_salon",),
    "barber": ("barber", "barber_shop"),
    "beauty": ("beauty_salon", "spa"),
    "gym": ("gym", "fitness_center"),
    "auto repair": ("auto_repair", "car_repair"),
    "car wash": ("car_wash",),
    "dentist": (
        "dental_clinic",
        "general_dentistry",
        "dentist",
        "orthodontist",
        "cosmetic_dentist",
        "pediatric_dentist",
        "oral_surgeon",
        "endodontist",
        "periodontist",
    ),
    "dental": ("dental_clinic", "general_dentistry", "dentist"),
    "dental clinic": ("dental_clinic", "general_dentistry", "dentist"),
    "pharmacy": ("pharmacy",),
    "contractor": ("general_contractor", "contractor"),
    "flooring": ("flooring", "flooring_contractor", "flooring_store"),
}


def overture_category_terms(category: str) -> tuple[str, ...]:
    cleaned = re.sub(r"[\s_-]+", " ", (category or "").strip().lower()).strip()
    if cleaned in OVERTURE_CATEGORY_MAP:
        return OVERTURE_CATEGORY_MAP[cleaned]
    if cleaned.endswith("s") and cleaned[:-1] in OVERTURE_CATEGORY_MAP:
        return OVERTURE_CATEGORY_MAP[cleaned[:-1]]
    slug = cleaned.replace(" ", "_")
    if slug.endswith("s") and len(slug) > 3:
        return (slug[:-1], slug)
    return (slug,) if slug else ()


def _bbox_around(lat: float, lon: float, radius_m: float) -> tuple[float, float, float, float]:
    d_lat = radius_m / 111_320.0
    d_lon = radius_m / (111_320.0 * max(0.01, abs(math.cos(math.radians(lat)))))
    return (lat - d_lat, lon - d_lon, lat + d_lat, lon + d_lon)


def _clean_website(raw: Optional[str]) -> Optional[str]:
    if not raw or not str(raw).strip():
        return None
    url = str(raw).strip()
    if "://" not in url:
        url = "https://" + url
    try:
        url = validate_public_http_url(url, resolve_dns=False)
        return None if rejected_host(url) else url
    except (UnsafeUrlError, ValueError):
        return None


def _first_str(seq: Any) -> Optional[str]:
    if isinstance(seq, (list, tuple)):
        for item in seq:
            if item and str(item).strip():
                return str(item).strip()
    elif isinstance(seq, str) and seq.strip():
        return seq.strip()
    return None


def _row_to_candidate(row: dict[str, Any], category: str) -> Optional[BusinessCandidate]:
    name = (row.get("name") or "").strip()
    if not name:
        return None

    website = None
    retired_fallback = None
    for candidate_url in row.get("websites") or []:
        cleaned_url = _clean_website(candidate_url)
        if not cleaned_url:
            continue
        if is_retired_host(cleaned_url):
            retired_fallback = retired_fallback or cleaned_url
            continue
        website = cleaned_url
        break
    if website is None and retired_fallback is not None:
        website = retired_fallback

    phone = _first_str(row.get("phones"))
    email = _first_str(row.get("emails"))

    addr_obj = None
    addresses = row.get("addresses")
    if isinstance(addresses, (list, tuple)) and addresses:
        addr_obj = addresses[0] if isinstance(addresses[0], dict) else None
    elif isinstance(addresses, dict):
        addr_obj = addresses

    address = None
    city = None
    state = None
    postal_code = None
    country = None
    if addr_obj:
        freeform = (addr_obj.get("freeform") or "").strip()
        city = (addr_obj.get("locality") or "").strip() or None
        state = (addr_obj.get("region") or "").strip() or None
        postal_code = (addr_obj.get("postcode") or "").strip() or None
        country = (addr_obj.get("country") or "").strip() or None
        parts = [p for p in (freeform, city, state, postal_code) if p]
        address = freeform or (", ".join(parts) if parts else None)

    lat = row.get("lat")
    lon = row.get("lon")
    try:
        lat_f = float(lat) if lat is not None else None
        lon_f = float(lon) if lon is not None else None
    except (TypeError, ValueError):
        lat_f, lon_f = None, None

    return BusinessCandidate(
        business_name=name,
        category=(row.get("primary_category") or category or "").strip(),
        url=website,
        phone=phone,
        email=email,
        city=city,
        state=state,
        country=country,
        latitude=lat_f,
        longitude=lon_f,
        address=address,
        postal_code=postal_code,
        osm_id=str(row.get("id")) if row.get("id") else None,
        osm_type="overture",
        source="overture",
        raw=dict(row),
    )


def _stac_metadata(url: str) -> dict[str, Any]:
    cache = DiskCache(DISCOVERY_CACHE_DIR, ttl_hours=24)
    http = HttpBackoff(delay=0, max_retries=1, backoff=1, timeout=8)
    return cache.cached(cache_key("stac", url), lambda: http.get_json(url))


def _resolve_path(path: str) -> str:
    if path != "s3://overturemaps-us-west-2/release/latest/theme=places/type=place/*":
        return path
    catalog = _stac_metadata("https://stac.overturemaps.org/catalog.json")
    link = next((item["href"] for item in catalog["links"]
                 if item.get("latest") and item["rel"] == "child"), "")
    match = re.fullmatch(r"https://stac\.overturemaps\.org/(\d{4}-\d{2}-\d{2}\.\d+)/catalog\.json", link)
    if not match:
        raise ProviderError("No current Overture release found")
    return path.replace("/latest/", f"/{match.group(1)}/")


def _place_files(release: str, south: float, west: float, north: float, east: float) -> list[str]:
    """Resolve only intersecting official STAC partitions, never a global glob."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", release):
        raise ProviderError("Invalid Overture release")
    root = f"https://stac.overturemaps.org/{release}/places/place/"
    collection = _stac_metadata(root + "collection.json")
    items = [link["href"] for link in collection["links"] if link["rel"] == "item"]
    boxes = collection["extent"]["spatial"]["bbox"][1:]
    if not items or len(items) != len(boxes):
        raise ProviderError("Missing Overture partition bounds")
    selected = []
    for link, bounds in zip(items, boxes):
        left, bottom, right, top = bounds
        if right < west or left > east or bottom > north or top < south:
            continue
        if not link.startswith(root) or len(selected) >= 4:
            raise ProviderError("Invalid or excessive Overture partition selection")
        item = _stac_metadata(link)
        url = item["assets"]["aws"]["href"]
        prefix = f"https://overturemaps-us-west-2.s3.us-west-2.amazonaws.com/release/{release}/theme=places/type=place/"
        if item["bbox"] != bounds or not url.startswith(prefix) or not re.fullmatch(r"[\w.-]+\.parquet", url[len(prefix):]):
            raise ProviderError("Unexpected Overture partition")
        selected.append(url)
    if not selected:
        raise ProviderError("No Overture partition covers this area")
    return selected


def query_duckdb_overture(
    *,
    parquet_path: str,
    south: float,
    west: float,
    north: float,
    east: float,
    category: str,
    min_confidence: float,
    limit: int,
    city: str = "",
    country: str = "",
    prefer_no_website: bool = False,
) -> list[dict[str, Any]]:
    """Read only local row groups with the requested category and locality."""
    if duckdb is None:
        raise ProviderError("DuckDB is unavailable")
    if not (-90 <= south < north <= 90 and -180 <= west < east <= 180
            and north - south <= 3 and east - west <= 5):
        raise ProviderError("Select a smaller city or district")
    parquet_path = _resolve_path(parquet_path)
    remote = parquet_path.startswith("s3://")
    if remote:
        match = re.fullmatch(r"s3://overturemaps-us-west-2/release/([^/]+)/theme=places/type=place/\*", parquet_path)
        if not match:
            raise ProviderError("Expected the official Overture Places path")
        release = match.group(1)
        paths = _place_files(release, south, west, north, east)
    else:
        if "://" in parquet_path:
            raise ProviderError("Use official Overture partitions or local Parquet")
        paths = [parquet_path]

    terms = list(overture_category_terms(category))
    cap = min(3500, max(1, int(limit)))
    with duckdb.connect(":memory:", config={"threads": 4, "memory_limit": "256MB"}) as con:
        timer = threading.Timer(150, con.interrupt)
        timer.start()
        try:
            if remote:
                con.execute("LOAD httpfs; SET http_retries=1; SET http_timeout=15; SET force_download=false")
            modern = remote or "taxonomy" in {
                col[0] for col in con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [paths]).fetchall()
            }
            primary = "taxonomy.primary" if modern else "categories.primary"
            fast_match = f"({primary} IN $terms OR basic_category IN $terms)" if modern else f"({primary} IN $terms)"
            rank_expr = (
                f"CASE WHEN {primary} IN $terms THEN 0 "
                "WHEN basic_category IN $terms THEN 1 ELSE 2 END"
                if modern
                else f"CASE WHEN {primary} IN $terms THEN 0 ELSE 1 END"
            )
            base_params = dict(
                paths=paths, west=west, east=east, south=south, north=north,
                terms=terms, confidence=min_confidence, cap=cap,
            )
            # For remote S3 GeoParquet, omit global ORDER BY and nested addresses filters
            # in SQL so DuckDB stops streaming as soon as enough rows are read (10-20x less
            # S3 scan on dense metros like London); exact polygon/locality filtering and
            # deterministic ranking then run locally in Python.
            order_clause = "" if remote else f"ORDER BY {rank_expr}, confidence DESC NULLS LAST, id"
            rows: list[dict[str, Any]] = []
            seen_ids: set[str] = set()

            # Pass 0 (optional): prioritize businesses with no listed website directly
            # within the bounded DuckDB scan so no-website prospects are not crowded
            # out by higher-confidence website-bearing listings.
            if prefer_no_website:
                cursor0 = con.execute(f"""
                    SELECT id, names.primary AS name, {primary} AS primary_category,
                           {rank_expr} AS category_rank,
                           websites, phones, emails, addresses, confidence::DOUBLE AS confidence,
                           (bbox.ymin + bbox.ymax)/2 AS lat, (bbox.xmin + bbox.xmax)/2 AS lon
                    FROM read_parquet($paths)
                    WHERE bbox.xmin BETWEEN $west AND $east AND bbox.ymin BETWEEN $south AND $north
                      AND (confidence IS NULL OR confidence >= $confidence)
                      AND (operating_status IS NULL OR operating_status = 'open')
                      AND length(trim(names.primary)) > 0
                      AND (websites IS NULL OR len(websites) = 0)
                      AND {fast_match}
                    {order_clause}
                    LIMIT $cap
                """, base_params)
                cols0 = [desc[0] for desc in cursor0.description]
                for row in cursor0.fetchall():
                    item = dict(zip(cols0, row))
                    rows.append(item)
                    if item.get("id") is not None:
                        seen_ids.add(str(item.get("id")))

            # Pass 1: flat dictionary-encoded taxonomy columns only.
            if len(rows) < cap:
                remaining1 = cap - len(rows)
                website_filter = "AND (websites IS NOT NULL AND len(websites) > 0)" if prefer_no_website else ""
                cursor = con.execute(f"""
                    SELECT id, names.primary AS name, {primary} AS primary_category,
                           {rank_expr} AS category_rank,
                           websites, phones, emails, addresses, confidence::DOUBLE AS confidence,
                           (bbox.ymin + bbox.ymax)/2 AS lat, (bbox.xmin + bbox.xmax)/2 AS lon
                    FROM read_parquet($paths)
                    WHERE bbox.xmin BETWEEN $west AND $east AND bbox.ymin BETWEEN $south AND $north
                      AND (confidence IS NULL OR confidence >= $confidence)
                      AND (operating_status IS NULL OR operating_status = 'open')
                      AND length(trim(names.primary)) > 0
                      {website_filter}
                      AND {fast_match}
                    {order_clause}
                    LIMIT $cap
                """, {**base_params, "cap": remaining1})
                cols = [desc[0] for desc in cursor.description]
                for row in cursor.fetchall():
                    item = dict(zip(cols, row))
                    if item.get("id") is None or str(item.get("id")) not in seen_ids:
                        rows.append(item)
                        if item.get("id") is not None:
                            seen_ids.add(str(item.get("id")))

            # Pass 2: only scan nested alternates/hierarchy lists when Pass 1 exhausted
            # the bbox without reaching cap (never touched on dense cities that fill cap).
            if modern and len(rows) < cap:
                remaining = cap - len(rows)
                cursor2 = con.execute(f"""
                    SELECT id, names.primary AS name, {primary} AS primary_category,
                           2 AS category_rank,
                           websites, phones, emails, addresses, confidence::DOUBLE AS confidence,
                           (bbox.ymin + bbox.ymax)/2 AS lat, (bbox.xmin + bbox.xmax)/2 AS lon
                    FROM read_parquet($paths)
                    WHERE bbox.xmin BETWEEN $west AND $east AND bbox.ymin BETWEEN $south AND $north
                      AND (confidence IS NULL OR confidence >= $confidence)
                      AND (operating_status IS NULL OR operating_status = 'open')
                      AND length(trim(names.primary)) > 0
                      AND NOT {fast_match}
                      AND (list_has_any(taxonomy.hierarchy, $terms)
                           OR list_has_any(taxonomy.alternates, $terms))
                    {"" if remote else "ORDER BY confidence DESC NULLS LAST, id"}
                    LIMIT $cap
                """, {**base_params, "cap": remaining})
                cols2 = [desc[0] for desc in cursor2.description]
                for row in cursor2.fetchall():
                    item = dict(zip(cols2, row))
                    if str(item.get("id")) not in seen_ids:
                        rows.append(item)
                        if item.get("id") is not None:
                            seen_ids.add(str(item.get("id")))
            return rows
        finally:
            timer.cancel()


class OvertureProvider(DiscoveryProvider):
    """Free local-business discovery using Overture Maps Places GeoParquet."""

    name = "overture"

    def __init__(
        self,
        *,
        parquet_path: Optional[str] = None,
        min_confidence: Optional[float] = None,
        cache: Optional[DiskCache] = None,
        query_fn: Optional[Callable[..., list[dict[str, Any]]]] = None,
    ) -> None:
        self._parquet_path = parquet_path or OVERTURE_PLACES_PARQUET_PATH
        self._min_confidence = (
            OVERTURE_MIN_CONFIDENCE if min_confidence is None else float(min_confidence)
        )
        self._cache = cache or DiskCache(
            DISCOVERY_CACHE_DIR,
            ttl_hours=DISCOVERY_POI_CACHE_TTL_HOURS,
        )
        self._query_fn = query_fn or query_duckdb_overture

    def search(
        self,
        query: DiscoveryQuery,
        *,
        radius: Optional[int] = None,
        limit: Optional[int] = None,
        prefer_no_website: bool = False,
    ) -> list[BusinessCandidate]:
        place = geocode(query.full_location)
        if place is None:
            raise ProviderError(
                f"Could not geocode location '{query.location}' via OpenStreetMap Nominatim."
            )

        effective_radius = float(radius or OVERPASS_RADIUS)
        poly_box = geojson_bbox(place.boundary_geojson)
        if poly_box is not None:
            south, west, north, east = poly_box
        elif place.bbox is not None:
            south, west, north, east = place.bbox
        else:
            south, west, north, east = _bbox_around(place.lat, place.lon, effective_radius)

        cap = min(1000, max(1, int(limit or 50)))
        # Bounded over-fetch headroom so polygon, relevance, and exact-duplicate filters
        # still fill the requested cap without over-scanning dense metro Parquet partitions.
        if cap <= 100:
            fetch_cap = min(2000, max(cap * 3, cap + 150))
        else:
            fetch_cap = min(2500, int(cap * 1.6))
        city = query.location.split(",")[0].strip()
        country = (place.raw.get("address") or {}).get("country_code", "")
        path = _resolve_path(self._parquet_path)

        def _fetch_rows(scan_limit: int) -> list[dict[str, Any]]:
            key_payload: dict[str, Any] = {
                "path": path,
                "category": (query.category or "").strip().lower(),
                "bbox": [round(south, 4), round(west, 4), round(north, 4), round(east, 4)],
                "limit": scan_limit,
            }
            if prefer_no_website:
                key_payload["prefer_no_website"] = True
            key = cache_key(
                "overture_places_v5",
                city,
                country,
                self._min_confidence,
                key_payload,
            )
            cached = self._cache.get(key)
            if isinstance(cached, list):
                return cached
            query_kwargs: dict[str, Any] = dict(
                parquet_path=path,
                south=south,
                west=west,
                north=north,
                east=east,
                category=query.category,
                min_confidence=self._min_confidence,
                limit=scan_limit,
                city=city,
                country=country,
            )
            if prefer_no_website:
                try:
                    sig = inspect.signature(self._query_fn)
                    if "prefer_no_website" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    ):
                        query_kwargs["prefer_no_website"] = True
                except (TypeError, ValueError):
                    pass
            result_rows = self._query_fn(**query_kwargs)
            self._cache.set(key, result_rows)
            return result_rows

        def _filter_rows(raw_rows: list[dict[str, Any]]) -> tuple[list[tuple[tuple[Any, ...], BusinessCandidate]], int, int, int]:
            accepted: list[tuple[tuple[Any, ...], BusinessCandidate]] = []
            outside_area = 0
            rejected = 0
            deduped = 0
            seen_ids: set[str] = set()
            seen_exact: set[str] = set()
            for row in raw_rows:
                row_id = str(row.get("id") or "")
                if row_id and row_id in seen_ids:
                    continue
                if row_id:
                    seen_ids.add(row_id)
                candidate = _row_to_candidate(row, query.category)
                if candidate is None:
                    continue
                in_area, _area_reason = is_within_requested_area(
                    lat=candidate.latitude,
                    lon=candidate.longitude,
                    locality=candidate.city,
                    address=candidate.address,
                    country=candidate.country,
                    target_city=city,
                    target_country=country,
                    alt_names=place.alt_names,
                    boundary_geojson=place.boundary_geojson,
                    bbox=(south, west, north, east),
                )
                if not in_area:
                    outside_area += 1
                    continue
                relevant, reason = is_category_relevant(candidate, query.category)
                if not relevant:
                    rejected += 1
                    logger.info("Overture filtered %r: %s", candidate.business_name, reason)
                    continue
                exact_key = _exact_duplicate_key(candidate)
                if exact_key and exact_key in seen_exact:
                    deduped += 1
                    continue
                if exact_key:
                    seen_exact.add(exact_key)
                rank = int(row.get("category_rank") if row.get("category_rank") is not None else 0)
                conf = float(row.get("confidence") or 0.0)
                if prefer_no_website:
                    # Prioritize businesses without dedicated websites (including social/directory-only),
                    # then direct contact availability, then address, then category/confidence.
                    sort_key: tuple[Any, ...] = (
                        0 if not candidate.url else 1,
                        -(int(bool(candidate.phone)) + int(bool(candidate.email))),
                        0 if candidate.address else 1,
                        rank,
                        -conf,
                        row_id,
                    )
                else:
                    sort_key = (rank, -conf, row_id)
                accepted.append((sort_key, candidate))
            return accepted, outside_area, rejected, deduped

        rows = _fetch_rows(fetch_cap)
        ranked, outside_area, rejected, deduped = _filter_rows(rows)

        # If early spatial row groups hit neighboring towns outside the polygon and we
        # hit the streaming scan_limit before filling cap, run one bounded wider scan.
        if len(ranked) < cap and len(rows) >= fetch_cap and fetch_cap < 3500:
            wider_cap = min(3500, max(fetch_cap * 2, cap * 2))
            rows = _fetch_rows(wider_cap)
            ranked, outside_area, rejected, deduped = _filter_rows(rows)

        ranked.sort(key=lambda item: item[0])
        candidates = [candidate for _, candidate in ranked[:cap]]
        if outside_area or rejected or deduped:
            logger.info(
                "Overture filtered %d out-of-area, %d unrelated, and %d exact-duplicate candidate(s) for %r in %r",
                outside_area,
                rejected,
                deduped,
                query.category,
                city,
            )
        return candidates


def _exact_duplicate_key(candidate: BusinessCandidate) -> str:
    """Delegate to shared branch-safe exact-duplicate key."""
    return exact_business_dedupe_key(
        business_name=candidate.business_name,
        address=candidate.address,
        phone=candidate.phone,
        url=candidate.url,
        latitude=candidate.latitude,
        longitude=candidate.longitude,
        state=candidate.state,
        country=candidate.country,
    )


def install_httpfs() -> None:
    """Install the matching official extension during the self-hosted image build."""
    import gzip
    import tempfile
    import urllib.request
    from pathlib import Path

    with duckdb.connect(":memory:") as con, tempfile.TemporaryDirectory() as directory:
        platform = con.execute("PRAGMA platform").fetchone()[0]
        url = f"https://extensions.duckdb.org/v{duckdb.__version__}/{platform}/httpfs.duckdb_extension.gz"
        target = Path(directory) / "httpfs.duckdb_extension"
        request = urllib.request.Request(url, headers={"User-Agent": "LeadBrain/1.0"})
        with urllib.request.urlopen(request, timeout=60) as response:
            target.write_bytes(gzip.decompress(response.read()))
        con.execute(f"INSTALL '{target}'; LOAD httpfs")


if __name__ == "__main__":
    install_httpfs()

"""Bounded adapters. Provider failures never count as a successful empty query."""
from __future__ import annotations

import time
from dataclasses import replace
from urllib.parse import urldefrag
from src.discovery._http import cache_key
from src.discovery.cache import DiskCache
from src import settings

from src.discovery.discovery import discover_candidates
from src.discovery.models import DiscoveryQuery
from src.discovery.nominatim import geocode
from src.discovery.qualification import inside, canonical_country
from src.enrichment.search import SearchUnavailable, search_evidence, search_exa
from src.scraping.crawl_policy import scoped


def classify_failure(error):
    message = str(error).lower()
    for outcome, markers in (
        ("cooldown", ("cooldown active",)),
        ("rate_limited", ("429", "rate limit", "limit reached", "quota")),
        ("challenge", ("challenge", "captcha")),
        ("access_denied", ("401", "403", "451", "blocked")),
        ("timeout", ("timeout", "timed out")),
        ("partial", ("incomplete", "202")),
        ("invalid_response", ("invalid", "malformed", "unexpected", "recognizable")),
    ):
        if any(marker in message for marker in markers):
            return outcome
    if isinstance(error, TimeoutError) or isinstance(error.__cause__, TimeoutError):
        return "timeout"
    return "unavailable"


def map_urls(source, provider, limit):
    query = DiscoveryQuery(source.category, source.location, source.country)
    place = geocode(query.full_location)
    if not place or not place.boundary_geojson:
        raise SearchUnavailable("Missing geographic boundary")
    country = (place.raw.get("address") or {}).get("country_code") or place.country
    if not country or canonical_country(country) != canonical_country(source.country):
        raise SearchUnavailable("Unverified country")
    candidates = discover_candidates([query], provider=provider, limit=limit, raise_on_error=True)
    return [c.url for c in candidates if c.url and inside(c, place, source.location)]


def providers_for(config):
    if not config.search_enabled:
        return []
    providers = []
    if config.searxng_url and config.search_backend in ("auto", "searxng"):
        providers.append("searxng")
    if (config.search_backend in ("auto", "duckduckgo", "ddg", "html") and config.search_url
            and (not providers or config.searxng_url.rstrip("/") == "http://searxng:8080")):
        providers.append("duckduckgo")
    if config.exa_mcp:
        providers.append("exa")
    return providers


def provider_search(provider, query, config, search_fn, *, discovery=False):
    # Share only the provider cooldown across jobs, never queries or hits.
    from pathlib import Path
    cache = DiskCache(Path(settings.DISCOVERY_CACHE_DIR) / "search_health", ttl_hours=1)
    endpoint = {"duckduckgo": config.search_url, "searxng": config.searxng_url}.get(provider, provider)
    key = cache_key("cooldown_v1", provider, endpoint)
    until = cache.get(key)
    if isinstance(until, (float, int)) and until > time.time():
        raise SearchUnavailable(f"{provider} cooldown active.")
    try:
        if provider == "exa":
            hits = search_fn(query, config, discovery=True) if discovery else search_fn(query, config)
        else:
            hits = search_fn(query, replace(config, search_backend=provider))
    except SearchUnavailable as exc:
        outcome = classify_failure(exc)
        if outcome in {"challenge", "access_denied", "rate_limited"}:
            cache.set(key, time.time() + 900)
        raise
    seen = set()
    result = []
    for url, snippet in hits:
        try:
            clean = urldefrag(url)[0]
        except ValueError:
            continue
        if clean and clean not in seen:
            result.append((clean, snippet))
            seen.add(clean)
    return result


def resolve(source, scope, config, cooldowns, limit):
    if hasattr(source, "url"):
        return [scoped(scope, source.url)], source.type, []
    if source.type == "maps":
        providers = ["osm", "overture"] if source.provider == "osm" else ["overture", "osm"]
    else:
        if not config.search_enabled:
            return [], "search", [{"provider": "search", "status": "disabled"}]
        providers = providers_for(config)
        if not providers:
            return [], "search", [{"provider": "search", "status": "disabled"}]
    attempts = []
    for provider in providers:
        if cooldowns.get(provider, 0) > time.time():
            attempts.append(dict(provider=provider, status="cooldown"))
            continue
        try:
            if source.type == "maps":
                hits = map_urls(source, provider, limit)
            else:
                search = search_exa if provider == "exa" else search_evidence
                hits = [url for url, _ in provider_search(provider, source.query, config, search, discovery=True)]
            urls = list(dict.fromkeys(u for url in hits if (u := scoped(scope, url))))[:limit]
            status = "success" if urls else ("out_of_scope" if hits else "empty")
            attempts.append(dict(provider=provider, status=status, accepted=len(urls)))
            if urls:
                return urls, provider, attempts
        except Exception as exc:
            outcome = classify_failure(exc)
            cooldowns[provider] = time.time() + (900 if outcome in {
                "rate_limited", "challenge", "access_denied"} else 60)
            attempts.append(dict(provider=provider, status=outcome))
    return [], provider, attempts

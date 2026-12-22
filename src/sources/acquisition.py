"""Bounded adapters. Provider failures never count as a successful empty query."""
from __future__ import annotations

import time
from dataclasses import replace
from urllib.parse import urldefrag
from src.sources import optional_search, search_state

from src.discovery.discovery import discover_candidates
from src.discovery.models import DiscoveryQuery
from src.discovery.nominatim import geocode
from src.discovery.qualification import inside, canonical_country
from src.enrichment.search import SearchUnavailable, search_evidence, search_exa
from src.scraping.crawl_policy import scoped


def classify_failure(error):
    message = str(error).lower()
    for outcome, markers in (
        ("budget_exhausted", ("daily budget exhausted",)),
        ("cooldown", ("cooldown active",)),
        ("rate_limited", ("429", "432", "402", "rate limit", "limit reached", "quota")),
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
    providers.extend(name for name in ("brave", "tavily")
                     if optional_search.configured(name) and search_state.limit(name))
    return providers


def provider_search(provider, query, config, search_fn, *, discovery=False, workspace=None,
                    scope="", trace=None, cache_only=False):
    if provider not in providers_for(config):
        raise SearchUnavailable("Provider disabled.")
    key = (search_state.evidence_key(provider, query, config, workspace, scope, discovery)
           if workspace is not None else None)

    def fetch():
        if provider in ("brave", "tavily"):
            hits = optional_search.search(provider, query, config)
        elif provider == "exa":
            hits = search_fn(query, config, discovery=True) if discovery else search_fn(query, config)
        else:
            hits = search_fn(query, replace(config, search_backend=provider))
        result = {}
        for url, snippet in hits:
            try:
                clean = urldefrag(url)[0]
            except ValueError:
                continue
            if clean:
                result.setdefault(clean, snippet)
        return list(result.items()), getattr(hits, "failed", [])

    try:
        return search_state.run(provider, key, config, fetch, classify_failure,
                                trace if trace is not None else {}, cache_only=cache_only)
    except (OSError, ValueError) as exc:
        raise SearchUnavailable("Search accounting unavailable.") from exc


def resolve(source, scope, config, cooldowns, limit, workspace=None, exclude=()):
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
    # Check evidence from every enabled provider before any network attempt.
    passes = [True, False] if workspace is not None and source.type == "search" else [False]
    cached = set()
    for cache_only, provider in ((mode, p) for mode in passes for p in providers):
        trace = {}
        if provider in cached:
            continue
        if not cache_only and cooldowns.get(provider, 0) > time.time():
            attempts.append(dict(provider=provider, status="cooldown"))
            continue
        try:
            if source.type == "maps":
                hits = map_urls(source, provider, limit)
            else:
                search = search_exa if provider == "exa" else search_evidence
                rows = provider_search(provider, source.query, config, search, discovery=True,
                                       workspace=workspace, trace=trace, cache_only=cache_only)
                if rows is None:
                    continue
                cached.add(provider)
                hits = [url for url, _ in rows]
            urls = list(dict.fromkeys(u for url in hits if (u := scoped(scope, url)) and u not in exclude))[:limit]
            status = "success" if urls else ("out_of_scope" if hits else "empty")
            attempts.append(dict(provider=provider, status=status, accepted=len(urls), **trace))
            if urls:
                return urls, provider, attempts
        except Exception as exc:
            outcome = classify_failure(exc)
            cooldowns[provider] = time.time() + (900 if outcome in {
                "rate_limited", "challenge", "access_denied"} else 60)
            attempts.append(dict(provider=provider, status=outcome, **trace))
    return [], provider, attempts

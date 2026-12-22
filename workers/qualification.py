"""Durable pre-publication screening for city discovery."""
from __future__ import annotations

import asyncio
import inspect
import os
import time
from dataclasses import asdict
from pathlib import Path

from src import settings
from src.sources import search_state
from src.sources.acquisition import provider_search, providers_for
from src.discovery._http import cache_key
from src.discovery.base import ProviderError
from src.discovery.cache import DiskCache
from src.discovery.discovery import DiscoveryQuery, discover_to_seeds
from src.discovery.nominatim import geocode
from src.discovery.qualification import (
    build_followup_query,
    build_identity_query,
    canonical_country,
    extract_profile_evidence,
    has_dedicated_website,
    host,
    inside,
    key,
    matched,
    norm,
    normalize_search_query,
    partition_outcomes,
    platform,
    qualify,
    query_branch_scope,
    select,
    target_slots,
    verification_candidates,
)
from src.enrichment.config import from_settings
from src.enrichment.search import SearchUnavailable, read_public_page_jina, search_evidence, search_exa
from src.scraping.site_classifier import is_retired_host
from src.url_loader import SeedRow

_PRIMARY_UNMATCHED_LIMIT = 5
_EXA_FALLBACK_REASONS = frozenset({
    "No independent evidence",
    "Identity or location unverified",
    "Insufficient independent profile evidence",
})


class _VerificationBudget:
    """Short-lived byte allowance for one qualification batch."""
    def __init__(self):
        self.remaining = 32_000_000

    def reserve(self, amount):
        reserved = min(amount, self.remaining)
        self.remaining -= reserved
        return reserved

    def refund(self, amount):
        self.remaining += amount


async def _verification_page(session, url):
    from bs4 import BeautifulSoup
    from src.scraping.browser_fetch import FetchResult

    doc, body, _ = await session.fetch(dict(url=url, depth=0, attempts=1))
    ok = doc["status"] == "retrieved" and doc["media_type"] in {
        "text/html", "application/xhtml+xml", "text/plain"}
    html = (doc.get("_rendered") or body).decode("utf8", "replace") if ok else ""
    text = BeautifulSoup(html, "html.parser").get_text(" ", strip=True) if html else ""
    status = doc["http_status"] if ok or doc["status"] == "http_error" else None
    return FetchResult(url, doc["final_url"], ok, status, html, text, None if ok else doc["status"])


def _page_cache(config) -> DiskCache | None:
    if config.cache_ttl_days <= 0:
        return None
    cache_dir = Path(settings.DISCOVERY_CACHE_DIR) / "qualification_pages"
    return DiskCache(cache_dir, ttl_hours=min(search_state.ttl(), float(config.cache_ttl_days) * 24.0))


def _merge_hits(first: list[tuple[str, str]], second: list[tuple[str, str]]) -> list[tuple[str, str]]:
    seen_pairs: set[tuple[str, str]] = set()
    merged: list[tuple[str, str]] = []
    for url, text in (*first, *second):
        pair = (url, text[:200])
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        merged.append((url, text))
    return merged


def summary(state, params, reason=""):
    selected = select(state, params)
    new = sum(item["kind"] == "new_website" for item in selected)
    pending_verification, confirmed_rejected = partition_outcomes(state["rejected"])
    return dict(
        checked=len(state["seen"]),
        selected=len(selected),
        new=new,
        issues=len(selected) - new,
        area=params["location"],
        search=state.get("search", {}),
        rejected=state["rejected"],
        pending_verification=pending_verification,
        confirmed_rejected=confirmed_rejected,
        reason=reason,
        examples=[{k: item[k] for k in ("name", "reason", "source")} for item in selected[:5]],
    )


async def screen(runtime, execution, ws, job, token):
    from workers.pipeline import _checked_fetcher, validate_worker_url, TransientWorkerError

    # Redis delivery can be stale. Read the authoritative decision after claiming.
    params = runtime.repositories.jobs.get_job(ws, job)["params_json"]
    target = params["limit"]
    query = DiscoveryQuery(params["category"], params["location"], params.get("country", ""))
    epoch = params.get("round", 0)
    state = params.get("_screen") or dict(seen=[], matches=[], rejected={}, pending=[], windows={})
    if state.get("round") != epoch:
        if params.get("decision") == "expand":
            state.setdefault("saved_areas", {})[params["qualification"]["area"]] = state["pending"]
            state["pending"] = state["saved_areas"].pop(params["location"], [])
        state.update(
            round=epoch, draws=0, attempts=0, primary_failed=False,
            primary_unmatched_streak=0, exa_exhausted=False, jina_rate_limited=False,
        )
    seen = set(state["seen"])
    budget = min(4000, max(10, 4 * target))
    started = time.monotonic()
    config = from_settings(settings)
    stats = state.setdefault("search", {})
    page_cache = _page_cache(config)
    query_memo: dict[tuple[str, str, str], list[tuple[str, str]]] = {}

    def count_search(label):
        stats[label] = stats.get(label, 0) + 1

    async def run_cached_search(
        provider_name: str, query_text: str, search_fn, *, scope: str = "", cache_only=False
    ) -> tuple[list[tuple[str, str]], bool]:
        """Run a provider search with in-run deduplication and persistent evidence caching.

        Only valid non-empty responses are persisted. ``SearchUnavailable`` propagates
        immediately and is never cached or treated as absence.
        """
        norm_q = normalize_search_query(query_text)
        memo_key = (provider_name, norm_q, scope)
        if memo_key in query_memo:
            count_search("deduped_queries")
            count_search("cache_hits")
            return list(query_memo[memo_key]), True
        trace = {}
        try:
            results = await asyncio.to_thread(
                provider_search, provider_name, query_text, config, search_fn,
                workspace=ws, scope=scope, trace=trace, cache_only=cache_only)
        finally:
            if trace.get("requested"):
                count_search("cache_misses")
                count_search(provider_name + "_requests")
            elif trace.get("cached"):
                count_search("cache_hits")
        if results is None:
            return [], False
        query_memo[memo_key] = list(results)
        return results, bool(trace.get("cached"))

    def checkpoint(reason="", release=None):
        return execution.checkpoint_screen(ws, job, token, state, summary(state, params, reason), release=release)

    def finish():
        if not checkpoint():
            return None
        return [SeedRow(**item["seed"]) for item in select(state, params)]

    def pause(reason):
        checkpoint(reason, "pause")
        return None

    documents = None
    if os.environ.get("CRAWLER_RPC_SOCKET"):
        from src.scraping.document_acquisition import DocumentSession
        from src.tasks.contracts import Scope
        documents = DocumentSession(_VerificationBudget(), Scope())

    async def fetch(url):
        async def allowed(candidate):
            return (await asyncio.to_thread(validate_worker_url, candidate, resolver=runtime.url_resolver))[0]
        if not await allowed(url):
            return None
        if documents is not None:
            page = await asyncio.wait_for(_verification_page(documents, url), timeout=25)
        else:
            async with _checked_fetcher(runtime) as client:
                page = await asyncio.wait_for(client.fetch_fast(url), timeout=25)
        if page.final_url and not await allowed(page.final_url):
            return None
        return page

    async def verify_evidence_pages(
        seed_row: SeedRow,
        raw_hits: list[tuple[str, str]],
        *,
        city_aliases: set[str] | None = None,
        expected_country: str = "",
    ) -> list[tuple[str, str]]:
        """Verify matched directory/social profiles and plausible domains via crawler + Jina Reader.

        Turns short search snippets into full branch-anchored evidence (address,
        phone, email, and any linked official business site) without spending
        extra search quota. Never bypasses CAPTCHAs, blocks, or rate limits.
        """
        if not raw_hits:
            return raw_hits
        profiles_to_check, domains_to_check = verification_candidates(
            seed_row, raw_hits, city_aliases=city_aliases, expected_country=expected_country
        )
        if not profiles_to_check and not domains_to_check:
            return raw_hits
        seed_id = key(seed_row)
        enriched_by_url: dict[str, str] = {}

        async def _verify_one(target_url: str, snippet: str, *, allow_jina: bool) -> str | None:
            p_key = cache_key(str(ws), "qual_page_v2", target_url, seed_id)
            if page_cache is not None:
                cached = page_cache.get(p_key)
                if isinstance(cached, str) and cached:
                    count_search("page_cache_hits")
                    return cached
            extracted = ""
            page = None
            try:
                page = await fetch(target_url)
                count_search("crawler_fetches")
                if page and page.success and not page.partial and not page.failure_kind and (page.html or page.text):
                    extracted = extract_profile_evidence(
                        seed_row, page.final_url or target_url, html=page.html or "", text=page.text or ""
                    )
            except Exception:
                extracted = ""
            combined = f"{snippet[:200]} {extracted}".strip()[:2400] if extracted else ""
            if (
                allow_jina
                and page and page.success and page.status == 200 and not page.partial
                and not page.failure_kind and page.final_url == target_url
                and config.jina_reader
                and not state.get("jina_rate_limited")
                and (not combined or not matched(seed_row, combined, city_aliases=city_aliases, expected_country=expected_country))
            ):
                jina_text, jina_status = await asyncio.to_thread(read_public_page_jina, target_url, config)
                count_search("jina_fetches")
                if jina_status == "rate_limited":
                    state["jina_rate_limited"] = True
                    count_search("jina_rate_limited")
                elif jina_status == "ok" and jina_text:
                    jina_extracted = extract_profile_evidence(seed_row, target_url, text=jina_text)
                    if jina_extracted:
                        combined = f"{snippet[:200]} {jina_extracted}".strip()[:2400]
            if combined and page_cache is not None:
                page_cache.set(p_key, combined)
            return combined or None

        # 1. Verify plausible official domains via isolated crawler first (catches
        #    active working sites early and prevents false new_website leads).
        for dom_url, snippet in domains_to_check[:1]:
            verified = await _verify_one(dom_url, snippet, allow_jina=False)
            if verified:
                enriched_by_url[dom_url] = verified

        # 2. Verify up to 3 directory/social profiles to corroborate exact branch
        #    identity (address/phone) and detect any listed external business site.
        #    Skip profile fetching when a dedicated website is already corroborated.
        listed_host = host(seed_row.url) if has_dedicated_website(seed_row) else ""
        listed_corroborated = bool(
            listed_host and any(
                (host(u) == listed_host or listed_host in t.lower())
                and matched(seed_row, t, city_aliases=city_aliases, expected_country=expected_country)
                for u, t in raw_hits
            )
        )
        corroborated_networks = {
            platform(host(u)).removeprefix("m.")
            for u, t in raw_hits
            if platform(host(u)) and matched(seed_row, t, city_aliases=city_aliases, expected_country=expected_country)
        }
        if not listed_corroborated:
            for prof_url, snippet in profiles_to_check[:3]:
                if len(corroborated_networks) >= 2:
                    break
                verified = await _verify_one(prof_url, snippet, allow_jina=True)
                if verified:
                    enriched_by_url[prof_url] = verified
                    if matched(seed_row, verified, city_aliases=city_aliases, expected_country=expected_country):
                        count_search("profiles_verified")
                        corroborated_networks.add(platform(host(prof_url)).removeprefix("m."))

        if not enriched_by_url:
            return raw_hits
        return [(u, enriched_by_url.get(u, t)) for u, t in raw_hits]

    if params.get("decision") == "accept":
        return finish()
    if not config.search_enabled:
        return pause("Independent search is disabled.")
    sources = ["osm", "overture"] if params["provider"] == "osm" else ["overture", "osm"]
    batch = 0
    while len(select(state, params)) < target:
        if state["attempts"] >= budget or (not state["pending"] and state["draws"] >= 2):
            return pause("Candidate budget exhausted in the selected area.")
        if runtime.continuation_enqueuer and (batch >= 10 or time.monotonic() - started >= 90):
            if checkpoint(release="batch"):
                try:
                    await runtime.continuation_enqueuer(ws, job, "discover_and_crawl",
                        {k: v for k, v in params.items() if k != "_screen"},
                        continuation_id=f"screen:{job}:{epoch}:{state['draws']}:{len(seen)}", defer_s=2)
                except Exception as exc:
                    raise TransientWorkerError("Could not queue verification batch") from exc
            return None
        if not state["pending"]:
            source = sources[state["draws"]]
            await runtime.publisher.emit(ws, job, stage="discovery", total=target,
                message=f"Searching {source} in {query.full_location} for candidates to verify")
            window_key = source + ":" + query.full_location
            # Map rows are cheap relative to individual checks. Rank a wider
            # local pool before spending the bounded verification budget.
            limit = min(1000, state["windows"].get(window_key, 0) + max(100, budget * 2))
            state["draws"] += 1
            try:
                place = await asyncio.to_thread(geocode, query.full_location)
                if not place or not place.boundary_geojson:
                    return pause("City boundary could not be verified.")
                place_cc = canonical_country(
                    getattr(place, "country_code", "")
                    or (getattr(place, "raw", {}).get("address") or {}).get("country_code", "")
                )
                state["expected_country"] = place_cc or canonical_country(query.country)
                state["city_aliases"] = sorted({norm(n) for n in getattr(place, "alt_names", ()) if norm(n)})
                discovery_fn = runtime.discovery_fn or discover_to_seeds
                prefer_new = params["mode"] in ("mixed", "new_website")
                discovery_kwargs = dict(provider=source, limit=limit, raise_on_error=True)
                if prefer_new:
                    try:
                        sig = inspect.signature(discovery_fn)
                        if "prefer_no_website" in sig.parameters or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                        ):
                            discovery_kwargs["prefer_no_website"] = True
                    except (TypeError, ValueError):
                        pass
                seeds = await asyncio.to_thread(discovery_fn, [query], **discovery_kwargs)
            except (ProviderError, OSError, TimeoutError, ValueError):
                deferred = state.pop("deferred_sites", [])
                if deferred:
                    state["pending"] = deferred
                    if not checkpoint():
                        return None
                    continue
                if state["draws"] >= 2:
                    return pause("Map provider unavailable.")
                continue
            state["windows"][window_key] = limit
            pool = {key(seed): seed for seed in seeds[:limit]
                    if inside(seed, place, query.location) and key(seed) not in seen}
            for item in state.pop("deferred_sites", []):
                deferred_seed = SeedRow(**item)
                dkey = key(deferred_seed)
                if dkey not in seen and dkey not in pool:
                    pool[dkey] = deferred_seed
            prefer_new = params["mode"] in ("mixed", "new_website")
            ordered = sorted(pool.values(), key=lambda seed: (
                has_dedicated_website(seed) == prefer_new,
                -bool(seed.phone) - bool(seed.email), -bool(seed.address)))
            state["pending"] = [asdict(seed) for seed in ordered]
            if not checkpoint():
                return None
            continue
        seed = SeedRow(**state["pending"][0])
        identity = key(seed)
        if identity in seen:
            state["pending"].pop(0)
            continue
        # Slot-aware pre-filtering: do not spend external searches on candidates
        # whose category cannot fill any remaining open slot, and exhaust
        # no-website candidates from both map providers before checking listed sites.
        new_target, issue_target = target_slots(params)
        current_selected = select(state, params)
        have_new = sum(item["kind"] == "new_website" for item in current_selected)
        have_issues = len(current_selected) - have_new
        need_new = have_new < new_target
        need_issues = have_issues < issue_target
        dedicated = has_dedicated_website(seed)
        if not dedicated and not need_new:
            state["pending"].pop(0)
            continue
        if dedicated and need_new and state["draws"] < 2:
            # All no-website candidates from the current provider are exhausted;
            # save website-bearing seeds and pull no-website candidates from the next provider first.
            state.setdefault("deferred_sites", []).extend(state["pending"])
            state["pending"] = []
            continue
        if dedicated and not need_issues and (
            params["mode"] == "new_website" or issue_target > 0
        ) and not (seed.url and is_retired_host(seed.url)):
            state["pending"].pop(0)
            continue
        city_aliases = set(state.get("city_aliases") or ())
        expected_country = state.get("expected_country") or canonical_country(seed.country)
        search = build_identity_query(seed)
        branch_scope = query_branch_scope(seed)
        use_json = config.search_backend == "searxng" or (config.search_backend == "auto" and config.searxng_url)
        primary_provider = "searxng" if use_json else "duckduckgo"
        provider = primary_provider
        hits: list[tuple[str, str]] = []
        used_network = False
        primary_healthy = False
        try:
            primary_unproductive = (
                config.exa_mcp
                and not state.get("exa_exhausted")
                and state.get("primary_unmatched_streak", 0) >= _PRIMARY_UNMATCHED_LIMIT
            )
            try:
                # Do not repeatedly contact a challenged, failing, or consistently
                # unproductive primary provider across batches when Exa fallback is available.
                if not (state.get("primary_failed") or primary_unproductive) or not config.exa_mcp:
                    if batch:
                        await asyncio.sleep(1)
                    primary = [p for p in providers_for(config) if p != "exa"]
                    # Probe all primary caches before spending quota on a miss.
                    for cached_only, candidate in ((mode, p) for mode in (True, False) for p in primary):
                        primary_provider = provider = candidate
                        try:
                            hits, from_cache = await run_cached_search(
                                candidate, search, search_evidence, scope=branch_scope, cache_only=cached_only)
                            if cached_only and not hits:
                                continue
                        except SearchUnavailable as exc:
                            if candidate != primary[-1]:
                                count_search(candidate + "_failures")
                                stats["last_failure"] = str(exc)
                                continue
                            raise
                        used_network = used_network or not from_cache
                        primary_healthy = True
                        count_search(candidate + ("_results" if hits else "_empty"))
                        if hits:
                            break
            except SearchUnavailable as exc:
                count_search(primary_provider + "_failures")
                stats["last_failure"] = str(exc)
                if not config.exa_mcp or state.get("exa_exhausted"):
                    return pause(str(exc))
                state["primary_failed"] = True

            # Verify matched directory/social profiles and plausible domains from
            # primary results using existing crawler + Jina Reader before falling back to Exa.
            if hits:
                hits = await verify_evidence_pages(
                    seed, hits, city_aliases=city_aliases, expected_country=expected_country
                )

            relevant = any(
                matched(seed, text, city_aliases=city_aliases, expected_country=expected_country)
                for _, text in hits
            )
            if hits and not relevant:
                count_search(primary_provider + "_unmatched")
            if primary_healthy:
                if relevant:
                    state["primary_unmatched_streak"] = 0
                else:
                    state["primary_unmatched_streak"] = state.get("primary_unmatched_streak", 0) + 1

            match, reason = (
                await qualify(seed, hits, fetch, city_aliases=city_aliases, expected_country=expected_country)
                if hits
                else (None, "No independent evidence")
            )

            # Selective Exa MCP fallback: only when primary failed, returned empty,
            # or could not corroborate branch identity even after page verification.
            needs_exa = (
                config.exa_mcp
                and not state.get("exa_exhausted")
                and (
                    state.get("primary_failed")
                    or not hits
                    or (match is None and reason in _EXA_FALLBACK_REASONS)
                )
            )
            if needs_exa:
                provider = "exa"
                if batch and not used_network:
                    await asyncio.sleep(1)
                try:
                    additional, from_cache = await run_cached_search(
                        "exa", search, search_exa, scope=branch_scope
                    )
                    used_network = used_network or not from_cache
                    count_search("exa_results" if additional else "exa_empty")
                    # Retain any plausible website hint even if primary results
                    # alone could not resolve this branch.
                    hits = _merge_hits(hits, additional)
                    match, reason = await qualify(
                        seed, hits, fetch, city_aliases=city_aliases, expected_country=expected_country
                    )
                except SearchUnavailable as exc:
                    count_search("exa_failures")
                    stats["last_failure"] = str(exc)
                    if primary_healthy:
                        # Primary search is still working; stop calling Exa for this
                        # round without ever inferring absence from Exa's limit.
                        state["exa_exhausted"] = True
                    elif primary_unproductive and not state.get("primary_failed"):
                        # Primary search was only skipped due to unmatched streak, not
                        # because it failed. Mark Exa exhausted and retry this candidate
                        # with primary search before abandoning the round.
                        state["exa_exhausted"] = True
                        state["primary_unmatched_streak"] = 0
                        try:
                            provider = primary_provider
                            hits, from_cache = await run_cached_search(
                                primary_provider, search, search_evidence, scope=branch_scope
                            )
                            used_network = used_network or not from_cache
                            primary_healthy = True
                            count_search(primary_provider + ("_results" if hits else "_empty"))
                            if hits:
                                hits = await verify_evidence_pages(
                                    seed, hits, city_aliases=city_aliases, expected_country=expected_country
                                )
                            match, reason = (
                                await qualify(seed, hits, fetch, city_aliases=city_aliases, expected_country=expected_country)
                                if hits
                                else (None, "No independent evidence")
                            )
                        except SearchUnavailable as primary_exc:
                            count_search(primary_provider + "_failures")
                            stats["last_failure"] = str(primary_exc)
                            return pause(str(primary_exc))
                    else:
                        return pause(str(exc))

            # Selective follow-up verification: only when initial results could not
            # confirm branch identity and an unused anchor (street/phone) exists.
            # Prefer healthy primary search first to conserve Exa quota.
            if match is None and reason == "Identity or location unverified" and not dedicated:
                followup = build_followup_query(seed, search)
                if followup and (state["attempts"] + 1) < budget:
                    followup_provider = (
                        primary_provider
                        if not state.get("primary_failed")
                        else ("exa" if config.exa_mcp and not state.get("exa_exhausted") else "")
                    )
                    if followup_provider:
                        followup_fn = search_exa if followup_provider == "exa" else search_evidence
                        try:
                            extra_hits, _ = await run_cached_search(
                                followup_provider, followup, followup_fn, scope=branch_scope
                            )
                            count_search("followup_queries")
                            count_search(followup_provider + ("_results" if extra_hits else "_empty"))
                            if extra_hits:
                                if followup_provider != "exa":
                                    extra_hits = await verify_evidence_pages(
                                        seed, extra_hits, city_aliases=city_aliases, expected_country=expected_country
                                    )
                                hits = _merge_hits(hits, extra_hits)
                                match, reason = await qualify(
                                    seed, hits, fetch, city_aliases=city_aliases, expected_country=expected_country
                                )
                        except SearchUnavailable as exc:
                            count_search(followup_provider + "_failures")
                            stats["last_failure"] = str(exc)
                            if followup_provider == primary_provider and config.exa_mcp and not state.get("exa_exhausted"):
                                state["primary_failed"] = True
                            elif followup_provider == "exa" and primary_healthy:
                                state["exa_exhausted"] = True
                            else:
                                return pause(str(exc))
        except SearchUnavailable as exc:
            count_search(provider + "_failures")
            stats["last_failure"] = str(exc)
            return pause(str(exc))
        except (OSError, TimeoutError, ValueError):
            match, reason = None, "Site verification unavailable"
        state["pending"].pop(0)
        state["seen"].append(identity)
        seen.add(identity)
        state["attempts"] += 1
        batch += 1
        if match and match["kind"] == "new_website":
            from src.services.seed_processor import build_no_fetch_lead
            leads = runtime.repositories.leads
            prior = leads.find_business(ws, build_no_fetch_lead(seed, run_id=0))
            if prior:
                lead_id = leads.get_lead_id_by_business_id(ws, prior)
                existing = leads.get_lead(ws, lead_id)
                if existing and existing.get("website_url") and not any(
                    item["method"] == "homepage_check" and host(item["source_url"]) == host(existing["website_url"])
                    for item in match["seed"]["qualification_evidence"]
                ):
                    match, reason = None, "Unresolved previously recorded website"
        if match and params["mode"] in ("mixed", match["kind"]):
            state["matches"].append(match)
        else:
            reason = reason or "Different service needed"
            state["rejected"][reason] = state["rejected"].get(reason, 0) + 1
        if not checkpoint():
            return None
        report = summary(state, params)
        count = report["selected"]
        await runtime.publisher.emit(
            ws, job, stage="qualification", total=target, business_name=seed.business_name,
            extra={"qualification": report, "search_provider": provider, "domains": sorted({host(url) for url, _ in hits})[:12]},
            message=f"{count}/{target} qualified · {len(seen)} checked · {seed.business_name} · {reason or match['reason']}",
        )
    return finish()

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from typing import Any, Optional

from src import settings as settings_module
from src.enrichment.base import FAILED, FOUND, EnrichmentResult, LeadContext
from src.enrichment.cache import CacheEntry, EnrichmentCache, PostgresEnrichmentCache, query_key
from src.enrichment.config import from_settings as enrichment_config_from_settings
from src.enrichment.search import SearchClient, search_web
from src.enrichment.service import _enrich_one, _now
from src.enrichment.verifier import PageVerification, fetch_page
from src.observability import log_structured
from src.search.search_service import IndexStats
from src.storage import db as sqlite_db
from src.storage.leads import LeadUpsert
from workers.pipeline import WorkerRuntime, validate_worker_url

_LOGGER = logging.getLogger("lead.worker.maintenance")


def _open_enrichment_cache(runtime: WorkerRuntime, ttl_days: int) -> tuple[Any, Optional[Any]]:
    if runtime.repositories.backend == "postgres" and runtime.repositories.engine is not None:
        return PostgresEnrichmentCache(runtime.repositories.engine, ttl_days=ttl_days), None
    conn = sqlite_db.connect(runtime.settings.db_path)
    sqlite_db.init_db(conn)
    return EnrichmentCache(conn, ttl_days=ttl_days), conn


async def execute_enrich_leads(
    runtime: WorkerRuntime,
    *,
    workspace_id: str,
    job_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Recover missing websites for website-less leads inside ``workspace_id``."""
    started = time.monotonic()
    limit = max(1, min(500, int(params.get("limit") or 100)))
    target_ids = {int(i) for i in (params.get("lead_ids") or [])}
    rows = runtime.repositories.leads.list_leads(workspace_id, limit=500)
    candidates = [
        row
        for row in rows
        if not (row.get("website_url") or "").strip()
        and (not target_ids or int(row["id"]) in target_ids)
    ][:limit]

    cfg = enrichment_config_from_settings(settings_module)
    if not cfg.enabled:
        cfg = replace(cfg, enabled=True)
    search_fn: SearchClient = runtime.enrichment_search or (
        lambda query, c=cfg: search_web(query, c)
    )
    raw_fetch = runtime.enrichment_fetcher or (
        lambda url, c=cfg: fetch_page(
            url,
            timeout_s=c.fetch_timeout_s,
            max_bytes=c.max_fetch_bytes,
            user_agent=c.user_agent,
        )
    )

    def _safe_fetch(url: str) -> PageVerification:
        safe_ok, err = validate_worker_url(url, resolver=runtime.url_resolver)
        if not safe_ok:
            return PageVerification(url=url, ok=False, error=err)
        page = raw_fetch(url)
        if page.ok and page.url:
            final_ok, final_err = validate_worker_url(
                page.url, resolver=runtime.url_resolver
            )
            if not final_ok:
                return PageVerification(url=page.url, ok=False, error=final_err)
        return page

    await runtime.publisher.emit(
        workspace_id,
        job_id,
        stage="enrichment",
        status="running",
        total=len(candidates),
        processed=0,
        failed=0,
        message=f"Enriching {len(candidates)} website-less lead(s)",
    )

    cache, sqlite_cache_conn = _open_enrichment_cache(runtime, cfg.cache_ttl_days)
    found_count = 0
    failed_count = 0
    processed = 0
    found_lead_ids: list[int] = []
    try:
        for row in candidates:
            ctx = LeadContext(
                business_name=str(row.get("business_name") or ""),
                city=str(row.get("city") or ""),
                state=str(row.get("state") or ""),
                category=str(row.get("category") or ""),
                address=row.get("address"), postal_code=row.get("postal_code"), country=row.get("country"),
                phone=row.get("phone"),
                email=row.get("email"),
            )
            cache_k = query_key(ctx) if ctx.business_name else None
            if not cache_k:
                cached = None
            elif isinstance(cache, PostgresEnrichmentCache):
                cached = await asyncio.to_thread(cache.get, cache_k)
            else:
                cached = cache.get(cache_k)
            if cached is not None:
                result = EnrichmentResult(
                    status=cached.status,
                    website_url=cached.website_url,
                    source=cached.source,
                    confidence=cached.confidence,
                    last_error=cached.error,
                    checked_at=_now(),
                )
            else:
                result = await asyncio.to_thread(_enrich_one, ctx, cfg, search_fn, _safe_fetch)
                if cache_k and result.status != FAILED:
                    entry = CacheEntry(
                        status=result.status,
                        website_url=result.website_url,
                        source=result.source,
                        confidence=result.confidence,
                        error=result.last_error,
                    )
                    if isinstance(cache, PostgresEnrichmentCache):
                        await asyncio.to_thread(cache.set, cache_k, entry)
                    else:
                        cache.set(cache_k, entry)
            if result.status == FOUND and result.website_url:
                found_count += 1
                norm = runtime.repositories.leads.upsert_lead(
                    workspace_id,
                    LeadUpsert(
                        business_id=row["business_id"], run_id=row.get("run_id"),
                        website_url=result.website_url,
                        business_name=row.get("business_name"),
                        phone=row.get("phone"),
                        email=row.get("email"),
                        city=row.get("city"),
                        state=row.get("state"),
                        category=row.get("category"),
                        score=row.get("score"),
                        priority=row.get("priority"),
                        extraction_success=bool(row.get("extraction_success")),
                        enrichment_status=result.status,
                        enrichment_source=result.source,
                        enrichment_confidence=result.confidence,
                        enrichment_last_error=result.last_error,
                        enrichment_last_checked_at=result.checked_at,
                    ),
                )
                found_id = runtime.repositories.leads.get_lead_id_by_business_id(
                    workspace_id, norm
                )
                if found_id is not None:
                    found_lead_ids.append(int(found_id))
            elif result.status == FAILED:
                failed_count += 1

            processed += 1
            await runtime.publisher.emit(
                workspace_id,
                job_id,
                stage="enrichment",
                status="running",
                total=len(candidates),
                processed=processed,
                failed=failed_count,
                business_name=row.get("business_name"),
                seed_url=result.website_url,
                message=f"Enriched {processed}/{len(candidates)}",
            )

        if found_lead_ids:
            search_service = runtime.make_search_service(workspace_id)
            for lid in found_lead_ids:
                await asyncio.to_thread(search_service.index_lead, lid)
    finally:
        if sqlite_cache_conn is not None:
            sqlite_cache_conn.close()

    latency_ms = round((time.monotonic() - started) * 1000.0, 2)
    log_structured(
        _LOGGER,
        logging.INFO,
        "Enrichment job completed",
        event="worker.enrich.completed",
        workspace_id=workspace_id,
        job_id=job_id,
        job_type="enrich_leads",
        status="completed",
        latency_ms=latency_ms,
    )
    await runtime.publisher.emit(
        workspace_id,
        job_id,
        stage="completed",
        status="completed",
        total=len(candidates),
        processed=processed,
        failed=failed_count,
        message="Enrichment completed",
        extra={"found": found_count},
    )
    return {
        "status": "completed",
        "total": len(candidates),
        "processed": processed,
        "found": found_count,
        "failed": failed_count,
        "latency_ms": latency_ms,
    }


async def execute_reindex_workspace(
    runtime: WorkerRuntime,
    *,
    workspace_id: str,
    job_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """Rebuild the vector + FTS search index for ``workspace_id``."""
    from src.services.refresh import refresh_workspace
    started = time.monotonic()
    await runtime.publisher.emit(
        workspace_id,
        job_id,
        stage="reindex",
        status="running",
        total=0,
        processed=0,
        failed=0,
        message="Rebuilding workspace search index",
    )
    service = runtime.make_search_service(workspace_id)
    stats: IndexStats = await (asyncio.to_thread(refresh_workspace, service)
                               if params.get("refresh_scores") else asyncio.to_thread(service.rebuild_index))
    latency_ms = round((time.monotonic() - started) * 1000.0, 2)
    log_structured(
        _LOGGER,
        logging.INFO,
        "Reindex job completed",
        event="worker.reindex.completed",
        workspace_id=workspace_id,
        job_id=job_id,
        job_type="reindex_workspace",
        status="completed",
        latency_ms=latency_ms,
    )
    await runtime.publisher.emit(
        workspace_id,
        job_id,
        stage="completed",
        status="completed",
        total=stats.total,
        processed=stats.indexed,
        failed=0,
        message=f"Indexed {stats.indexed}/{stats.total} leads",
        extra={"indexed": stats.indexed, "skipped": stats.skipped},
    )
    return {
        "status": "completed",
        "total": stats.total,
        "indexed": stats.indexed,
        "skipped": stats.skipped,
        "latency_ms": latency_ms,
    }

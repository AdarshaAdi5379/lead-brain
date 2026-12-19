from __future__ import annotations

import asyncio
import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from src import settings as settings_module
from src.costing import estimate_cost, pricing_config
from src.llm.trusted_transport import single_user_inference
from src.discovery.discovery import DiscoveryQuery, discover_to_seeds
from src.enrichment.config import from_settings as enrichment_config_from_settings
from src.enrichment.service import run_enrichment
from src.scraping.crawl_profile import CrawlProfileName, resolve_crawl_profile
from src.scraping.focused_crawler import FocusedCrawler
from src.search.config import from_settings as search_config_from_settings
from src.search.search_service import SearchService
from src.services.export_service import export_csv_for_run
from src.services.seed_processor import (
    audit_site_for_seed,
    build_contact_fields,
    build_deterministic_extraction,
    crawl_summary,
    extract_from_crawl,
    extract_from_fetch,
    fallback_lead_score,
    fingerprint_fetch,
    is_inference_failure,
    persist_derived_intelligence,
    platform_override,
    process_seed_no_fetch,
    run_audits_for_seed,
    build_crawled_lead,
    score_publication,
    tech_banner,
    visual_page_context,
)
from src.settings import BROWSER_ENGINE, DB_PATH
from src.storage.artifacts import ArtifactStore
from src.storage.db import connect, init_db
from src.storage.leads import find_business, upsert_lead
from src.storage.technologies import get_lead_id_by_business_id
from src.storage.runs import RunStats, complete_run, start_run, update_run_stats
from src.url_loader import SeedRow

__all__ = [
    "PipelineProgress",
    "PipelineResult",
    "ProgressCallback",
    "audit_site_for_seed",
    "build_contact_fields",
    "crawl_summary",
    "enrich_seeds_pass",
    "extract_from_crawl",
    "extract_from_fetch",
    "fallback_lead_score",
    "fingerprint_fetch",
    "index_run_leads",
    "load_failed_seeds_from_db",
    "make_crawler",
    "platform_override",
    "process_seed_no_fetch",
    "rebuild_search_index",
    "run_discovery_pipeline",
    "run_pipeline",
    "run_seeds",
    "tech_banner",
    "visual_page_context",
]


@dataclass(frozen=True)
class PipelineProgress:
    """Structured progress update emitted by the lead pipeline."""

    stage: str
    current: int
    total: int
    ok: int
    failed: int
    cost_usd: float
    message: str = ""
    seed_url: Optional[str] = None
    business_name: Optional[str] = None


ProgressCallback = Callable[[PipelineProgress], None]


@dataclass(frozen=True)
class PipelineResult:
    """Summary returned by ``run_pipeline``."""

    run_id: int
    total: int
    ok: int
    failed: int
    cost_usd: float
    seeds: int
    export_path: Optional[Path]


def _emit_progress(
    callback: Optional[ProgressCallback],
    *,
    stage: str,
    current: int,
    total: int,
    ok: int,
    failed: int,
    cost_usd: float,
    message: str = "",
    seed_url: Optional[str] = None,
    business_name: Optional[str] = None,
) -> None:
    if callback is None:
        return
    callback(
        PipelineProgress(
            stage=stage,
            current=current,
            total=total,
            ok=ok,
            failed=failed,
            cost_usd=round(float(cost_usd), 6),
            message=message,
            seed_url=seed_url,
            business_name=business_name,
        )
    )


def _maybe_playwright_fetcher(
    *,
    adaptive: Optional[bool] = None,
    crawl_profile: Optional[str] = None,
) -> Any:
    from src.scraping.browser_fetch import _browser_candidates
    from src.scraping.engine_router import UniversalFetcher
    import os

    configured = os.environ.get("CRAWLER_ENGINE", "legacy").strip().lower()
    if configured in {"http", "isolated", "crawl4ai", "adaptive"} or adaptive or crawl_profile:
        return UniversalFetcher(
            engine=configured if configured != "legacy" else ("adaptive" if (adaptive or crawl_profile) else "legacy"),
            adaptive=adaptive,
            crawl_profile=crawl_profile,
        )
    if not _browser_candidates(BROWSER_ENGINE):
        return None
    return UniversalFetcher(adaptive=adaptive, crawl_profile=crawl_profile)


def make_crawler() -> FocusedCrawler:
    return FocusedCrawler()


def enrich_seeds_pass(
    connection: Any,
    logger: Optional[logging.Logger],
    seeds: list[SeedRow],
    *,
    no_crawl: bool = False,
    no_enrichment: bool = False,
    config_loader: Optional[Callable[[Any], Any]] = None,
    runner: Optional[Callable[..., tuple[list[SeedRow], Any]]] = None,
) -> list[SeedRow]:
    """Website enrichment pre-pass before crawling website-less seeds."""
    if no_crawl or no_enrichment:
        return seeds
    load_cfg = config_loader or enrichment_config_from_settings
    config = load_cfg(settings_module)
    if not config.enabled:
        return seeds
    execute = runner or run_enrichment
    enriched, report = execute(connection, seeds, config, logger=logger)
    if logger is not None:
        logger.info("Website enrichment: %s", report.to_log_summary())
    return enriched


@single_user_inference
def run_seeds(
    connection: sqlite3.Connection,
    logger: logging.Logger,
    run_id: int,
    seeds: list[SeedRow],
    *,
    max_cost_usd: Optional[float],
    crawler: Optional[FocusedCrawler] = None,
    no_crawl: bool = False,
    progress_callback: Optional[ProgressCallback] = None,
    fetcher_factory: Optional[Callable[[], Any]] = None,
    crawl_profile: Optional[str | CrawlProfileName] = None,
    adaptive: Optional[bool] = None,
) -> RunStats:
    """Process all seeds for a run and emit structured progress updates."""
    total = 0
    ok = 0
    failed = 0
    total_cost = 0.0
    total_seeds = len(seeds)
    def _default_fetcher_factory() -> Any:
        return _maybe_playwright_fetcher(adaptive=adaptive, crawl_profile=str(crawl_profile.value if isinstance(crawl_profile, CrawlProfileName) else crawl_profile) if crawl_profile else None)
    get_fetcher = fetcher_factory or _default_fetcher_factory

    async def _async_run() -> None:
        nonlocal total, ok, failed, total_cost

        def _run_no_fetch_batch() -> None:
            nonlocal total, failed
            for seed in seeds:
                total += 1
                try:
                    process_seed_no_fetch(connection, run_id, seed)
                except Exception as exc:
                    logger.error("[FAIL] no-fetch seed %s: %s", seed.url or seed.business_name, exc)
                failed += 1
                _emit_progress(
                    progress_callback,
                    stage="no_fetch",
                    current=total,
                    total=total_seeds,
                    ok=ok,
                    failed=failed,
                    cost_usd=total_cost,
                    seed_url=seed.url,
                    business_name=seed.business_name,
                )

        fetcher_cm = get_fetcher()
        if fetcher_cm is None:
            logger.warning("Playwright not available; processing leads without browser fetch.")
            _run_no_fetch_batch()
            return

        try:
            fetcher = await fetcher_cm.__aenter__()
        except Exception as exc:
            logger.warning(
                "Playwright browser launch failed (%s); processing leads without browser fetch.",
                exc,
            )
            _run_no_fetch_batch()
            return

        try:
            for seed in seeds:
                total += 1
                if max_cost_usd is not None and total_cost >= max_cost_usd:
                    logger.warning(
                        "Stopping early: estimated cost $%.4f >= $%.4f",
                        total_cost,
                        max_cost_usd,
                    )
                    return

                if not seed.url:
                    try:
                        process_seed_no_fetch(connection, run_id, seed)
                    except Exception as exc:
                        logger.error("[FAIL] no-fetch seed %s: %s", seed.business_name, exc)
                    failed += 1
                    _emit_progress(
                        progress_callback,
                        stage="no_fetch",
                        current=total,
                        total=total_seeds,
                        ok=ok,
                        failed=failed,
                        cost_usd=total_cost,
                        seed_url=None,
                        business_name=seed.business_name,
                    )
                    continue

                use_adaptive = bool(
                    (adaptive is True or crawl_profile is not None or getattr(fetcher, "adaptive", False))
                    and callable(getattr(fetcher, "crawl_adaptive", None))
                )
                adaptive_profile = None
                precomputed_crawl = None
                if use_adaptive:
                    adaptive_profile = resolve_crawl_profile(crawl_profile or getattr(fetcher, "crawl_profile", None))
                    adaptive_res = await fetcher.crawl_adaptive(
                        seed.url,
                        profile=adaptive_profile,
                        business_name=seed.business_name or None,
                        no_crawl=no_crawl,
                        crawler=crawler,
                    )
                    fetch = adaptive_res.home_fetch
                    precomputed_crawl = adaptive_res.crawl
                    logger.info(
                        "Adaptive crawl %s: profile=%s class=%s engines=%s stop=%s quality=%s",
                        seed.url,
                        adaptive_res.trace.crawl_profile,
                        adaptive_res.trace.website_classification,
                        ",".join(adaptive_res.trace.engines_used) or "none",
                        adaptive_res.trace.stop_reason,
                        adaptive_res.trace.outcome_quality,
                    )
                else:
                    fetch = await fetcher.fetch(seed.url)

                (
                    fingerprint,
                    override,
                    crawl,
                    seo_audit,
                    seo_text,
                    visual_audit,
                    visual_text,
                ) = await run_audits_for_seed(
                    fetcher,
                    crawler,
                    logger,
                    seed,
                    fetch,
                    no_crawl=no_crawl,
                    precomputed_crawl=precomputed_crawl,
                    allow_visual_audit=(adaptive_profile.allow_visual_audit if adaptive_profile is not None else None),
                )

                if (adaptive_profile is not None and not adaptive_profile.allow_llm_extraction) or settings_module.LLM_PROVIDER in {"", "none"}:
                    extracted = build_deterministic_extraction(
                        seed,
                        fetch,
                        crawl,
                        fingerprint=fingerprint,
                        override=override,
                    )
                elif crawl is not None and crawl.ok and crawl.merged_text.strip():
                    logger.info(
                        "Sending merged content (%d chars, %d pages) to LLM for %s",
                        len(crawl.merged_text),
                        len(crawl.pages),
                        seed.url,
                    )
                    extracted = extract_from_crawl(
                        seed,
                        crawl,
                        fingerprint=fingerprint,
                        detected_seo_text=seo_text,
                        detected_visual_text=visual_text,
                    )
                else:
                    logger.info(
                        "Crawl produced no usable content for %s; using homepage only",
                        seed.url,
                    )
                    extracted = extract_from_fetch(
                        seed,
                        fetch,
                        fingerprint=fingerprint,
                        detected_seo_text=seo_text,
                        detected_visual_text=visual_text,
                    )

                inference_failed = bool(fetch.success and is_inference_failure(extracted))
                if inference_failed:
                    prior_usage = extracted.get("_usage")
                    extracted = build_deterministic_extraction(seed, fetch, crawl, fingerprint=fingerprint, override=override)
                    if prior_usage is not None:
                        extracted["_usage"] = prior_usage

                if override:
                    extracted["platform"] = override

                lead = build_crawled_lead(run_id, seed, fetch, crawl, extracted)
                incomplete = (not fetch.success or bool(getattr(fetch, "partial", False)) or
                              (crawl is not None and (not crawl.ok or
                               bool(getattr(getattr(crawl, "metadata", None), "failed_pages", 0)))))
                preserve_existing = ((inference_failed or incomplete) and
                                     find_business(connection, lead) is not None)
                try:
                    if not preserve_existing:
                        with connection:
                            key = upsert_lead(connection, lead, commit=False)
                            lead_id = get_lead_id_by_business_id(connection, key)
                            if lead_id is None:
                                raise RuntimeError("Published lead could not be located")
                            if fetch.success and not getattr(fetch, "partial", False):
                                from src.storage.evidence import observations_from_crawl, observations_from_fetch, record_sqlite
                                observations = (observations_from_crawl(crawl, fingerprint)
                                                if crawl is not None and crawl.ok else
                                                observations_from_fetch(fetch, fingerprint))
                                record_sqlite(connection, lead_id, observations)
                            stored = dict(connection.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone())
                            lead_score, opportunity_report = score_publication(
                                stored, fetch, crawl, extracted, fingerprint, seo_audit, visual_audit)
                            persist_derived_intelligence(
                                connection, logger, seed.url, fingerprint=fingerprint,
                                seo_audit=seo_audit, visual_audit=visual_audit,
                                lead_score=lead_score, opportunity_report=opportunity_report,
                                lead_id=lead_id, commit=False, strict=True,
                            )
                    if lead.extraction_success:
                        ok += 1
                    else:
                        failed += 1
                except Exception as exc:
                    failed += 1
                    logger.error("[FAIL] upsert %s: %s", seed.url, exc)

                usage = extracted.get("_usage")
                cost = estimate_cost(usage) if usage is not None else None
                if cost is not None:
                    total_cost += cost.total_cost_usd

                _emit_progress(
                    progress_callback,
                    stage="crawl",
                    current=total,
                    total=total_seeds,
                    ok=ok,
                    failed=failed,
                    cost_usd=total_cost,
                    seed_url=seed.url,
                    business_name=lead.business_name,
                )
                if total % 10 == 0:
                    logger.info(
                        "Processed %d/%d (ok=%d, failed=%d, cost=$%.4f)",
                        total,
                        total_seeds,
                        ok,
                        failed,
                        total_cost,
                    )
        finally:
            await fetcher_cm.__aexit__(None, None, None)

    asyncio.run(_async_run())
    logger.info(
        "Finished URLs=%d ok=%d failed=%d estimated_cost=$%.4f",
        total,
        ok,
        failed,
        total_cost,
    )
    return RunStats(
        total_urls_processed=total,
        successful_extractions=ok,
        failed_extractions=failed,
        total_cost_usd=round(float(total_cost), 6),
    )


def index_run_leads(
    logger: logging.Logger,
    run_id: int,
    *,
    rebuild: bool = False,
    db_path: Path = DB_PATH,
) -> None:
    """Incrementally update the local semantic search index for a pipeline run."""
    try:
        config = search_config_from_settings(settings_module)
        if not config.enabled:
            logger.info("Search indexing disabled (SEARCH_ENABLED=0); skipping")
            return
        service = SearchService(db_path, config=config)
        stats = service.rebuild_index() if rebuild else service.index_run(run_id)
        logger.info(
            "Search index for run %s: %d indexed, %d skipped (of %d) via %s",
            run_id,
            stats.indexed,
            stats.skipped,
            stats.total,
            service.embedder.name,
        )
    except Exception as exc:
        logger.debug("Search indexing failed for run %s: %s", run_id, exc)


def rebuild_search_index(logger: logging.Logger, *, db_path: Path = DB_PATH) -> Any:
    """Rebuild the entire search index (all leads in the database)."""
    config = search_config_from_settings(settings_module)
    if not config.enabled:
        logger.info("Search indexing disabled (SEARCH_ENABLED=0); skipping")
        from src.search.search_service import IndexStats

        return IndexStats(total=0, indexed=0, skipped=0)
    return SearchService(db_path, config=config).rebuild_index()


def run_pipeline(
    connection: sqlite3.Connection,
    logger: logging.Logger,
    seeds: list[SeedRow],
    *,
    max_cost_usd: Optional[float] = None,
    min_score_export: int = 30,
    no_crawl: bool = False,
    no_enrichment: bool = False,
    no_index: bool = False,
    rebuild_index: bool = False,
    export_dir: Optional[Path] = None,
    artifact_store: Optional[ArtifactStore] = None,
    progress_callback: Optional[ProgressCallback] = None,
    db_path: Path = DB_PATH,
    skip_enrichment: bool = False,
    enrichment_config_loader: Optional[Callable[[Any], Any]] = None,
    enrichment_runner: Optional[Callable[..., tuple[list[SeedRow], Any]]] = None,
    fetcher_factory: Optional[Callable[[], Any]] = None,
    crawler: Optional[FocusedCrawler] = None,
    crawl_profile: Optional[str | CrawlProfileName] = None,
    adaptive: Optional[bool] = None,
) -> PipelineResult:
    """Execute the full lead pipeline for ``seeds`` and return ``PipelineResult``."""
    if max_cost_usd is not None:
        pricing = pricing_config()
        if not pricing.enabled:
            raise SystemExit(
                "--max-cost-usd was set, but pricing is not configured. "
                "Set OPENAI_INPUT_COST_PER_1K and/or OPENAI_OUTPUT_COST_PER_1K "
                "(OpenRouter free models are zero-cost by default, so a cost "
                "cap needs explicit per-1K prices)."
            )
        logger.info(
            "Cost stop enabled at $%.4f (prices: input=$%.6f/1K, output=$%.6f/1K)",
            float(max_cost_usd),
            pricing.input_cost_per_1k,
            pricing.output_cost_per_1k,
        )

    run_id = start_run(connection)
    if not skip_enrichment:
        _emit_progress(
            progress_callback,
            stage="enrichment",
            current=0,
            total=len(seeds),
            ok=0,
            failed=0,
            cost_usd=0.0,
            message="Running website enrichment",
        )
        seeds = enrich_seeds_pass(
            connection,
            logger,
            seeds,
            no_crawl=no_crawl,
            no_enrichment=no_enrichment,
            config_loader=enrichment_config_loader,
            runner=enrichment_runner,
        )

    stats = run_seeds(
        connection,
        logger,
        run_id,
        seeds,
        max_cost_usd=max_cost_usd,
        crawler=crawler if crawler is not None else make_crawler(),
        no_crawl=no_crawl,
        progress_callback=progress_callback,
        fetcher_factory=fetcher_factory,
        crawl_profile=crawl_profile,
        adaptive=adaptive,
    )
    update_run_stats(connection, run_id, stats)
    complete_run(connection, run_id)

    _emit_progress(
        progress_callback,
        stage="export",
        current=stats.total_urls_processed,
        total=len(seeds),
        ok=stats.successful_extractions,
        failed=stats.failed_extractions,
        cost_usd=stats.total_cost_usd,
        message="Exporting CSV",
    )
    export_path = export_csv_for_run(
        connection,
        run_id=run_id,
        min_score=min_score_export,
        output_dir=export_dir,
        artifact_store=artifact_store,
    )
    logger.info("Run %s complete. Export: %s", run_id, export_path)

    if not no_index:
        _emit_progress(
            progress_callback,
            stage="index",
            current=stats.total_urls_processed,
            total=len(seeds),
            ok=stats.successful_extractions,
            failed=stats.failed_extractions,
            cost_usd=stats.total_cost_usd,
            message="Indexing search documents",
        )
        index_run_leads(logger, run_id, rebuild=rebuild_index, db_path=db_path)

    _emit_progress(
        progress_callback,
        stage="complete",
        current=stats.total_urls_processed,
        total=len(seeds),
        ok=stats.successful_extractions,
        failed=stats.failed_extractions,
        cost_usd=stats.total_cost_usd,
        message="Run complete",
    )
    return PipelineResult(
        run_id=run_id,
        total=stats.total_urls_processed,
        ok=stats.successful_extractions,
        failed=stats.failed_extractions,
        cost_usd=stats.total_cost_usd,
        seeds=len(seeds),
        export_path=export_path,
    )


def run_discovery_pipeline(
    *,
    category: str,
    location: str,
    limit: int = 50,
    max_cost_usd: Optional[float] = None,
    min_score_export: int = 30,
    provider: str = "osm",
    db_path: Path = DB_PATH,
    progress_callback: Optional[ProgressCallback] = None,
    artifact_store: Optional[ArtifactStore] = None,
) -> dict[str, Any]:
    """Run discovery + scrape + extract + score pipeline inline."""
    logger = logging.getLogger("lead.dashboard")
    queries = [DiscoveryQuery(category=category, location=location)]
    _emit_progress(
        progress_callback,
        stage="discovery",
        current=0,
        total=int(limit),
        ok=0,
        failed=0,
        cost_usd=0.0,
        message=f"Discovering {category} in {location}",
    )
    discovered_seeds = discover_to_seeds(queries, provider=provider, limit=int(limit))[
        : max(0, int(limit))
    ]
    logger.info("Discovered %d seeds via provider '%s'", len(discovered_seeds), provider)

    if not discovered_seeds:
        return {"total": 0, "ok": 0, "failed": 0, "cost": 0.0, "seeds": 0}

    connection = connect(db_path)
    try:
        init_db(connection)
        result = run_pipeline(
            connection,
            logger,
            discovered_seeds,
            max_cost_usd=max_cost_usd,
            min_score_export=min_score_export,
            no_index=True,
            skip_enrichment=True,
            progress_callback=progress_callback,
            artifact_store=artifact_store,
            db_path=db_path,
        )
        return {
            "total": result.total,
            "ok": result.ok,
            "failed": result.failed,
            "cost": result.cost_usd,
            "seeds": result.seeds,
            "run_id": result.run_id,
            "export": str(result.export_path),
        }
    finally:
        connection.close()


def load_failed_seeds_from_db(connection: sqlite3.Connection, *, limit: int) -> list[SeedRow]:
    """Load previously-failed leads from the DB as seeds for a re-run."""
    rows = connection.execute(
        """
        SELECT business_id, business_name, category, website_url AS url, city, state, address, postal_code, country, osm_id, osm_type
        FROM leads
        WHERE (extraction_success = 0 OR last_error IS NOT NULL)
          AND website_url IS NOT NULL
        ORDER BY extracted_at DESC
        LIMIT ?
        """,
        (int(limit),),
    ).fetchall()
    return [
        SeedRow(
            business_id=row["business_id"], address=row["address"], postal_code=row["postal_code"],
            country=row["country"], osm_id=row["osm_id"], osm_type=row["osm_type"],
            business_name=row["business_name"] or "",
            category=row["category"] or "",
            url=row["url"],
            city=row["city"] or "",
            state=row["state"] or "",
        )
        for row in rows
    ]

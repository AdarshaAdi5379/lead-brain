from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

try:
    from dotenv import load_dotenv  # type: ignore
except Exception:  # pragma: no cover
    load_dotenv = None  # type: ignore

from src.discovery.cache import clear_discovery_cache
from src.discovery.discovery import (
    DiscoveryQuery,
    discover_to_seeds,
    load_discovery_queries_csv,
)
from src.enrichment.config import from_settings as enrichment_config_from_settings
from src.enrichment.service import run_enrichment
from src.scraping.focused_crawler import FocusedCrawler
from src.scraping.page_cache import PageCache
from src.services.export_service import (
    EXPORT_COLUMNS,
    export_csv_for_run as _service_export_csv_for_run,
    sanitize_csv_cell as _sanitize_csv_cell,
)
from src.services.pipeline_service import (
    _maybe_playwright_fetcher,
    audit_site_for_seed as _audit_site_for_seed,
    build_contact_fields as _build_contact_fields,
    crawl_summary as _crawl_summary,
    enrich_seeds_pass as _service_enrich_seeds_pass,
    extract_from_crawl as _extract_from_crawl,
    extract_from_fetch as _extract_from_fetch,
    fallback_lead_score as _fallback_lead_score,
    fingerprint_fetch as _fingerprint,
    index_run_leads as _index_run_leads,
    load_failed_seeds_from_db as _load_failed_seeds_from_db,
    make_crawler as _make_crawler,
    platform_override as _platform_override,
    process_seed_no_fetch as _process_seed_no_fetch,
    rebuild_search_index as _rebuild_search_index,
    run_discovery_pipeline,
    run_pipeline as _service_run_pipeline,
    run_seeds as _service_run_seeds,
    tech_banner as _tech_banner,
    visual_page_context as _visual_page_context,
)
from src.settings import CRAWL_CACHE_DIR, CRAWL_CACHE_FILE, DB_PATH
from src.storage.db import connect, init_db
from src.url_loader import SeedRow, load_seed_csv

__all__ = [
    "EXPORT_COLUMNS",
    "main",
    "run_discovery_pipeline",
]


def main() -> None:
    if load_dotenv is not None:
        load_dotenv()

    parser = _build_parser()
    args = parser.parse_args()

    if args.limit <= 0:
        raise SystemExit("--limit must be > 0")
    if args.limit > 1000:
        raise SystemExit("--limit is capped at 1000 for safety (v1)")
    if args.max_cost_usd is not None and args.max_cost_usd <= 0:
        raise SystemExit("--max-cost-usd must be > 0")

    logger = _setup_logging(args.log_file)
    logger.info("Starting run")

    if args.refresh_scores:
        from src.search.search_service import SearchService
        from src.services.refresh import refresh_workspace
        if args.input or args.discover or args.only_failed:
            parser.error("--refresh-scores runs separately from crawling")
        stats = refresh_workspace(SearchService(DB_PATH))
        logger.info("Refreshed scores and search for %d leads", stats.indexed)
        return

    if args.clear_cache:
        cleared = clear_discovery_cache()
        logger.info("Cleared discovery cache files: %d", cleared)
        if not args.discover and not args.input and not args.only_failed:
            logger.info("Cache cleared; nothing else to do.")
            return 0  # type: ignore[return-value]

    if args.clear_crawl_cache:
        logger.info(
            "Cleared crawl page cache entries: %d",
            PageCache(CRAWL_CACHE_DIR, CRAWL_CACHE_FILE).clear(),
        )

    if args.rebuild_index and not (args.discover or args.input or args.only_failed):
        stats = _rebuild_search_index(logger)
        logger.info(
            "Search index rebuilt: %d indexed, %d skipped (of %d)",
            stats.indexed,
            stats.skipped,
            stats.total,
        )
        logger.info("Run complete.")
        return

    if args.discover:
        if args.provider == "google":
            logger.warning(
                "Google Places provider is deprecated and requires a paid "
                "GOOGLE_MAPS_API_KEY. Prefer the default 'osm' provider."
            )
        queries = _resolve_discovery_queries(args)
        logger.info("Discovery queries: %d", len(queries))
        for q in queries:
            logger.info("  Discover: %s in %s", q.category, q.location)

        discovered_seeds = discover_to_seeds(
            queries, provider=args.provider, limit=int(args.limit)
        )[: max(0, int(args.limit))]
        logger.info("Discovered seeds: %d", len(discovered_seeds))

        _process_seeds_through_pipeline(
            connection=connect(DB_PATH),
            logger=logger,
            seeds=discovered_seeds,
            args=args,
        )
    elif args.only_failed:
        connection = connect(DB_PATH)
        try:
            init_db(connection)
            seeds = _load_failed_seeds_from_db(connection, limit=int(args.limit))
            logger.info("Failed leads loaded from DB: %d", len(seeds))
            _run_pipeline(connection, logger, seeds, args)
        finally:
            connection.close()
    else:
        if not args.input:
            raise SystemExit("--input is required in CSV mode (or use --discover)")
        input_path = Path(args.input)
        logger.info("Seed CSV: %s", input_path)
        connection = connect(DB_PATH)
        try:
            init_db(connection)
            seeds = load_seed_csv(input_path)[: max(0, int(args.limit))]
            logger.info("Seed rows (after limit): %d", len(seeds))
            _run_pipeline(connection, logger, seeds, args)
        finally:
            connection.close()

    logger.info("Run complete.")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        epilog="This product includes software developed by UncleCode (https://x.com/unclecode) as part of the Crawl4AI project (https://github.com/unclecode/crawl4ai).",
        description="Second Brain Lead Finder (v1)")

    discovery_group = parser.add_argument_group("discovery mode")
    discovery_group.add_argument(
        "--discover",
        action="store_true",
        help="Enable Google Places discovery mode (discover leads automatically)",
    )
    discovery_group.add_argument(
        "--discover-queries",
        default=None,
        help="CSV file with discovery queries (columns: category, location)",
    )
    discovery_group.add_argument(
        "--category",
        default=None,
        help="Business category for inline discovery (e.g. 'plumber')",
    )
    discovery_group.add_argument(
        "--location",
        default=None,
        help="Location for inline discovery (e.g. 'Austin, TX')",
    )
    discovery_group.add_argument(
        "--provider",
        default="osm",
        choices=["osm", "overture", "google"],
        help="Discovery source: 'osm' (OpenStreetMap, free, no key), "
        "'overture' (Overture Maps Places via DuckDB, free, no key), or "
        "'google' (deprecated, requires GOOGLE_MAPS_API_KEY). Default: osm",
    )
    discovery_group.add_argument(
        "--clear-cache",
        action="store_true",
        help="Clear the local discovery cache (geocode + Overpass responses)",
    )

    parser.add_argument("--input", default=None, help="Seed CSV path")
    parser.add_argument("--min-score-export", type=int, default=30)
    parser.add_argument("--limit", type=int, default=200)
    parser.add_argument("--max-cost-usd", type=float, default=None)
    parser.add_argument(
        "--only-failed",
        action="store_true",
        help="Ignore input CSV URLs and re-run extraction for failed leads already in the DB",
    )
    parser.add_argument(
        "--log-file",
        default="auto",
        help="Log file path, 'auto' for logs/run_<timestamp>.log, or 'none' to disable",
    )
    parser.add_argument(
        "--no-crawl",
        action="store_true",
        help="Disable focused multi-page crawling; only audit the homepage (v1 behaviour)",
    )
    parser.add_argument(
        "--clear-crawl-cache",
        action="store_true",
        help="Clear the persisted page cache used by the focused crawler",
    )
    parser.add_argument(
        "--refresh-scores", action="store_true",
        help="Refresh local scores, opportunities and search from stored evidence",
    )
    parser.add_argument(
        "--rebuild-index",
        action="store_true",
        help="Rebuild the full local semantic search index (after processing, "
        "or standalone when no pipeline mode is given)",
    )
    parser.add_argument(
        "--no-index",
        action="store_true",
        help="Skip incremental search indexing for this run",
    )
    parser.add_argument(
        "--no-enrichment",
        action="store_true",
        help="Skip website enrichment for leads without a website URL "
        "(also skipped automatically with --no-crawl)",
    )
    parser.add_argument(
        "--adaptive",
        action="store_true",
        help="Enable opt-in Phase 7 adaptive multi-engine crawling",
    )
    parser.add_argument(
        "--crawl-profile",
        choices=["fast", "balanced", "deep"],
        default=None,
        help="Optional adaptive crawl profile (fast, balanced, deep); implies --adaptive",
    )
    return parser


def _enrich_seeds_pass(connection, logger, seeds: list[SeedRow], args) -> list[SeedRow]:
    return _service_enrich_seeds_pass(
        connection,
        logger,
        seeds,
        no_crawl=bool(getattr(args, "no_crawl", False)),
        no_enrichment=bool(getattr(args, "no_enrichment", False)),
        config_loader=enrichment_config_from_settings,
        runner=run_enrichment,
    )


def _run_seeds(
    connection,
    logger: logging.Logger,
    run_id: int,
    seeds: list[SeedRow],
    *,
    max_cost_usd: Optional[float],
    crawler: Optional[FocusedCrawler] = None,
    no_crawl: bool = False,
):
    return _service_run_seeds(
        connection,
        logger,
        run_id,
        seeds,
        max_cost_usd=max_cost_usd,
        crawler=crawler,
        no_crawl=no_crawl,
        fetcher_factory=_maybe_playwright_fetcher,
    )


def _run_pipeline(connection, logger, seeds: list[SeedRow], args) -> None:
    crawl_profile = getattr(args, "crawl_profile", None)
    adaptive = bool(getattr(args, "adaptive", False)) or crawl_profile is not None
    _service_run_pipeline(
        connection,
        logger,
        seeds,
        max_cost_usd=args.max_cost_usd,
        min_score_export=args.min_score_export,
        no_crawl=bool(args.no_crawl),
        no_enrichment=bool(args.no_enrichment),
        no_index=bool(args.no_index),
        rebuild_index=bool(args.rebuild_index),
        enrichment_config_loader=enrichment_config_from_settings,
        enrichment_runner=run_enrichment,
        fetcher_factory=(
            None
            if adaptive
            else _maybe_playwright_fetcher
        ),
        crawl_profile=crawl_profile,
        adaptive=True if adaptive else None,
    )


def _process_seeds_through_pipeline(connection, logger, seeds, args) -> None:
    try:
        init_db(connection)
        _run_pipeline(connection, logger, seeds, args)
    finally:
        connection.close()


def _export_csv_for_run(connection, *, run_id: int, min_score: int) -> Path:
    return _service_export_csv_for_run(connection, run_id=run_id, min_score=min_score)


def _resolve_discovery_queries(args) -> list[DiscoveryQuery]:
    if args.discover_queries:
        path = Path(args.discover_queries)
        return load_discovery_queries_csv(path)
    if args.category and args.location:
        return [DiscoveryQuery(category=args.category, location=args.location)]
    raise SystemExit(
        "Discovery mode requires either --discover-queries <csv> or "
        "--category <cat> --location <loc>."
    )


def _setup_logging(log_file: str) -> logging.Logger:
    logger = logging.getLogger("lead")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")

    sh = logging.StreamHandler(stream=sys.stdout)
    sh.setLevel(logging.INFO)
    sh.setFormatter(formatter)
    logger.addHandler(sh)

    log_file_clean = (log_file or "").strip().lower()
    if log_file_clean and log_file_clean != "none":
        if log_file_clean == "auto":
            logs_dir = Path("logs")
            logs_dir.mkdir(parents=True, exist_ok=True)
            path = logs_dir / f"run_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
        else:
            path = Path(log_file)
            path.parent.mkdir(parents=True, exist_ok=True)

        fh = logging.FileHandler(path, encoding="utf-8")
        fh.setLevel(logging.INFO)
        fh.setFormatter(formatter)
        logger.addHandler(fh)
        logger.info("Logging to %s", path)

    return logger


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)

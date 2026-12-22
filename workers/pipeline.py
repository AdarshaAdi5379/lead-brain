from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Optional

from src import settings as settings_module
from src.billing.plans import get_plan_quota
from src.costing import estimate_cost
from src.discovery.base import ProviderError
from src.discovery.discovery import DiscoveryQuery, discover_to_seeds
from src.discovery.relevance import website_matches_business
from src.enrichment.search import SearchClient
from src.enrichment.verifier import PageVerification
from src.net.url_guard import Resolver, UnsafeUrlError, validate_public_http_url
from src.observability import capture_exception, log_structured
from src.scraping.browser_fetch import PlaywrightFetcher
from src.scraping.crawl_profile import resolve_crawl_profile
from src.scraping.engine_contract import FailureKind
from src.scraping.engine_router import EngineUnavailableError
from src.scraping.focused_crawler import FocusedCrawler
from src.scraping.site_classifier import detect_parked_or_retired_site
from src.search.config import from_settings as search_config_from_settings
from src.search.search_service import SearchService
from src.services.seed_processor import (
    build_cost_guarded_extraction,
    build_deterministic_extraction,
    is_inference_failure,
    build_no_fetch_lead,
    extract_from_crawl,
    extract_from_fetch,
    platform_override,
    run_audits_for_seed,
    build_crawled_lead,
    score_publication,
)
from src.storage.artifacts import ArtifactStore, artifact_store_from_settings
from src.storage.artifact_lifecycle import PostgresArtifactLifecycle
from src.storage.factory import RepositoryBundle, create_repositories
from src.storage.job_seeds import LostSeedClaim, PostgresJobSeedRepository, seed_key
from src.storage.runs import RunStats
from src.url_loader import SeedRow
from src.visual.config import VisualConfig, from_settings as visual_config_from_settings
from workers.config import WorkerSettings
from workers.credits import (
    InsufficientCreditsError,
    TransientWorkerError,
    reconcile_job_credits,
    reserve_job_credits,
)
from workers.events import JobEventPublisher
from workers.screenshots import upload_visual_screenshots

_LOGGER = logging.getLogger("lead.worker")


@asynccontextmanager
async def _checked_fetcher(runtime: "WorkerRuntime"):
    """Treat isolated crawler startup loss as retryable before claiming work."""
    manager = runtime.make_fetcher()
    try:
        fetcher = await manager.__aenter__()
    except (OSError, ConnectionError, TimeoutError, RuntimeError, EngineUnavailableError) as exc:
        raise TransientWorkerError("Crawler service unavailable at startup") from exc
    try:
        yield fetcher
    except BaseException:
        await manager.__aexit__(*sys.exc_info())
        raise
    else:
        await manager.__aexit__(None, None, None)


@dataclass
class WorkerRuntime:
    """Shared container for worker task execution (live or test-injected)."""

    settings: WorkerSettings
    repositories: RepositoryBundle
    artifact_store: ArtifactStore
    publisher: JobEventPublisher
    browser_semaphore: asyncio.Semaphore
    fetcher_factory: Optional[Callable[[], Any]] = None
    crawler_factory: Optional[Callable[[int], FocusedCrawler]] = None
    url_resolver: Optional[Resolver] = None
    discovery_fn: Optional[Callable[..., list[SeedRow]]] = None
    enrichment_search: Optional[SearchClient] = None
    enrichment_fetcher: Optional[Callable[[str], PageVerification]] = None
    search_factory: Optional[Callable[[str], SearchService]] = None
    continuation_enqueuer: Optional[Callable[..., Awaitable[Any]]] = None

    @classmethod
    def from_settings(
        cls,
        settings: Optional[WorkerSettings] = None,
        *,
        repositories: Optional[RepositoryBundle] = None,
        artifact_store: Optional[ArtifactStore] = None,
        redis_client: Optional[Any] = None,
        mirror_events: Optional[dict[str, list[dict[str, Any]]]] = None,
        continuation_enqueuer: Optional[Callable[..., Awaitable[Any]]] = None,
    ) -> "WorkerRuntime":
        cfg = settings or WorkerSettings.from_env()
        repos = repositories or create_repositories(
            db_path=cfg.db_path, database_url=cfg.database_url
        )
        store = artifact_store or artifact_store_from_settings()
        return cls(
            settings=cfg,
            repositories=repos,
            artifact_store=store,
            publisher=JobEventPublisher(
                repos.jobs, redis_client=redis_client, mirror_store=mirror_events
            ),
            browser_semaphore=asyncio.Semaphore(max(1, cfg.max_concurrent_browsers)),
            continuation_enqueuer=continuation_enqueuer,
        )

    def make_fetcher(self) -> Any:
        if self.fetcher_factory is not None:
            return self.fetcher_factory()
        from src.scraping.engine_router import UniversalFetcher
        return UniversalFetcher(context_semaphore=self.browser_semaphore, resolver=self.url_resolver)

    def make_crawler(self, max_pages: int) -> FocusedCrawler:
        if self.crawler_factory is not None:
            return self.crawler_factory(max_pages)
        return FocusedCrawler(max_pages=max_pages)

    def make_search_service(self, workspace_id: str) -> SearchService:
        if self.search_factory is not None:
            return self.search_factory(workspace_id)
        cfg = search_config_from_settings(settings_module)
        if self.repositories.backend == "postgres":
            return SearchService(
                pg_engine=self.repositories.engine,
                workspace_id=workspace_id,
                pg_dimensions=self.settings.pgvector_dimensions,
                config=cfg,
            )
        return SearchService(db_path=self.settings.db_path, config=cfg, workspace_id=workspace_id)


def seeds_from_crawl_params(params: dict[str, Any]) -> list[SeedRow]:
    """Build ``SeedRow`` instances from queued ``crawl_urls`` job parameters."""
    raw_seeds = params.get("seeds")
    if isinstance(raw_seeds, list) and raw_seeds:
        rows: list[SeedRow] = []
        for item in raw_seeds:
            if not isinstance(item, dict):
                continue
            rows.append(
                SeedRow(
                    url=item.get("url") or None,
                    business_name=str(item.get("business_name") or ""),
                    category=str(item.get("category") or ""),
                    city=str(item.get("city") or ""),
                    state=str(item.get("state") or ""),
                    address=item.get("address"), postal_code=item.get("postal_code"),
                    country=item.get("country"), osm_id=item.get("osm_id"), osm_type=item.get("osm_type"),
                    phone=item.get("phone") or None,
                    email=item.get("email") or None,
                    url_error=item.get("url_error") or None,
                )
            )
        return rows
    return [
        SeedRow(url=str(u).strip(), business_name="", category="", city="", state="")
        for u in (params.get("urls") or [])
        if str(u).strip()
    ]


def validate_worker_url(
    url: str, *, resolver: Optional[Resolver]
) -> tuple[bool, Optional[str]]:
    try:
        validate_public_http_url(url, resolver=resolver, resolve_dns=True)
    except UnsafeUrlError as exc:
        return False, str(exc)
    return True, None


def _has_safe_seeds(seeds: list[SeedRow], resolver: Optional[Resolver]) -> bool:
    return any(
        seed.url and not seed.url_error and validate_worker_url(seed.url, resolver=resolver)[0]
        for seed in seeds
    )


def _persist_intelligence_repo(
    runtime: WorkerRuntime,
    workspace_id: str,
    seed_url: str,
    *,
    fingerprint: Any,
    seo_audit: Any,
    visual_audit: Any,
    lead_score: Any,
    opportunity_report: Any,
    prepared_visual: Optional[dict[str, Any]] = None,
    lead_key: str,
) -> Optional[int]:
    leads_repo = runtime.repositories.leads
    lead_id = leads_repo.get_lead_id_by_business_id(workspace_id, lead_key)
    if lead_id is None:
        raise RuntimeError("Published business could not be located")
    leads_repo.replace_detections(workspace_id, lead_id, list(fingerprint.detections) if fingerprint else [])
    if seo_audit is not None:
        seo_dict = seo_audit.to_dict()
        seo_pages = list(seo_dict.pop("pages", []))
        leads_repo.replace_seo_audit(workspace_id, lead_id, seo_dict, seo_pages)
    if visual_audit is not None:
        vis_dict = prepared_visual if prepared_visual is not None else upload_visual_screenshots(
            visual_audit.to_dict(),
            workspace_id=workspace_id,
            lead_url=seed_url,
            artifact_store=runtime.artifact_store,
        )
        vis_pages = list(vis_dict.pop("pages", []))
        leads_repo.replace_visual_audit(workspace_id, lead_id, vis_dict, vis_pages)
    if lead_score is not None:
        leads_repo.replace_score(workspace_id, lead_id, lead_score)
    if opportunity_report is not None:
        leads_repo.replace_opportunities(workspace_id, lead_id, opportunity_report)
    return lead_id


def _persist_failed_seed_row(
    runtime: WorkerRuntime,
    workspace_id: str,
    run_id: int,
    seed: SeedRow,
    *,
    reason: str,
) -> Optional[int]:
    rejected = replace(seed, url_error=reason)
    lead = build_no_fetch_lead(rejected, run_id=run_id)
    from contextlib import nullcontext
    from src.storage.sqlite_repo import SqliteLeadRepository
    repo = runtime.repositories.leads
    with repo.publication() if isinstance(repo, SqliteLeadRepository) else nullcontext():
        business_id = repo.upsert_lead(workspace_id, lead)
        lead_id = repo.get_lead_id_by_business_id(workspace_id, business_id)
        if lead_id is None:
            raise RuntimeError("Missing business after no-fetch upsert")
        if seed.qualification_evidence:
            repo.record_observations(workspace_id, lead_id, seed.qualification_evidence)
        from src.website_status import website_status
        stored = repo.get_lead(workspace_id, lead_id)
        lead_score, _ = score_publication(dict(stored, website_confidence=website_status(stored, seed.qualification_evidence)))
        repo.replace_score(workspace_id, lead_id, lead_score)
    return lead_id


def _build_temp_visual_config(tmp_dir: str) -> VisualConfig:
    base = visual_config_from_settings(settings_module)
    return replace(base, screenshot_dir=tmp_dir, recapture=True)


def _sanitized_audit_failure_reason(fetch: Any) -> str:
    """Return a short, sanitized audit status explaining why a website was not audited."""
    if fetch is None:
        return "Website audit unavailable"
    err = str(getattr(fetch, "error", None) or "").strip()
    fk = getattr(fetch, "failure_kind", None)
    status = getattr(fetch, "status", None)
    lowered = err.lower()

    if "appears unrelated" in lowered or "does not match business" in lowered:
        return err[:160]
    if any(tok in lowered for tok in ("parked", "for sale", "retired google", "disconnected wix", "expired", "suspended")):
        return err[:160]
    if fk == FailureKind.POLICY_DENIED:
        if "dns" in lowered or "egress gateway denied" in lowered:
            return "Website unreachable (DNS or destination unavailable)"
        return "Website URL rejected by security policy"
    if fk == FailureKind.ACCESS_DENIED or status in {401, 403, 429, 451, 465}:
        code = f" (HTTP {status})" if status else ""
        return f"Website access restricted{code}"
    if status in {404, 410}:
        return f"Website not found (HTTP {status})"
    if fk == FailureKind.LIMIT_EXCEEDED:
        return "Website exceeded crawl size or redirect limits"
    if fk == FailureKind.TIMEOUT:
        return "Website timed out during audit"
    return "Website audit unavailable"


def _is_terminal_fetch_failure(fetch: Any) -> bool:
    """Whether a failed homepage fetch is deterministic/terminal rather than transient."""
    fk = getattr(fetch, "failure_kind", None)
    status = getattr(fetch, "status", None)
    err = str(getattr(fetch, "error", None) or "").lower()
    if "lifetime transfer budget exhausted" in err or "crawler service unavailable" in err:
        return False
    if fk in {FailureKind.ACCESS_DENIED, FailureKind.POLICY_DENIED, FailureKind.LIMIT_EXCEEDED, FailureKind.MALFORMED}:
        return True
    if status in {400, 401, 403, 404, 405, 410, 451, 465}:
        return True
    if any(tok in err for tok in ("parked", "for sale", "retired google", "disconnected wix", "appears unrelated", "does not match business")):
        return True
    return False


async def _process_one_seed(
    runtime: WorkerRuntime,
    *,
    workspace_id: str,
    run_id: int,
    seed: SeedRow,
    fetcher: Any,
    crawler: FocusedCrawler,
    db_lock: asyncio.Lock,
    llm_model: Optional[str] = None,
    llm_budget_exhausted: Optional[Callable[[], bool]] = None,
    publish: Optional[Callable[..., bool]] = None,
    checkpoint_cost: Optional[Callable[[float, int, int], bool]] = None,
    crawl_profile: Optional[str] = None,
    adaptive: Optional[bool] = None,
    failure_note: Optional[list[str]] = None,
) -> tuple[bool, bool, float, int, int, bool]:
    """Process one seed safely.

    Returns ``(extraction_ok, credit_consumed, cost_usd, in_tokens, out_tokens, llm_skipped)``.
    Raises ``TransientWorkerError`` on transient fetch/infrastructure faults.
    """
    if not seed.url or seed.url_error:
        if publish is not None and seed.business_name and not seed.url and not seed.url_error:
            def publish_offline():
                lead = build_no_fetch_lead(seed, run_id=run_id)
                existing = runtime.repositories.leads.find_business(workspace_id, lead)
                if existing:
                    if seed.qualification_evidence:
                        repo = runtime.repositories.leads
                        lead_id = repo.get_lead_id_by_business_id(workspace_id, existing)
                        repo.record_observations(workspace_id, lead_id, seed.qualification_evidence)
                        return lead_id
                    return None
                return _persist_failed_seed_row(runtime, workspace_id, run_id, seed,
                                                reason=(seed.qualification_evidence[0]["value"] if seed.qualification_evidence
                                                        else "No website URL provided"))
            publish(publish_offline, billable=False, extraction_ok=False, cost_usd=0.0,
                    input_tokens=0, output_tokens=0, llm_skipped=True)
        elif publish is None:
            async with db_lock:
                _persist_failed_seed_row(runtime, workspace_id, run_id, seed, reason=seed.url_error or "No website URL provided")
        return False, False, 0.0, 0, 0, False

    safe_ok, unsafe_reason = await asyncio.to_thread(
        validate_worker_url, seed.url, resolver=runtime.url_resolver
    )
    if not safe_ok:
        if publish is None:
            async with db_lock:
                _persist_failed_seed_row(runtime, workspace_id, run_id, seed, reason=unsafe_reason or "Unsafe URL rejected")
        return False, False, 0.0, 0, 0, False

    use_adaptive = bool(
        (adaptive is True or crawl_profile is not None or getattr(fetcher, "adaptive", False))
        and callable(getattr(fetcher, "crawl_adaptive", None))
    )
    adaptive_res = None
    adaptive_profile = None
    precomputed_crawl = None
    try:
        if use_adaptive:
            adaptive_profile = resolve_crawl_profile(crawl_profile or getattr(fetcher, "crawl_profile", None))
            checker = None
            if seed.source in {"overture", "openstreetmap"} and seed.business_name:
                def _check_site(final_url: str, html: str, text: str) -> tuple[bool, Optional[str]]:
                    return website_matches_business(
                        business_name=seed.business_name,
                        category=seed.category,
                        city=seed.city,
                        phone=seed.phone,
                        email=seed.email,
                        final_url=final_url,
                        html=html,
                        visible_text=text,
                    )
                checker = _check_site
            try:
                adaptive_res = await fetcher.crawl_adaptive(
                    seed.url,
                    profile=adaptive_profile,
                    business_name=seed.business_name or None,
                    workspace_id=workspace_id,
                    crawler=crawler,
                    business_checker=checker,
                )
            except TypeError:
                adaptive_res = await fetcher.crawl_adaptive(
                    seed.url,
                    profile=adaptive_profile,
                    business_name=seed.business_name or None,
                    workspace_id=workspace_id,
                    crawler=crawler,
                )
            fetch = adaptive_res.home_fetch
            precomputed_crawl = adaptive_res.crawl
            log_structured(
                _LOGGER,
                logging.INFO,
                "Adaptive seed crawl evaluated",
                event="worker.seed.adaptive",
                workspace_id=workspace_id,
                job_id=str(run_id),
                seed_url=seed.url,
                adaptive=adaptive_res.trace.compact_summary(),
            )
        else:
            fetch_fn = getattr(fetcher, "fetch_fast", None) or fetcher.fetch
            fetch = await fetch_fn(seed.url)
    except (TransientWorkerError, ConnectionError, TimeoutError, OSError, EngineUnavailableError) as exc:
        raise TransientWorkerError(f"Transient fetch failure for {seed.url}: {exc}") from exc

    if fetch.final_url:
        redirect_ok, redirect_reason = await asyncio.to_thread(
            validate_worker_url, fetch.final_url, resolver=runtime.url_resolver
        )
        if not redirect_ok:
            if failure_note is not None:
                failure_note.append("Website redirect rejected by security policy")
            if publish is None:
                async with db_lock:
                    _persist_failed_seed_row(runtime, workspace_id, run_id, seed, reason=redirect_reason or "Unsafe redirect target rejected")
            return False, False, 0.0, 0, 0, False

    # Reject parked/for-sale domains and clearly unrelated directory-linked websites
    # before running audits or polluting lead contacts/scores.
    if fetch.success:
        parked_reason = detect_parked_or_retired_site(
            url=seed.url,
            final_url=fetch.final_url,
            http_status=fetch.status,
            html=fetch.html,
            visible_text=fetch.text,
        )
        if parked_reason:
            fetch = replace(
                fetch,
                success=False,
                html=None,
                text=None,
                error=parked_reason,
                failure_kind=FailureKind.FETCH_FAILED,
            )
            precomputed_crawl = None
        elif seed.source in {"overture", "openstreetmap"} and seed.business_name:
            matched, mismatch_reason = website_matches_business(
                business_name=seed.business_name,
                category=seed.category,
                city=seed.city,
                phone=seed.phone,
                email=seed.email,
                final_url=fetch.final_url or seed.url,
                html=fetch.html,
                visible_text=fetch.text,
            )
            if not matched:
                _LOGGER.info("Rejected mismatched website for %r (%s): %s", seed.business_name, seed.url, mismatch_reason)
                fetch = replace(
                    fetch,
                    success=False,
                    html=None,
                    text=None,
                    error=mismatch_reason or "Listed website appears unrelated to this business",
                    failure_kind=FailureKind.FETCH_FAILED,
                )
                precomputed_crawl = None

    if publish is not None and not fetch.success and not _is_terminal_fetch_failure(fetch) and getattr(fetch, "failure_kind", None) in {
        FailureKind.UNAVAILABLE, FailureKind.TIMEOUT, FailureKind.TRANSIENT,
        FailureKind.FETCH_FAILED,
    }:
        if failure_note is not None:
            failure_note.append(_sanitized_audit_failure_reason(fetch))
        raise TransientWorkerError("Crawler transport unavailable; seed remains retryable")

    if publish is not None and not fetch.success:
        if failure_note is not None:
            failure_note.append(_sanitized_audit_failure_reason(fetch))
        return False, False, 0.0, 0, 0, False
    if publish is not None and getattr(fetch, "partial", False):
        raise TransientWorkerError("Homepage fetch incomplete; keeping the previous published intelligence")

    if publish is not None and adaptive_res is not None and adaptive_res.trace.outcome_quality == "partial" and adaptive_res.budget.exhausted_reason:
        raise TransientWorkerError("Adaptive execution budget exhausted before complete audit; preserving prior intelligence")

    with tempfile.TemporaryDirectory(prefix="lead-worker-vis-") as tmp_dir:
        visual_cfg = _build_temp_visual_config(tmp_dir)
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
            _LOGGER,
            seed,
            fetch,
            no_crawl=False,
            visual_config=visual_cfg,
            precomputed_crawl=precomputed_crawl,
            allow_visual_audit=(adaptive_profile.allow_visual_audit if adaptive_profile is not None else None),
        )
        if publish is not None and crawl is not None and getattr(getattr(crawl, "metadata", None), "failed_pages", 0):
            raise TransientWorkerError("Selected crawl pages failed; keeping the previous published intelligence")
        if publish is not None and (crawl is None or not crawl.ok or fingerprint is None or seo_audit is None):
            raise TransientWorkerError("Crawl or audit incomplete; keeping the previous published intelligence")
        if publish is not None and visual_cfg.enabled and (adaptive_profile is None or adaptive_profile.allow_visual_audit) and visual_audit is None:
            raise TransientWorkerError("Visual audit incomplete; keeping the previous published intelligence")

        skipped_budget = bool(llm_budget_exhausted and llm_budget_exhausted())
        if (crawl_profile == "fast" or (adaptive_profile is not None and not adaptive_profile.allow_llm_extraction)
                or settings_module.LLM_PROVIDER in {"", "none"}):
            extracted = build_deterministic_extraction(
                seed, fetch, crawl, fingerprint=fingerprint, override=override
            )
        elif skipped_budget:
            extracted = build_cost_guarded_extraction(
                seed, (crawl.url if crawl else None) or fetch.final_url or seed.url
            )
        elif crawl is not None and crawl.ok and crawl.merged_text.strip():
            extracted = await asyncio.to_thread(
                extract_from_crawl,
                seed,
                crawl,
                fingerprint=fingerprint,
                detected_seo_text=seo_text,
                detected_visual_text=visual_text,
                model_primary=llm_model,
            )
        else:
            extracted = await asyncio.to_thread(
                extract_from_fetch,
                seed,
                fetch,
                fingerprint=fingerprint,
                detected_seo_text=seo_text,
                detected_visual_text=visual_text,
                model_primary=llm_model,
            )

        inference_failed = bool(fetch.success and not skipped_budget and is_inference_failure(extracted))
        if inference_failed:
            prior_usage = extracted.get("_usage")
            extracted = build_deterministic_extraction(seed, fetch, crawl, fingerprint=fingerprint, override=override)
            if prior_usage is not None:
                extracted["_usage"] = prior_usage

        if override:
            extracted["platform"] = override

        lead = build_crawled_lead(run_id, seed, fetch, crawl, extracted)
        usage = extracted.get("_usage")
        cost = estimate_cost(usage) if usage is not None else None
        cost_usd = float(cost.total_cost_usd) if cost is not None else 0.0
        in_tokens = int(cost.input_tokens) if cost is not None else 0
        out_tokens = int(cost.output_tokens) if cost is not None else 0
        if checkpoint_cost is not None and not checkpoint_cost(cost_usd, in_tokens, out_tokens):
            raise LostSeedClaim(seed.url)

        prepared_visual = None
        if publish is not None and visual_audit is not None:
            lifecycle = PostgresArtifactLifecycle(runtime.repositories.engine)
            prepared_visual = upload_visual_screenshots(
                visual_audit.to_dict(), workspace_id=workspace_id,
                lead_url=seed.url, artifact_store=runtime.artifact_store,
                stage_upload=lambda key: lifecycle.stage(workspace_id, key),
            )

        def _write() -> Optional[int]:
            if publish is not None and (not lead.extraction_success or inference_failed):
                existing = runtime.repositories.leads.find_business(workspace_id, lead)
                if existing is not None:
                    return None
            lead_key = runtime.repositories.leads.upsert_lead(workspace_id, lead)
            repo = runtime.repositories.leads
            lead_id = repo.get_lead_id_by_business_id(workspace_id, lead_key)
            if lead_id is None:
                raise RuntimeError("Missing business after upsert")
            from src.storage.evidence import observations_from_crawl, observations_from_fetch
            observations = (observations_from_crawl(crawl, fingerprint) if crawl and crawl.ok
                            else observations_from_fetch(fetch, fingerprint))
            if seed.qualification_evidence:
                observations.extend(seed.qualification_evidence)
            if observations:
                repo.record_observations(workspace_id, lead_id, observations)
            lead_score, opportunity_report = score_publication(
                repo.get_lead(workspace_id, lead_id), fetch, crawl, extracted, fingerprint, seo_audit, visual_audit)
            lead_id = _persist_intelligence_repo(
                runtime, workspace_id, seed.url, fingerprint=fingerprint,
                seo_audit=seo_audit, visual_audit=visual_audit,
                lead_score=lead_score, opportunity_report=opportunity_report,
                prepared_visual=prepared_visual, lead_key=lead_key,
            )
            return lead_id

        async with db_lock:
            if publish is None:
                from src.storage.sqlite_repo import SqliteLeadRepository
                if isinstance(runtime.repositories.leads, SqliteLeadRepository):
                    with runtime.repositories.leads.publication():
                        _write()
                else:
                    _write()
            else:
                publish(_write,
                        billable=bool(fetch.success), extraction_ok=bool(lead.extraction_success),
                        cost_usd=cost_usd, input_tokens=in_tokens, output_tokens=out_tokens,
                        llm_skipped=skipped_budget)

    return bool(lead.extraction_success), bool(fetch.success), cost_usd, in_tokens, out_tokens, skipped_budget


async def _execute_durable_crawl_seeds(
    runtime: WorkerRuntime, *, workspace_id: str, job_id: str, seeds: list[SeedRow],
    max_pages_per_site: Optional[int], max_llm_cost_usd: Optional[float],
    no_index: bool, is_final_attempt: bool,
    crawl_profile: Optional[str] = None, adaptive: Optional[bool] = None,
    batch_size: Optional[int] = None,
) -> dict[str, Any]:
    """PostgreSQL worker path: claim, publish and account for each seed durably."""
    execution = PostgresJobSeedRepository(runtime.repositories.engine)
    execution.ensure(workspace_id, job_id, seeds)
    existing = execution.summary(workspace_id, job_id)
    current_job = runtime.repositories.jobs.get_job(workspace_id, job_id)
    if current_job and current_job["status"] in ("canceled", "failed"):
        return {"status": current_job["status"], "total": existing["total"],
                "processed": existing["processed"], "failed": existing["failed"]}
    planned = sum(1 for seed in seeds if seed.url and not seed.url_error)
    reserved = 0
    if runtime.settings.enforce_credits and planned:
        try:
            reserved = reserve_job_credits(runtime.repositories.workspaces, workspace_id, job_id, count=planned)
        except InsufficientCreditsError as exc:
            execution.terminate(workspace_id, job_id, "failed", error=str(exc))
            raise
    if runtime.repositories.jobs.get_job(workspace_id, job_id)["status"] == "canceled":
        execution.cancel_unfinished(workspace_id, job_id)
        summary = execution.summary(workspace_id, job_id)
        if reserved:
            reconcile_job_credits(runtime.repositories.workspaces, workspace_id, job_id,
                                  reserved=reserved, consumed=summary["consumed"])
        return {"status": "canceled", "total": summary["total"],
                "processed": summary["processed"], "failed": summary["failed"]}
    ws = runtime.repositories.workspaces.get_workspace(workspace_id)
    quota = get_plan_quota(ws["plan_tier"] if ws else None)
    cap = max_llm_cost_usd if max_llm_cost_usd is not None else (
        runtime.settings.max_job_llm_cost_usd if runtime.settings.max_job_llm_cost_usd is not None
        else quota.max_job_llm_cost_usd
    )
    model = (runtime.settings.bulk_llm_model or quota.bulk_llm_model) if settings_module.LLM_PROVIDER == "openrouter" else None
    page_limit = min(quota.max_pages_per_site, max(1, int(max_pages_per_site or runtime.settings.max_pages_per_site)))
    crawler = runtime.make_crawler(page_limit)
    lock = asyncio.Lock()
    run_id: Optional[int] = None

    async def _progress(stage: str, status: str = "running", **kwargs: Any) -> dict[str, Any]:
        summary = execution.summary(workspace_id, job_id)
        current = runtime.repositories.jobs.get_job(workspace_id, job_id)
        if current and current["status"] in ("canceled", "failed", "completed") and status != current["status"]:
            return summary
        await runtime.publisher.emit(
            workspace_id, job_id, stage=stage, status=status,
            total=summary["total"], processed=summary["processed"], failed=summary["failed"],
            **kwargs,
        )
        return summary

    async def _drain_pending_indexes(current_summary: dict[str, Any]) -> None:
        if no_index or not current_summary["pending_index"]:
            return
        await _progress("index", message="Updating semantic search index")
        service = runtime.make_search_service(workspace_id)
        for idx_key, lead_id in current_summary["pending_index"]:
            try:
                await asyncio.to_thread(service.index_lead, lead_id)
            except Exception as exc:
                _LOGGER.warning("Index update remains pending for lead %s: %s", lead_id, exc)
            else:
                execution.mark_indexed(workspace_id, job_id, idx_key)

    effective_batch_size = (
        max(1, min(200, int(batch_size)))
        if batch_size is not None
        else max(1, min(200, int(runtime.settings.crawl_batch_size)))
    )
    is_discover_job = bool(current_job and current_job["job_type"] == "discover_and_crawl")
    remaining = existing["remaining"]
    batching_enabled = (
        batch_size is not None
        or (runtime.continuation_enqueuer is not None and (is_discover_job or len(remaining) > effective_batch_size))
    )
    attempts_by_index: dict[int, int] = dict(existing.get("attempts_by_index") or {})
    max_seed_attempts = max(1, int(runtime.settings.max_seed_attempts))
    slice_budget_s = max(
        30,
        min(
            int(runtime.settings.batch_time_budget_s),
            max(30, int(runtime.settings.job_timeout_s) - 60),
        ),
    )

    try:
        # A completed retry must still drain pending indexing before returning.
        if remaining:
            run_id = runtime.repositories.leads.start_run(workspace_id, job_id=job_id)
            ordered_remaining = sorted(remaining, key=lambda idx: (attempts_by_index.get(idx, 0), idx))
            batch_indices = ordered_remaining[:effective_batch_size] if batching_enabled else ordered_remaining
            slice_deadline = time.monotonic() + slice_budget_s
            if batching_enabled and len(batch_indices) < len(ordered_remaining):
                batch_msg = f"Processing batch of {len(batch_indices)} ({len(ordered_remaining)} remaining)"
            else:
                batch_msg = f"Processing {len(batch_indices)} remaining businesses"
            latest_summary = await _progress("crawl", message=batch_msg)
            safe = await asyncio.to_thread(_has_safe_seeds, [seeds[i] for i in batch_indices], runtime.url_resolver)

            async def _process(fetcher: Any) -> None:
                nonlocal latest_summary
                retry_sites = False
                processed_in_slice = 0
                for index in batch_indices:
                    if batching_enabled and processed_in_slice > 0 and time.monotonic() >= slice_deadline:
                        _LOGGER.info(
                            "Batch time budget (%ds) reached after %d seed(s) for job %s; checkpointing",
                            slice_budget_s,
                            processed_in_slice,
                            job_id,
                        )
                        break
                    seed = seeds[index]
                    key = seed_key(index, seed.url, seed.business_name)
                    token = execution.claim(workspace_id, job_id, key, lease_s=max(120, runtime.settings.job_timeout_s + 60))
                    if token is None:
                        cur = runtime.repositories.jobs.get_job(workspace_id, job_id)
                        if cur and cur["status"] in ("canceled", "failed", "completed"):
                            break
                        continue
                    seed_attempt = attempts_by_index.get(index, 0) + 1
                    discovered = is_discover_job and seed.source in {"overture", "openstreetmap"}

                    failure_note: list[str] = []

                    def save_listing():
                        # Retain the listing without replacing an earlier publication.
                        lead = build_no_fetch_lead(seed, run_id=run_id)
                        if runtime.repositories.leads.find_business(workspace_id, lead):
                            return None
                        reason = failure_note[-1] if failure_note else "Website audit unavailable"
                        return _persist_failed_seed_row(runtime, workspace_id, run_id, seed, reason=reason)

                    # Renew while browser, visual and LLM work is in progress. A stale
                    # worker cannot publish because publish fences on this token.
                    stopped = asyncio.Event()

                    async def _renew() -> None:
                        while not stopped.is_set():
                            try:
                                await asyncio.wait_for(stopped.wait(), timeout=30)
                            except asyncio.TimeoutError:
                                await asyncio.to_thread(execution.renew, workspace_id, job_id, key, token,
                                                        lease_s=max(120, runtime.settings.job_timeout_s + 60))

                    renewal = asyncio.create_task(_renew())
                    try:
                        def _publish(writer: Optional[Callable[[], Optional[int]]], **values: Any) -> bool:
                            return execution.publish(workspace_id, job_id, key, token, runtime.repositories.leads,
                                                     writer, **values)

                        def _checkpoint(cost_usd: float, input_tokens: int, output_tokens: int) -> bool:
                            return execution.record_cost(
                                workspace_id, job_id, key, token, cost_usd=cost_usd,
                                input_tokens=input_tokens, output_tokens=output_tokens,
                            )

                        prior = latest_summary
                        _, billable, _, _, _, _ = await _process_one_seed(
                            runtime, workspace_id=workspace_id, run_id=run_id,
                            seed=seed, fetcher=fetcher, crawler=crawler, db_lock=lock,
                            llm_model=model,
                            llm_budget_exhausted=lambda: cap is not None and prior["cost_usd"] >= float(cap),
                            publish=_publish, checkpoint_cost=_checkpoint,
                            crawl_profile=crawl_profile, adaptive=adaptive,
                            failure_note=failure_note,
                        )
                        if not billable and (seed.url or seed.url_error or not seed.business_name):
                            if discovered and seed.url and not seed.url_error:
                                _publish(save_listing, billable=False, extraction_ok=False, cost_usd=0.0,
                                         input_tokens=0, output_tokens=0, llm_skipped=True)
                            else:
                                execution.fail(workspace_id, job_id, key, token, retryable=False,
                                               error=seed.url_error or "Website unavailable or unsafe")
                    except LostSeedClaim:
                        # Another claimant or cancellation won; its outcome is authoritative.
                        pass
                    except (TransientWorkerError, ConnectionError, TimeoutError, OSError) as exc:
                        seed_exhausted = (seed_attempt >= max_seed_attempts) if batching_enabled else is_final_attempt
                        if discovered and seed_exhausted:
                            _publish(save_listing, billable=False, extraction_ok=False, cost_usd=0.0,
                                     input_tokens=0, output_tokens=0, llm_skipped=True)
                        else:
                            execution.fail(workspace_id, job_id, key, token, retryable=True, error=str(exc))
                            if not discovered:
                                raise TransientWorkerError(str(exc)) from exc
                            retry_sites = True
                    except Exception as exc:
                        execution.fail(workspace_id, job_id, key, token, retryable=False, error=str(exc))
                        raise
                    finally:
                        stopped.set()
                        await renewal
                    processed_in_slice += 1
                    latest_summary = await _progress("crawl", seed_url=seed.url, business_name=seed.business_name or None,
                                                     message=seed.business_name or seed.url)
                if retry_sites and not batching_enabled:
                    raise TransientWorkerError("Retrying incomplete website audits")

            if safe:
                async with _checked_fetcher(runtime) as fetcher:
                    await _process(fetcher)
            else:
                await _process(None)

        summary = execution.summary(workspace_id, job_id)
        current_job = runtime.repositories.jobs.get_job(workspace_id, job_id)
        if current_job and current_job["status"] == "canceled":
            return {"status": "canceled", "total": summary["total"], "processed": summary["processed"],
                    "failed": summary["failed"], "credits_consumed": summary["consumed"]}
        if summary["unfinished"]:
            if batching_enabled:
                await _drain_pending_indexes(summary)
                summary = execution.summary(workspace_id, job_id)
                if run_id is not None:
                    runtime.repositories.leads.update_run_stats(workspace_id, run_id, RunStats(
                        total_urls_processed=summary["processed"], successful_extractions=summary["ok"],
                        failed_extractions=summary["failed"], total_cost_usd=summary["cost_usd"],
                    ))
                claimable = int(summary.get("claimable", summary["unfinished"]))
                if claimable > 0 and runtime.continuation_enqueuer is not None and current_job:
                    rem_attempts = summary.get("attempts_by_index") or {}
                    all_retries = bool(rem_attempts) and all(v > 0 for v in rem_attempts.values())
                    defer_s = max(1, int(runtime.settings.retry_delay_s)) if all_retries else 1
                    total_attempts = int(summary.get("total_attempts", summary["unfinished"]))
                    continuation_id = (
                        f"batch:{job_id}:{summary['processed']}:{total_attempts}"
                    )
                    try:
                        await runtime.continuation_enqueuer(
                            workspace_id,
                            job_id,
                            current_job["job_type"],
                            dict(current_job.get("params_json") or {}),
                            continuation_id=continuation_id,
                            defer_s=defer_s,
                        )
                    except Exception as exc:
                        raise TransientWorkerError(f"Failed to enqueue next batch: {exc}") from exc
                    await _progress(
                        "crawl",
                        message=f"Batch checkpoint: {summary['processed']}/{summary['total']} processed, {summary['unfinished']} remaining",
                        extra={"batch_completed": True, "remaining": summary["unfinished"]},
                    )
                    return {
                        "status": "running",
                        "total": summary["total"],
                        "processed": summary["processed"],
                        "failed": summary["failed"],
                        "remaining": summary["unfinished"],
                        "resumed_next_batch": True,
                    }
                if claimable > 0:
                    await _progress(
                        "crawl",
                        message=f"Batch paused: {summary['processed']}/{summary['total']} processed, {summary['unfinished']} remaining",
                        extra={"batch_completed": True, "remaining": summary["unfinished"]},
                    )
                    return {
                        "status": "running",
                        "total": summary["total"],
                        "processed": summary["processed"],
                        "failed": summary["failed"],
                        "remaining": summary["unfinished"],
                        "resumed_next_batch": False,
                    }
            # Another worker owns live leases; do not finish or refund this job.
            return {"status": "running", **{k: summary[k] for k in ("total", "processed", "failed")}}
        await _drain_pending_indexes(summary)
        summary = execution.summary(workspace_id, job_id)
        if run_id is not None:
            runtime.repositories.leads.update_run_stats(workspace_id, run_id, RunStats(
                total_urls_processed=summary["processed"], successful_extractions=summary["ok"],
                failed_extractions=summary["failed"], total_cost_usd=summary["cost_usd"],
            ))
            runtime.repositories.leads.complete_run(workspace_id, run_id)
        terminal = execution.terminate(workspace_id, job_id, "completed")
        if terminal != "completed":
            return {"status": terminal, "total": summary["total"],
                    "processed": summary["processed"], "failed": summary["failed"]}
        refunded = reconcile_job_credits(runtime.repositories.workspaces, workspace_id, job_id,
                                          reserved=reserved, consumed=summary["consumed"]) if reserved else 0
        await _progress("completed", status="completed", message="Job completed", extra={
            "run_id": run_id, "credits_reserved": reserved, "credits_consumed": summary["consumed"],
            "credits_refunded": refunded, "llm_cost_usd": summary["cost_usd"],
        })
        return {
            "status": "completed", "total": summary["total"], "processed": summary["processed"],
            "failed": summary["failed"], "run_id": run_id,
            "credits_reserved": reserved, "credits_consumed": summary["consumed"],
            "credits_refunded": refunded, "llm_model": model,
            "llm_cost_usd": summary["cost_usd"], "llm_input_tokens": summary["input_tokens"],
            "llm_output_tokens": summary["output_tokens"], "llm_skipped_budget": summary["llm_skipped"],
        }
    except BaseException as exc:
        # Cancellation (including process shutdown) keeps committed seeds intact.
        terminating = isinstance(exc, Exception) and (is_final_attempt or not isinstance(exc, TransientWorkerError))
        if terminating:
            terminal = execution.terminate(workspace_id, job_id, "failed", error=str(exc))
            summary = execution.summary(workspace_id, job_id)
            if reserved:
                reconcile_job_credits(runtime.repositories.workspaces, workspace_id, job_id,
                                      reserved=reserved, consumed=summary["consumed"])
            if terminal == "failed":
                await _progress("failed", status="failed", error=str(exc), message=str(exc))
        if run_id is not None and terminating:
            runtime.repositories.leads.complete_run(workspace_id, run_id)
        raise


async def execute_crawl_seeds(
    runtime: WorkerRuntime,
    *,
    workspace_id: str,
    job_id: str,
    seeds: list[SeedRow],
    max_pages_per_site: Optional[int] = None,
    max_llm_cost_usd: Optional[float] = None,
    no_index: bool = False,
    is_final_attempt: bool = True,
    crawl_profile: Optional[str] = None,
    adaptive: Optional[bool] = None,
    batch_size: Optional[int] = None,
) -> dict[str, Any]:
    """Execute crawl/audit/scoring pipeline for ``seeds`` with credit, SSRF & cost guards."""
    if runtime.repositories.backend == "postgres":
        return await _execute_durable_crawl_seeds(
            runtime, workspace_id=workspace_id, job_id=job_id, seeds=seeds,
            max_pages_per_site=max_pages_per_site, max_llm_cost_usd=max_llm_cost_usd,
            no_index=no_index, is_final_attempt=is_final_attempt,
            crawl_profile=crawl_profile, adaptive=adaptive,
            batch_size=batch_size,
        )
    started = time.monotonic()
    total = len(seeds)
    planned_credits = sum(1 for seed in seeds if seed.url and not seed.url_error)
    ws_row = runtime.repositories.workspaces.get_workspace(workspace_id)
    quota = get_plan_quota(ws_row["plan_tier"] if ws_row else None)
    resolved_cost_cap = (
        float(max_llm_cost_usd)
        if max_llm_cost_usd is not None
        else (
            runtime.settings.max_job_llm_cost_usd
            if runtime.settings.max_job_llm_cost_usd is not None
            else quota.max_job_llm_cost_usd
        )
    )
    resolved_llm_model = (runtime.settings.bulk_llm_model or quota.bulk_llm_model) if settings_module.LLM_PROVIDER == "openrouter" else None

    reserved = 0
    consumed = 0
    processed = 0
    failed = 0
    run_id: Optional[int] = None

    try:
        if runtime.settings.enforce_credits and planned_credits > 0:
            reserved = reserve_job_credits(
                runtime.repositories.workspaces,
                workspace_id,
                job_id,
                count=planned_credits,
            )

        run_id = runtime.repositories.leads.start_run(workspace_id, job_id=job_id)
        await runtime.publisher.emit(
            workspace_id,
            job_id,
            stage="crawl",
            status="running",
            total=total,
            processed=0,
            failed=0,
            message=f"Starting crawl for {total} lead(s)",
        )

        safe_seeds_exist = await asyncio.to_thread(
            _has_safe_seeds, seeds, runtime.url_resolver
        )
        page_limit = min(
            quota.max_pages_per_site,
            max(1, int(max_pages_per_site or runtime.settings.max_pages_per_site)),
        )
        crawler = runtime.make_crawler(page_limit)
        db_lock = asyncio.Lock()
        seed_sem = asyncio.Semaphore(max(1, runtime.settings.max_concurrent_browsers))
        ok_count = 0
        total_cost_usd = 0.0
        total_input_tokens = 0
        total_output_tokens = 0
        llm_skipped_budget = 0

        def _budget_exhausted() -> bool:
            return resolved_cost_cap is not None and total_cost_usd >= float(resolved_cost_cap)

        async def _run_bounded(seed: SeedRow, fetcher: Any) -> None:
            nonlocal consumed, processed, failed, ok_count, total_cost_usd
            nonlocal total_input_tokens, total_output_tokens, llm_skipped_budget
            async with seed_sem:
                ext_ok, did_consume, item_cost, in_tok, out_tok, skipped_llm = await _process_one_seed(
                    runtime,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    seed=seed,
                    fetcher=fetcher,
                    crawler=crawler,
                    db_lock=db_lock,
                    llm_model=resolved_llm_model,
                    llm_budget_exhausted=_budget_exhausted,
                    crawl_profile=crawl_profile,
                    adaptive=adaptive,
                )
                async with db_lock:
                    processed += 1
                    total_cost_usd += item_cost
                    total_input_tokens += in_tok
                    total_output_tokens += out_tok
                    if skipped_llm:
                        llm_skipped_budget += 1
                    if did_consume:
                        consumed += 1
                    else:
                        failed += 1
                    if ext_ok:
                        ok_count += 1
            await runtime.publisher.emit(
                workspace_id,
                job_id,
                stage="crawl",
                status="running",
                total=total,
                processed=processed,
                failed=failed,
                message=f"Processed {processed}/{total}",
                seed_url=seed.url,
                business_name=seed.business_name or None,
            )

        if safe_seeds_exist:
            try:
                fetcher_cm = runtime.make_fetcher()
                async with fetcher_cm as fetcher:
                    await asyncio.gather(*(_run_bounded(seed, fetcher) for seed in seeds))
            except (TransientWorkerError, ConnectionError, TimeoutError, OSError) as exc:
                raise TransientWorkerError(str(exc)) from exc
        else:
            await asyncio.gather(*(_run_bounded(seed, None) for seed in seeds))

        rounded_cost = round(total_cost_usd, 6)
        stats = RunStats(
            total_urls_processed=processed,
            successful_extractions=ok_count,
            failed_extractions=failed,
            total_cost_usd=rounded_cost,
        )
        runtime.repositories.leads.update_run_stats(workspace_id, run_id, stats)
        runtime.repositories.leads.complete_run(workspace_id, run_id)

        if not no_index:
            search_cfg = search_config_from_settings(settings_module)
            if search_cfg.enabled:
                await runtime.publisher.emit(
                    workspace_id,
                    job_id,
                    stage="index",
                    status="running",
                    total=total,
                    processed=processed,
                    failed=failed,
                    message="Updating semantic search index",
                )
                service = runtime.make_search_service(workspace_id)
                await asyncio.to_thread(service.index_run, run_id)

        refunded = 0
        if runtime.settings.enforce_credits and reserved > 0:
            refunded = reconcile_job_credits(
                runtime.repositories.workspaces,
                workspace_id,
                job_id,
                reserved=reserved,
                consumed=consumed,
            )

        summary_extra = {
            "run_id": run_id,
            "credits_reserved": reserved,
            "credits_consumed": consumed,
            "credits_refunded": refunded,
            "llm_model": resolved_llm_model,
            "llm_cost_usd": rounded_cost,
            "llm_input_tokens": total_input_tokens,
            "llm_output_tokens": total_output_tokens,
            "llm_skipped_budget": llm_skipped_budget,
        }
        latency_ms = round((time.monotonic() - started) * 1000.0, 2)
        log_structured(
            _LOGGER,
            logging.INFO,
            "Worker crawl job completed",
            event="worker.job.completed",
            workspace_id=workspace_id,
            job_id=job_id,
            job_type="crawl_seeds",
            status="completed",
            latency_ms=latency_ms,
            token_cost_usd=rounded_cost,
            llm_cost_usd=rounded_cost,
            llm_input_tokens=total_input_tokens,
            llm_output_tokens=total_output_tokens,
            credits_reserved=reserved,
            credits_consumed=consumed,
        )
        await runtime.publisher.emit(
            workspace_id,
            job_id,
            stage="completed",
            status="completed",
            total=total,
            processed=processed,
            failed=failed,
            message="Job completed",
            extra=summary_extra,
        )
        return {
            "status": "completed",
            "total": total,
            "processed": processed,
            "failed": failed,
            "latency_ms": latency_ms,
            **summary_extra,
        }
    except InsufficientCreditsError as exc:
        log_structured(
            _LOGGER,
            logging.WARNING,
            f"Worker crawl job rejected for insufficient credits: {exc}",
            event="worker.job.insufficient_credits",
            workspace_id=workspace_id,
            job_id=job_id,
            job_type="crawl_seeds",
            status="failed",
            latency_ms=round((time.monotonic() - started) * 1000.0, 2),
        )
        if run_id is not None:
            runtime.repositories.leads.complete_run(workspace_id, run_id)
        if runtime.settings.enforce_credits and reserved > 0:
            reconcile_job_credits(
                runtime.repositories.workspaces,
                workspace_id,
                job_id,
                reserved=reserved,
                consumed=consumed,
            )
        await runtime.publisher.emit(
            workspace_id,
            job_id,
            stage="failed",
            status="failed",
            total=total,
            processed=processed,
            failed=max(failed, total - processed if total else 0),
            error=str(exc),
            message=str(exc),
        )
        raise
    except TransientWorkerError:
        if run_id is not None:
            runtime.repositories.leads.complete_run(workspace_id, run_id)
        if is_final_attempt and runtime.settings.enforce_credits and reserved > 0:
            reconcile_job_credits(
                runtime.repositories.workspaces,
                workspace_id,
                job_id,
                reserved=reserved,
                consumed=consumed,
            )
        raise
    except Exception as exc:
        capture_exception(
            exc,
            tags={"workspace_id": workspace_id, "job_id": job_id, "stage": "crawl_seeds"},
            extra={"processed": processed, "failed": failed, "reserved": reserved},
        )
        log_structured(
            _LOGGER,
            logging.ERROR,
            f"Worker crawl job failed: {exc}",
            event="worker.job.failed",
            workspace_id=workspace_id,
            job_id=job_id,
            job_type="crawl_seeds",
            status="failed",
            latency_ms=round((time.monotonic() - started) * 1000.0, 2),
        )
        if run_id is not None:
            runtime.repositories.leads.complete_run(workspace_id, run_id)
        if runtime.settings.enforce_credits and reserved > 0:
            reconcile_job_credits(
                runtime.repositories.workspaces,
                workspace_id,
                job_id,
                reserved=reserved,
                consumed=consumed,
            )
        await runtime.publisher.emit(
            workspace_id,
            job_id,
            stage="failed",
            status="failed",
            total=total,
            processed=processed,
            failed=max(failed, total - processed if total else 0),
            error=str(exc),
            message="Job failed",
        )
        raise


async def execute_discover_and_crawl(
    runtime: WorkerRuntime,
    *,
    workspace_id: str,
    job_id: str,
    params: dict[str, Any],
    is_final_attempt: bool = True,
) -> dict[str, Any]:
    """Discover local business seeds and run the bounded crawl pipeline."""
    if runtime.repositories.backend == "postgres":
        from src.tasks.workflows import preferences
        with runtime.repositories.engine.connect() as db:
            blocked = preferences(db, workspace_id).access != "providers"
        if blocked:
            await runtime.publisher.emit(workspace_id, job_id, stage="failed", status="failed",
                                         error="Discovery disabled by workspace privacy settings.",
                                         message="Discovery disabled by workspace privacy settings.")
            return {"status": "failed"}
    category = str(params.get("category") or "").strip()
    location = str(params.get("location") or "").strip()
    country = str(params.get("country") or "").strip()
    query = DiscoveryQuery(category=category, location=location, country=country)
    provider = str(params.get("provider") or "auto").strip().lower()
    limit = min(1000, max(1, int(params.get("limit") or 50)))
    if not category or not location:
        await runtime.publisher.emit(
            workspace_id,
            job_id,
            stage="failed",
            status="failed",
            error="Discovery job requires category and location.",
            message="Validation failed",
        )
        raise ValueError("Discovery job requires category and location.")

    execution = (PostgresJobSeedRepository(runtime.repositories.engine)
                 if runtime.repositories.backend == "postgres" else None)
    saved = execution.load_seeds(workspace_id, job_id) if execution is not None else []
    if saved or (execution is not None and execution.discovery_done(workspace_id, job_id)):
        seeds = saved
    else:
        token = (execution.claim_discovery(
            workspace_id, job_id, lease_s=max(120, runtime.settings.job_timeout_s + 60))
            if execution is not None else None)
        if execution is not None and token is None:
            current = runtime.repositories.jobs.get_job(workspace_id, job_id)
            return {"status": current["status"] if current else "running"}
        stopped = asyncio.Event()

        async def _renew_discovery() -> None:
            while not stopped.is_set():
                try:
                    await asyncio.wait_for(stopped.wait(), timeout=30)
                except asyncio.TimeoutError:
                    if execution is not None and token is not None:
                        await asyncio.to_thread(execution.renew_discovery, workspace_id, job_id, token,
                                                lease_s=max(120, runtime.settings.job_timeout_s + 60))

        renewal = asyncio.create_task(_renew_discovery()) if execution is not None else None
        try:
            if params.get("mode", "general") != "general":
                from workers.qualification import screen
                if execution is None:
                    raise ValueError("Qualified discovery requires durable PostgreSQL jobs")
                seeds = await screen(runtime, execution, workspace_id, job_id, token)
                if seeds is None:
                    return {"status": runtime.repositories.jobs.get_job(workspace_id, job_id)["status"]}
                label = "Qualification"
            else:
                discover = runtime.discovery_fn or discover_to_seeds
                providers = {"auto": ("overture", "osm"), "overture": ("overture", "osm"),
                             "osm": ("osm", "overture")}.get(provider, (provider,))
                for attempt, source in enumerate(providers):
                    label = {"osm": "OpenStreetMap", "overture": "Overture Maps"}.get(source, source)
                    prefix = "First provider unavailable. Trying" if attempt else "Searching"
                    await runtime.publisher.emit(
                        workspace_id, job_id, stage="discovery", status="running",
                        total=0, processed=0, failed=0,
                        message=f"{prefix} {label} for {category} in {query.full_location} (up to {limit})",
                    )
                    try:
                        seeds = await asyncio.to_thread(
                            discover, [query],
                            provider=source, limit=limit,
                            **({"raise_on_error": True} if runtime.discovery_fn is None else {}),
                        )
                        break  # A successful empty response is authoritative.
                    except (ProviderError, ConnectionError, TimeoutError, OSError) as exc:
                        _LOGGER.warning("Discovery failed for %s", source, exc_info=True)
                        if attempt + 1 == len(providers):
                            if attempt:
                                raise ProviderError("Overture Maps and OpenStreetMap could not complete the lookup. "
                                                    "Check the location or retry later. Crawling did not start.") from exc
                            raise
                seeds = list(seeds or [])[:limit]
            if execution is not None and token is not None:
                if not execution.complete_discovery(workspace_id, job_id, token, seeds):
                    return {"status": "running"}
                seeds = execution.load_seeds(workspace_id, job_id)
            listed = sum(bool(seed.url) for seed in seeds)
            await runtime.publisher.emit(
                workspace_id, job_id, stage="discovery", status="running", total=len(seeds),
                processed=0, failed=0,
                message=f"{label} found {len(seeds)} businesses. {listed} websites to audit, "
                        f"{len(seeds) - listed} without a listed website.",
            )
        except (ProviderError, TransientWorkerError, ConnectionError, TimeoutError, OSError) as exc:
            if execution is not None and token is not None:
                execution.fail_discovery(workspace_id, job_id, token)
            raise TransientWorkerError(f"Discovery provider failed: {exc}") from exc
        except BaseException:
            if execution is not None and token is not None:
                execution.fail_discovery(workspace_id, job_id, token)
            raise
        finally:
            stopped.set()
            if renewal is not None:
                await renewal
    if not seeds:
        if execution is not None:
            terminal = execution.terminate(workspace_id, job_id, "completed")
            if terminal != "completed":
                return {"status": terminal}
        await runtime.publisher.emit(
            workspace_id,
            job_id,
            stage="completed",
            status="completed",
            total=0,
            processed=0,
            failed=0,
            message="No businesses discovered",
        )
        return {
            "status": "completed",
            "total": 0,
            "processed": 0,
            "failed": 0,
            "credits_reserved": 0,
            "credits_consumed": 0,
            "credits_refunded": 0,
        }

    return await execute_crawl_seeds(
        runtime,
        workspace_id=workspace_id,
        job_id=job_id,
        seeds=seeds,
        max_pages_per_site=params.get("max_pages_per_site"),
        max_llm_cost_usd=params.get("max_llm_cost_usd"),
        is_final_attempt=is_final_attempt,
        crawl_profile=params.get("crawl_profile"),
        adaptive=params.get("adaptive"),
        batch_size=params.get("batch_size"),
    )


async def execute_crawl_urls(
    runtime: WorkerRuntime,
    *,
    workspace_id: str,
    job_id: str,
    params: dict[str, Any],
    is_final_attempt: bool = True,
) -> dict[str, Any]:
    """Execute ``crawl_urls_job`` from JSON URL list or parsed CSV seeds."""
    seeds = seeds_from_crawl_params(params)
    return await execute_crawl_seeds(
        runtime,
        workspace_id=workspace_id,
        job_id=job_id,
        seeds=seeds,
        max_pages_per_site=params.get("max_pages_per_site"),
        max_llm_cost_usd=params.get("max_llm_cost_usd"),
        is_final_attempt=is_final_attempt,
        crawl_profile=params.get("crawl_profile"),
        adaptive=params.get("adaptive"),
        batch_size=params.get("batch_size"),
    )

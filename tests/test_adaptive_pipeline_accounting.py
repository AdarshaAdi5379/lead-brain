from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import uuid

from api.schemas import CrawlUrlsJobRequest, DiscoverJobRequest
from pydantic import ValidationError
from src.scraping.adaptive_telemetry import AdaptiveExecutionResult, AdaptiveExecutionTrace
from src.scraping.browser_fetch import FetchResult
from src.scraping.crawl_profile import resolve_crawl_profile
from src.scraping.engine_contract import FailureKind
from src.scraping.evidence_sufficiency import EvidenceState, assess_evidence_sufficiency
from src.scraping.execution_budget import SharedExecutionBudget
from src.scraping.site_classifier import classify_website
from src.services.pipeline_service import run_pipeline
from src.storage.db import connect, init_db
from src.storage.normalization import normalize_url_for_dedupe
from src.url_loader import SeedRow
from workers.credits import TransientWorkerError
from workers.pipeline import _process_one_seed


class AdaptivePipelineAndSchemaTests(unittest.TestCase):
    def test_api_schemas_validate_bounded_crawl_profile_strictly(self) -> None:
        req = CrawlUrlsJobRequest(urls=["https://example.com"], crawl_profile="fast", adaptive=True)
        self.assertEqual(req.crawl_profile, "fast")
        disc = DiscoverJobRequest(category="plumber", location="Austin, TX", crawl_profile="balanced")
        self.assertEqual(disc.crawl_profile, "balanced")
        with self.assertRaises(ValidationError):
            CrawlUrlsJobRequest(urls=["https://example.com"], crawl_profile="unlimited")  # type: ignore[arg-type]
        with self.assertRaises(ValidationError):
            CrawlUrlsJobRequest(urls=["https://example.com"], proxy={"url": "http://bad"})  # type: ignore[call-arg]

    def test_fast_profile_runs_deterministic_without_llm_or_visual_or_browser(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "test.sqlite"
            conn = connect(db_path)
            init_db(conn)
            try:
                html = (
                    "<html><head><title>Fast Plumbing</title></head><body><h1>Fast Plumbing</h1>"
                    "<p>Drain repairs in Austin TX. Call +1 512 555 0101 or email hi@fastplumb.example</p>"
                    "</body></html>"
                )

                class _FastFetcher:
                    adaptive = True
                    crawl_profile = resolve_crawl_profile("fast")

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        return None

                    async def crawl_adaptive(self, url, **kwargs):
                        fr = FetchResult(url, url, True, 200, html, "Fast Plumbing Drain repairs", None, downloaded_bytes=220)
                        prof = resolve_crawl_profile("fast")
                        budget = SharedExecutionBudget(prof)
                        diag = classify_website(http_status=200, html=html)
                        suff = assess_evidence_sufficiency(website_url=url, fetch_ok=True, business_name="Fast Plumbing")
                        trace = AdaptiveExecutionTrace(
                            crawl_profile="fast", initial_engine="http",
                            website_classification=diag.classification.value,
                            classification_reasons=diag.reasons, engine_promotion_reasons=(),
                            engines_used=("http",), evidence_sufficiency=suff.to_dict(),
                            cache_hits=0, cache_stale_hits=0, cache_misses=1, revalidated_304=0,
                            pages_attempted=1, pages_inspected=1, failed_pages=0,
                            network_transfer_bytes=220, decompressed_bytes=220,
                            execution_duration_s=0.01, deterministic_interactions=0,
                            agent_actions=0, agent_model_calls=0, agent_tokens=0,
                            agent_escalated=False, agent_candidate_only=False,
                            resource_limit_events=(), stop_reason="evidence_sufficient",
                            outcome_quality="complete",
                        )
                        return AdaptiveExecutionResult(fr, None, diag, suff, budget.snapshot(), trace)

                seeds = [SeedRow("Fast Plumbing", "plumber", "https://fastplumb.example/", "Austin", "TX")]
                with patch("src.services.pipeline_service.extract_from_fetch", side_effect=AssertionError("LLM must not run in Fast")), \
                     patch("src.services.pipeline_service.extract_from_crawl", side_effect=AssertionError("LLM must not run in Fast")):
                    res = run_pipeline(
                        conn,
                        logging.getLogger("test"),
                        seeds,
                        no_crawl=True,
                        no_enrichment=True,
                        no_index=True,
                        export_dir=Path(tmp) / "exports",
                        fetcher_factory=_FastFetcher,
                        crawl_profile="fast",
                        adaptive=True,
                    )
                self.assertEqual(res.ok, 1)
                row = conn.execute("SELECT email, phone, extraction_success FROM leads").fetchone()
                self.assertEqual(row["email"], "hi@fastplumb.example")
                self.assertEqual(row["phone"], "+1 512 555 0101")
                self.assertEqual(row["extraction_success"], 1)
            finally:
                conn.close()


class AdaptiveDurableAccountingTests(unittest.IsolatedAsyncioTestCase):
    async def test_partial_budget_exhaustion_fences_publication(self) -> None:
        seed = SeedRow("Acme", "plumber", "https://acme.example/", "Austin", "TX")

        class _ExhaustedFetcher:
            adaptive = True
            crawl_profile = resolve_crawl_profile("balanced")

            async def crawl_adaptive(self, url, **kwargs):
                fr = FetchResult(url, url, True, 200, "<html>ok</html>", "ok", None, partial=False)
                prof = resolve_crawl_profile("balanced")
                b = SharedExecutionBudget(prof)
                b.downloaded_bytes = prof.max_total_bytes
                snap = b.snapshot(reason_override="byte_budget_exhausted")
                diag = classify_website(http_status=200, html="<html>ok</html>")
                suff = assess_evidence_sufficiency(website_url=url, fetch_ok=True, business_name="Acme")
                trace = AdaptiveExecutionTrace(
                    crawl_profile="balanced", initial_engine="http",
                    website_classification=diag.classification.value, classification_reasons=diag.reasons,
                    engine_promotion_reasons=(), engines_used=("http",),
                    evidence_sufficiency=suff.to_dict(), cache_hits=0, cache_stale_hits=0, cache_misses=1,
                    revalidated_304=0, pages_attempted=1, pages_inspected=1, failed_pages=0,
                    network_transfer_bytes=prof.max_total_bytes, decompressed_bytes=0, execution_duration_s=0.1,
                    deterministic_interactions=0, agent_actions=0, agent_model_calls=0, agent_tokens=0,
                    agent_escalated=False, agent_candidate_only=False,
                    resource_limit_events=("byte_budget_exhausted",),
                    stop_reason="byte_budget_exhausted", outcome_quality="partial",
                )
                return AdaptiveExecutionResult(fr, None, diag, suff, snap, trace)

        runtime = type("R", (), {"url_resolver": lambda h: ["93.184.216.34"]})()
        with patch("workers.pipeline.validate_worker_url", return_value=(True, None)):
            with self.assertRaisesRegex(TransientWorkerError, "Adaptive execution budget exhausted"):
                await _process_one_seed(
                    runtime, workspace_id="ws", run_id=1, seed=seed,
                    fetcher=_ExhaustedFetcher(), crawler=object(),
                    db_lock=asyncio.Lock(),
                    publish=lambda *a, **kw: self.fail("Partial exhausted crawl reached publish"),
                    crawl_profile="balanced", adaptive=True,
                )


class PostgresAdaptiveDurabilityTests(unittest.TestCase):
    def test_adaptive_crawl_postgres_publication_and_exhausted_retry_preserves_balance(self) -> None:
        database_url = os.environ.get("TEST_DATABASE_URL", "")
        if "phase11_test" not in database_url:
            self.skipTest("TEST_DATABASE_URL pointing to phase11_test is not set")

        from src.storage.artifacts import LocalArtifactStore
        from src.storage.factory import create_repositories
        from workers.config import WorkerSettings
        from workers.events import JobEventPublisher
        from workers.pipeline import WorkerRuntime, execute_crawl_urls

        seed_url = "https://adaptive-pg.example/"
        html = (
            "<html><head><title>Adaptive PG</title></head><body><h1>Adaptive PG</h1>"
            + ("<p>Quality local roofing and gutter installation in Austin.</p>" * 4)
            + "<p>Email roof@adaptive-pg.example or call +1 512 555 0149</p></body></html>"
        )

        class _OkFetcher:
            adaptive = True
            crawl_profile = resolve_crawl_profile("fast")

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def crawl_adaptive(self, url, **kwargs):
                fr = FetchResult(url, url, True, 200, html, "Adaptive PG", None, downloaded_bytes=300)
                prof = resolve_crawl_profile("fast")
                b = SharedExecutionBudget(prof)
                diag = classify_website(http_status=200, html=html)
                suff = assess_evidence_sufficiency(website_url=url, fetch_ok=True, business_name="Adaptive PG")
                trace = AdaptiveExecutionTrace(
                    crawl_profile="fast", initial_engine="http", website_classification=diag.classification.value,
                    classification_reasons=diag.reasons, engine_promotion_reasons=(), engines_used=("http",),
                    evidence_sufficiency=suff.to_dict(), cache_hits=0, cache_stale_hits=0, cache_misses=1,
                    revalidated_304=0, pages_attempted=1, pages_inspected=1, failed_pages=0,
                    network_transfer_bytes=300, decompressed_bytes=300, execution_duration_s=0.01,
                    deterministic_interactions=0, agent_actions=0, agent_model_calls=0, agent_tokens=0,
                    agent_escalated=False, agent_candidate_only=False, resource_limit_events=(),
                    stop_reason="evidence_sufficient", outcome_quality="complete",
                )
                return AdaptiveExecutionResult(fr, None, diag, suff, b.snapshot(), trace)

        with tempfile.TemporaryDirectory() as tmp:
            bundle = create_repositories(database_url=database_url)
            try:
                ident = uuid.uuid4().hex[:12]
                ws = str(bundle.workspaces.create_workspace(name="Adaptive PG", slug="apg-" + ident, credit_balance=5)["id"])
                job = bundle.jobs.create_job(ws, job_type="crawl_urls", total_items=1)
                runtime = WorkerRuntime(
                    settings=WorkerSettings(database_url=database_url, enforce_credits=True),
                    repositories=bundle,
                    artifact_store=LocalArtifactStore(Path(tmp)),
                    publisher=JobEventPublisher(bundle.jobs),
                    browser_semaphore=asyncio.Semaphore(1),
                    fetcher_factory=_OkFetcher,
                    url_resolver=lambda h: ["93.184.216.34"],
                )
                res = asyncio.run(execute_crawl_urls(
                    runtime, workspace_id=ws, job_id=str(job["id"]),
                    params={"urls": [seed_url], "crawl_profile": "fast", "adaptive": True},
                ))
                self.assertEqual(res["credits_consumed"], 1)
                self.assertEqual(bundle.workspaces.get_billing_summary(ws)["credit_balance"], 4)
                lid = bundle.leads.get_lead_id_by_url(ws, normalize_url_for_dedupe(seed_url))
                self.assertIsNotNone(lid)
                intel = bundle.leads.lead_intelligence(ws, lid)
                self.assertEqual(intel["lead"]["email"], "roof@adaptive-pg.example")
                # Retry must charge 0 additional credits
                res2 = asyncio.run(execute_crawl_urls(
                    runtime, workspace_id=ws, job_id=str(job["id"]),
                    params={"urls": [seed_url], "crawl_profile": "fast", "adaptive": True},
                ))
                self.assertEqual(res2["credits_consumed"], 1)
                self.assertEqual(bundle.workspaces.get_billing_summary(ws)["credit_balance"], 4)
            finally:
                if bundle.engine is not None:
                    bundle.engine.dispose()


if __name__ == "__main__":
    unittest.main()

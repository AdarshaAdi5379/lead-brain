"""Live PostgreSQL + pgvector + Alembic integration tests (Phase M2).

Destructive. Requires an explicit TEST_DATABASE_URL for a disposable test database.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url

from src.billing.plans import current_month_start
from src.enrichment.cache import CacheEntry, PostgresEnrichmentCache

from src.opportunities.base import Opportunity, OpportunityReport
from src.scoring.base import LeadScore
from src.search.config import SearchConfig
from src.search.pg_vector_store import PgVectorStore
from src.search.query import SearchQuery
from src.search.search_service import SearchService
from src.storage.factory import create_repositories
from src.storage.leads import LeadUpsert
from src.storage.job_seeds import LostSeedClaim, PostgresJobSeedRepository, seed_key
from src.storage.postgres import create_pg_engine
from src.storage.runs import RunStats

_PG_URL = os.environ.get("TEST_DATABASE_URL", "").strip()


def _alembic_cfg(url: str) -> Config:
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


@unittest.skipUnless(_PG_URL.startswith("postgresql"), "TEST_DATABASE_URL not set")
class PostgresPgVectorIntegrationTest(unittest.TestCase):
    def test_atomic_score_refresh(self):
        from unittest.mock import patch
        from src.services.refresh import refresh_workspace

        repo = self.bundle.leads
        for ws in (self.ws_a_id, self.ws_b_id):
            repo.upsert_lead(ws, LeadUpsert("https://example.test", business_name="Example", score=999))
        lid = repo.get_lead_id_by_url(self.ws_a_id, "https://example.test")
        service = SearchService(pg_engine=self.engine, workspace_id=str(self.ws_a_id))
        with patch.object(service.store, "upsert", side_effect=RuntimeError("index failed")):
            with self.assertRaisesRegex(RuntimeError, "index failed"):
                refresh_workspace(service)
        self.assertEqual(repo.get_lead(self.ws_a_id, lid)["score"], 999)
        for _ in range(2):
            self.assertEqual(refresh_workspace(service).indexed, 1)
            item = repo.lead_intelligence(self.ws_a_id, lid)
            score = item["score"]["final_score"]
            self.assertEqual(score, item["lead"]["score"])
            with self.engine.connect() as conn:
                self.assertEqual(conn.scalar(text("SELECT metadata_json->>'lead_score' FROM lead_embeddings "
                                                  "WHERE lead_id=:id"), {"id": lid}), str(score))
        self.assertEqual(repo.list_leads(self.ws_b_id)[0]["score"], 999)

    def test_existing_business_migration_and_resolved_publication(self):
        from tests.test_phase9_evidence import verify_business_publication
        cfg = _alembic_cfg(_PG_URL)
        command.downgrade(cfg, "0005_intelligence_observations")
        try:
            with self.engine.begin() as conn:
                conn.execute(text("INSERT INTO leads(id,workspace_id,business_name,website_url,normalized_url,address,notes) "
                                  "VALUES(42,:ws,'Old','https://old.test','https://old.test','1 Main','keep')"),
                             {"ws": self.ws_a_id})
                conn.execute(text("INSERT INTO lead_technologies(workspace_id,lead_id,technology_name,category,confidence) "
                                  "VALUES(:ws,42,'CMS','cms',90)"), {"ws": self.ws_a_id})
                conn.execute(text("INSERT INTO intelligence_observations(workspace_id,lead_id,field,value,"
                                  "source_url,content_hash,method,verification_status) VALUES "
                                  "(:ws,42,'email','legacy@old.test','https://old.test','abcd','mailto','observed')"),
                             {"ws": self.ws_a_id})
        finally:
            command.upgrade(cfg, "head")
        self.assertEqual(self.bundle.leads.get_lead(self.ws_a_id, 42)["email"], "legacy@old.test")
        repo = self.bundle.leads
        key = repo.upsert_lead(self.ws_a_id, LeadUpsert("https://old.test", business_name="Old", address="1 Main"))
        self.assertEqual(repo.get_lead_id_by_business_id(self.ws_a_id, key), 42)
        old = repo.lead_intelligence(self.ws_a_id, 42)
        self.assertEqual(old["lead"]["notes"], "keep")
        self.assertEqual(old["detections"][0]["technology_name"], "CMS")
        verify_business_publication(self, repo, self.ws_a_id, self.ws_b_id)

    def test_discovery_retains_shared_branches_and_publishes_offline_seed(self):
        from dataclasses import replace
        from types import SimpleNamespace
        from src.url_loader import SeedRow
        from workers.pipeline import _process_one_seed

        ws = str(self.ws_a_id)
        execution = PostgresJobSeedRepository(self.engine)
        job = self.bundle.jobs.create_job(ws, job_type="discover_and_crawl", total_items=4)
        jid = str(job["id"])
        discovery = execution.claim_discovery(ws, jid)
        first = SeedRow("Acme", "services", "https://shared.test", "Austin", "TX", address="1 Main")
        second = replace(first, address="2 Main")
        offline = replace(first, address="3 Main", url=None)
        self.assertTrue(execution.complete_discovery(ws, jid, discovery, [first, first, second, offline]))
        self.assertEqual(execution.load_seeds(ws, jid), [first, second, offline])
        key = seed_key(2, None, offline.business_name)
        token = execution.claim(ws, jid, key)
        repo = self.bundle.leads

        def publish(writer, **kwargs):
            return execution.publish(ws, jid, key, token, repo, writer, **kwargs)

        asyncio.run(_process_one_seed(SimpleNamespace(repositories=self.bundle), workspace_id=ws,
                                      run_id=repo.start_run(ws), seed=offline, fetcher=None, crawler=None,
                                      db_lock=asyncio.Lock(), publish=publish))
        summary = execution.summary(ws, jid)
        self.assertEqual(summary["consumed"], 0)
        self.assertEqual(summary["processed"], 1)
        [(published_key, lid)] = summary["pending_index"]
        self.assertEqual(published_key, key)
        intel = repo.lead_intelligence(ws, lid)
        self.assertEqual(intel["lead"]["address"], "3 Main")
        self.assertEqual(intel["lead"]["score"], intel["score"]["final_score"])
        self.assertIsNone(execution.claim(ws, jid, key))

    def test_observations_are_workspace_scoped_and_rollback_with_publication(self) -> None:
        from src.url_loader import SeedRow
        leads = self.bundle.leads
        key = leads.upsert_lead(self.ws_a_id, LeadUpsert(website_url="https://evidence.example", business_name="Evidence"))
        lead_id = leads.get_lead_id_by_url(self.ws_a_id, key)
        row = {"field": "email", "value": "hello@evidence.example", "source_url": "https://evidence.example/contact",
               "observed_at": "2026-01-01T00:00:00+00:00", "content_hash": "a" * 64,
               "method": "mailto", "verification_status": "observed"}
        job = self.bundle.jobs.create_job(self.ws_a_id, job_type="crawl_urls", total_items=1)
        execution = PostgresJobSeedRepository(self.engine)
        seed = SeedRow("Evidence", "services", "https://evidence.example", "", "")
        execution.ensure(str(self.ws_a_id), str(job["id"]), [seed])
        key = seed_key(0, seed.url, seed.business_name)
        token = execution.claim(str(self.ws_a_id), str(job["id"]), key)
        def writer():
            leads.record_observations(self.ws_a_id, lead_id, [row])
            raise RuntimeError("simulate interrupted publication")
        with self.assertRaises(RuntimeError):
            execution.publish(str(self.ws_a_id), str(job["id"]), key, token, leads, writer,
                              billable=True, extraction_ok=True, cost_usd=0, input_tokens=0,
                              output_tokens=0, llm_skipped=False)
        self.assertEqual(leads.lead_intelligence(self.ws_a_id, lead_id)["observations"], [])
        leads.record_observations(self.ws_a_id, lead_id, [row])
        result = leads.lead_intelligence(self.ws_a_id, lead_id)
        self.assertEqual(result["resolved_evidence"]["email"]["value"], row["value"])
        self.assertIsNone(leads.lead_intelligence(self.ws_b_id, lead_id))
        with self.assertRaises(ValueError):
            leads.record_observations(self.ws_b_id, lead_id, [row])
        duplicate = LeadUpsert(website_url="https://evidence.example/other", business_name="Evidence")
        b_key = leads.upsert_lead(self.ws_b_id, duplicate)
        self.assertIsNotNone(leads.get_lead_id_by_url(self.ws_b_id, b_key))
        self.assertEqual(leads.duplicate_candidates(self.ws_a_id, lead_id), [])

    @classmethod
    def setUpClass(cls) -> None:
        cfg = _alembic_cfg(_PG_URL)
        # The old schema cannot represent shared URLs. Clear disposable fixtures
        # before resetting migrations, never merge branches on downgrade.
        if make_url(_PG_URL).database not in {"leadbrain_test", "leadbrain_phase11_test"}:
            raise RuntimeError("Refusing to reset a non-test PostgreSQL database")
        engine = create_pg_engine(_PG_URL)
        with engine.begin() as conn:
            if conn.scalar(text("SELECT to_regclass('leads')")):
                conn.execute(text("TRUNCATE leads CASCADE"))
        engine.dispose()
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")
        cls.engine = create_pg_engine(_PG_URL)
        cls.bundle = create_repositories(database_url=_PG_URL)

    @classmethod
    def tearDownClass(cls) -> None:
        if getattr(cls, "bundle", None) and cls.bundle.engine is not None:
            cls.bundle.engine.dispose()
        if getattr(cls, "engine", None) is not None:
            cls.engine.dispose()

    def setUp(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    "TRUNCATE TABLE job_seeds, chat_messages, chat_sessions, lead_embeddings, "
                    "business_opportunities, lead_scores, visual_page_audits, visual_audits, "
                    "seo_page_audits, seo_audits, lead_technologies, leads, runs, "
                    "credit_ledger, jobs, subscriptions, workspace_members, users, workspaces, "
                    "website_enrichment_cache, workspace_api_keys RESTART IDENTITY CASCADE"
                )
            )
        assert self.bundle.workspaces is not None
        self.ws_a = self.bundle.workspaces.create_workspace(
            name="Workspace A", slug="ws-a", credit_balance=10
        )
        self.ws_b = self.bundle.workspaces.create_workspace(
            name="Workspace B", slug="ws-b", credit_balance=5
        )
        self.ws_a_id = self.ws_a["id"]
        self.ws_b_id = self.ws_b["id"]

    def test_pgvector_hnsw_and_gin_indexes_exist(self) -> None:
        with self.engine.connect() as conn:
            indexes = {
                row[0]
                for row in conn.execute(
                    text("SELECT indexname FROM pg_indexes WHERE tablename = 'lead_embeddings'")
                )
            }
            ext = conn.execute(
                text("SELECT extname FROM pg_extension WHERE extname = 'vector'")
            ).scalar_one_or_none()
        self.assertEqual(ext, "vector")
        self.assertIn("ix_lead_embeddings_embedding_hnsw", indexes)
        self.assertIn("ix_lead_embeddings_search_vector", indexes)

    def test_search_hides_stale_index_until_publication_is_indexed(self) -> None:
        from src.url_loader import SeedRow

        ws = str(self.ws_a_id)
        url = "https://search-pending.example.com"
        norm = self.bundle.leads.upsert_lead(ws, LeadUpsert(
            website_url=url, business_name="Search Pending", score=70,
            extraction_success=True,
        ))
        lid = self.bundle.leads.get_lead_id_by_url(ws, norm)
        self.assertIsNotNone(lid)
        vector = [1.0 / 384] * 384
        store = PgVectorStore(self.engine, ws, dimensions=384)
        store.upsert(lead_id=lid, vector=vector, metadata={},
                     document_text="Search Pending plumber Austin",
                     document_hash="initial", embedding_hash="initial",
                     embedder_id="test")
        self.assertIn(lid, store.search_keyword("plumber", ["plumber"]))
        self.assertEqual(store.query(vector, 5)[0].lead_id, lid)

        seed = SeedRow("Search Pending", "plumber", url, "Austin", "TX")
        job = self.bundle.jobs.create_job(ws, job_type="crawl_urls", total_items=1)
        jid = str(job["id"])
        execution = PostgresJobSeedRepository(self.engine)
        execution.ensure(ws, jid, [seed])
        key = seed_key(0, url, seed.business_name)
        token = execution.claim(ws, jid, key)
        execution.publish(ws, jid, key, token, self.bundle.leads, lambda: lid,
                          billable=True, extraction_ok=True, cost_usd=0,
                          input_tokens=0, output_tokens=0, llm_skipped=False)
        self.assertEqual(store.search_keyword("plumber", ["plumber"]), {})
        self.assertEqual(store.query(vector, 5), [])
        service = SearchService(pg_engine=self.engine, workspace_id=ws)
        from unittest.mock import patch
        with patch.object(service.store, "upsert", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                service.rebuild_index()
        self.assertEqual(store.get_embedding_row(lid)["document_hash"], "initial")
        self.assertEqual(store.query(vector, 5), [])
        self.assertEqual(service.rebuild_index().indexed, 1)
        self.assertEqual(self.bundle.leads.get_lead(ws, lid)["score"], 70)
        self.assertIn(lid, store.search_keyword("pending", ["pending"]))
        self.assertEqual(store.query(vector, 5)[0].lead_id, lid)

    def test_tenant_isolation_and_per_workspace_dedupe(self) -> None:
        leads = self.bundle.leads
        run_a = leads.start_run(self.ws_a_id)
        run_b = leads.start_run(self.ws_b_id)

        shared_url = "https://shared-plumbing.example.com"
        norm_a = leads.upsert_lead(
            self.ws_a_id,
            LeadUpsert(
                website_url=shared_url,
                business_name="Alpha Plumbing",
                phone="512-555-0100",
                city="Austin",
                state="TX",
                category="plumber",
                score=82,
                priority="Hot",
                extraction_success=True,
                run_id=run_a,
            ),
        )
        norm_b = leads.upsert_lead(
            self.ws_b_id,
            LeadUpsert(
                website_url=shared_url,
                business_name="Beta Plumbing",
                phone="214-555-0200",
                city="Dallas",
                state="TX",
                category="plumber",
                score=65,
                priority="Warm",
                extraction_success=True,
                run_id=run_b,
            ),
        )
        self.assertNotEqual(norm_a, norm_b)

        lid_a = leads.get_lead_id_by_url(self.ws_a_id, norm_a)
        lid_b = leads.get_lead_id_by_url(self.ws_b_id, norm_b)
        self.assertIsNotNone(lid_a)
        self.assertIsNotNone(lid_b)
        self.assertNotEqual(lid_a, lid_b)
        assert lid_a is not None and lid_b is not None

        # Re-upsert in Workspace A with blank/null contact must preserve stored values.
        leads.upsert_lead(
            self.ws_a_id,
            LeadUpsert(
                website_url=shared_url,
                business_id=norm_a,
                business_name="   ",
                phone=None,
                city="",
                score=85,
                priority="Hot",
                extraction_success=True,
                run_id=run_a,
            ),
        )
        lead_a = leads.get_lead(self.ws_a_id, lid_a)
        assert lead_a is not None
        self.assertEqual(lead_a["business_name"], "Alpha Plumbing")
        self.assertEqual(lead_a["phone"], "512-555-0100")
        self.assertEqual(lead_a["city"], "Austin")

        # Tenant isolation across reads, mutations, and child-table attachment.
        self.assertIsNone(leads.get_lead(self.ws_a_id, lid_b))
        self.assertFalse(leads.update_lead_actions(self.ws_a_id, lid_b, outreach_sent=True, notes="hack"))
        self.assertEqual([r["business_name"] for r in leads.list_leads(self.ws_a_id)], ["Alpha Plumbing"])
        self.assertEqual([r["business_name"] for r in leads.list_leads(self.ws_b_id)], ["Beta Plumbing"])
        with self.assertRaises(ValueError):
            leads.replace_score(
                self.ws_a_id,
                lid_b,
                LeadScore(
                    final_score=10,
                    priority_label="Avoid",
                    dimension_scores={},
                    dimension_reasons={},
                    top_positive_reasons=[],
                    top_negative_reasons=[],
                    recommended_outreach_angle="",
                ),
            )

        leads.update_run_stats(self.ws_a_id, run_a, RunStats(1, 1, 0, 0.0))
        leads.complete_run(self.ws_a_id, run_a)

    def test_workspace_credits_jobs_and_chat_isolation(self) -> None:
        ws_repo = self.bundle.workspaces
        job_repo = self.bundle.jobs
        chat_repo = self.bundle.chat
        assert ws_repo is not None and job_repo is not None

        user = ws_repo.upsert_user(email="owner@example.com", clerk_user_id="user_1", full_name="Owner")
        member = ws_repo.add_member(self.ws_a_id, user["id"], role="owner")
        self.assertEqual(member["role"], "owner")

        job_a = job_repo.create_job(self.ws_a_id, job_type="crawl_urls", params={"urls": ["https://a.com"]}, total_items=1)
        self.assertIsNone(job_repo.get_job(self.ws_b_id, job_a["id"]))
        self.assertEqual(len(job_repo.list_jobs(self.ws_b_id)), 0)

        entry1 = ws_repo.record_credit_delta(
            self.ws_a_id, delta=-3, reason="job_reserve", job_id=job_a["id"], idempotency_key="res-1"
        )
        entry2 = ws_repo.record_credit_delta(
            self.ws_a_id, delta=-3, reason="job_reserve", job_id=job_a["id"], idempotency_key="res-1"
        )
        self.assertEqual(entry1["id"], entry2["id"])
        self.assertEqual(entry2["balance_after"], 7)
        self.assertTrue(ws_repo.has_ledger_idempotency_key(self.ws_a_id, "res-1"))
        self.assertFalse(ws_repo.has_ledger_idempotency_key(self.ws_b_id, "res-1"))

        with self.assertRaises(ValueError):
            ws_repo.record_credit_delta(self.ws_a_id, delta=-100, reason="overdraw")

        updated_job = job_repo.update_job_progress(
            self.ws_a_id, job_a["id"], status="completed", processed_items=1
        )
        assert updated_job is not None
        self.assertEqual(updated_job["status"], "completed")

        chat_repo.create_session(self.ws_a_id, "sess-1")
        chat_repo.append_message(self.ws_a_id, session_id="sess-1", role="user", message="secret A")
        self.assertEqual(len(chat_repo.messages_for_session(self.ws_b_id, "sess-1")), 0)
        self.assertEqual(len(chat_repo.messages_for_session(self.ws_a_id, "sess-1")), 1)
        chat_repo.append_message(self.ws_a_id, session_id="sess-1", role="assistant", message="answer A")
        self.assertEqual(
            chat_repo.count_monthly_assistant_messages(self.ws_a_id, since=current_month_start()),
            1,
        )
        self.assertEqual(
            chat_repo.count_monthly_assistant_messages(self.ws_b_id, since=current_month_start()),
            0,
        )

    def test_pgvector_search_unification_and_isolation(self) -> None:
        leads = self.bundle.leads
        run_a = leads.start_run(self.ws_a_id)
        run_b = leads.start_run(self.ws_b_id)

        norm_a = leads.upsert_lead(
            self.ws_a_id,
            LeadUpsert(
                website_url="https://taco-a.example.com",
                business_name="Austin Taco Bistro",
                category="Restaurant",
                city="Austin",
                state="TX",
                score=78,
                priority="Hot",
                extraction_success=True,
                run_id=run_a,
            ),
        )
        norm_b = leads.upsert_lead(
            self.ws_b_id,
            LeadUpsert(
                website_url="https://taco-b.example.com",
                business_name="Secret Rival Bistro",
                category="Restaurant",
                city="Austin",
                state="TX",
                score=90,
                priority="Hot",
                extraction_success=True,
                run_id=run_b,
            ),
        )
        lid_a = leads.get_lead_id_by_url(self.ws_a_id, norm_a)
        lid_b = leads.get_lead_id_by_url(self.ws_b_id, norm_b)
        assert lid_a is not None and lid_b is not None

        leads.replace_seo_audit(self.ws_a_id, lid_a, {"site_score": 32, "overall_health": "Poor"}, [])
        leads.replace_opportunities(
            self.ws_a_id,
            lid_a,
            OpportunityReport(
                opportunities=(
                    Opportunity(
                        category="seo_improvement",
                        label="SEO Improvement",
                        score=88,
                        severity="high",
                        confidence=95,
                        evidence=("Missing meta",),
                        recommended_services=("Local SEO",),
                        business_impact="More traffic",
                        implementation_effort="Low",
                    ),
                ),
                opportunity_priority="High Revenue Potential",
                top_opportunity="SEO Improvement",
                top_opportunity_score=88,
                opportunity_count=1,
            ),
        )

        cfg = SearchConfig(embedder="hash", hash_dimensions=384, vector_store="pgvector")
        svc_a = SearchService(pg_engine=self.engine, workspace_id=str(self.ws_a_id), config=cfg)
        svc_b = SearchService(pg_engine=self.engine, workspace_id=str(self.ws_b_id), config=cfg)

        stats_a = svc_a.index_run(run_a)
        stats_b = svc_b.index_run(run_b)
        self.assertEqual(stats_a.indexed, 1)
        self.assertEqual(stats_b.indexed, 1)
        self.assertEqual(svc_a.count(), 1)
        self.assertEqual(svc_b.count(), 1)

        for mode in ("hybrid", "semantic", "keyword"):
            hits = svc_a.search(SearchQuery(text="Austin Restaurant poor SEO", mode=mode, top_k=10))
            self.assertEqual([h.lead_id for h in hits], [lid_a])
            self.assertEqual(hits[0].business_name, "Austin Taco Bistro")

        # Cross-tenant pgvector lookup cannot leak workspace B's lead.
        store_a = PgVectorStore(self.engine, self.ws_a_id, dimensions=384)
        self.assertIsNone(store_a.get_embedding_row(lid_b))

    def test_worker_crawl_job_and_pgvector_indexing(self) -> None:
        from tests.test_workers_m4 import _FakeFetcher, _FakeRedisPubSub, _resolver
        from src.storage.artifacts import LocalArtifactStore
        from workers.config import WorkerSettings
        from workers.events import JobEventPublisher
        from workers.pipeline import WorkerRuntime
        from workers.tasks import crawl_urls_job

        with tempfile.TemporaryDirectory() as tmp_dir:
            artifacts = LocalArtifactStore(Path(tmp_dir) / "r2", base_url="https://r2.example.com")
            redis_pub = _FakeRedisPubSub()
            fetcher = _FakeFetcher()
            settings = WorkerSettings(
                database_url=_PG_URL,
                pgvector_dimensions=384,
                max_concurrent_browsers=2,
            )
            runtime = WorkerRuntime(
                settings=settings,
                repositories=self.bundle,
                artifact_store=artifacts,
                publisher=JobEventPublisher(self.bundle.jobs, redis_client=redis_pub),
                browser_semaphore=asyncio.Semaphore(2),
                fetcher_factory=lambda: fetcher,
                url_resolver=_resolver,
                search_factory=lambda ws_id: SearchService(
                    pg_engine=self.engine,
                    workspace_id=ws_id,
                    pg_dimensions=384,
                    config=SearchConfig(embedder="hash", hash_dimensions=384, vector_store="pgvector"),
                ),
            )
            job = self.bundle.jobs.create_job(
                self.ws_a_id,
                job_type="crawl_urls",
                params={
                    "urls": [
                        "https://acme-dental.example.com",
                        "http://127.0.0.1:8080/admin",
                    ]
                },
                total_items=2,
            )
            res = asyncio.run(
                crawl_urls_job(
                    {"runtime": runtime, "job_try": 1, "max_tries": 3},
                    workspace_id=str(self.ws_a_id),
                    job_id=str(job["id"]),
                    params=job["params_json"],
                )
            )
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["credits_reserved"], 2)
            self.assertEqual(res["credits_consumed"], 1)
            self.assertEqual(res["credits_refunded"], 1)
            self.assertEqual(self.bundle.workspaces.get_billing_summary(self.ws_a_id)["credit_balance"], 9)

            lid = self.bundle.leads.get_lead_id_by_url(
                self.ws_a_id, "https://acme-dental.example.com"
            )
            self.assertIsNotNone(lid)
            intel = self.bundle.leads.lead_intelligence(self.ws_a_id, int(lid))
            assert intel is not None and intel.get("visual") is not None
            pages = self.bundle.leads.visual_page_audits(self.ws_a_id, int(intel["visual"]["id"]))
            self.assertTrue(any(artifacts.exists(p["screenshot_path"]) for p in pages if p.get("screenshot_path")))

            search_svc = SearchService(
                pg_engine=self.engine,
                workspace_id=str(self.ws_a_id),
                pg_dimensions=384,
                config=SearchConfig(embedder="hash", hash_dimensions=384, vector_store="pgvector"),
            )
            hits = search_svc.search(SearchQuery(text="Acme Dental Austin", mode="hybrid", top_k=5))
            self.assertGreaterEqual(len(hits), 1)
            self.assertEqual(hits[0].lead_id, lid)

    def test_seed_claim_expiry_isolation_and_rollback(self) -> None:
        from src.url_loader import SeedRow

        execution = PostgresJobSeedRepository(self.engine)
        job = self.bundle.jobs.create_job(self.ws_a_id, job_type="crawl_urls", total_items=1)
        jid = str(job["id"])
        seed = SeedRow("Acme", "plumber", "https://acme.example.com", "Austin", "TX")
        execution.ensure(str(self.ws_a_id), jid, [seed])
        key = seed_key(0, seed.url, seed.business_name)
        with self.assertRaises(ValueError):
            execution.ensure(str(self.ws_b_id), jid, [seed])
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda _: execution.claim(str(self.ws_a_id), jid, key), (0, 1)))
        self.assertEqual(sum(bool(c) for c in claims), 1)
        token = next(c for c in claims if c)
        with self.engine.begin() as conn:
            conn.execute(text("UPDATE job_seeds SET lease_expires_at = now() - interval '1 second' WHERE job_id = :job"), {"job": job["id"]})
        replacement = execution.claim(str(self.ws_a_id), jid, key)
        self.assertIsNotNone(replacement)
        with self.assertRaises(LostSeedClaim):
            execution.publish(str(self.ws_a_id), jid, key, token, self.bundle.leads,
                              lambda: None, billable=True, extraction_ok=True, cost_usd=0,
                              input_tokens=0, output_tokens=0, llm_skipped=False)
        self.assertTrue(execution.record_cost(str(self.ws_a_id), jid, key, replacement,
                                              cost_usd=0.12, input_tokens=10, output_tokens=5))
        self.assertTrue(execution.record_cost(str(self.ws_a_id), jid, key, replacement,
                                              cost_usd=0.12, input_tokens=10, output_tokens=5))

        def broken_writer():
            self.bundle.leads.upsert_lead(self.ws_a_id, LeadUpsert(
                website_url=seed.url, business_name="Acme", run_id=None, score=80))
            raise RuntimeError("injected failure after lead upsert")

        with self.assertRaisesRegex(RuntimeError, "injected failure"):
            execution.publish(str(self.ws_a_id), jid, key, replacement, self.bundle.leads,
                              broken_writer, billable=True, extraction_ok=True, cost_usd=0.12,
                              input_tokens=10, output_tokens=5, llm_skipped=False)
        self.assertIsNone(self.bundle.leads.get_lead_id_by_url(self.ws_a_id, "https://acme.example.com"))
        self.assertEqual(execution.summary(str(self.ws_a_id), jid)["consumed"], 0)
        self.assertAlmostEqual(execution.summary(str(self.ws_a_id), jid)["cost_usd"], 0.12)
        self.assertEqual(execution.summary(str(self.ws_a_id), jid)["input_tokens"], 10)
        self.assertTrue(execution.fail(str(self.ws_a_id), jid, key, replacement, retryable=True, error="injected"))
        next_token = execution.claim(str(self.ws_a_id), jid, key)
        self.assertIsNotNone(next_token)
        self.assertTrue(execution.record_cost(str(self.ws_a_id), jid, key, next_token,
                                              cost_usd=0.03, input_tokens=4, output_tokens=1))
        self.assertAlmostEqual(execution.summary(str(self.ws_a_id), jid)["cost_usd"], 0.15)

    def test_completed_seed_survives_retry_and_reconciles_once(self) -> None:
        from tests.test_workers_m4 import _FakeFetcher, _resolver
        from src.storage.artifacts import LocalArtifactStore
        from src.url_loader import SeedRow
        from workers.config import WorkerSettings
        from workers.credits import reconcile_job_credits, reserve_job_credits
        from workers.events import JobEventPublisher
        from workers.pipeline import WorkerRuntime, execute_crawl_seeds

        ws, jid = str(self.ws_a_id), None
        job = self.bundle.jobs.create_job(ws, job_type="crawl_urls", total_items=2)
        jid = str(job["id"])
        seeds = [SeedRow("First", "plumber", "https://first.example.com", "Austin", "TX"),
                 SeedRow("Second", "plumber", "https://second.example.com", "Austin", "TX")]
        execution = PostgresJobSeedRepository(self.engine)
        execution.ensure(ws, jid, seeds)
        reserve_job_credits(self.bundle.workspaces, ws, jid, count=2)
        key = seed_key(0, seeds[0].url, seeds[0].business_name)
        token = execution.claim(ws, jid, key)
        self.assertIsNotNone(token)

        def first_writer():
            normalized = self.bundle.leads.upsert_lead(ws, LeadUpsert(
                website_url=seeds[0].url, business_name="First", score=70,
                priority="Hot", extraction_success=True))
            return self.bundle.leads.get_lead_id_by_url(ws, normalized)

        execution.publish(ws, jid, key, token, self.bundle.leads, first_writer,
                          billable=True, extraction_ok=True, cost_usd=0.07,
                          input_tokens=11, output_tokens=4, llm_skipped=False)
        # Simulate process death immediately after the committed publication.
        fetcher = _FakeFetcher()
        with tempfile.TemporaryDirectory() as tmp_dir:
            runtime = WorkerRuntime(
                settings=WorkerSettings(database_url=_PG_URL, pgvector_dimensions=384),
                repositories=self.bundle, artifact_store=LocalArtifactStore(Path(tmp_dir)),
                publisher=JobEventPublisher(self.bundle.jobs), browser_semaphore=asyncio.Semaphore(2),
                fetcher_factory=lambda: fetcher, url_resolver=_resolver,
                search_factory=lambda work: SearchService(
                    pg_engine=self.engine, workspace_id=work, pg_dimensions=384,
                    config=SearchConfig(embedder="hash", hash_dimensions=384, vector_store="pgvector")),
            )
            result = asyncio.run(execute_crawl_seeds(runtime, workspace_id=ws, job_id=jid, seeds=seeds))
        self.assertEqual(result["status"], "completed")
        self.assertNotIn(seeds[0].url, fetcher.calls)
        self.assertIn(seeds[1].url, fetcher.calls)
        self.assertEqual(result["credits_consumed"], 2)
        self.assertEqual(result["llm_cost_usd"] >= 0.07, True)
        self.assertEqual(self.bundle.workspaces.get_billing_summary(ws)["credit_balance"], 8)
        self.assertEqual(reconcile_job_credits(self.bundle.workspaces, ws, jid, reserved=2, consumed=2), 0)
        self.assertEqual(execution.summary(ws, jid)["processed"], 2)

    def test_browser_resource_limit_preserves_publication_and_reconciles_without_charge(self) -> None:
        from tests.test_workers_m4 import _FakeFetcher, _resolver
        from src.scraping.browser_fetch import FetchResult
        from src.scraping.engine_contract import FailureKind
        from src.storage.artifacts import LocalArtifactStore
        from src.url_loader import SeedRow
        from workers.config import WorkerSettings
        from workers.credits import reconcile_job_credits
        from workers.events import JobEventPublisher
        from workers.pipeline import WorkerRuntime, execute_crawl_seeds

        class LimitedFetcher(_FakeFetcher):
            async def fetch(self, url):
                return FetchResult(url, None, False, None, None, None, "Browser resource limit",
                                   partial=True, failure_kind=FailureKind.LIMIT_EXCEEDED)
            fetch_fast = fetch

        ws = str(self.ws_a_id)
        seed = SeedRow("Stable", "plumber", "https://stable.example.com", "Austin", "TX")
        self.bundle.leads.upsert_lead(ws, LeadUpsert(website_url=seed.url, business_name="Stable", score=75))
        lid = self.bundle.leads.get_lead_id_by_url(ws, seed.url)
        job = self.bundle.jobs.create_job(ws, job_type="crawl_urls", total_items=1)
        jid = str(job["id"])
        balance = self.bundle.workspaces.get_billing_summary(ws)["credit_balance"]
        with tempfile.TemporaryDirectory() as folder:
            runtime = WorkerRuntime(settings=WorkerSettings(database_url=_PG_URL, pgvector_dimensions=384),
                repositories=self.bundle, artifact_store=LocalArtifactStore(Path(folder)),
                publisher=JobEventPublisher(self.bundle.jobs), browser_semaphore=asyncio.Semaphore(1),
                fetcher_factory=LimitedFetcher, url_resolver=_resolver)
            first = asyncio.run(execute_crawl_seeds(runtime, workspace_id=ws, job_id=jid, seeds=[seed]))
            second = asyncio.run(execute_crawl_seeds(runtime, workspace_id=ws, job_id=jid, seeds=[seed]))
        self.assertEqual(first["credits_consumed"], 0)
        self.assertEqual(second["credits_consumed"], 0)
        reconcile_job_credits(self.bundle.workspaces, ws, jid, reserved=1, consumed=0)
        self.assertEqual(self.bundle.leads.get_lead(ws, lid)["score"], 75)
        self.assertEqual(self.bundle.workspaces.get_billing_summary(ws)["credit_balance"], balance)

    def test_empty_rerun_and_partial_failure_preserve_published_intelligence(self) -> None:
        from src.fingerprinting.base import Detection
        from src.url_loader import SeedRow

        execution = PostgresJobSeedRepository(self.engine)
        ws = str(self.ws_a_id)
        seed = SeedRow("Acme", "plumber", "https://acme.example.com", "Austin", "TX")
        key = seed_key(0, seed.url, seed.business_name)
        report = OpportunityReport(opportunities=(Opportunity(
            category="seo_improvement", label="SEO", score=80, severity="High", confidence=90),),
            opportunity_count=1)

        def publish_round(job_id: str, token: str, *, empty: bool, broken: bool = False) -> None:
            def writer():
                normalized = self.bundle.leads.upsert_lead(ws, LeadUpsert(
                    website_url=seed.url, business_name="Acme", score=75, extraction_success=True))
                lid = self.bundle.leads.get_lead_id_by_url(ws, normalized)
                self.bundle.leads.replace_detections(ws, lid, [] if empty else [Detection(
                    name="WordPress", category="cms", confidence=90, evidence=("HTML",))])
                self.bundle.leads.replace_opportunities(ws, lid, OpportunityReport() if empty else report)
                if broken:
                    raise RuntimeError("publication interrupted")
                return lid
            execution.publish(ws, job_id, key, token, self.bundle.leads, writer,
                              billable=True, extraction_ok=True, cost_usd=0,
                              input_tokens=0, output_tokens=0, llm_skipped=False)

        def new_round() -> tuple[str, str]:
            job = self.bundle.jobs.create_job(ws, job_type="crawl_urls", total_items=1)
            jid = str(job["id"])
            execution.ensure(ws, jid, [seed])
            return jid, execution.claim(ws, jid, key)

        first_job, first_token = new_round()
        publish_round(first_job, first_token, empty=False)
        lid = self.bundle.leads.get_lead_id_by_url(ws, seed.url)
        second_job, second_token = new_round()
        with self.assertRaisesRegex(RuntimeError, "publication interrupted"):
            publish_round(second_job, second_token, empty=True, broken=True)
        intel = self.bundle.leads.lead_intelligence(ws, lid)
        self.assertEqual(len(intel["detections"]), 1)
        self.assertEqual(len(intel["opportunities"]), 1)
        publish_round(second_job, second_token, empty=True)
        intel = self.bundle.leads.lead_intelligence(ws, lid)
        self.assertEqual(intel["detections"], [])
        self.assertEqual(intel["opportunities"], [])

    def test_cancel_reconcile_is_idempotent_and_progress_is_monotonic(self) -> None:
        from src.url_loader import SeedRow
        from workers.credits import reconcile_job_credits, reserve_job_credits

        ws = str(self.ws_a_id)
        job = self.bundle.jobs.create_job(ws, job_type="crawl_urls", total_items=2)
        jid = str(job["id"])
        seeds = [SeedRow("One", "plumber", "https://one.example.com", "Austin", "TX"),
                 SeedRow("Two", "plumber", "https://two.example.com", "Austin", "TX")]
        execution = PostgresJobSeedRepository(self.engine)
        execution.ensure(ws, jid, seeds)
        reserve_job_credits(self.bundle.workspaces, ws, jid, count=2)
        key = seed_key(0, seeds[0].url, seeds[0].business_name)
        token = execution.claim(ws, jid, key)
        execution.publish(ws, jid, key, token, self.bundle.leads,
                          lambda: None, billable=True, extraction_ok=True,
                          cost_usd=0.03, input_tokens=1, output_tokens=1, llm_skipped=False)
        self.bundle.jobs.update_job_progress(ws, jid, status="running", processed_items=1)
        self.bundle.jobs.update_job_progress(ws, jid, status="running", processed_items=0)
        self.assertEqual(self.bundle.jobs.get_job(ws, jid)["processed_items"], 1)
        self.assertEqual(execution.terminate(ws, jid, "canceled"), "canceled")
        self.bundle.jobs.update_job_progress(ws, jid, status="running", processed_items=0)
        self.assertEqual(self.bundle.jobs.get_job(ws, jid)["status"], "canceled")
        self.assertIsNone(execution.claim(ws, jid, seed_key(1, seeds[1].url, seeds[1].business_name)))
        self.assertEqual(execution.summary(ws, jid)["consumed"], 1)
        self.assertIn((ws, jid, 2, "canceled"), execution.terminal_reservations())
        self.assertEqual(reconcile_job_credits(self.bundle.workspaces, ws, jid, reserved=2, consumed=1), 1)
        self.assertEqual(reconcile_job_credits(self.bundle.workspaces, ws, jid, reserved=2, consumed=1), 1)
        self.assertEqual(self.bundle.workspaces.get_billing_summary(ws)["credit_balance"], 9)
        self.assertNotIn((ws, jid, 2, "canceled"), execution.terminal_reservations())

    def test_permanent_failure_preserves_committed_seed_and_refunds_rest(self) -> None:
        from src.url_loader import SeedRow
        from workers.credits import reconcile_job_credits, reserve_job_credits

        ws = str(self.ws_a_id)
        job = self.bundle.jobs.create_job(ws, job_type="crawl_urls", total_items=2)
        jid = str(job["id"])
        seeds = [SeedRow("One", "plumber", "https://one.example.com", "Austin", "TX"),
                 SeedRow("Two", "plumber", "https://two.example.com", "Austin", "TX")]
        execution = PostgresJobSeedRepository(self.engine)
        execution.ensure(ws, jid, seeds)
        reserve_job_credits(self.bundle.workspaces, ws, jid, count=2)
        key = seed_key(0, seeds[0].url, seeds[0].business_name)
        token = execution.claim(ws, jid, key)
        execution.publish(ws, jid, key, token, self.bundle.leads,
                          lambda: None, billable=True, extraction_ok=True,
                          cost_usd=0.04, input_tokens=2, output_tokens=1, llm_skipped=False)
        self.assertEqual(execution.terminate(ws, jid, "failed"), "failed")
        summary = execution.summary(ws, jid)
        self.assertEqual((summary["processed"], summary["failed"], summary["consumed"]), (2, 1, 1))
        reconcile_job_credits(self.bundle.workspaces, ws, jid, reserved=2, consumed=summary["consumed"])
        self.assertEqual(self.bundle.workspaces.get_billing_summary(ws)["credit_balance"], 9)

    def test_recovery_scan_excludes_live_leases_and_terminal_jobs(self) -> None:
        from src.url_loader import SeedRow

        ws = str(self.ws_a_id)
        execution = PostgresJobSeedRepository(self.engine)
        seed = SeedRow("Recover", "plumber", "https://recover.example.com", "Austin", "TX")
        job = self.bundle.jobs.create_job(ws, job_type="crawl_urls", params={"urls": [seed.url]}, total_items=1)
        jid = str(job["id"])
        execution.ensure(ws, jid, [seed])
        with self.engine.begin() as conn:
            conn.execute(text("UPDATE jobs SET created_at = now() - interval '10 minutes' WHERE id = :job"), {"job": job["id"]})
        self.assertIn((ws, jid, "crawl_urls", {"urls": [seed.url]}), execution.recoverable_jobs())
        key = seed_key(0, seed.url, seed.business_name)
        token = execution.claim(ws, jid, key)
        self.assertIsNotNone(token)
        self.assertNotIn(jid, [row[1] for row in execution.recoverable_jobs()])
        with self.engine.begin() as conn:
            conn.execute(text("UPDATE job_seeds SET lease_expires_at = now() - interval '1 second' WHERE job_id = :job"), {"job": job["id"]})
        self.assertIn(jid, [row[1] for row in execution.recoverable_jobs()])
        from types import SimpleNamespace
        from workers.tasks import _recover_once

        class RecordingRedis:
            def __init__(self):
                self.calls = []

            async def enqueue_job(self, name, **kwargs):
                self.calls.append((name, kwargs))
                return object()

        redis = RecordingRedis()
        runtime = SimpleNamespace(repositories=self.bundle, settings=SimpleNamespace(arq_queue_name="lead:queue"))
        self.assertEqual(asyncio.run(_recover_once({"runtime": runtime, "redis": redis})), 1)
        self.assertEqual(redis.calls[0][0], "crawl_urls_job")
        self.assertEqual(redis.calls[0][1]["job_id"], jid)
        self.assertEqual(execution.terminate(ws, jid, "failed"), "failed")
        self.assertNotIn(jid, [row[1] for row in execution.recoverable_jobs()])

    def test_discovery_claim_crash_recovery_and_atomic_deduplication(self) -> None:
        from src.url_loader import SeedRow

        ws = str(self.ws_a_id)
        execution = PostgresJobSeedRepository(self.engine)
        job = self.bundle.jobs.create_job(ws, job_type="discover_and_crawl",
                                          params={"category": "dentist", "location": "Austin"}, total_items=10)
        jid = str(job["id"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            tokens = list(pool.map(lambda _: execution.claim_discovery(ws, jid), (0, 1)))
        self.assertEqual(sum(bool(token) for token in tokens), 1)
        stale = next(token for token in tokens if token)
        with self.engine.begin() as conn:
            conn.execute(text("UPDATE jobs SET created_at = now() - interval '10 minutes', "
                              "discovery_lease_expires_at = now() - interval '1 second' WHERE id = :job"),
                         {"job": job["id"]})
        self.assertIn(jid, [row[1] for row in execution.recoverable_jobs()])
        fresh = execution.claim_discovery(ws, jid)
        self.assertIsNotNone(fresh)
        seed = SeedRow("One", "dentist", "https://one.example.com", "Austin", "TX")
        self.assertFalse(execution.complete_discovery(ws, jid, stale, [seed]))
        self.assertTrue(execution.complete_discovery(ws, jid, fresh, [seed, seed]))
        self.assertTrue(execution.discovery_done(ws, jid))
        self.assertEqual(len(execution.load_seeds(ws, jid)), 1)
        self.assertEqual(self.bundle.jobs.get_job(ws, jid)["total_items"], 1)
        self.assertFalse(execution.complete_discovery(ws, jid, fresh, [seed]))
        self.assertEqual(len(execution.load_seeds(ws, jid)), 1)

        empty = self.bundle.jobs.create_job(ws, job_type="discover_and_crawl", total_items=10)
        empty_id = str(empty["id"])
        empty_claim = execution.claim_discovery(ws, empty_id)
        self.assertTrue(execution.complete_discovery(ws, empty_id, empty_claim, []))
        self.assertTrue(execution.discovery_done(ws, empty_id))
        self.assertEqual(execution.load_seeds(ws, empty_id), [])

    def test_empty_discovery_result_is_not_repeated_after_retry(self) -> None:
        from src.storage.artifacts import LocalArtifactStore
        from workers.config import WorkerSettings
        from workers.events import JobEventPublisher
        from workers.pipeline import WorkerRuntime, execute_discover_and_crawl

        ws = str(self.ws_a_id)
        params = {"category": "dentist", "location": "Nowhere", "provider": "osm", "limit": 2}
        job = self.bundle.jobs.create_job(ws, job_type="discover_and_crawl", params=params, total_items=2)
        calls = []

        def discover(*args, **kwargs):
            calls.append((args, kwargs))
            return []

        with tempfile.TemporaryDirectory() as tmp:
            runtime = WorkerRuntime(
                settings=WorkerSettings(database_url=_PG_URL), repositories=self.bundle,
                artifact_store=LocalArtifactStore(Path(tmp)),
                publisher=JobEventPublisher(self.bundle.jobs),
                browser_semaphore=asyncio.Semaphore(1), discovery_fn=discover,
            )
            first = asyncio.run(execute_discover_and_crawl(runtime, workspace_id=ws,
                job_id=str(job["id"]), params=params))
            second = asyncio.run(execute_discover_and_crawl(runtime, workspace_id=ws,
                job_id=str(job["id"]), params=params))
        self.assertEqual((first["status"], second["status"]), ("completed", "completed"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.bundle.workspaces.get_billing_summary(ws)["credit_balance"], 10)

    def test_artifact_cleanup_preserves_references_and_tenant_boundary(self) -> None:
        from src.storage.artifact_lifecycle import PostgresArtifactLifecycle
        from src.storage.artifacts import LocalArtifactStore

        ws = str(self.ws_a_id)
        other = str(self.ws_b_id)
        lifecycle = PostgresArtifactLifecycle(self.engine)
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalArtifactStore(Path(tmp))
            keep = f"workspaces/{ws}/screenshots/site/keep.png"
            orphan = f"workspaces/{ws}/screenshots/site/orphan.png"
            foreign = f"workspaces/{other}/screenshots/site/foreign.png"
            for key in (keep, orphan, foreign):
                lifecycle.stage(other if key == foreign else ws, key)
                store.save_bytes(key, b"png")
            with self.assertRaises(ValueError):
                lifecycle.stage(ws, foreign)
            norm = self.bundle.leads.upsert_lead(ws, LeadUpsert(
                website_url="https://artifact.example.com", business_name="Artifact"))
            lid = self.bundle.leads.get_lead_id_by_url(ws, norm)
            self.bundle.leads.replace_visual_audit(ws, lid,
                {"visual_score": 80, "visual_health_label": "Good"},
                [{"url": "https://artifact.example.com", "screenshot_path": keep}])
            with self.engine.begin() as conn:
                conn.execute(text("UPDATE artifact_stages SET staged_at = now() - interval '2 days'"))
            result = lifecycle.cleanup(store, grace_hours=24)
            self.assertEqual(result["deleted"], 2)
            self.assertTrue(store.exists(keep))
            self.assertFalse(store.exists(orphan))
            self.assertFalse(store.exists(foreign))
            self.assertEqual(lifecycle.cleanup(store, grace_hours=24)["deleted"], 0)

    def test_pending_index_retries_until_dependency_recovers(self) -> None:
        from types import SimpleNamespace
        from src.storage.artifacts import LocalArtifactStore
        from src.url_loader import SeedRow
        from workers.tasks import _reconcile_once

        ws = str(self.ws_a_id)
        seed = SeedRow("Index", "plumber", "https://index.example.com", "Austin", "TX")
        job = self.bundle.jobs.create_job(ws, job_type="crawl_urls", total_items=1)
        jid = str(job["id"])
        execution = PostgresJobSeedRepository(self.engine)
        execution.ensure(ws, jid, [seed])
        key = seed_key(0, seed.url, seed.business_name)
        token = execution.claim(ws, jid, key)

        def writer():
            norm = self.bundle.leads.upsert_lead(ws, LeadUpsert(
                website_url=seed.url, business_name="Index", extraction_success=True))
            return self.bundle.leads.get_lead_id_by_url(ws, norm)

        execution.publish(ws, jid, key, token, self.bundle.leads, writer,
                          billable=True, extraction_ok=True, cost_usd=0,
                          input_tokens=0, output_tokens=0, llm_skipped=False)
        attempts = []

        class FlakySearch:
            def index_lead(self, lead_id):
                attempts.append(lead_id)
                if len(attempts) <= 2:
                    raise ConnectionError("index unavailable")

        with tempfile.TemporaryDirectory() as tmp:
            runtime = SimpleNamespace(repositories=self.bundle,
                                      artifact_store=LocalArtifactStore(Path(tmp)),
                                      make_search_service=lambda _ws: FlakySearch())
            _reconcile_once(runtime)
            _reconcile_once(runtime)
            self.assertEqual(len(execution.pending_indexes()), 1)
            _reconcile_once(runtime)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(execution.pending_indexes(), [])

    def test_durable_events_replay_order_and_tenant_isolation(self) -> None:
        from types import SimpleNamespace
        from starlette.requests import Request
        from fastapi import HTTPException
        from api.routes.jobs import stream_job_events
        from api.security import AuthContext
        from workers.events import JobEventPublisher

        ws, other = str(self.ws_a_id), str(self.ws_b_id)
        job = self.bundle.jobs.create_job(ws, job_type="crawl_urls", total_items=2)
        jid = str(job["id"])
        publisher = JobEventPublisher(self.bundle.jobs)
        first = asyncio.run(publisher.emit(ws, jid, stage="crawl", status="running",
                                           total=2, processed=1))
        second = asyncio.run(publisher.emit(ws, jid, stage="completed", status="completed",
                                            total=2, processed=2))
        self.assertLess(first["event_id"], second["event_id"])
        self.assertEqual(self.bundle.jobs.list_events(ws, jid, after_id=first["event_id"]), [second])
        self.assertEqual(self.bundle.jobs.list_events(other, jid), [])

        container = SimpleNamespace(repositories=self.bundle,
                                    settings=SimpleNamespace(sse_timeout_s=1))
        app = SimpleNamespace(state=SimpleNamespace(container=container))
        scope = {"type": "http", "method": "GET", "path": f"/jobs/{jid}/events",
                 "headers": [(b"last-event-id", str(first["event_id"]).encode())], "app": app}
        ctx = AuthContext(workspace_id=ws, role="owner", auth_type="api_key")
        response = stream_job_events(jid, Request(scope), ctx)

        async def collect():
            return b"".join([chunk.encode() if isinstance(chunk, str) else chunk
                             async for chunk in response.body_iterator]).decode()

        body = asyncio.run(collect())
        self.assertIn(f"id: {second['event_id']}", body)
        self.assertNotIn(f"id: {first['event_id']}\n", body)
        with self.assertRaises(HTTPException) as error:
            stream_job_events(jid, Request(scope), AuthContext(
                workspace_id=other, role="owner", auth_type="api_key"))
        self.assertEqual(error.exception.status_code, 404)

    def test_failed_extraction_completion_keeps_previous_publication(self) -> None:
        from src.url_loader import SeedRow

        ws = str(self.ws_a_id)
        seed = SeedRow("Stable", "plumber", "https://stable.example.com", "Austin", "TX")
        execution = PostgresJobSeedRepository(self.engine)
        key = seed_key(0, seed.url, seed.business_name)
        first = self.bundle.jobs.create_job(ws, job_type="crawl_urls", total_items=1)
        first_id = str(first["id"])
        execution.ensure(ws, first_id, [seed])
        token = execution.claim(ws, first_id, key)

        def writer():
            norm = self.bundle.leads.upsert_lead(ws, LeadUpsert(
                website_url=seed.url, business_name="Stable", score=75, extraction_success=True))
            lid = self.bundle.leads.get_lead_id_by_url(ws, norm)
            self.bundle.leads.replace_detections(ws, lid, [])
            return lid

        execution.publish(ws, first_id, key, token, self.bundle.leads, writer,
                          billable=True, extraction_ok=True, cost_usd=0.04,
                          input_tokens=10, output_tokens=2, llm_skipped=False)
        second = self.bundle.jobs.create_job(ws, job_type="crawl_urls", total_items=1)
        second_id = str(second["id"])
        execution.ensure(ws, second_id, [seed])
        second_token = execution.claim(ws, second_id, key)
        execution.publish(ws, second_id, key, second_token, self.bundle.leads, None,
                          billable=True, extraction_ok=False, cost_usd=0.02,
                          input_tokens=5, output_tokens=1, llm_skipped=False)
        self.assertEqual(execution.summary(ws, second_id)["consumed"], 1)
        self.assertEqual(execution.summary(ws, second_id)["pending_index"], [])
        with self.engine.connect() as conn:
            published = conn.execute(text("SELECT published_at FROM job_seeds WHERE job_id = :job"),
                                     {"job": second["id"]}).scalar_one()
        self.assertIsNone(published)
        lead = self.bundle.leads.get_lead(ws, self.bundle.leads.get_lead_id_by_url(ws, seed.url))
        self.assertEqual(lead["score"], 75)

    def test_upsert_user_preserves_clerk_id_and_full_name_on_invite(self) -> None:
        ws_repo = self.bundle.workspaces
        assert ws_repo is not None
        first = ws_repo.upsert_user(
            email="member@example.com",
            clerk_user_id="user_real_123",
            full_name="Alice Real",
        )
        invited = ws_repo.upsert_user(
            email="member@example.com",
            clerk_user_id=None,
            full_name=None,
        )
        self.assertEqual(first["id"], invited["id"])
        self.assertEqual(invited["clerk_user_id"], "user_real_123")
        self.assertEqual(invited["full_name"], "Alice Real")

    def test_concurrent_credit_delta_idempotency_and_apply_billing_event(self) -> None:
        ws_repo = self.bundle.workspaces
        assert ws_repo is not None

        def _charge(_i: int):
            return ws_repo.record_credit_delta(
                self.ws_a_id,
                delta=-4,
                reason="concurrent_reserve",
                idempotency_key="race-key-1",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            entries = list(pool.map(_charge, (0, 1)))

        self.assertEqual(entries[0]["id"], entries[1]["id"])
        self.assertEqual(ws_repo.get_billing_summary(self.ws_a_id)["credit_balance"], 6)

        processed = ws_repo.apply_billing_event(
            self.ws_a_id,
            event_id="pg_evt_inv_0",
            event_type="invoice.paid",
            provider="stripe",
            plan_tier="pro",
            monthly_credits=0,
            customer_id="cus_pg",
            subscription_id="sub_pg",
            grant_credits=True,
            update_plan=True,
        )
        self.assertTrue(processed)
        dup = ws_repo.apply_billing_event(
            self.ws_a_id,
            event_id="pg_evt_inv_0",
            event_type="invoice.paid",
            provider="stripe",
            plan_tier="pro",
            monthly_credits=0,
            customer_id="cus_pg",
            subscription_id="sub_pg",
            grant_credits=True,
            update_plan=True,
        )
        self.assertFalse(dup)
        summary = ws_repo.get_billing_summary(self.ws_a_id)
        self.assertEqual(summary["plan_tier"], "pro")
        self.assertEqual(summary["subscription"]["status"], "active")
        self.assertEqual(summary["credit_balance"], 6)

    def test_postgres_sql_query_lead_ids_and_enrichment_cache(self) -> None:
        leads = self.bundle.leads
        run_id = leads.start_run(self.ws_a_id)
        leads.upsert_lead(
            self.ws_a_id,
            LeadUpsert(
                website_url="https://100pct.example.com",
                business_name="Austin 100% Smile",
                category="Dentist",
                city="Austin",
                state="TX",
                score=94,
                priority="Hot",
                latitude=30.26,
                longitude=-97.74,
                extraction_success=True,
                run_id=run_id,
            ),
        )
        leads.upsert_lead(
            self.ws_a_id,
            LeadUpsert(
                website_url="https://plain.example.com",
                business_name="Austin Plain Clinic",
                category="Dentist",
                city="Austin",
                state="TX",
                score=72,
                priority="Warm",
                latitude=30.29,
                longitude=-97.76,
                extraction_success=True,
                run_id=run_id,
            ),
        )
        ids, total = leads.query_lead_ids(self.ws_a_id, search="100%", city=["Austin"])
        self.assertEqual(total, 1)
        self.assertEqual(len(ids), 1)

        page_ids, geo_total = leads.query_lead_ids(
            self.ws_a_id,
            geo_bounds=(30.0, 31.0, -98.0, -97.0),
            sort_by="score",
            sort_dir="desc",
            page=1,
            limit=1,
        )
        self.assertEqual(geo_total, 2)
        self.assertEqual(page_ids, ids)

        pg_cache = PostgresEnrichmentCache(self.engine, ttl_days=7)
        pg_cache.set(
            "cache-key-pg-1",
            CacheEntry(
                status="found",
                website_url="https://cached.example.com",
                source="web_search",
                confidence=0.92,
                error=None,
            ),
        )
        hit = pg_cache.get("cache-key-pg-1")
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.website_url, "https://cached.example.com")


if __name__ == "__main__":
    unittest.main()

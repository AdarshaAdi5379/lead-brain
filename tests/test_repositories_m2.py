"""Offline tests for Phase M2 repository abstractions, ORM constraints, and SQLite parity."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from src.opportunities.base import Opportunity, OpportunityReport
from src.scoring.base import LeadScore
from src.search.pg_vector_store import PgVectorStore
from src.search.search_service import SearchService
from src.storage.factory import create_repositories
from src.storage.leads import LeadUpsert
from src.storage.models import Base, Lead, LeadEmbedding
from src.storage.runs import RunStats


class SqliteRepositoryContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "repo_test.sqlite"
        self.bundle = create_repositories(db_path=self.db_path, database_url="")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_factory_defaults_to_sqlite_and_round_trips_lead_intelligence(self) -> None:
        self.assertEqual(self.bundle.backend, "sqlite")
        repo = self.bundle.leads
        run_id = repo.start_run("ws-local")
        norm = repo.upsert_lead(
            "ws-local",
            LeadUpsert(
                website_url="https://repo.example.com",
                business_name="Repo Plumbing",
                phone="512-555-0100",
                city="Austin",
                state="TX",
                category="plumber",
                score=78,
                priority="Hot",
                extraction_success=True,
                run_id=run_id,
            ),
        )
        lead_id = repo.get_lead_id_by_url("ws-local", norm)
        self.assertIsNotNone(lead_id)
        assert lead_id is not None

        repo.replace_detections(
            "ws-local",
            lead_id,
            [SimpleNamespace(name="WordPress", category="cms", confidence=90, evidence=("wp-content",))],
        )
        repo.replace_score(
            "ws-local",
            lead_id,
            LeadScore(
                final_score=84,
                priority_label="Hot",
                dimension_scores={"seo_health": 60},
                dimension_reasons={"seo_health": ["Good title"]},
                top_positive_reasons=["Strong contactability"],
                top_negative_reasons=["Slow load"],
                recommended_outreach_angle="Pitch redesign",
            ),
        )
        repo.replace_opportunities(
            "ws-local",
            lead_id,
            OpportunityReport(
                opportunities=(
                    Opportunity(
                        category="website_redesign",
                        label="Website Redesign",
                        score=80,
                        severity="high",
                        confidence=90,
                        evidence=("Outdated layout",),
                        recommended_services=("Redesign",),
                        business_impact="Higher conversions",
                        implementation_effort="Medium",
                    ),
                ),
                opportunity_priority="High Revenue Potential",
                top_opportunity="Website Redesign",
                top_opportunity_score=80,
                opportunity_count=1,
            ),
        )
        repo.update_run_stats("ws-local", run_id, RunStats(1, 1, 0, 0.0))
        repo.complete_run("ws-local", run_id)

        self.assertTrue(repo.update_lead_actions("ws-local", lead_id, outreach_sent=True, notes="Pinged"))
        lead = repo.get_lead("ws-local", lead_id)
        self.assertIsNotNone(lead)
        assert lead is not None
        self.assertEqual(lead["notes"], "Pinged")
        self.assertEqual(len(repo.list_leads("ws-local")), 1)

        intel = repo.lead_intelligence("ws-local", lead_id)
        self.assertIsNotNone(intel)
        assert intel is not None
        self.assertEqual(intel["score"]["final_score"], 84)
        self.assertEqual(intel["detections"][0]["technology_name"], "WordPress")
        self.assertEqual(intel["opportunities"][0]["category"], "website_redesign")

    def test_assessed_filter_uses_latest_evidence_in_workspace(self):
        from src.website_status import PROFILE
        repo = self.bundle.leads
        ws = "ws-local"
        key = repo.upsert_lead(ws, LeadUpsert(website_url=None, business_name="Test",
            phone="5125550100", city="Austin", run_id=repo.start_run(ws)))
        lid = repo.get_lead_id_by_business_id(ws, key)
        obs = dict(field="website_assessment", method="independent_search", value=PROFILE,
                   observed_at="2026-12-19", content_hash="0"*64, source_url="https://example.org", verification_status="observed")
        repo.record_observations(ws, lid, [obs])
        self.assertEqual(repo.query_lead_ids(ws, qualified_only=True), ([lid], 1))
        self.assertEqual(repo.query_lead_ids("other", qualified_only=True), ([], 0))
        repo.record_observations(ws, lid, [dict(obs, value="Unavailable")])
        self.assertEqual(repo.query_lead_ids(ws, qualified_only=True), ([], 0))

    def test_sqlite_chat_repository_round_trip(self) -> None:
        chat = self.bundle.chat
        chat.create_session("ws-local", "s-1")
        chat.append_message("ws-local", session_id="s-1", role="user", message="hello", retrieved_lead_ids=[1])
        chat.touch_session("ws-local", "s-1")
        msgs = chat.messages_for_session("ws-local", "s-1")
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["retrieved_lead_ids"], [1])
        self.assertEqual(chat.last_session_id("ws-local"), "s-1")
        self.assertEqual(chat.delete_session("ws-local", "s-1"), 1)


class OrmSchemaAndPgVectorContractTest(unittest.TestCase):
    def test_multi_tenant_tables_and_composite_constraints_registered(self) -> None:
        tables = Base.metadata.tables
        for expected in (
            "workspaces",
            "users",
            "workspace_members",
            "subscriptions",
            "credit_ledger",
            "jobs",
            "runs",
            "leads",
            "lead_technologies",
            "seo_audits",
            "seo_page_audits",
            "visual_audits",
            "visual_page_audits",
            "lead_scores",
            "business_opportunities",
            "lead_embeddings",
            "chat_sessions",
            "chat_messages",
            "website_enrichment_cache",
        ):
            self.assertIn(expected, tables)

        lead_constraints = {c.name for c in Lead.__table__.constraints if c.name}
        self.assertIn("ux_leads_workspace_business", lead_constraints)
        self.assertIn("ux_leads_workspace_id", lead_constraints)

        emb_indexes = {ix.name for ix in LeadEmbedding.__table__.indexes if ix.name}
        self.assertIn("ix_lead_embeddings_embedding_hnsw", emb_indexes)
        self.assertIn("ix_lead_embeddings_search_vector", emb_indexes)
        self.assertEqual(LeadEmbedding.__table__.c.embedding.type.dim, 384)

    def test_pg_vector_store_validates_dimensions_and_requires_workspace_in_search(self) -> None:
        store = PgVectorStore(object(), "11111111-1111-1111-1111-111111111111", dimensions=384)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            store.upsert(
                lead_id=1,
                vector=[0.1] * 512,
                metadata={},
                document_text="doc",
                document_hash="h1",
                embedding_hash="h2",
                embedder_id="test",
            )
        with self.assertRaises(ValueError):
            SearchService(database_url="postgresql+psycopg://user:pass@localhost:5432/db")


if __name__ == "__main__":
    unittest.main()

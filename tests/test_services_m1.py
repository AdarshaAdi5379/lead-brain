"""Unit tests for Phase M1 extracted services (lead, export, CRM, pipeline)."""

from __future__ import annotations

import csv
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.crm.service import (
    CrmEditResult,
    CrmService,
    apply_crm_edits,
    crm_filter_options,
    extract_crm_records,
    filter_crm_rows,
)
from src.crm.workbook import openpyxl_available
from src.services.export_service import (
    EXPORT_COLUMNS,
    export_csv_for_run,
    sanitize_csv_cell,
    write_csv,
)
from src.services.lead_service import (
    LeadFilters,
    LeadRow,
    distinct_technologies,
    distinct_values,
    fetch_leads,
    filter_and_sort_leads,
    lead_as_dict,
    load_leads_bundle,
    update_lead_actions,
)
from src.services.pipeline_service import (
    PipelineProgress,
    PipelineResult,
    enrich_seeds_pass,
    load_failed_seeds_from_db,
    process_seed_no_fetch,
    run_discovery_pipeline,
    run_pipeline,
    run_seeds,
)
from src.storage.artifacts import LocalArtifactStore
from src.url_loader import SeedRow
from tests.search_fixtures import SearchTestDb


class ExportServiceTest(unittest.TestCase):
    def test_sanitize_csv_cell_guards_formulas_and_preserves_phones(self) -> None:
        self.assertEqual(sanitize_csv_cell("=1+1"), "'=1+1")
        self.assertEqual(sanitize_csv_cell("@SUM(A1)"), "'@SUM(A1)")
        self.assertEqual(sanitize_csv_cell("+cmd|a"), "'+cmd|a")
        self.assertEqual(sanitize_csv_cell("-1+1"), "'-1+1")
        self.assertEqual(sanitize_csv_cell("-42.5"), "-42.5")
        self.assertEqual(sanitize_csv_cell("+1-512-555-0100"), "+1-512-555-0100")

    def test_write_csv_sanitizes_and_handles_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_path = Path(tmp) / "nested" / "empty.csv"
            write_csv(empty_path, [])
            self.assertEqual(empty_path.read_text(encoding="utf-8"), "")

            out_path = Path(tmp) / "nested" / "leads.csv"
            write_csv(out_path, [{"name": "=Evil", "phone": "+1-512-555-0100"}])
            with out_path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["name"], "'=Evil")
            self.assertEqual(rows[0]["phone"], "+1-512-555-0100")

    def test_export_csv_for_run_supports_output_dir_and_artifact_store(self) -> None:
        db = SearchTestDb()
        try:
            lid = db.add_lead(name="Acme", website="https://acme.example", score=80)
            db.add_score(lid, final_score=82, priority_label="Hot")
            with tempfile.TemporaryDirectory() as tmp:
                store = LocalArtifactStore(Path(tmp) / "artifacts")
                out = export_csv_for_run(
                    db.connection,
                    run_id=db.run_id,
                    min_score=0,
                    output_dir=Path(tmp) / "exports",
                    artifact_store=store,
                )
                self.assertTrue(out.exists())
                self.assertTrue(store.exists(out.name))
                with out.open(newline="", encoding="utf-8") as handle:
                    reader = csv.DictReader(handle)
                    self.assertEqual(set(reader.fieldnames or []), set(EXPORT_COLUMNS))
                    rows = list(reader)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["final_score"], "82")
        finally:
            db.close()


class LeadServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.db = SearchTestDb()
        self.hot_id = self.db.add_lead(
            name="Hot Plumbing",
            website="https://hot.example",
            category="plumber",
            city="Austin",
            state="TX",
            platform="wordpress",
            score=85,
            priority="Hot",
        )
        self.db.add_score(self.hot_id, final_score=88, priority_label="Hot")
        self.db.add_detection(self.hot_id, "WordPress", category="cms")
        self.db.add_seo(self.hot_id, site_score=45, overall_health="Poor")
        self.db.add_visual(self.hot_id, visual_score=40, label="Poor")
        self.db.connection.execute(
            "UPDATE visual_audits SET pages_with_weak_mobile_signal = 1 WHERE lead_id = ?",
            (self.hot_id,),
        )
        self.db.connection.execute(
            "INSERT INTO business_opportunities (lead_id, category, label, score, priority, severity, evidence_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (self.hot_id, "website_redesign", "Website Redesign", 85, "High Revenue Potential", "high", "[]"),
        )
        self.db.connection.commit()

        self.cold_id = self.db.add_lead(
            name="Cold Bakery",
            website="https://cold.example",
            category="bakery",
            city="Dallas",
            state="TX",
            platform="custom_html",
            score=35,
            priority="Cold",
        )
        self.db.add_score(self.cold_id, final_score=38, priority_label="Cold")

    def tearDown(self) -> None:
        self.db.close()

    def test_fetch_leads_and_facets(self) -> None:
        rows = fetch_leads(self.db.connection)
        self.assertEqual(len(rows), 2)
        self.assertIsInstance(rows[0], LeadRow)
        self.assertEqual(distinct_values(self.db.connection, "city"), ["Austin", "Dallas"])
        self.assertEqual(distinct_technologies(self.db.connection), ["WordPress"])
        with self.assertRaises(ValueError):
            distinct_values(self.db.connection, "id; DROP TABLE leads")

    def test_bundle_filtering_and_sorting(self) -> None:
        bundle = load_leads_bundle(self.db.path)
        self.assertEqual(len(bundle.leads), 2)

        filtered = filter_and_sort_leads(
            bundle,
            LeadFilters(
                min_score=30,
                priority=("Hot", "Warm", "Cold"),
                tech_categories=("cms",),
                visual_weak_mobile=True,
                opp_categories=("website_redesign",),
                min_opp_score=70,
            ),
        )
        self.assertEqual([lead.id for lead in filtered], [self.hot_id])
        self.assertEqual(lead_as_dict(filtered[0])["business_name"], "Hot Plumbing")

    def test_update_lead_actions_toggles_and_syncs_workbook(self) -> None:
        update_lead_actions(
            self.db.connection,
            self.hot_id,
            outreach_sent=True,
            notes="  Called owner  ",
            workbook_path=self.db.path.parent / "missing.xlsx",
        )
        row = self.db.connection.execute(
            "SELECT outreach_sent, outreach_sent_at, notes FROM leads WHERE id = ?",
            (self.hot_id,),
        ).fetchone()
        self.assertEqual(row["outreach_sent"], 1)
        self.assertIsNotNone(row["outreach_sent_at"])
        self.assertEqual(row["notes"], "Called owner")

        update_lead_actions(
            self.db.connection,
            self.hot_id,
            outreach_sent=False,
            notes="",
            workbook_path=self.db.path.parent / "missing.xlsx",
        )
        row2 = self.db.connection.execute(
            "SELECT outreach_sent, outreach_sent_at, notes FROM leads WHERE id = ?",
            (self.hot_id,),
        ).fetchone()
        self.assertEqual(row2["outreach_sent"], 0)
        self.assertIsNone(row2["outreach_sent_at"])
        self.assertIsNone(row2["notes"])


class CrmHelpersTest(unittest.TestCase):
    def test_filter_options_extract_and_apply_edits(self) -> None:
        rows = [
            {
                "lead_id": 1,
                "business_name": "Alpha",
                "status": "New",
                "priority_label": "Hot",
                "category": "plumber",
                "city": "Austin",
                "assigned_to": "Alice",
                "notes": None,
            },
            {
                "lead_id": 2,
                "business_name": "Beta",
                "status": "Contacted",
                "priority_label": "Warm",
                "category": "salon",
                "city": "Dallas",
                "assigned_to": "",
                "notes": None,
            },
        ]
        options = crm_filter_options(rows)
        self.assertEqual(options["statuses"], ["Contacted", "New"])
        self.assertEqual(options["cities"], ["Austin", "Dallas"])
        self.assertEqual(options["assignees"], ["Alice"])

        filtered = filter_crm_rows(rows, ["New"], ["Hot"], [], [], [])
        self.assertEqual([r["lead_id"] for r in filtered], [1])
        self.assertEqual(extract_crm_records(None), [])
        self.assertEqual(extract_crm_records(rows), rows)

    @unittest.skipUnless(openpyxl_available(), "openpyxl not installed")
    def test_apply_crm_edits_persists_manual_fields(self) -> None:
        db = SearchTestDb()
        try:
            db.add_lead(name="Alpha", website="https://alpha.example", city="Austin")
            wb = db.path.parent / "crm_test.xlsx"
            service = CrmService(db.path, workbook_path=wb)
            base_rows = service.load()
            edited = [dict(base_rows[0], status="Contacted", notes="Left voicemail")]
            result = apply_crm_edits(service, edited, base_rows)
            self.assertIsInstance(result, CrmEditResult)
            self.assertTrue(result.ok)
            self.assertEqual(result.updated_count, 1)
            self.assertEqual(service.load()[0]["status"], "Contacted")
        finally:
            db.close()


class PipelineServiceTest(unittest.TestCase):
    def test_no_fetch_run_emits_structured_progress_and_exports(self) -> None:
        db = SearchTestDb()
        events: list[PipelineProgress] = []
        seeds = [
            SeedRow(business_name="Siteless Co", category="plumber", url=None, city="Austin", state="TX"),
            SeedRow(business_name="Offline Site", category="plumber", url="https://offline.example", city="Austin", state="TX"),
        ]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                with patch("src.services.pipeline_service._maybe_playwright_fetcher", return_value=None):
                    result = run_pipeline(
                        db.connection,
                        logging.getLogger("test.pipeline"),
                        seeds,
                        no_crawl=True,
                        no_enrichment=True,
                        no_index=True,
                        min_score_export=0,
                        export_dir=Path(tmp) / "exports",
                        progress_callback=events.append,
                    )
                self.assertIsInstance(result, PipelineResult)
                self.assertEqual(result.total, 2)
                self.assertEqual(result.ok, 0)
                self.assertEqual(result.failed, 2)
                self.assertIsNotNone(result.export_path)
                assert result.export_path is not None
                self.assertTrue(result.export_path.exists())
                stages = [e.stage for e in events]
                self.assertIn("no_fetch", stages)
                self.assertIn("export", stages)
                self.assertEqual(stages[-1], "complete")

                retryable = load_failed_seeds_from_db(db.connection, limit=10)
                self.assertEqual([s.url for s in retryable], ["https://offline.example"])
        finally:
            db.close()

    def test_run_discovery_pipeline_handles_empty_seeds(self) -> None:
        with patch("src.services.pipeline_service.discover_to_seeds", return_value=[]):
            summary = run_discovery_pipeline(category="plumber", location="Nowhere, XX", limit=5)
        self.assertEqual(summary["seeds"], 0)
        self.assertEqual(summary["total"], 0)

    def test_enrich_seeds_pass_respects_no_crawl_flag(self) -> None:
        seeds = [SeedRow(business_name="A", category="plumber", url=None, city="Austin", state="TX")]
        self.assertEqual(enrich_seeds_pass(None, logging.getLogger("test"), seeds, no_crawl=True), seeds)

    def test_process_seed_no_fetch_direct(self) -> None:
        db = SearchTestDb()
        try:
            process_seed_no_fetch(
                db.connection,
                db.run_id,
                SeedRow(business_name="Direct Co", category="plumber", url=None, city="Austin", state="TX"),
            )
            row = db.connection.execute(
                "SELECT business_name, website_url_normalized FROM leads WHERE business_name = 'Direct Co'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertTrue(str(row["website_url_normalized"]).startswith("biz://"))
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import tempfile
import logging
import os
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from src.contact.schema import ContactSignals
from src.contact.sources import ContactCandidate
from src.discovery.base import BusinessCandidate
from src.discovery.discovery import _candidate_key
from src.storage.db import connect, init_db
from src.storage.evidence import observations_from_crawl, observed_changes, record_sqlite, resolve_observations
from src.storage.leads import LeadUpsert, upsert_lead
from src.storage.identity import compare_identities
from src.storage.search import leads_intelligence
from src.storage.sqlite_repo import SqliteLeadRepository


class EvidenceTests(unittest.TestCase):
    def page(self, phone, *, cached=False, fetched_at=None):
        return SimpleNamespace(url="https://business.example/contact", html=f"Call {phone}", text="",
                               from_cache=cached, fetched_at=fetched_at,
                               contact=ContactSignals(phone_candidates=[ContactCandidate(phone, "tel")]))

    def test_page_provenance_and_unknown_cached_freshness(self):
        page = self.page("+15125550100", cached=True)
        rows = observations_from_crawl(SimpleNamespace(ok=True, pages=(page,)))
        phone = next(row for row in rows if row["field"] == "phone")
        self.assertEqual(phone["source_url"], page.url)
        self.assertEqual(len(phone["content_hash"]), 64)
        self.assertIsNone(phone["observed_at"])
        self.assertEqual(phone["method"], "tel")

    def test_conflicts_are_preserved_and_freshness_affects_resolution(self):
        old = self.page("+15125550100", cached=True, fetched_at="2020-01-01T00:00:00+00:00")
        new = self.page("+15125550200", cached=True, fetched_at="2026-01-01T00:00:00+00:00")
        rows = observations_from_crawl(SimpleNamespace(ok=True, pages=(old, new)))
        result = resolve_observations(rows, now=datetime(2026, 2, 1, tzinfo=timezone.utc))["phone"]
        self.assertEqual(result["value"], "+15125550200")
        self.assertEqual(len(result["candidates"]), 2)
        self.assertEqual(resolve_observations(rows)["email"]["status"], "unknown")
        changes = observed_changes(rows)
        self.assertEqual(changes[0]["previous_values"], ["+15125550100"])
        self.assertEqual(changes[0]["observed_values"], ["+15125550200"])

    def test_independent_page_corroboration_and_source_reliability_are_ranked(self):
        now = datetime(2026, 2, 1, tzinfo=timezone.utc)
        base = {"field": "email", "observed_at": now.isoformat(), "verification_status": "observed"}
        rows = [{**base, "value": "a@example.test", "source_url": "https://a.test/one", "method": "mailto"},
                {**base, "value": "b@example.test", "source_url": "https://b.test/one", "method": "mailto"},
                {**base, "value": "b@example.test", "source_url": "https://b.test/two", "method": "mailto"}]
        result = resolve_observations(rows, now=now)["email"]
        self.assertEqual(result["value"], "b@example.test")
        self.assertEqual(result["candidates"][0]["source_count"], 2)
        rows[0]["method"] = "json_ld"
        rows = rows[:2]
        self.assertEqual(resolve_observations(rows, now=now)["email"]["value"], "a@example.test")

    def test_sqlite_history_projection_and_transaction_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            connection = connect(Path(tmp) / "lead.sqlite")
            try:
                init_db(connection)
                key = upsert_lead(connection, LeadUpsert(business_name="Acme", website_url="https://acme.example"))
                lead_id = connection.execute("SELECT id FROM leads WHERE business_id=?", (key,)).fetchone()[0]
                crawl = SimpleNamespace(ok=True, pages=(self.page("+15125550100"),))
                rows = observations_from_crawl(crawl)
                record_sqlite(connection, lead_id, rows)
                connection.rollback()
                self.assertEqual(leads_intelligence(connection, lead_ids=[lead_id])[lead_id]["observations"], [])
                record_sqlite(connection, lead_id, rows)
                record_sqlite(connection, lead_id, observations_from_crawl(
                    SimpleNamespace(ok=True, pages=(self.page("+15125550200"),))))
                connection.commit()
                result = leads_intelligence(connection, lead_ids=[lead_id])[lead_id]
                self.assertEqual(len(result["resolved_evidence"]["phone"]["candidates"]), 2)
                self.assertEqual(len([x for x in result["observations"] if x["field"] == "phone"]), 2)
            finally:
                connection.close()

    def test_successful_empty_results_clear_previous_derived_rows(self):
        from src.fingerprinting.base import Detection
        from src.opportunities.base import Opportunity, OpportunityReport
        from src.services.seed_processor import persist_derived_intelligence
        from src.storage.opportunities import replace_opportunities
        from src.storage.technologies import replace_detections
        with tempfile.TemporaryDirectory() as tmp:
            connection = connect(Path(tmp) / "leads.sqlite")
            try:
                init_db(connection)
                key = upsert_lead(connection, LeadUpsert(website_url="https://acme.example", business_name="Acme"))
                lead_id = connection.execute("SELECT id FROM leads WHERE business_id=?", (key,)).fetchone()[0]
                replace_detections(connection, lead_id, [Detection("WordPress", "cms", 90)])
                old = Opportunity("seo_improvement", "SEO", 70, "High", 80)
                replace_opportunities(connection, lead_id, OpportunityReport(opportunities=(old,)))
                with connection:
                    persist_derived_intelligence(connection, logging.getLogger("test"), "https://acme.example",
                        fingerprint=SimpleNamespace(detections=[]), seo_audit=None, visual_audit=None,
                        lead_score=None, opportunity_report=OpportunityReport(), lead_id=lead_id,
                        commit=False, strict=True)
                intel = leads_intelligence(connection, lead_ids=[lead_id])[lead_id]
                self.assertEqual(intel["detections"], [])
                self.assertEqual(intel["opportunities"], [])
            finally:
                connection.close()

    def test_local_pipeline_persists_observed_page_contact(self):
        from src.net.url_guard import resolve_public_target, validate_public_http_url
        from src.scraping.engine_router import UniversalFetcher
        from src.services.pipeline_service import run_pipeline
        from src.url_loader import SeedRow
        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'<html><head><title>Acme</title></head><body><h1>Acme Plumbing</h1><p>Professional plumbing services for local customers.</p><a href="mailto:hello@acme.test">Email</a></body></html>'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        def policy(url, **kwargs):
            return url if url.startswith(base + "/") else validate_public_http_url(url, **kwargs)
        def target(url):
            return (url, "127.0.0.1", server.server_port) if url.startswith(base + "/") else resolve_public_target(url)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "leads.sqlite"
            connection = connect(path)
            try:
                init_db(connection)
                seed = SeedRow("Acme", "plumber", base + "/", "Austin", "TX")
                # Historical JSON-LD outranks the new page's mailto candidate.
                prior = upsert_lead(connection, LeadUpsert(base + "/", business_name="Acme",
                                                          category="plumber", city="Austin", state="TX"))
                lid = connection.execute("SELECT id FROM leads WHERE business_id=?", (prior,)).fetchone()[0]
                record_sqlite(connection, lid, [dict(field="email", value="resolved@acme.test",
                              source_url=base + "/contact", content_hash="b" * 64,
                              observed_at=datetime.now(timezone.utc).isoformat(), method="json_ld",
                              verification_status="observed")])
                connection.commit()
                from src.scoring import score_site_lead
                with patch("src.services.seed_processor.score_site_lead", wraps=score_site_lead) as scoring, \
                     patch.dict(os.environ, {}, clear=True), \
                     patch("src.services.pipeline_service.settings_module.LLM_PROVIDER", "none"), \
                     patch("src.scraping.engine_router.validate_public_http_url", side_effect=policy), \
                     patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=policy), \
                     patch("src.scraping.focused_crawler.validate_public_http_url", side_effect=policy), \
                     patch("src.net.limited_http.validate_public_http_url", side_effect=policy), \
                     patch("src.net.limited_http.resolve_public_target", side_effect=target):
                    run_pipeline(connection, logging.getLogger("test.phase9"), [seed], no_crawl=False,
                                 no_enrichment=True, min_score_export=0, export_dir=Path(tmp), db_path=path,
                                 fetcher_factory=lambda: UniversalFetcher(engine="http"))
                row = connection.execute("SELECT id FROM leads").fetchone()
                evidence = leads_intelligence(connection, lead_ids=[row[0]])[row[0]]
                self.assertEqual(evidence["resolved_evidence"]["email"]["value"], "resolved@acme.test")
                self.assertEqual(scoring.call_args.args[0].extracted["email"], "resolved@acme.test")
                self.assertEqual(evidence["resolved_evidence"]["email"]["candidates"][0]["source_count"], 1)
                from src.services.lead_service import load_leads_bundle
                import csv
                self.assertEqual(load_leads_bundle(path).leads[0].email, "resolved@acme.test")
                with next(Path(tmp).glob("leads_*.csv")).open() as stream:
                    exported = next(csv.DictReader(stream))
                self.assertEqual(exported["email"], "resolved@acme.test")
                self.assertEqual(exported["score"], exported["final_score"])
                before = dict(connection.execute("SELECT * FROM leads WHERE id=?", (row[0],)).fetchone())
                with patch.dict(os.environ, {}, clear=True), \
                     patch("src.services.pipeline_service.settings_module.LLM_PROVIDER", "none"), \
                     patch("src.scraping.engine_router.validate_public_http_url", side_effect=policy), \
                     patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=policy), \
                     patch("src.scraping.focused_crawler.validate_public_http_url", side_effect=policy), \
                     patch("src.net.limited_http.validate_public_http_url", side_effect=policy), \
                     patch("src.net.limited_http.resolve_public_target", side_effect=target), \
                     patch("src.storage.evidence.record_sqlite", side_effect=RuntimeError("injected failure")):
                    run_pipeline(connection, logging.getLogger("test.phase9"),
                                 [SeedRow("Changed name", "plumber", base + "/", "Austin", "TX", business_id=before["business_id"])],
                                 no_crawl=False, no_enrichment=True, min_score_export=0,
                                 export_dir=Path(tmp), db_path=path,
                                 fetcher_factory=lambda: UniversalFetcher(engine="http"))
                after = dict(connection.execute("SELECT * FROM leads WHERE id=?", (row[0],)).fetchone())
                self.assertEqual(before, after)
                self.assertEqual(evidence["observations"], leads_intelligence(connection, lead_ids=[row[0]])[row[0]]["observations"])
                from dataclasses import replace
                original_fetch = UniversalFetcher.fetch
                async def partial_fetch(fetcher, url, *args, **kwargs):
                    result = await original_fetch(fetcher, url, *args, **kwargs)
                    return replace(result, partial=True)
                with patch.dict(os.environ, {}, clear=True), \
                     patch("src.services.pipeline_service.settings_module.LLM_PROVIDER", "none"), \
                     patch("src.scraping.engine_router.validate_public_http_url", side_effect=policy), \
                     patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=policy), \
                     patch("src.scraping.focused_crawler.validate_public_http_url", side_effect=policy), \
                     patch("src.net.limited_http.validate_public_http_url", side_effect=policy), \
                     patch("src.net.limited_http.resolve_public_target", side_effect=target), \
                     patch.object(UniversalFetcher, "fetch", partial_fetch):
                    run_pipeline(connection, logging.getLogger("test.phase9"),
                                 [SeedRow("Partial rerun", "plumber", base + "/", "Austin", "TX", business_id=before["business_id"])],
                                 no_crawl=False, no_enrichment=True, min_score_export=0,
                                 export_dir=Path(tmp), db_path=path,
                                 fetcher_factory=lambda: UniversalFetcher(engine="http"))
                self.assertEqual(before, dict(connection.execute("SELECT * FROM leads WHERE id=?", (row[0],)).fetchone()))
            finally:
                connection.close()

    def test_discovery_does_not_collapse_conflicting_branches_or_states(self):
        a = BusinessCandidate("Acme", url="https://acme.example", city="Springfield", state="IL", address="1 Main")
        b = BusinessCandidate("Acme", url="https://acme.example", city="Springfield", state="IL", address="2 Main")
        c = BusinessCandidate("Acme", city="Springfield", state="MA")
        d = BusinessCandidate("Acme", city="Springfield", state="IL")
        self.assertNotEqual(_candidate_key(a), _candidate_key(b))
        self.assertNotEqual(_candidate_key(c), _candidate_key(d))

    def test_duplicate_suggestions_reject_branch_and_shared_domain_collisions(self):
        first = {"business_name": "Acme Plumbing", "website_url": "https://acme.example/one",
                 "phone": "+1 512 555 0100", "city": "Austin", "address": "1 Main Street"}
        same = {**first, "website_url": "https://www.acme.example/two"}
        self.assertEqual(compare_identities(first, same)["decision"], "possible_duplicate")
        self.assertIn("domain", compare_identities(first, same)["matching_signals"])
        self.assertEqual(compare_identities(first, {**same, "address": "2 Main Street"})["decision"], "location_conflict")
        self.assertEqual(compare_identities(first, {**same, "business_name": "Other Company"})["decision"], "distinct_or_unknown")
        self.assertEqual(compare_identities({"business_name": "Acme"}, {"business_name": "Acme"})["decision"], "distinct_or_unknown")

    def test_sqlite_repository_returns_review_suggestions_without_merging(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = SqliteLeadRepository(Path(tmp) / "identities.sqlite")
            ws = "local"
            key1 = repo.upsert_lead(ws, LeadUpsert(business_name="Acme", website_url="https://acme.example/a",
                                                   phone="5125550100", city="Austin", address="1 Main"))
            key2 = repo.upsert_lead(ws, LeadUpsert(business_name="Acme", website_url="https://acme.example/b",
                                                   phone="5125550100", city="Austin", address="1 Main"))
            repo.upsert_lead(ws, LeadUpsert(business_name="Acme", website_url="https://acme.example/c",
                                           phone="5125550100", city="Austin", address="2 Main"))
            lead_id = repo.get_lead_id_by_url(ws, key1)
            matches = repo.duplicate_candidates(ws, lead_id)
            self.assertEqual([item["lead_id"] for item in matches], [repo.get_lead_id_by_url(ws, key2)])
            self.assertEqual(len(repo.list_leads(ws)), 3)

    def test_worker_derived_writes_use_upsert_returned_key(self):
        from workers.pipeline import _persist_intelligence_repo
        class Repo:
            def __init__(self):
                self.lookups = []
            def get_lead_id_by_business_id(self, workspace, key):
                self.lookups.append((workspace, key))
                return 17
            def replace_detections(self, workspace, lead_id, detections):
                self.saved = (workspace, lead_id, detections)
        repo = Repo()
        runtime = SimpleNamespace(repositories=SimpleNamespace(leads=repo))
        result = _persist_intelligence_repo(runtime, "workspace", "https://shared.example",
            fingerprint=None, seo_audit=None, visual_audit=None, lead_score=None,
            opportunity_report=None, lead_key="stable-business-key")
        self.assertEqual(result, 17)
        self.assertEqual(repo.lookups, [("workspace", "stable-business-key")])
        self.assertEqual(repo.saved, ("workspace", 17, []))


def verify_business_publication(case, repo, ws, other):
    import csv
    import io
    from dataclasses import replace
    from api.routes.leads import export_leads, _summary_item
    from api.schemas import LeadExportRequest
    from src.chat.context_builder import build_lead_block
    from src.search.index import build_lead_document
    from src.services.seed_processor import score_publication
    from src.storage.normalization import normalize_url_for_dedupe
    from unittest.mock import Mock

    run = repo.start_run(ws)
    site = "https://shared.example"
    north = LeadUpsert(site, business_name="Acme", address="1 North", city="Austin",
                       state="TX", run_id=run, email="weak@acme.test")
    key = repo.upsert_lead(ws, north)
    lid = repo.get_lead_id_by_business_id(ws, key)
    south = replace(north, address="2 South")
    key2 = repo.upsert_lead(ws, south)
    case.assertNotEqual(key, key2)
    case.assertEqual(repo.upsert_lead(ws, south), key2)
    case.assertIsNone(repo.get_lead_id_by_url(ws, normalize_url_for_dedupe(site)))
    case.assertIsNone(repo.get_lead_id_by_business_id(other, key))
    with case.assertRaises(ValueError):
        repo.upsert_lead(other, replace(north, business_id=key, run_id=None))
    case.assertIsNone(repo.lead_intelligence(other, lid))
    case.assertNotIn(repo.upsert_lead(ws, replace(north, address=None)), (key, key2))
    changed = replace(north, website_url="https://new.example")
    case.assertEqual(repo.upsert_lead(ws, changed), key)
    case.assertEqual(repo.get_lead(ws, lid)["website_url"], changed.website_url)
    offline = replace(north, website_url=None, business_name="Offline")
    offline_key = repo.upsert_lead(ws, offline)
    case.assertEqual(repo.upsert_lead(ws, offline), offline_key)
    case.assertNotEqual(repo.upsert_lead(ws, replace(offline, address="2 South")), offline_key)
    case.assertEqual(repo.upsert_lead(ws, replace(offline, website_url=site)), offline_key)
    row = dict(field="email", source_url=changed.website_url, content_hash="b" * 64,
               observed_at="2026-12-01T00:00:00+00:00", verification_status="observed")
    repo.record_observations(ws, lid, [dict(row, method="json_ld", value="strong@acme.test"),
                                       dict(row, method="mailto", value="weak@acme.test")])
    case.assertEqual(repo.upsert_lead(ws, changed), key)
    stored = repo.get_lead(ws, lid)
    case.assertEqual(stored["email"], "strong@acme.test")
    case.assertEqual(stored["email_source"], "json_ld")
    score, report = score_publication(stored, extracted={"email": "weak@acme.test"})
    repo.replace_score(ws, lid, score)
    intel = repo.lead_intelligence(ws, lid)
    case.assertEqual(intel["score"]["final_score"], intel["lead"]["score"])
    case.assertEqual(intel["lead"]["email"], intel["resolved_evidence"]["email"]["value"])
    case.assertEqual(_summary_item(intel)["email"], "strong@acme.test")
    for output in (build_lead_document(intel).text, build_lead_block(intel)):
        case.assertIn("strong@acme.test", output)
        case.assertNotIn("weak@acme.test", output)
    store = Mock()
    container = SimpleNamespace(repositories=SimpleNamespace(leads=repo), artifact_store=store)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(container=container)))
    with patch("api.routes.leads.build_export_payload", return_value={}):
        export_leads(LeadExportRequest(), request, SimpleNamespace(workspace_id=ws))
    exported = list(csv.DictReader(io.StringIO(store.save_bytes.call_args.args[1].decode())))
    winner = next(item for item in exported if item["website_url"] == changed.website_url)
    case.assertEqual(winner["email"], "strong@acme.test")
    case.assertEqual(winner["final_score"], str(score.final_score))


class BusinessMigrationTests(unittest.TestCase):
    def test_sqlite_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            verify_business_publication(self, SqliteLeadRepository(Path(tmp) / "db"), "a", "b")

    def test_upgrade_existing_sqlite(self):
        from src.storage.db import SCHEMA_SQL
        from src.services.pipeline_service import load_failed_seeds_from_db
        from src.storage.technologies import get_lead_id_by_business_id
        with tempfile.TemporaryDirectory() as tmp:
            cx = connect(Path(tmp) / "legacy")
            self.addCleanup(cx.close)
            legacy = SCHEMA_SQL.replace("  business_id TEXT,\n  workspace_id TEXT,\n  branch_identity TEXT,\n", "")
            cx.executescript(legacy.replace("CREATE INDEX IF NOT EXISTS ix_leads_website_url_normalized",
                                           "CREATE UNIQUE INDEX IF NOT EXISTS ux_leads_website_url_normalized"))
            cx.execute("INSERT INTO leads(id,business_name,website_url,website_url_normalized,address,notes) "
                       "VALUES(42,'Acme','https://shared.test','https://shared.test','1 North','keep')")
            cx.execute("INSERT INTO technology_detections(lead_id,technology_name,category,confidence,evidence) "
                       "VALUES(42,'CMS','cms',90,'[]')")
            cx.execute("INSERT INTO intelligence_observations(lead_id,field,value,source_url,content_hash,"
                       "method,verification_status) VALUES(42,'email','legacy@old.test','https://old.test',"
                       "'abcd','mailto','observed')")
            init_db(cx)
            self.assertEqual(cx.execute("SELECT email FROM leads WHERE id=42").fetchone()[0], "legacy@old.test")
            key = upsert_lead(cx, LeadUpsert("https://shared.test", business_name="Acme", address="1 North"))
            self.assertEqual(get_lead_id_by_business_id(cx, key), 42)
            second = upsert_lead(cx, LeadUpsert("https://shared.test", business_name="Acme", address="2 South"))
            init_db(cx)
            self.assertEqual({s.business_id for s in load_failed_seeds_from_db(cx, limit=10)}, {key, second})
            self.assertEqual(cx.execute("SELECT notes FROM leads JOIN technology_detections ON leads.id=lead_id "
                                        "WHERE lead_id=42").fetchone()[0], "keep")
            self.assertFalse(cx.execute("PRAGMA foreign_key_check").fetchall())

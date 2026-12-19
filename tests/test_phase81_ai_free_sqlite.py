from __future__ import annotations

import csv
import logging
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from src.chat.service import ChatService
from src.net.url_guard import resolve_public_target, validate_public_http_url
from src.scraping.engine_router import UniversalFetcher
from src.search.query import SearchQuery
from src.search.search_service import SearchService
from src.services.pipeline_service import run_pipeline
from src.storage.db import connect, init_db
from src.url_loader import SeedRow


class AiFreeSqliteIntegrationTest(unittest.TestCase):
    def test_real_http_sqlite_search_chat_and_export_without_inference(self):
        paths = []
        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                body = b'<html><head><title>Fixture Plumbing</title><meta name="generator" content="WordPress 6.0"><link href="/wp-content/theme.css" rel="stylesheet"></head><body><h1>Fixture Plumbing</h1><a href="mailto:hello@fixture.test">Email</a><a href="tel:+15125550101">Call</a></body></html>'
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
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
            db_path = Path(tmp) / "leads.sqlite"
            connection = connect(db_path)
            self.addCleanup(connection.close)
            init_db(connection)
            seed = SeedRow("Fixture Plumbing", "plumber", base + "/", "Austin", "TX")
            with patch.dict(os.environ, {"OPENROUTER_API_KEY": "unrelated-test-key"}, clear=True), \
                 patch("src.services.pipeline_service.settings_module.LLM_PROVIDER", "none"), \
                 patch("src.scraping.engine_router.validate_public_http_url", side_effect=policy), \
                 patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=policy), \
                 patch("src.net.limited_http.validate_public_http_url", side_effect=policy), \
                 patch("src.net.limited_http.resolve_public_target", side_effect=target), \
                 patch("src.llm.openai_responses.open_inference", side_effect=AssertionError("unexpected inference request")) as inference_calls, \
                 patch("src.chat.llm.open_inference", side_effect=AssertionError("unexpected chat inference")) as chat_calls:
                result = run_pipeline(connection, logging.getLogger("test.phase81"), [seed], no_crawl=True,
                                      no_enrichment=True, min_score_export=0, export_dir=Path(tmp),
                                      db_path=db_path, fetcher_factory=lambda: UniversalFetcher(engine="http"))
                row = connection.execute("SELECT business_name, email, score, extraction_success FROM leads").fetchone()
                self.assertEqual(row["business_name"], "Fixture Plumbing")
                self.assertEqual(row["email"], "hello@fixture.test")
                self.assertTrue(connection.execute(
                    "SELECT 1 FROM intelligence_observations WHERE field='email' AND value=?",
                    ("hello@fixture.test",)).fetchone())
                self.assertIsNotNone(row["score"])
                self.assertTrue(row["extraction_success"])
                self.assertGreater(connection.execute("SELECT COUNT(*) FROM seo_audits").fetchone()[0], 0)
                self.assertGreater(connection.execute("SELECT COUNT(*) FROM technology_detections WHERE technology_name = 'WordPress'").fetchone()[0], 0)
                self.assertGreater(connection.execute("SELECT COUNT(*) FROM lead_scores").fetchone()[0], 0)
                self.assertGreater(connection.execute("SELECT COUNT(*) FROM business_opportunities").fetchone()[0], 0)
                self.assertTrue(SearchService(db_path).search(SearchQuery(text="Fixture Plumbing")))
                self.assertIn("Fixture Plumbing", ChatService(db_path).ask("Fixture Plumbing").answer)
                with open(result.export_path, newline="", encoding="utf-8") as handle:
                    self.assertEqual(next(csv.DictReader(handle))["email"], "hello@fixture.test")
                inference_calls.assert_not_called()
                chat_calls.assert_not_called()
                connection.execute("UPDATE leads SET business_name = ?", ("Previously Verified",))
                connection.commit()
                with patch("src.services.pipeline_service.settings_module.LLM_PROVIDER", "openrouter"), \
                     patch("src.services.pipeline_service.extract_from_fetch", return_value={"extraction_success": False, "last_error": "LLM extraction failed: provider unavailable"}):
                    run_pipeline(connection, logging.getLogger("test.phase81"), [seed], no_crawl=True,
                                 no_enrichment=True, min_score_export=0, export_dir=Path(tmp),
                                 db_path=db_path, fetcher_factory=lambda: UniversalFetcher(engine="http"))
                    self.assertEqual(connection.execute("SELECT business_name FROM leads").fetchone()[0], "Previously Verified")
                    new_seed = SeedRow("New Fixture", "plumber", base + "/new", "Austin", "TX")
                    run_pipeline(connection, logging.getLogger("test.phase81"), [new_seed], no_crawl=True,
                                 no_enrichment=True, min_score_export=0, export_dir=Path(tmp),
                                 db_path=db_path, fetcher_factory=lambda: UniversalFetcher(engine="http"))
                    self.assertTrue(connection.execute("SELECT extraction_success FROM leads WHERE business_name = ?", ("New Fixture",)).fetchone()[0])
                with patch.dict(os.environ, {}, clear=True):
                    no_key_seed = SeedRow("No Key Fixture", "plumber", base + "/no-key", "Austin", "TX")
                    run_pipeline(connection, logging.getLogger("test.phase81"), [no_key_seed], no_crawl=True,
                                 no_enrichment=True, min_score_export=0, export_dir=Path(tmp),
                                 db_path=db_path, fetcher_factory=lambda: UniversalFetcher(engine="http"))
                    self.assertTrue(connection.execute("SELECT extraction_success FROM leads WHERE business_name = ?", ("No Key Fixture",)).fetchone()[0])
                inference_calls.assert_not_called()
        self.assertIn("/", paths)

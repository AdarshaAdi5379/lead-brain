from __future__ import annotations

import json
import asyncio
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import uuid


@unittest.skipUnless(os.environ.get("RUN_CRAWL4AI_TESTS") == "1", "actual optional Crawl4AI image not enabled")
class RealCrawl4AIIntegrationTests(unittest.TestCase):
    def run_fixture(self, script, marker, output):
        command = ["docker", "compose", "-f", "docker-compose.saas.yml", "-f", "docker-compose.crawler-browser-test.yml",
                   "-f", "docker-compose.security-test.yml", "-f", "docker-compose.crawl4ai-test.yml",
                   *(["-f", "docker-compose.agent-browser-test.yml"] if os.environ.get("RUN_AGENT_BROWSER_TESTS") == "1" else []),
                   "run", "--rm", "--no-deps", "-T", "crawler", "python", "/fixtures/" + script]
        result = subprocess.run(command, text=True, capture_output=True, timeout=240,
            env={**os.environ, "CRAWLER_INTERNAL_TOKEN": "phase4-offline-testing-token-32-characters"})
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-14000:])
        evidence = json.loads(next(line for line in result.stdout.splitlines() if line.startswith(marker)).split("=", 1)[1])
        Path(output).write_text(json.dumps(evidence, indent=2) + "\n")
        return evidence

    def test_actual_crawl4ai_dns_tls_and_resource_security(self):
        evidence = self.run_fixture("phase32_probe.py", "PHASE32_EVIDENCE=", "/tmp/lead-phase4-security.json")
        self.assertEqual(evidence["destination_connections_final"].get("prohibited", 0), 0)

    def test_actual_engine_comparison_and_focused_pipeline(self):
        evidence = self.run_fixture("phase4_benchmark.py", "PHASE4_BENCHMARK=", "/tmp/lead-phase4-benchmark.json")
        self.assertTrue(evidence["crawl4ai_actual_execution"])

    def test_actual_rpc_to_sqlite_postgres_publication_index_and_credits(self):
        from src.storage.factory import create_repositories
        from src.storage.artifacts import LocalArtifactStore
        from src.storage.normalization import normalize_url_for_dedupe
        from src.scraping.engine_router import UniversalFetcher
        from src.scraping.remote_engine import RemoteCrawl4AIEngine
        from src.scraping.engine_contract import EngineHealth
        from src.search.config import SearchConfig
        from src.search.query import SearchQuery
        from src.search.search_service import SearchService
        from src.url_loader import SeedRow
        from workers.config import WorkerSettings
        from workers.events import JobEventPublisher
        from workers.pipeline import WorkerRuntime, execute_crawl_seeds
        from tests.test_workers_m4 import _resolver

        database_url = os.environ.get("TEST_DATABASE_URL", "")
        self.assertIn("phase11_test", database_url, "Real pipeline test requires isolated PostgreSQL")
        async def docker_unix_rpc(payload, *, timeout_s=50):
            # The host test cannot access the container-owned 0600 Unix socket directly.
            code = ("import asyncio,json,sys;from src.scraping.remote_engine import crawler_rpc;"
                    "print(json.dumps(asyncio.run(crawler_rpc(json.load(sys.stdin)))))")
            process = await asyncio.create_subprocess_exec("docker", "exec", "-i", "lead-crawler-1", "python", "-c", code,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            output, errors = await asyncio.wait_for(process.communicate(json.dumps(payload).encode()), timeout_s + 5)
            if process.returncode:
                raise RuntimeError(errors.decode())
            return json.loads(output)
        live_health = asyncio.run(docker_unix_rpc({"op": "health"}))
        manifest = next(item for item in live_health["engines"] if item["engine"] == "crawl4ai")
        self.assertTrue(live_health["ok"] and manifest["available"])
        class DockerUnixEngine(RemoteCrawl4AIEngine):
            def health(self):
                return EngineHealth("crawl4ai", manifest["available"], frozenset(manifest["capabilities"]))
        def actual_fetcher():
            fetcher = UniversalFetcher(engine="crawl4ai")
            fetcher.registry._engines["crawl4ai"] = DockerUnixEngine()
            return fetcher
        for postgres in (False, True):
            with self.subTest(postgres=postgres), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "test.sqlite"
                bundle = create_repositories(database_url=database_url if postgres else None, db_path=path)
                identifier = uuid.uuid4().hex[:12]
                ws = str(bundle.workspaces.create_workspace(name="Crawl4AI fixture", slug="c4-" + identifier, credit_balance=5)["id"])
                other = str(bundle.workspaces.create_workspace(name="Other fixture", slug="other-" + identifier, credit_balance=5)["id"])
                job = bundle.jobs.create_job(ws, job_type="crawl_urls", total_items=1)
                seed = SeedRow("Fixture Plumbing", "plumber", "http://fixture.test:18080/", "Austin", "TX")
                def search(workspace):
                    if postgres:
                        return SearchService(pg_engine=bundle.engine, workspace_id=workspace, pg_dimensions=384,
                            config=SearchConfig(embedder="hash", hash_dimensions=384, vector_store="pgvector"))
                    return SearchService(db_path=path, config=SearchConfig(embedder="hash", vector_store="sqlite"))
                runtime = WorkerRuntime(settings=WorkerSettings(database_url=database_url if postgres else None,
                    db_path=path, pgvector_dimensions=384), repositories=bundle,
                    artifact_store=LocalArtifactStore(Path(folder) / "artifacts"), publisher=JobEventPublisher(bundle.jobs),
                    browser_semaphore=asyncio.Semaphore(1), fetcher_factory=actual_fetcher,
                    url_resolver=_resolver, search_factory=search)
                # Only optional paid LLM extraction is replaced; crawler, audits, storage and indexing are real.
                payload = {"business_name": seed.business_name, "website_url": seed.url,
                           "extraction_success": True, "summary": "Controlled offline business fixture"}
                with patch("workers.pipeline.settings_module.VISUAL_LLM_ENABLED", False), patch("src.scraping.remote_engine.crawler_rpc", docker_unix_rpc), patch("workers.pipeline.extract_from_crawl", return_value=payload), patch(
                        "workers.pipeline.extract_from_fetch", return_value=payload), patch(
                        "src.scraping.focused_crawler.CRAWL_CACHE_DIR", Path(folder) / "cache"):
                    result = asyncio.run(execute_crawl_seeds(runtime, workspace_id=ws, job_id=str(job["id"]), seeds=[seed]))
                    if postgres:
                        retry = asyncio.run(execute_crawl_seeds(runtime, workspace_id=ws, job_id=str(job["id"]), seeds=[seed]))
                        self.assertEqual(retry["credits_consumed"], 1, retry)
                self.assertEqual(result["credits_consumed"], 1, result)
                self.assertEqual(bundle.workspaces.get_billing_summary(ws)["credit_balance"], 4)
                lid = bundle.leads.get_lead_id_by_url(ws, normalize_url_for_dedupe(seed.url))
                self.assertIsNotNone(lid)
                intel = bundle.leads.lead_intelligence(ws, lid)
                self.assertEqual(intel["lead"]["email"], "hello@fixture.test")
                self.assertIsNotNone(intel["score"])
                self.assertIsNotNone(intel["seo"])
                self.assertTrue(any(hit.lead_id == lid for hit in search(ws).search(
                    SearchQuery(text="Fixture Plumbing", top_k=5))), "Real publication was not searchable")
                if postgres:
                    self.assertIsNone(bundle.leads.get_lead(other, lid))
                    from src.storage.job_seeds import PostgresJobSeedRepository
                    self.assertEqual(PostgresJobSeedRepository(bundle.engine).summary(ws, str(job["id"]))["pending_index"], [])
                if bundle.engine is not None:
                    bundle.engine.dispose()

"""Real Redis/ARQ multi-process integration tests with offline website fixtures.

Run only with RUN_PHASE11_PROCESS_TESTS=1, an isolated TEST_REDIS_URL, and an
isolated TEST_DATABASE_URL. The fixture worker never crawls public websites.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import redis
from alembic import command
from alembic.config import Config
from arq import create_pool
from arq.connections import RedisSettings
from sqlalchemy import text
from sqlalchemy.engine import make_url
from starlette.requests import Request

from api.routes.jobs import cancel_job
from api.security import AuthContext
from src.storage.factory import create_repositories
from src.storage.job_seeds import PostgresJobSeedRepository
from workers.dispatcher import ArqJobDispatcher

_PG_URL = os.environ.get("TEST_DATABASE_URL", "")
_REDIS_URL = os.environ.get("TEST_REDIS_URL", "")
_ENABLED = os.environ.get("RUN_PHASE11_PROCESS_TESTS") == "1"


@unittest.skipUnless(_ENABLED, "RUN_PHASE11_PROCESS_TESTS=1 required for real Redis/ARQ tests")
class Phase11RealArqIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not _PG_URL or make_url(_PG_URL).database != "leadbrain_phase11_test" or _REDIS_URL != "redis://127.0.0.1:16379/15":
            raise RuntimeError("Real ARQ tests require the isolated phase11 PostgreSQL DB and Redis db 15")
        root = Path(__file__).resolve().parents[1]
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "migrations"))
        config.set_main_option("sqlalchemy.url", _PG_URL)
        command.upgrade(config, "head")
        cls.bundle = create_repositories(database_url=_PG_URL)
        cls.redis = redis.Redis.from_url(_REDIS_URL)
        cls.redis.ping()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.redis.close()
        cls.bundle.engine.dispose()

    def setUp(self) -> None:
        self.redis.flushdb()
        with self.bundle.engine.begin() as conn:
            conn.execute(text(
                "TRUNCATE TABLE artifact_stages, job_events, job_seeds, chat_messages, chat_sessions, "
                "lead_embeddings, business_opportunities, lead_scores, visual_page_audits, visual_audits, "
                "seo_page_audits, seo_audits, lead_technologies, leads, runs, credit_ledger, jobs, "
                "subscriptions, workspace_members, users, workspaces, website_enrichment_cache, "
                "workspace_api_keys RESTART IDENTITY CASCADE"
            ))
        self.ws = str(self.bundle.workspaces.create_workspace(
            name="Phase 11", slug="phase11", credit_balance=10)["id"])
        self.execution = PostgresJobSeedRepository(self.bundle.engine)
        self.tmp = tempfile.TemporaryDirectory()
        self.workers: list[subprocess.Popen] = []
        self.logs = []
        self.queue = "lead:phase11:queue"

    def tearDown(self) -> None:
        for worker in self.workers:
            if worker.poll() is None:
                worker.terminate()
                try:
                    worker.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait(timeout=5)
        for handle in self.logs:
            handle.close()
        self.tmp.cleanup()

    def _start_worker(self, *, fetch_delay: float = 0, discovery_delay: float = 0, phase81_url: str | None = None, fail_inference: bool = False) -> subprocess.Popen:
        env = os.environ.copy()
        env.pop("OPENROUTER_API_KEY", None)
        env.update({
            "DATABASE_URL": _PG_URL, "REDIS_URL": _REDIS_URL,
            "ARQ_QUEUE_NAME": self.queue, "SEARCH_EMBEDDER": "hash",
            "SEARCH_VECTOR_STORE": "pgvector", "VISUAL_ENABLED": "0",
            "PHASE11_FETCH_DELAY_S": str(fetch_delay),
            "PHASE11_DISCOVERY_DELAY_S": str(discovery_delay),
            "PHASE11_ARTIFACT_DIR": str(Path(self.tmp.name) / "artifacts"),
        })
        if phase81_url:
            env.update({"PHASE81_FIXTURE_URL": phase81_url, "LLM_PROVIDER": "none",
                        "OPENROUTER_API_KEY": "unrelated-test-key",
                        "PHASE81_INFERENCE_LOG": str(Path(self.tmp.name) / "inference-attempted")})
            if fail_inference:
                env.update({"LLM_PROVIDER": "openai-compatible", "LLM_BASE_URL": "http://127.0.0.1:1/v1", "LLM_MODEL": "fixture"})
                if env.get("LEADBRAIN_MANAGED") == "1":
                    env.update(AI_REMOTE_ALLOWED_ORIGINS="https://inference.invalid",
                               LLM_BASE_URL="https://inference.invalid/v1")
        log = open(Path(self.tmp.name) / f"worker-{len(self.workers)}.log", "w+")
        self.logs.append(log)
        worker = subprocess.Popen(
            [sys.executable, "-m", "arq", "tests.phase81_worker.WorkerSettings" if phase81_url else "tests.phase11_worker.WorkerSettings"],
            cwd=str(Path(__file__).resolve().parents[1]), env=env,
            stdout=log, stderr=subprocess.STDOUT,
        )
        self.workers.append(worker)
        self._until(lambda: worker.poll() is not None or "Starting worker" in Path(log.name).read_text(), 12)
        if worker.poll() is not None:
            log.flush()
            raise AssertionError(f"ARQ worker exited early: {Path(log.name).read_text()}")
        return worker

    @staticmethod
    def _until(predicate, timeout: float = 45) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.1)
        raise AssertionError("Timed out waiting for real worker state")

    def _create_job(self, urls: list[str] | None = None, *, discover: bool = False, location: str = "Austin") -> str:
        params = ({"category": "dentist", "location": location, "provider": "osm", "limit": 2}
                  if discover else {"urls": urls or []})
        job = self.bundle.jobs.create_job(
            self.ws, job_type="discover_and_crawl" if discover else "crawl_urls",
            params=params, total_items=2,
        )
        return str(job["id"])

    def _enqueue(self, job_id: str, *, duplicate: bool = False) -> None:
        job = self.bundle.jobs.get_job(self.ws, job_id)
        if not duplicate:
            asyncio.run(ArqJobDispatcher(_REDIS_URL, queue_name=self.queue)(
                self.ws, job_id, job["job_type"], job["params_json"]))
            return

        async def deliver_again():
            pool = await create_pool(RedisSettings.from_dsn(_REDIS_URL))
            try:
                await pool.enqueue_job(
                    "crawl_urls_job", workspace_id=self.ws, job_id=job_id,
                    params=job["params_json"], _job_id=f"duplicate:{job_id}",
                    _queue_name=self.queue,
                )
            finally:
                await pool.aclose()

        asyncio.run(deliver_again())

    def _assert_settled(self, job_id: str, *, consumed: int, leads: int) -> None:
        self._until(lambda: self.bundle.jobs.get_job(self.ws, job_id)["status"] == "completed", 55)
        summary = self.execution.summary(self.ws, job_id)
        self.assertEqual(summary["unfinished"], 0)
        self.assertEqual(summary["consumed"], consumed)
        self.assertEqual(summary["processed"], summary["total"])
        self.assertEqual(self.bundle.workspaces.get_billing_summary(self.ws)["credit_balance"], 10 - consumed)
        with self.bundle.engine.connect() as conn:
            lead_count = conn.execute(text("SELECT count(*) FROM leads WHERE workspace_id = :ws"), {"ws": self.ws}).scalar_one()
            ledger = conn.execute(text("SELECT count(*) FROM credit_ledger WHERE job_id = :job"), {"job": job_id}).scalar_one()
        self.assertEqual(lead_count, leads)
        self.assertEqual(ledger, 2)
        events = self.bundle.jobs.list_events(self.ws, job_id)
        self.assertEqual([e["event_id"] for e in events], sorted(e["event_id"] for e in events))
        self.assertEqual([e["processed"] for e in events], sorted(e["processed"] for e in events))

    def test_two_workers_duplicate_delivery_process_each_seed_once(self) -> None:
        first = self._start_worker(fetch_delay=0.4)
        second = self._start_worker(fetch_delay=0.4)
        self.assertNotEqual(first.pid, second.pid)
        urls = ["https://phase11-a.example.com", "https://phase11-b.example.com"]
        jid = self._create_job(urls)
        self._enqueue(jid)
        self._enqueue(jid, duplicate=True)
        self._assert_settled(jid, consumed=2, leads=2)
        with self.bundle.engine.connect() as conn:
            attempts = conn.execute(text("SELECT attempts FROM job_seeds WHERE job_id = :job"), {"job": jid}).scalars().all()
        self.assertEqual(attempts, [1, 1])

    def test_ai_free_actual_http_publication_and_accounting(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        requests = []
        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                body = b'<html><head><title>Fixture Plumbing</title></head><body><h1>Fixture Plumbing</h1><a href="mailto:hello@fixture.test">Email</a><a href="tel:+15125550101">Call</a></body></html>'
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
        self._start_worker(phase81_url=base)
        jid = self._create_job([base + "/"])
        self._enqueue(jid)
        self._enqueue(jid, duplicate=True)
        self._assert_settled(jid, consumed=1, leads=1)
        with self.bundle.engine.connect() as conn:
            lead = conn.execute(text("SELECT email, id FROM leads WHERE workspace_id = :ws"), {"ws": self.ws}).one()
            self.assertEqual(lead.email, "hello@fixture.test")
            self.assertGreater(conn.execute(text("SELECT count(*) FROM lead_scores WHERE lead_id = :id"), {"id": lead.id}).scalar_one(), 0)
            self.assertGreater(conn.execute(text("SELECT count(*) FROM seo_audits WHERE lead_id = :id"), {"id": lead.id}).scalar_one(), 0)
            self.assertEqual(conn.execute(text("SELECT count(*) FROM lead_embeddings WHERE lead_id = :id AND workspace_id = :ws"), {"id": lead.id, "ws": self.ws}).scalar_one(), 1)
        other = str(self.bundle.workspaces.create_workspace(name="Other", slug="phase81-other", credit_balance=10)["id"])
        self.assertIsNone(self.bundle.leads.lead_intelligence(other, lead.id))
        from api.routes.search_chat import _retrieve_workspace_context
        from src.chat.config import ChatConfig
        from src.chat.llm import NoLLMBackend
        from src.chat.response import ResponseGenerator
        from src.search.config import SearchConfig
        from src.search.search_service import SearchService
        def search(workspace):
            return SearchService(pg_engine=self.bundle.engine, workspace_id=workspace, pg_dimensions=384,
                                 config=SearchConfig(embedder="hash", hash_dimensions=384))
        container = SimpleNamespace(repositories=self.bundle, search_service=search)
        route, context = _retrieve_workspace_context(container, self.ws, "fixture plumbing", filters={}, lead_id=None)
        self.assertEqual([item.lead_id for item in context.retrieved_leads], [lead.id])
        self.assertEqual(context.retrieved_leads[0].lead["email"], "hello@fixture.test")
        answer = ResponseGenerator(NoLLMBackend(), ChatConfig()).generate(route, context)
        self.assertIn(f"Lead #{lead.id}", answer.answer)
        _, other_context = _retrieve_workspace_context(container, other, "fixture plumbing", filters={}, lead_id=None)
        self.assertTrue(other_context.is_empty)
        self.assertIn("/", requests)
        self.assertFalse((Path(self.tmp.name) / "inference-attempted").exists())

    def test_unavailable_provider_publishes_new_and_preserves_existing(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'<html><head><title>Fixture Plumbing</title></head><body><h1>Fixture Plumbing</h1><a href="mailto:hello@fixture.test">Email</a></body></html>'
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
        self._start_worker(phase81_url=base, fail_inference=True)
        first = self._create_job([base + "/"])
        self._enqueue(first)
        self._assert_settled(first, consumed=1, leads=1)
        self.assertTrue((Path(self.tmp.name) / "inference-attempted").exists())
        with self.bundle.engine.begin() as conn:
            conn.execute(text("UPDATE leads SET business_name = 'Previously Verified' WHERE workspace_id = :ws"), {"ws": self.ws})
        second = self._create_job([base + "/"])
        self._enqueue(second)
        self._until(lambda: self.bundle.jobs.get_job(self.ws, second)["status"] == "completed", 55)
        with self.bundle.engine.connect() as conn:
            row = conn.execute(text("SELECT business_name, email FROM leads WHERE workspace_id = :ws"), {"ws": self.ws}).one()
        self.assertEqual(row.business_name, "Previously Verified")
        self.assertEqual(row.email, "hello@fixture.test")
        self.assertEqual(self.execution.summary(self.ws, second)["consumed"], 1)

    def _age_recovery_events(self, job_id):
        # Production ignores jobs with progress in the last two minutes even
        # when their lease expired. Exercise both sides of that safety window.
        def eligible():
            return job_id in {row[1] for row in self.execution.recoverable_jobs()}

        self.assertFalse(eligible())
        with self.bundle.engine.begin() as conn:
            changed = conn.execute(text(
                "UPDATE job_events SET created_at = created_at - interval '3 minutes' WHERE job_id = :job"
            ), {"job": job_id})
            self.assertGreater(changed.rowcount, 0)
        self.assertTrue(eligible())

    def test_sigkill_after_publication_recovers_expired_lease(self) -> None:
        worker = self._start_worker(fetch_delay=1.5)
        jid = self._create_job(["https://phase11-crash-a.example.com", "https://phase11-crash-b.example.com"])
        self._enqueue(jid)
        def second_seed_claimed() -> bool:
            summary = self.execution.summary(self.ws, jid)
            if summary["processed"] != 1 or summary["unfinished"] != 1:
                return False
            with self.bundle.engine.connect() as conn:
                status = conn.execute(text(
                    "SELECT status FROM job_seeds WHERE job_id = :job AND seed_index = 1"
                ), {"job": jid}).scalar_one_or_none()
            return status == "running"

        self._until(second_seed_claimed, 35)
        worker.kill()
        worker.wait(timeout=5)
        with self.bundle.engine.begin() as conn:
            conn.execute(text("UPDATE job_seeds SET lease_expires_at = now() - interval '1 second' "
                              "WHERE job_id = :job AND status = 'running'"), {"job": jid})
            conn.execute(text("UPDATE jobs SET created_at = now() - interval '10 minutes' WHERE id = :job"), {"job": jid})
        self._age_recovery_events(jid)
        self._start_worker()
        self._start_worker()
        self._assert_settled(jid, consumed=2, leads=2)
        with self.bundle.engine.connect() as conn:
            attempts = conn.execute(text("SELECT attempts FROM job_seeds WHERE job_id = :job ORDER BY seed_index"),
                                    {"job": jid}).scalars().all()
        self.assertEqual(attempts[0], 1)
        self.assertGreaterEqual(attempts[1], 2)

    def test_sigkill_during_discovery_rediscovers_once(self) -> None:
        worker = self._start_worker(discovery_delay=20)
        jid = self._create_job(discover=True, location="Crash Discovery")
        self._enqueue(jid)
        self._until(lambda: self.bundle.jobs.get_job(self.ws, jid)["discovery_status"] == "running", 15)
        worker.kill()
        worker.wait(timeout=5)
        with self.bundle.engine.begin() as conn:
            conn.execute(text("UPDATE jobs SET created_at = now() - interval '10 minutes', "
                              "discovery_lease_expires_at = now() - interval '1 second' WHERE id = :job"),
                         {"job": jid})
        self._age_recovery_events(jid)
        self._start_worker()
        self._start_worker()
        self._assert_settled(jid, consumed=2, leads=2)
        self.assertTrue(self.execution.discovery_done(self.ws, jid))
        self.assertEqual(len(self.execution.load_seeds(self.ws, jid)), 2)

    def test_cancellation_fences_running_seed_and_refunds_once(self) -> None:
        self._start_worker(fetch_delay=1.5)
        self._start_worker(fetch_delay=1.5)
        jid = self._create_job(["https://phase11-cancel-a.example.com", "https://phase11-cancel-b.example.com"])
        self._enqueue(jid)
        self._until(lambda: self.execution.summary(self.ws, jid)["processed"] == 1 and
                    self.execution.summary(self.ws, jid)["unfinished"] == 1, 35)
        container = SimpleNamespace(repositories=self.bundle, job_events={})
        app = SimpleNamespace(state=SimpleNamespace(container=container))
        scope = {"type": "http", "method": "POST", "path": f"/jobs/{jid}/cancel", "headers": [], "app": app}
        ctx = AuthContext(workspace_id=self.ws, role="owner", auth_type="api_key")
        asyncio.run(cancel_job(jid, Request(scope), ctx))
        self.assertEqual(self.bundle.jobs.get_job(self.ws, jid)["status"], "canceled")
        self.assertEqual(self.execution.summary(self.ws, jid)["consumed"], 1)
        self.assertEqual(self.bundle.workspaces.get_billing_summary(self.ws)["credit_balance"], 9)
        self.assertEqual(len(self.execution.terminal_reservations()), 0)

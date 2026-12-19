"""Automated Phase M7 hardening, observability, security, and packaging tests."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import logging
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path

import jwt
import yaml
from fastapi import Depends, HTTPException
from fastapi.testclient import TestClient

from api.app import create_app
from api.config import ApiSettings, validate_cors_origins
from api.deps import build_container
from api.security import AuthContext, WorkspaceRateLimiter, get_auth_context
from src.observability import (
    StructuredJsonFormatter,
    log_structured,
    set_sentry_test_hook,
)
from src.storage.artifacts import (
    LocalArtifactStore,
    S3ArtifactStore,
    sign_artifact_download_path,
    verify_artifact_download_signature,
)
from src.storage.factory import create_repositories
from src.storage.leads import LeadUpsert
from src.url_loader import SeedRow
from workers.config import WorkerSettings
from workers.events import JobEventPublisher
from workers.pipeline import WorkerRuntime, execute_crawl_seeds
from workers.tasks import crawl_urls_job

_REPO_ROOT = Path(__file__).resolve().parents[1]
_JWT_SECRET = "m7-test-jwt-secret-with-at-least-32-bytes"
_SIGNING_SECRET = "m7-test-artifact-signing-secret-32-bytes+"
_WEBHOOK_SECRET = "m7-test-webhook-secret"


def _make_jwt(sub: str = "m7_owner", email: str = "owner@m7.example.com") -> str:
    payload = {
        "sub": sub,
        "email": email,
        "name": "M7 Owner",
        "exp": int(time.time()) + 3600,
    }
    return jwt.encode(payload, _JWT_SECRET, algorithm="HS256")


class HardeningObservabilityM7Tests(unittest.TestCase):
    def test_structured_json_formatter_redacts_secrets_and_preserves_metrics(self) -> None:
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setFormatter(StructuredJsonFormatter(service="lead-api", environment="production"))
        logger = logging.getLogger("lead.test.m7.json")
        logger.handlers = [handler]
        logger.setLevel(logging.INFO)
        logger.propagate = False

        log_structured(
            logger,
            logging.INFO,
            "Audit completed",
            event="worker.job.completed",
            workspace_id="ws-123",
            job_id="job-456",
            latency_ms=42.5,
            token_cost_usd=0.0123,
            llm_input_tokens=1500,
            llm_output_tokens=320,
            authorization="Bearer super-secret-jwt",
            x_api_key="lbk_secret_token",
            nested={"password": "p@ss", "api_key": "k_live", "safe_metric": 7},
        )
        record = json.loads(buf.getvalue().strip())
        self.assertEqual(record["service"], "lead-api")
        self.assertEqual(record["environment"], "production")
        self.assertEqual(record["workspace_id"], "ws-123")
        self.assertEqual(record["job_id"], "job-456")
        self.assertEqual(record["latency_ms"], 42.5)
        self.assertEqual(record["token_cost_usd"], 0.0123)
        self.assertEqual(record["llm_input_tokens"], 1500)
        self.assertEqual(record["llm_output_tokens"], 320)
        self.assertEqual(record["authorization"], "[REDACTED]")
        self.assertEqual(record["x_api_key"], "[REDACTED]")
        self.assertEqual(record["nested"]["password"], "[REDACTED]")
        self.assertEqual(record["nested"]["api_key"], "[REDACTED]")
        self.assertEqual(record["nested"]["safe_metric"], 7)

    def test_cors_validation_and_production_config_checks(self) -> None:
        with self.assertRaises(ValueError):
            validate_cors_origins(("*",), allow_credentials=True)
        with self.assertRaises(ValueError):
            validate_cors_origins(("https://app.example.com/path",), allow_credentials=True)
        self.assertEqual(
            validate_cors_origins(("https://App.Example.COM/",), allow_credentials=True),
            ("https://app.example.com",),
        )

        weak_prod = ApiSettings(environment="production")
        errors = weak_prod.validate_production()
        self.assertGreaterEqual(len(errors), 4)
        with self.assertRaises(RuntimeError):
            weak_prod.ensure_valid_for_startup()

        strong_prod = ApiSettings(
            environment="production",
            database_url="postgresql+psycopg://user:pw@db.example.com:5432/leadbrain",
            cors_origins=("https://app.leadbrain.io",),
            auth_jwks_url="https://clerk.leadbrain.io/.well-known/jwks.json",
            artifact_signing_secret=_SIGNING_SECRET,
            billing_webhook_secret=_WEBHOOK_SECRET,
            strict_origin_check=True,
        )
        self.assertEqual(strong_prod.validate_production(), [])
        strong_prod.ensure_valid_for_startup()


class SecurityMiddlewareAndRateLimitM7Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "m7_api.sqlite"
        self.artifacts = LocalArtifactStore(self.root / "artifacts")
        self.captured_events: list[dict] = []
        set_sentry_test_hook(self.captured_events.append)
        self.addCleanup(lambda: set_sentry_test_hook(None))

        self.settings = ApiSettings(
            db_path=self.db_path,
            cors_origins=("http://localhost:3000",),
            strict_origin_check=True,
            enable_hsts=True,
            auth_jwt_secret=_JWT_SECRET,
            artifact_signing_secret=_SIGNING_SECRET,
            billing_webhook_secret=_WEBHOOK_SECRET,
            auth_rate_limit_requests=100,
            job_rate_limit_requests=2,
            webhook_rate_limit_requests=2,
        )
        self.container = build_container(
            self.settings,
            artifact_store=self.artifacts,
            job_dispatcher=lambda *_: None,
        )
        self.app = create_app(container=self.container, settings=self.settings)

        @self.app.get("/api/v1/_test_crash")
        def _crash(ctx: AuthContext = Depends(get_auth_context)) -> dict:
            del ctx
            raise RuntimeError("boom")

        self.client = TestClient(self.app, raise_server_exceptions=False)
        self.headers = {"Authorization": f"Bearer {_make_jwt()}"}
        me = self.client.get("/api/v1/me", headers=self.headers).json()["data"]
        self.ws_id = me["workspace_id"]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_security_headers_csrf_origin_and_ready_probe(self) -> None:
        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(health.headers.get("X-Frame-Options"), "DENY")
        self.assertIn("max-age=31536000", health.headers.get("Strict-Transport-Security", ""))
        self.assertTrue(health.headers.get("X-Request-Id"))

        ready = self.client.get("/ready")
        self.assertEqual(ready.status_code, 200)
        self.assertEqual(ready.json()["data"]["checks"]["database"], "ok")

        # Point db_path to a directory to simulate broken DB readiness -> 503
        self.container.settings = ApiSettings(
            db_path=self.root,
            auth_jwt_secret=_JWT_SECRET,
        )
        degraded = self.client.get("/ready")
        self.assertEqual(degraded.status_code, 503)
        self.container.settings = self.settings

        # Cross-origin state-changing request blocked (403); trusted origin allowed
        evil_post = self.client.post(
            "/api/v1/jobs/discover",
            json={"category": "plumber", "location": "Austin, TX", "limit": 2},
            headers={**self.headers, "Origin": "https://evil.example.com"},
        )
        self.assertEqual(evil_post.status_code, 403)

        trusted_post = self.client.post(
            "/api/v1/jobs/discover",
            json={"category": "plumber", "location": "Austin, TX", "limit": 2},
            headers={**self.headers, "Origin": "http://localhost:3000"},
        )
        self.assertEqual(trusted_post.status_code, 202)

        # Unhandled exception captures Sentry event with redacted details
        crash = self.client.get("/api/v1/_test_crash", headers=self.headers)
        self.assertEqual(crash.status_code, 500)
        self.assertEqual(len(self.captured_events), 1)
        self.assertEqual(self.captured_events[0]["tags"]["workspace_id"], self.ws_id)

    def test_auth_job_and_webhook_specific_rate_limits(self) -> None:
        # Dedicated job rate limit = 2 / 60s
        for _ in range(2):
            ok = self.client.post(
                "/api/v1/jobs/discover",
                json={"category": "dentist", "location": "Austin, TX", "limit": 2},
                headers=self.headers,
            )
            self.assertEqual(ok.status_code, 202)
        job_limited = self.client.post(
            "/api/v1/jobs/discover",
            json={"category": "dentist", "location": "Austin, TX", "limit": 2},
            headers=self.headers,
        )
        self.assertEqual(job_limited.status_code, 429)
        self.assertIn("Retry-After", job_limited.headers)
        # Non-job read endpoints stay open
        self.assertEqual(self.client.get("/api/v1/leads", headers=self.headers).status_code, 200)

        # Webhook IP rate limit = 2 / 60s
        body = json.dumps({"event_id": "evt_rl", "type": "invoice.paid", "workspace_id": self.ws_id, "credits": 1}).encode("utf-8")
        sig = hmac.new(_WEBHOOK_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()
        for _ in range(2):
            w_ok = self.client.post("/api/v1/webhooks/billing", content=body, headers={"X-Billing-Signature": sig})
            self.assertEqual(w_ok.status_code, 200)
        w_limited = self.client.post("/api/v1/webhooks/billing", content=body, headers={"X-Billing-Signature": sig})
        self.assertEqual(w_limited.status_code, 429)

        # Dedicated auth IP rate limiter throttles even bad tokens before brute force
        self.container.auth_rate_limiter = self.container.auth_rate_limiter.__class__(
            max_requests=2, window_seconds=60
        )
        self.assertEqual(self.client.get("/api/v1/me").status_code, 401)
        self.assertEqual(self.client.get("/api/v1/me").status_code, 401)
        self.assertEqual(self.client.get("/api/v1/me").status_code, 429)

    def test_signed_artifact_urls_and_s3_sigv4_presigning(self) -> None:
        key = f"workspaces/{self.ws_id}/exports/m7_signed.csv"
        self.artifacts.save_bytes(key, b"name,score\nAcme,90\n", content_type="text/csv")

        # Export returns signed api_download_path usable without Authorization header
        exp_res = self.client.post("/api/v1/leads/export", json={"min_score": 0}, headers=self.headers)
        self.assertEqual(exp_res.status_code, 200)
        signed_path = exp_res.json()["data"]["api_download_path"]
        self.assertIn("sig=", signed_path)
        self.assertIn("exp=", signed_path)

        anon_dl = self.client.get(f"/api/v1{signed_path}")
        self.assertEqual(anon_dl.status_code, 200)
        self.assertEqual(anon_dl.headers.get("X-Content-Type-Options"), "nosniff")

        # Tampered, expired, and foreign-workspace signed links are rejected
        bad_sig = self.client.get(f"/api/v1{signed_path}00")
        self.assertEqual(bad_sig.status_code, 401)

        expired = sign_artifact_download_path(
            key,
            workspace_id=self.ws_id,
            secret=_SIGNING_SECRET,
            expires_in_s=5,
            clock=lambda: 100.0,
        )
        self.assertEqual(self.client.get(f"/api/v1{expired}").status_code, 401)

        ok, err = verify_artifact_download_signature(
            f"workspaces/00000000-0000-0000-0000-000000000000/exports/secret.csv",
            workspace_id=self.ws_id,
            exp=int(time.time()) + 60,
            sig="0" * 64,
            secret=_SIGNING_SECRET,
        )
        self.assertFalse(ok)
        self.assertIn("workspace", (err or "").lower())

        # S3 / R2 client passes TTL bounds cleanly
        captured_expiries: list[int] = []

        class _FakeS3Client:
            def generate_presigned_url(self, operation: str, *, Params: dict, ExpiresIn: int) -> str:
                del operation, Params
                captured_expiries.append(ExpiresIn)
                return f"https://r2.example.com/obj?X-Amz-Expires={ExpiresIn}"

        s3 = S3ArtifactStore("lead-bucket", endpoint_url="https://acct.r2.cloudflarestorage.com", client=_FakeS3Client())
        url = s3.get_url(key, expires_in_s=999999)
        self.assertEqual(captured_expiries[-1], 86400)
        self.assertIn("X-Amz-Expires=86400", url)


class WorkerObservabilityAndManifestM7Tests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_job_emits_structured_cost_and_latency_logs(self) -> None:
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.setFormatter(StructuredJsonFormatter(service="lead-worker", environment="production"))
        worker_logger = logging.getLogger("lead.worker")
        orig_handlers = list(worker_logger.handlers)
        orig_prop = worker_logger.propagate
        worker_logger.handlers = [handler]
        worker_logger.setLevel(logging.INFO)
        worker_logger.propagate = False
        self.addCleanup(lambda: setattr(worker_logger, "handlers", orig_handlers))
        self.addCleanup(lambda: setattr(worker_logger, "propagate", orig_prop))

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "w.sqlite"
            settings = WorkerSettings(db_path=db_path, enforce_credits=False)
            runtime = WorkerRuntime.from_settings(
                settings,
                artifact_store=LocalArtifactStore(Path(tmp) / "artifacts"),
                mirror_events={},
            )
            ws = runtime.repositories.workspaces.ensure_workspace(slug="m7-w", name="M7 Worker")
            ws_id = str(ws["id"])
            job = runtime.repositories.jobs.create_job(ws_id, job_type="crawl_urls", total_items=1)
            job_id = str(job["id"])

            result = await execute_crawl_seeds(
                runtime,
                workspace_id=ws_id,
                job_id=job_id,
                seeds=[SeedRow(url=None, business_name="Offline Lead", category="plumber", city="Austin", state="TX")],
                no_index=True,
            )
            self.assertEqual(result["status"], "completed")
            lines = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
            job_logs = [item for item in lines if item.get("event") == "worker.job.completed"]
            self.assertEqual(len(job_logs), 1)
            self.assertEqual(job_logs[0]["workspace_id"], ws_id)
            self.assertEqual(job_logs[0]["job_id"], job_id)
            self.assertIn("latency_ms", job_logs[0])
            self.assertIn("token_cost_usd", job_logs[0])

    def test_deployment_and_packaging_manifests_valid(self) -> None:
        compose = yaml.safe_load((_REPO_ROOT / "docker-compose.saas.yml").read_text(encoding="utf-8"))
        self.assertEqual(
            set(compose["services"].keys()),
            {"postgres", "redis", "migrate", "api", "worker", "web", "egress", "crawler"},
        )
        self.assertEqual(compose["services"]["crawler"]["network_mode"], "none")
        self.assertEqual(compose["services"]["egress"]["networks"], ["crawler_outbound"])
        self.assertEqual(compose["services"]["postgres"]["image"], "pgvector/pgvector:pg16")
        self.assertIn("worker", compose["services"])

        for rel in (
            "deploy/Dockerfile.api",
            "deploy/Dockerfile.worker",
            "deploy/Dockerfile.web",
            ".env.saas.example",
            "deploy/README.md",
            "deploy/PACKAGING.md",
            ".github/workflows/ci-saas.yml",
            "web/capacitor.config.ts",
        ):
            self.assertTrue((_REPO_ROOT / rel).is_file(), f"Missing {rel}")

        fly_api = tomllib.loads((_REPO_ROOT / "deploy/fly.api.toml").read_text(encoding="utf-8"))
        self.assertEqual(fly_api["http_service"]["internal_port"], 8000)
        fly_worker = tomllib.loads((_REPO_ROOT / "deploy/fly.worker.toml").read_text(encoding="utf-8"))
        self.assertIn("arq workers.tasks.WorkerSettings", fly_worker["processes"]["worker"])

        vercel_cfg = json.loads((_REPO_ROOT / "web/vercel.json").read_text(encoding="utf-8"))
        self.assertEqual(vercel_cfg["framework"], "nextjs")

        tauri_cfg = json.loads((_REPO_ROOT / "web/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
        self.assertEqual(tauri_cfg["identifier"], "io.leadbrain.desktop")
        cap_cfg = json.loads((_REPO_ROOT / "web/src-tauri/capabilities/default.json").read_text(encoding="utf-8"))
        self.assertIn("core:default", cap_cfg["permissions"])
        cargo = tomllib.loads((_REPO_ROOT / "web/src-tauri/Cargo.toml").read_text(encoding="utf-8"))
        self.assertEqual(cargo["dependencies"]["tauri"]["version"], "2")

        from PIL import Image

        with Image.open(_REPO_ROOT / "web/src-tauri/icons/icon.png") as img:
            self.assertEqual(img.mode, "RGBA")
            self.assertEqual(img.size, (512, 512))


class PostReviewRegressionM7Tests(unittest.TestCase):
    def test_rate_limiter_eviction_empty_keys_and_redis_fallback(self) -> None:
        limiter = WorkspaceRateLimiter(
            max_requests=2,
            window_seconds=10,
            clock=lambda: 100.0,
            max_tracked_keys=16,
        )
        for i in range(40):
            limiter.check(f"ip:{i}")
        self.assertLessEqual(len(limiter._hits), 16)

        limiter.check("")
        limiter.check("   ")
        with self.assertRaises(HTTPException) as ctx:
            limiter.check("anonymous")
        self.assertEqual(ctx.exception.status_code, 429)

        class _FakeRedis:
            def __init__(self, *, fail: bool = False) -> None:
                self.counts: dict[str, int] = {}
                self.ttls: dict[str, int] = {}
                self.fail = fail

            def incr(self, key: str) -> int:
                if self.fail:
                    raise ConnectionError("redis unreachable")
                self.counts[key] = self.counts.get(key, 0) + 1
                return self.counts[key]

            def expire(self, key: str, ttl: int) -> bool:
                self.ttls[key] = ttl
                return True

        shared_redis = _FakeRedis()
        l1 = WorkspaceRateLimiter(
            max_requests=2, window_seconds=60, redis_client=shared_redis, key_prefix="test:rl"
        )
        l2 = WorkspaceRateLimiter(
            max_requests=2, window_seconds=60, redis_client=shared_redis, key_prefix="test:rl"
        )
        l1.check("ws_shared")
        l2.check("ws_shared")
        with self.assertRaises(HTTPException) as shared_exc:
            l1.check("ws_shared")
        self.assertEqual(shared_exc.exception.status_code, 429)
        self.assertTrue(all(ttl == 61 for ttl in shared_redis.ttls.values()))

        # Redis failure degrades safely to local throttling instead of raising 500
        broken_limiter = WorkspaceRateLimiter(
            max_requests=2,
            window_seconds=60,
            redis_client=_FakeRedis(fail=True),
            key_prefix="test:down",
        )
        broken_limiter.check("ws_down")
        broken_limiter.check("ws_down")
        with self.assertRaises(HTTPException) as down_exc:
            broken_limiter.check("ws_down")
        self.assertEqual(down_exc.exception.status_code, 429)

    def test_worker_dns_nonblocking_and_insufficient_credits_skips_sentry(self) -> None:
        captured: list[dict] = []
        set_sentry_test_hook(captured.append)
        self.addCleanup(lambda: set_sentry_test_hook(None))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "reg.sqlite"
            repos = create_repositories(db_path=db_path)
            ws_empty = repos.workspaces.create_workspace(
                name="NoCredits", slug="no-credits", credit_balance=0
            )
            runtime_empty = WorkerRuntime(
                settings=WorkerSettings(db_path=db_path, enforce_credits=True),
                repositories=repos,
                artifact_store=LocalArtifactStore(root / "art"),
                publisher=JobEventPublisher(repos.jobs),
                browser_semaphore=asyncio.Semaphore(1),
            )
            job0 = repos.jobs.create_job(
                ws_empty["id"],
                job_type="crawl_urls",
                params={"urls": ["https://example.com"]},
                total_items=1,
            )
            res0 = asyncio.run(
                crawl_urls_job(
                    {"runtime": runtime_empty, "job_try": 1, "max_tries": 1},
                    workspace_id=ws_empty["id"],
                    job_id=str(job0["id"]),
                    params=job0["params_json"],
                )
            )
            self.assertEqual(res0, {"status": "failed", "reason": "insufficient_credits"})
            self.assertEqual(captured, [])

            # DNS resolution during SSRF checks runs off the event-loop thread via asyncio.to_thread
            ws_ok = repos.workspaces.create_workspace(
                name="DnsOk", slug="dns-ok", credit_balance=10
            )
            main_thread = threading.get_ident()
            resolver_threads: list[int] = []

            def _recording_resolver(_host: str) -> list[str]:
                resolver_threads.append(threading.get_ident())
                return ["127.0.0.1"]

            runtime_dns = WorkerRuntime(
                settings=WorkerSettings(db_path=db_path, enforce_credits=True),
                repositories=repos,
                artifact_store=LocalArtifactStore(root / "art"),
                publisher=JobEventPublisher(repos.jobs),
                browser_semaphore=asyncio.Semaphore(1),
                url_resolver=_recording_resolver,
            )
            job1 = repos.jobs.create_job(
                ws_ok["id"],
                job_type="crawl_urls",
                params={"urls": ["https://dns-offload.example.com"]},
                total_items=1,
            )
            res1 = asyncio.run(
                crawl_urls_job(
                    {"runtime": runtime_dns, "job_try": 1, "max_tries": 1},
                    workspace_id=ws_ok["id"],
                    job_id=str(job1["id"]),
                    params=job1["params_json"],
                )
            )
            self.assertEqual(res1["status"], "completed")
            self.assertGreaterEqual(len(resolver_threads), 1)
            self.assertTrue(all(tid != main_thread for tid in resolver_threads))

    def test_sql_query_lead_ids_and_targeted_intelligence_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "sql.sqlite"
            settings = ApiSettings(
                db_path=db_path,
                auth_jwt_secret=_JWT_SECRET,
                rate_limit_requests=200,
            )
            container = build_container(settings, artifact_store=LocalArtifactStore(root / "r2"))
            client = TestClient(create_app(container=container, settings=settings))
            token = jwt.encode(
                {"sub": "u_sql", "email": "sql@example.com", "exp": int(time.time()) + 3600},
                _JWT_SECRET,
                algorithm="HS256",
            )
            headers = {"Authorization": f"Bearer {token}"}
            ws_id = client.get("/api/v1/me", headers=headers).json()["data"]["workspace_id"]
            leads_repo = container.repositories.leads
            run_id = leads_repo.start_run(ws_id)
            leads_repo.upsert_lead(
                ws_id,
                LeadUpsert(
                    website_url="https://austin-dental.example.com",
                    business_name="Austin 100% Dental",
                    category="Dentist",
                    city="Austin",
                    state="TX",
                    score=92,
                    priority="Hot",
                    latitude=30.26,
                    longitude=-97.74,
                    extraction_success=True,
                    run_id=run_id,
                ),
            )
            leads_repo.upsert_lead(
                ws_id,
                LeadUpsert(
                    website_url="https://austin-roof.example.com",
                    business_name="Austin Roofing",
                    category="Roofer",
                    city="Austin",
                    state="TX",
                    score=60,
                    priority="Warm",
                    latitude=30.28,
                    longitude=-97.75,
                    extraction_success=True,
                    run_id=run_id,
                ),
            )
            leads_repo.upsert_lead(
                ws_id,
                LeadUpsert(
                    website_url="https://dallas-dental.example.com",
                    business_name="Dallas Dental",
                    category="Dentist",
                    city="Dallas",
                    state="TX",
                    score=85,
                    priority="Hot",
                    latitude=32.77,
                    longitude=-96.79,
                    extraction_success=True,
                    run_id=run_id,
                ),
            )

            ids, total = leads_repo.query_lead_ids(ws_id, search="100%", city=["Austin"])
            self.assertEqual(total, 1)
            self.assertEqual(len(ids), 1)

            geo_ids, geo_total = leads_repo.query_lead_ids(
                ws_id, geo_bounds=(30.0, 31.0, -98.0, -97.0), page=1, limit=1
            )
            self.assertEqual(geo_total, 2)
            self.assertEqual(len(geo_ids), 1)

            recorded_lead_ids_args: list[object] = []
            orig_intel = leads_repo.leads_intelligence

            def _spy_intel(workspace_id: str, *, lead_ids=None):
                recorded_lead_ids_args.append(lead_ids)
                return orig_intel(workspace_id, lead_ids=lead_ids)

            leads_repo.leads_intelligence = _spy_intel  # type: ignore[method-assign]

            self.assertEqual(client.get("/api/v1/leads?city=Austin&limit=1", headers=headers).status_code, 200)
            self.assertEqual(client.get("/api/v1/map/pins", headers=headers).status_code, 200)
            self.assertEqual(client.get("/api/v1/crm?limit=1", headers=headers).status_code, 200)
            sess_id = client.post("/api/v1/chat/sessions", headers=headers).json()["data"]["session_id"]
            self.assertEqual(
                client.post(
                    f"/api/v1/chat/sessions/{sess_id}/messages",
                    json={"message": "Show Austin leads"},
                    headers=headers,
                ).status_code,
                200,
            )
            self.assertGreaterEqual(len(recorded_lead_ids_args), 4)
            self.assertTrue(all(arg is not None for arg in recorded_lead_ids_args))

    def test_api_deps_lean_and_workers_lazy_import(self) -> None:
        api_reqs = (_REPO_ROOT / "requirements-api.txt").read_text(encoding="utf-8").lower()
        for heavy in ("streamlit", "playwright", "patchright", "pandas", "duckdb", "folium", "openpyxl", "pillow"):
            self.assertNotIn(heavy, api_reqs)
        dockerfile_api = (_REPO_ROOT / "deploy/Dockerfile.api").read_text(encoding="utf-8")
        self.assertIn("requirements-api.txt", dockerfile_api)
        self.assertNotIn("requirements-saas.txt", dockerfile_api)

        subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, workers.dispatcher, workers.credits; assert 'workers.pipeline' not in sys.modules",
            ],
            cwd=str(_REPO_ROOT),
            check=True,
        )


if __name__ == "__main__":
    unittest.main()

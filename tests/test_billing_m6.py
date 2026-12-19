"""Unit & contract tests for Phase M6 monetization, credit metering & LLM cost guards."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import jwt
from fastapi.testclient import TestClient

from api.app import create_app
from api.config import ApiSettings
from api.deps import build_container
from src.billing.plans import PLAN_MONTHLY_CREDITS, get_plan_quota
from src.billing.webhooks import parse_billing_webhook
from src.llm.openai_responses import OpenAIUsage
from src.llm_extraction import ExtractionResult
from src.extraction_schema import ExtractedLead
from src.scraping.browser_fetch import FetchResult
from src.search.config import SearchConfig
from src.search.search_service import SearchService
from src.storage.artifacts import LocalArtifactStore
from src.storage.factory import create_repositories
from workers.config import WorkerSettings
from workers.events import JobEventPublisher
from workers.pipeline import WorkerRuntime
from workers.tasks import crawl_urls_job

_JWT_SECRET = "billing-m6-secret-key-at-least-32-bytes"
_WEBHOOK_SECRET = "billing-m6-webhook-secret"


def _make_jwt(sub: str = "user_m6", email: str = "m6@example.com") -> str:
    return jwt.encode(
        {"sub": sub, "email": email, "name": "M6 Owner", "exp": int(time.time()) + 3600},
        _JWT_SECRET,
        algorithm="HS256",
    )


def _sign(body: bytes) -> str:
    return hmac.new(_WEBHOOK_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()


class BillingAndCostGuardM6Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "m6.sqlite"
        self.artifacts = LocalArtifactStore(self.root / "r2")
        self.settings = ApiSettings(
            db_path=self.db_path,
            auth_jwt_secret=_JWT_SECRET,
            billing_webhook_secret=_WEBHOOK_SECRET,
            rate_limit_requests=200,
        )
        self.fail_dispatch = False

        def _dispatch(_ws: str, _jid: str, _jtype: str, _params: dict) -> None:
            if self.fail_dispatch:
                raise RuntimeError("Redis queue down")

        self.container = build_container(
            self.settings,
            artifact_store=self.artifacts,
            job_dispatcher=_dispatch,
        )
        self.app = create_app(container=self.container, settings=self.settings)
        self.client = TestClient(self.app)
        self.headers = {"Authorization": f"Bearer {_make_jwt()}"}
        me = self.client.get("/api/v1/me", headers=self.headers).json()["data"]
        self.ws_id = me["workspace_id"]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_plan_quotas_and_stripe_polar_webhook_normalization(self) -> None:
        self.assertEqual(PLAN_MONTHLY_CREDITS["pro"], 1000)
        self.assertEqual(get_plan_quota("agency").monthly_chat_quota, 5000)
        self.assertEqual(get_plan_quota("unknown-tier").tier, "free")

        stripe_evt = parse_billing_webhook(
            {
                "id": "evt_stripe_1",
                "type": "customer.subscription.created",
                "data": {
                    "object": {
                        "id": "sub_123",
                        "customer": "cus_456",
                        "metadata": {"workspace_id": "ws-1", "plan_tier": "pro"},
                    }
                },
            }
        )
        self.assertEqual(stripe_evt.event_type, "subscription.created")
        self.assertEqual(stripe_evt.plan_tier, "pro")
        self.assertEqual(stripe_evt.monthly_credits, 1000)
        self.assertEqual(stripe_evt.subscription_id, "sub_123")

        polar_evt = parse_billing_webhook(
            {
                "event_id": "evt_polar_1",
                "type": "order.paid",
                "data": {
                    "metadata": {"workspace_id": "ws-1", "plan_tier": "starter", "provider": "polar"}
                },
            }
        )
        self.assertEqual(polar_evt.event_type, "invoice.paid")
        self.assertTrue(polar_evt.grant_credits)
        self.assertEqual(polar_evt.monthly_credits, 250)

    def test_queue_credit_reservation_402_dispatch_refund_and_worker_reconcile(self) -> None:
        # Discovery job is free on queue (0 credits deducted).
        disc = self.client.post(
            "/api/v1/jobs/discover",
            json={"category": "dentist", "location": "Austin, TX", "limit": 5},
            headers=self.headers,
        )
        self.assertEqual(disc.status_code, 202)
        self.assertEqual(disc.json()["meta"]["credits_reserved"], 0)
        self.assertEqual(
            self.container.repositories.workspaces.get_billing_summary(self.ws_id)["credit_balance"],
            100,
        )

        # Drain balance down to 2 credits cleanly.
        self.container.repositories.workspaces.record_credit_delta(
            self.ws_id, delta=-98, reason="test_adjust"
        )

        # Requesting 3 URLs when only 2 credits exist -> 402 Payment Required.
        too_expensive = self.client.post(
            "/api/v1/jobs/crawl",
            json={
                "urls": [
                    "https://one.example.com",
                    "https://two.example.com",
                    "https://three.example.com",
                ]
            },
            headers=self.headers,
        )
        self.assertEqual(too_expensive.status_code, 402)
        self.assertFalse(too_expensive.json()["success"])
        self.assertEqual(
            self.container.repositories.workspaces.get_billing_summary(self.ws_id)["credit_balance"],
            2,
        )

        # Dispatch failure refunds reserved credits immediately.
        self.fail_dispatch = True
        with self.assertRaises(RuntimeError):
            self.client.post(
                "/api/v1/jobs/crawl",
                json={"urls": ["https://one.example.com", "https://two.example.com"]},
                headers=self.headers,
            )
        self.assertEqual(
            self.container.repositories.workspaces.get_billing_summary(self.ws_id)["credit_balance"],
            2,
        )
        self.fail_dispatch = False

        # Queue valid 2-URL job -> reserves 2 immediately (balance 0), then worker reconciles
        # without double-reserving and refunds 1 unreachable/private URL cleanly.
        queued = self.client.post(
            "/api/v1/jobs/crawl",
            json={"urls": ["https://good.example.com", "https://down.example.com"]},
            headers=self.headers,
        )
        self.assertEqual(queued.status_code, 202)
        job_id = queued.json()["data"]["id"]
        self.assertEqual(queued.json()["meta"]["credits_reserved"], 2)
        self.assertEqual(
            self.container.repositories.workspaces.get_billing_summary(self.ws_id)["credit_balance"],
            0,
        )

        class _PartialFetcher:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def fetch(self, url: str) -> FetchResult:
                if "down" in url:
                    return FetchResult(url, None, False, None, None, None, "Connection reset")
                return FetchResult(
                    url,
                    url,
                    True,
                    200,
                    "<html><title>Good</title><body><p>Hello world site</p></body></html>",
                    "Hello world site",
                    None,
                )

        runtime = WorkerRuntime(
            settings=WorkerSettings(db_path=self.db_path),
            repositories=self.container.repositories,
            artifact_store=self.artifacts,
            publisher=JobEventPublisher(self.container.repositories.jobs),
            browser_semaphore=asyncio.Semaphore(2),
            fetcher_factory=lambda: _PartialFetcher(),
            url_resolver=lambda _h: ["93.184.216.34"],
            search_factory=lambda _ws: SearchService(
                db_path=self.db_path, config=SearchConfig(embedder="hash", vector_store="sqlite")
            ),
        )
        res = asyncio.run(
            crawl_urls_job(
                {"runtime": runtime, "job_try": 1, "max_tries": 3},
                workspace_id=self.ws_id,
                job_id=job_id,
                params=queued.json()["data"]["params"],
            )
        )
        self.assertEqual(res["credits_reserved"], 2)
        self.assertEqual(res["credits_consumed"], 1)
        self.assertEqual(res["credits_refunded"], 1)
        self.assertEqual(
            self.container.repositories.workspaces.get_billing_summary(self.ws_id)["credit_balance"],
            1,
        )

    def test_chat_monthly_quota_metering_and_idempotent_webhooks(self) -> None:
        # Exhaust monthly free chat quota (20 turns).
        session_id = self.client.post("/api/v1/chat/sessions", headers=self.headers).json()[
            "data"
        ]["session_id"]
        for i in range(20):
            self.container.repositories.chat.append_message(
                self.ws_id, session_id=session_id, role="assistant", message=f"reply {i}"
            )

        summary = self.client.get("/api/v1/billing/summary", headers=self.headers).json()["data"]
        self.assertEqual(summary["chat_usage"]["used"], 20)
        self.assertEqual(summary["chat_usage"]["remaining"], 0)
        self.assertEqual(summary["quotas"]["monthly_chat_quota"], 20)

        blocked = self.client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={"message": "hello"},
            headers=self.headers,
        )
        self.assertEqual(blocked.status_code, 429)

        # Process subscription.created + update + replay idempotently.
        for evt in (
            {"event_id": "e1", "type": "subscription.created", "workspace_id": self.ws_id, "plan_tier": "pro", "grant_credits": True},
            {"event_id": "e1", "type": "subscription.created", "workspace_id": self.ws_id, "plan_tier": "pro", "grant_credits": True},
            {"event_id": "e2", "type": "subscription.canceled", "workspace_id": self.ws_id},
            {"event_id": "e2", "type": "subscription.canceled", "workspace_id": self.ws_id},
        ):
            raw = json.dumps(evt).encode("utf-8")
            resp = self.client.post(
                "/api/v1/webhooks/billing",
                content=raw,
                headers={"X-Billing-Signature": _sign(raw)},
            )
            self.assertEqual(resp.status_code, 200)

        after = self.client.get("/api/v1/billing/summary", headers=self.headers).json()["data"]
        # Initial 100 + single pro grant 1000 = 1100; plan reverted to free on cancel.
        self.assertEqual(after["credit_balance"], 1100)
        self.assertEqual(after["plan_tier"], "free")
        self.assertEqual(after["subscription"]["status"], "canceled")

    def test_worker_fast_path_first_and_per_job_llm_cost_guard(self) -> None:
        fast_calls: list[str] = []
        browser_calls: list[str] = []

        class _FastPreferredFetcher:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def fetch_fast(self, url: str) -> FetchResult:
                fast_calls.append(url)
                return FetchResult(
                    url,
                    url,
                    True,
                    200,
                    "<html><title>Fast Site</title><body><p>Static fast HTML content</p></body></html>",
                    "Static fast HTML content",
                    None,
                )

            async def fetch(self, url: str) -> FetchResult:
                browser_calls.append(url)
                raise AssertionError("Browser fetch() should not run when fetch_fast() succeeds")

        runtime = WorkerRuntime(
            settings=WorkerSettings(
                db_path=self.db_path,
                max_concurrent_browsers=1,
                max_job_llm_cost_usd=0.0005,
                bulk_llm_model="openrouter/free",
            ),
            repositories=self.container.repositories,
            artifact_store=self.artifacts,
            publisher=JobEventPublisher(self.container.repositories.jobs),
            browser_semaphore=asyncio.Semaphore(1),
            fetcher_factory=lambda: _FastPreferredFetcher(),
            url_resolver=lambda _h: ["93.184.216.34"],
            search_factory=lambda _ws: SearchService(
                db_path=self.db_path, config=SearchConfig(embedder="hash", vector_store="sqlite")
            ),
        )
        job = self.container.repositories.jobs.create_job(
            self.ws_id,
            job_type="crawl_urls",
            params={"urls": ["https://site1.example.com", "https://site2.example.com"]},
            total_items=2,
        )

        llm_calls = 0

        def _fake_extract(*_args, **_kwargs) -> ExtractionResult:
            nonlocal llm_calls
            llm_calls += 1
            return ExtractionResult(
                lead=ExtractedLead(
                    url="https://site1.example.com",
                    business_name="Site One",
                    phone=None,
                    email=None,
                    platform="wordpress",
                    complexity="basic",
                    load_speed="fast",
                    extraction_success=True,
                ),
                usage=OpenAIUsage(input_tokens=1000, output_tokens=500, total_tokens=1500),
                raw_text="{}",
            )

        with (
            mock.patch("workers.pipeline.settings_module.LLM_PROVIDER", "openrouter"),
            mock.patch.dict(
                os.environ,
                {"OPENAI_INPUT_COST_PER_1K": "0.001", "OPENAI_OUTPUT_COST_PER_1K": "0.002"},
            ),
            mock.patch(
                "src.services.seed_processor.extract_lead_from_merged_content", side_effect=_fake_extract
            ),
            mock.patch(
                "src.services.seed_processor.extract_lead_from_fetch", side_effect=_fake_extract
            ),
        ):
            res = asyncio.run(
                crawl_urls_job(
                    {"runtime": runtime, "job_try": 1, "max_tries": 3},
                    workspace_id=self.ws_id,
                    job_id=str(job["id"]),
                    params=job["params_json"],
                )
            )

        self.assertGreaterEqual(len(fast_calls), 2)
        self.assertEqual(browser_calls, [])
        # First seed cost = 1*0.001 + 0.5*0.002 = $0.002 >= $0.0005 cap -> second seed skips LLM.
        self.assertEqual(llm_calls, 1)
        self.assertEqual(res["llm_skipped_budget"], 1)
        self.assertEqual(res["llm_input_tokens"], 1000)
        self.assertEqual(res["llm_output_tokens"], 500)
        self.assertAlmostEqual(res["llm_cost_usd"], 0.002, places=6)

    def test_invoice_paid_activates_plan_and_honors_explicit_zero_credits(self) -> None:
        starting_balance = self.container.repositories.workspaces.get_billing_summary(self.ws_id)[
            "credit_balance"
        ]
        # invoice.paid with explicit credits: 0 must activate plan without falling back to default monthly grant
        evt_zero = {
            "event_id": "evt_inv_zero",
            "type": "invoice.paid",
            "data": {
                "object": {
                    "subscription": "sub_inv_99",
                    "customer": "cus_inv_99",
                    "metadata": {"workspace_id": self.ws_id, "plan_tier": "pro"},
                    "credits": 0,
                }
            },
        }
        raw_zero = json.dumps(evt_zero).encode("utf-8")
        r1 = self.client.post(
            "/api/v1/webhooks/billing",
            content=raw_zero,
            headers={"X-Billing-Signature": _sign(raw_zero)},
        )
        self.assertEqual(r1.status_code, 200)
        self.assertFalse(r1.json()["data"]["duplicate"])
        summary1 = self.client.get("/api/v1/billing/summary", headers=self.headers).json()["data"]
        self.assertEqual(summary1["plan_tier"], "pro")
        self.assertEqual(summary1["subscription"]["status"], "active")
        self.assertEqual(summary1["credit_balance"], starting_balance)

        # Duplicate replay is ignored atomically
        r1_dup = self.client.post(
            "/api/v1/webhooks/billing",
            content=raw_zero,
            headers={"X-Billing-Signature": _sign(raw_zero)},
        )
        self.assertEqual(r1_dup.status_code, 200)
        self.assertTrue(r1_dup.json()["data"]["duplicate"])

        # invoice.paid without explicit credits grants plan monthly allocation and activates plan
        evt_default = {
            "event_id": "evt_inv_default",
            "type": "invoice.paid",
            "data": {
                "object": {
                    "subscription": "sub_inv_99",
                    "customer": "cus_inv_99",
                    "metadata": {"workspace_id": self.ws_id, "plan_tier": "agency"},
                }
            },
        }
        raw_default = json.dumps(evt_default).encode("utf-8")
        r2 = self.client.post(
            "/api/v1/webhooks/billing",
            content=raw_default,
            headers={"X-Billing-Signature": _sign(raw_default)},
        )
        self.assertEqual(r2.status_code, 200)
        summary2 = self.client.get("/api/v1/billing/summary", headers=self.headers).json()["data"]
        self.assertEqual(summary2["plan_tier"], "agency")
        self.assertEqual(
            summary2["credit_balance"], starting_balance + PLAN_MONTHLY_CREDITS["agency"]
        )


if __name__ == "__main__":
    unittest.main()

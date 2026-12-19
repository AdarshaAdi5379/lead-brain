"""Offline unit & integration tests for Phase M4 async crawl workers."""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, AsyncIterator

import jwt
from arq import Retry
from fastapi.testclient import TestClient
from PIL import Image

from api.app import create_app
from api.config import ApiSettings
from api.deps import build_container
from src.discovery.discovery import SeedRow
from src.enrichment.verifier import PageVerification
from src.scraping.browser_fetch import FetchResult, PlaywrightFetcher, ScreenshotResult
from src.search.config import SearchConfig
from src.search.query import SearchQuery
from src.search.search_service import SearchService
from src.storage.artifacts import LocalArtifactStore
from src.storage.factory import create_repositories
from src.storage.leads import LeadUpsert
from workers.config import WorkerSettings
from workers.credits import TransientWorkerError
from workers.dispatcher import ArqJobDispatcher
from workers.events import JobEventPublisher, job_events_channel
from workers.pipeline import WorkerRuntime
from workers.tasks import (
    crawl_urls_job,
    discover_and_crawl_job,
    enrich_leads_job,
    reindex_workspace_job,
)

def _build_tiny_png() -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (64, 64), (250, 250, 252))
    for x in range(8, 56):
        img.putpixel((x, 12), (30, 41, 59))
        img.putpixel((x, 32), (37, 99, 235))
    img.save(buf, format="PNG")
    return buf.getvalue()


_TINY_PNG = _build_tiny_png()
_JWT_SECRET = "worker-test-secret-key-at-least-32-bytes"


class _FakeRedisPubSub:
    def __init__(self) -> None:
        self.published: list[tuple[str, str]] = []

    async def publish(self, channel: str, payload: str) -> int:
        self.published.append((channel, payload))
        return 1


class _FakeFetcher:
    def __init__(
        self,
        *,
        fail_first_n: int = 0,
        delay_s: float = 0.0,
        redirect_to: str | None = None,
    ) -> None:
        self.calls: list[str] = []
        self.screenshot_paths: list[str] = []
        self.active = 0
        self.peak_active = 0
        self._fail_first_n = fail_first_n
        self._delay_s = delay_s
        self._redirect_to = redirect_to
        self._attempts = 0

    async def __aenter__(self) -> "_FakeFetcher":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def fetch(self, url: str) -> FetchResult:
        self._attempts += 1
        self.active += 1
        self.peak_active = max(self.peak_active, self.active)
        try:
            if self._delay_s:
                await asyncio.sleep(self._delay_s)
            self.calls.append(url)
            if self._attempts <= self._fail_first_n:
                raise TransientWorkerError("Simulated transient Chromium IPC error")
            if self._redirect_to:
                return FetchResult(
                    url=url,
                    final_url=self._redirect_to,
                    success=True,
                    status=200,
                    html="<html><body><title>Redirect</title><h1>Internal</h1></body></html>",
                    text="Internal panel content",
                    error=None,
                )
            html = (
                "<html><head><title>Acme Dental Austin</title>"
                "<meta name='description' content='Family dental clinic in Austin TX'>"
                "</head><body>"
                "<h1>Acme Dental Austin</h1>"
                "<p>Friendly dental care for Austin families. Call +1-512-555-0199 "
                "or email care@acme-dental.example.com for appointments.</p>"
                "<a href='/contact'>Contact Us</a>"
                "</body></html>"
            )
            return FetchResult(
                url=url,
                final_url=url,
                success=True,
                status=200,
                html=html,
                text="Acme Dental Austin Friendly dental care Call +1-512-555-0199 care@acme-dental.example.com",
                error=None,
                headers={"Server": "nginx"},
                cookies=[],
            )
        finally:
            self.active -= 1

    async def screenshot(
        self,
        url: str,
        output_path: str,
        *,
        width: int = 1365,
        height: int = 900,
        max_full_height: int = 12_000,
        timeout_ms: int = 20_000,
    ) -> ScreenshotResult:
        del max_full_height, timeout_ms
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(_TINY_PNG)
        self.screenshot_paths.append(output_path)
        return ScreenshotResult(
            url=url,
            final_url=url,
            width=width,
            height=height,
            full_page=True,
            probe={
                "inner_width": width,
                "inner_height": height,
                "scroll_width": width,
                "scroll_height": height,
                "horizontal_overflow": False,
                "cta_count": 2,
                "tel_links": 1,
                "mailto_links": 1,
                "body_bg": "rgb(255, 255, 255)",
                "broken_images": 0,
                "body_font_px": 16.0,
                "low_contrast_text": 0,
            },
        )


def _resolver(host: str) -> list[str]:
    lowered = host.lower()
    if "rebind" in lowered or "internal" in lowered:
        return ["10.0.0.5"]
    return ["93.184.216.34"]


class WorkerM4Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "worker_test.sqlite"
        self.artifacts = LocalArtifactStore(
            self.root / "r2", base_url="https://r2.example.com"
        )
        self.repos = create_repositories(db_path=self.db_path)
        self.ws = self.repos.workspaces.create_workspace(
            name="Worker Agency",
            slug="worker-agency",
            plan_tier="pro",
            credit_balance=10,
        )
        self.ws_id = str(self.ws["id"])
        self.redis = _FakeRedisPubSub()
        self.mirror_events: dict[str, list[dict[str, Any]]] = {}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _runtime(
        self,
        *,
        fetcher: Any = None,
        concurrency: int = 2,
        discovery_fn: Any = None,
        enrichment_search: Any = None,
        enrichment_fetcher: Any = None,
    ) -> WorkerRuntime:
        settings = WorkerSettings(
            db_path=self.db_path,
            max_concurrent_browsers=concurrency,
            retry_delay_s=1,
            job_max_tries=3,
        )
        return WorkerRuntime(
            settings=settings,
            repositories=self.repos,
            artifact_store=self.artifacts,
            publisher=JobEventPublisher(
                self.repos.jobs,
                redis_client=self.redis,
                mirror_store=self.mirror_events,
            ),
            browser_semaphore=asyncio.Semaphore(concurrency),
            fetcher_factory=(lambda: fetcher) if fetcher is not None else None,
            url_resolver=_resolver,
            discovery_fn=discovery_fn,
            enrichment_search=enrichment_search,
            enrichment_fetcher=enrichment_fetcher,
            search_factory=lambda _ws_id: SearchService(
                db_path=self.db_path,
                config=SearchConfig(embedder="hash", vector_store="sqlite"),
            ),
        )

    def test_crawl_urls_screenshots_r2_cleanup_credits_and_ssrf(self) -> None:
        fetcher = _FakeFetcher()
        runtime = self._runtime(fetcher=fetcher, concurrency=2)
        job = self.repos.jobs.create_job(
            self.ws_id,
            job_type="crawl_urls",
            params={
                "urls": [
                    "https://acme-dental.example.com",
                    "http://127.0.0.1:8080/admin",
                    "http://rebind.example.com/secret",
                ]
            },
            total_items=3,
        )
        job_id = str(job["id"])

        result = asyncio.run(
            crawl_urls_job(
                {"runtime": runtime, "job_try": 1, "max_tries": 3},
                workspace_id=self.ws_id,
                job_id=job_id,
                params=job["params_json"],
            )
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["credits_reserved"], 3)
        self.assertEqual(result["credits_consumed"], 1)
        self.assertEqual(result["credits_refunded"], 2)

        # SSRF URLs must never reach the browser fetcher; contact page crawl is fine.
        self.assertIn("https://acme-dental.example.com", fetcher.calls)
        self.assertTrue(all(u.startswith("https://acme-dental.example.com") for u in fetcher.calls))
        self.assertNotIn("http://127.0.0.1:8080/admin", fetcher.calls)
        self.assertNotIn("http://rebind.example.com/secret", fetcher.calls)

        # Redirect-to-private-IP SSRF test
        redir_fetcher = _FakeFetcher(redirect_to="http://169.254.169.254/latest/meta-data/")
        redir_runtime = self._runtime(fetcher=redir_fetcher)
        redir_job = self.repos.jobs.create_job(
            self.ws_id,
            job_type="crawl_urls",
            params={"urls": ["https://redirect-ssrf.example.com"]},
            total_items=1,
        )
        redir_res = asyncio.run(
            crawl_urls_job(
                {"runtime": redir_runtime, "job_try": 1, "max_tries": 3},
                workspace_id=self.ws_id,
                job_id=str(redir_job["id"]),
                params=redir_job["params_json"],
            )
        )
        self.assertEqual(redir_res["credits_consumed"], 0)
        self.assertEqual(redir_res["credits_refunded"], 1)
        redir_lead = self.repos.leads.get_lead(
            self.ws_id,
            self.repos.leads.get_lead_id_by_url(self.ws_id, "https://redirect-ssrf.example.com"),
        )
        assert redir_lead is not None
        self.assertIn("Unsafe URL", str(redir_lead.get("last_error") or ""))

        # Temporary screenshots uploaded to ArtifactStore AND cleaned up immediately.
        self.assertGreaterEqual(len(fetcher.screenshot_paths), 2)
        for temp_path in fetcher.screenshot_paths:
            self.assertFalse(Path(temp_path).exists(), f"Temp screenshot not cleaned up: {temp_path}")

        lead_id = self.repos.leads.get_lead_id_by_url(
            self.ws_id, "https://acme-dental.example.com"
        )
        self.assertIsNotNone(lead_id)
        intel = self.repos.leads.lead_intelligence(self.ws_id, int(lead_id))
        assert intel is not None
        vis_pages = self.repos.leads.visual_page_audits(
            self.ws_id, int(intel["visual"]["id"])
        )
        self.assertGreaterEqual(len(vis_pages), 1)
        desktop_key = vis_pages[0]["screenshot_path"]
        mobile_key = vis_pages[0]["mobile_screenshot_path"]
        self.assertTrue(str(desktop_key).startswith(f"workspaces/{self.ws_id}/screenshots/"))
        self.assertTrue(str(mobile_key).startswith(f"workspaces/{self.ws_id}/screenshots/"))
        self.assertTrue(self.artifacts.exists(desktop_key))
        self.assertTrue(self.artifacts.exists(mobile_key))

        # Reconciled credits: 10 - 3 reserved + 2 refunded = 9 remaining.
        billing = self.repos.workspaces.get_billing_summary(self.ws_id)
        self.assertEqual(billing["credit_balance"], 9)

        # Postgres/DB job row & Redis Pub/Sub events reflect completion.
        stored_job = self.repos.jobs.get_job(self.ws_id, job_id)
        assert stored_job is not None
        self.assertEqual(stored_job["status"], "completed")
        self.assertEqual(stored_job["processed_items"], 3)
        self.assertEqual(stored_job["failed_items"], 2)
        channel = job_events_channel(job_id)
        published_stages = [json.loads(msg)["stage"] for ch, msg in self.redis.published if ch == channel]
        self.assertIn("crawl", published_stages)
        self.assertEqual(published_stages[-1], "completed")

    def test_retry_behavior_on_transient_errors_and_final_refund(self) -> None:
        # 1) Attempt 1 fails with TransientWorkerError -> Retry, no double-charge on Attempt 2
        fetcher = _FakeFetcher(fail_first_n=1)
        runtime = self._runtime(fetcher=fetcher)
        job = self.repos.jobs.create_job(
            self.ws_id,
            job_type="crawl_urls",
            params={"urls": ["https://retry-ok.example.com"]},
            total_items=1,
        )
        job_id = str(job["id"])

        with self.assertRaises(Retry):
            asyncio.run(
                crawl_urls_job(
                    {"runtime": runtime, "job_try": 1, "max_tries": 3},
                    workspace_id=self.ws_id,
                    job_id=job_id,
                    params=job["params_json"],
                )
            )
        self.assertEqual(self.repos.workspaces.get_billing_summary(self.ws_id)["credit_balance"], 9)
        self.assertEqual(self.repos.jobs.get_job(self.ws_id, job_id)["status"], "running")

        # Attempt 2 succeeds without charging a second credit (idempotent reserve)
        res = asyncio.run(
            crawl_urls_job(
                {"runtime": runtime, "job_try": 2, "max_tries": 3},
                workspace_id=self.ws_id,
                job_id=job_id,
                params=job["params_json"],
            )
        )
        self.assertEqual(res["status"], "completed")
        self.assertEqual(self.repos.workspaces.get_billing_summary(self.ws_id)["credit_balance"], 9)

        # 2) Final attempt failure refunds all unused credits & marks job failed
        always_fail = _FakeFetcher(fail_first_n=99)
        runtime_fail = self._runtime(fetcher=always_fail)
        job2 = self.repos.jobs.create_job(
            self.ws_id,
            job_type="crawl_urls",
            params={"urls": ["https://down.example.com", "https://also-down.example.com"]},
            total_items=2,
        )
        job2_id = str(job2["id"])
        with self.assertRaises(TransientWorkerError):
            asyncio.run(
                crawl_urls_job(
                    {"runtime": runtime_fail, "job_try": 3, "max_tries": 3},
                    workspace_id=self.ws_id,
                    job_id=job2_id,
                    params=job2["params_json"],
                )
            )
        self.assertEqual(self.repos.workspaces.get_billing_summary(self.ws_id)["credit_balance"], 9)
        self.assertEqual(self.repos.jobs.get_job(self.ws_id, job2_id)["status"], "failed")

    def test_insufficient_credits_fails_cleanly_without_crawling(self) -> None:
        # Leave workspace with only 1 credit, ask for 3 URLs
        self.repos.workspaces.record_credit_delta(
            self.ws_id, delta=-9, reason="test_drain"
        )
        fetcher = _FakeFetcher()
        runtime = self._runtime(fetcher=fetcher)
        job = self.repos.jobs.create_job(
            self.ws_id,
            job_type="crawl_urls",
            params={
                "urls": [
                    "https://one.example.com",
                    "https://two.example.com",
                    "https://three.example.com",
                ]
            },
            total_items=3,
        )
        res = asyncio.run(
            crawl_urls_job(
                {"runtime": runtime, "job_try": 1, "max_tries": 3},
                workspace_id=self.ws_id,
                job_id=str(job["id"]),
                params=job["params_json"],
            )
        )
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["reason"], "insufficient_credits")
        self.assertEqual(fetcher.calls, [])
        self.assertEqual(self.repos.jobs.get_job(self.ws_id, str(job["id"]))["status"], "failed")
        self.assertEqual(self.repos.workspaces.get_billing_summary(self.ws_id)["credit_balance"], 1)

    def test_browser_context_concurrency_semaphore_caps_active_contexts(self) -> None:
        class _FakeCdpSession:
            def on(self, _event, _handler):
                return None

            async def send(self, _method, _params):
                return None

        class _FakePage:
            async def close(self) -> None:
                return None

        class _FakeContext:
            def __init__(self, tracker: dict[str, int]) -> None:
                self._tracker = tracker

            async def route(self, _pattern: str, _handler: Any) -> None:
                return None

            async def new_page(self) -> _FakePage:
                return _FakePage()

            async def new_cdp_session(self, _page):
                return _FakeCdpSession()

            async def close(self) -> None:
                self._tracker["active"] -= 1

        class _FakeBrowser:
            def __init__(self) -> None:
                self.tracker = {"active": 0, "peak": 0}

            async def new_context(self, **_kwargs: Any) -> _FakeContext:
                self.tracker["active"] += 1
                self.tracker["peak"] = max(self.tracker["peak"], self.tracker["active"])
                return _FakeContext(self.tracker)

        fetcher = PlaywrightFetcher(max_concurrent_contexts=2)
        fake_browser = _FakeBrowser()
        fetcher._browser = fake_browser  # type: ignore[assignment]

        async def _use_one() -> None:
            async with fetcher._guarded_page():
                await asyncio.sleep(0.02)

        async def _run_batch() -> None:
            await asyncio.gather(*(_use_one() for _ in range(8)))

        asyncio.run(_run_batch())
        self.assertEqual(fake_browser.tracker["peak"], 2)

        # Also check multi-seed worker concurrency honors max_concurrent_browsers=2
        delayed = _FakeFetcher(delay_s=0.02)
        runtime = self._runtime(fetcher=delayed, concurrency=2)
        job = self.repos.jobs.create_job(
            self.ws_id,
            job_type="crawl_urls",
            params={
                "urls": [
                    "https://a.example.com",
                    "https://b.example.com",
                    "https://c.example.com",
                    "https://d.example.com",
                    "https://e.example.com",
                ]
            },
            total_items=5,
        )
        asyncio.run(
            crawl_urls_job(
                {"runtime": runtime, "job_try": 1, "max_tries": 3},
                workspace_id=self.ws_id,
                job_id=str(job["id"]),
                params=job["params_json"],
            )
        )
        self.assertLessEqual(delayed.peak_active, 2)

    def test_city_provider_failover_and_valid_empty(self):
        from src.discovery.base import ProviderError
        for provider, expected in (("auto", ["overture","osm"]), ("osm", ["osm","overture"]),
                                   ("overture", ["overture"])):
            calls = []
            def discover(queries, *, provider, limit):
                calls.append(provider)
                if len(calls) < len(expected):
                    raise ProviderError("offline")
                return []
            params = {"category":"plumber","location":"Austin, TX","country":"US","provider":provider,"limit":25}
            job = self.repos.jobs.create_job(self.ws_id, job_type="discover_and_crawl", params=params)
            result = asyncio.run(discover_and_crawl_job(
                {"runtime":self._runtime(discovery_fn=discover)}, workspace_id=self.ws_id,
                job_id=str(job["id"]),params=params))
            self.assertEqual(calls, expected)
            self.assertEqual((result["status"],result["total"]),("completed",0))

    def test_discovery_outage_is_not_an_empty_success(self) -> None:
        from unittest.mock import patch
        from src.discovery.base import ProviderError

        params = {"category": "plumber", "location": "Austin, TX"}
        job = self.repos.jobs.create_job(self.ws_id, job_type="discover_and_crawl", params=params)
        runtime = self._runtime()
        with patch("src.discovery.discovery.get_provider") as provider:
            provider.return_value.search.side_effect = ProviderError("502 private detail")
            for attempt, expected in [(1, Retry), (2, TransientWorkerError)]:
                with self.assertRaises(expected):
                    asyncio.run(discover_and_crawl_job(
                        {"runtime": runtime, "job_try": attempt, "max_tries": 2},
                        workspace_id=self.ws_id, job_id=str(job["id"]), params=params))
        result = self.repos.jobs.get_job(self.ws_id, job["id"])
        self.assertEqual(result["status"], "failed")
        self.assertNotIn("private detail", result["error"])

    def test_map_outage_explains_why_crawling_did_not_start(self) -> None:
        from unittest.mock import patch
        from src.discovery.models import DiscoveryQuery
        from src.discovery.discovery import discover_to_seeds
        from src.discovery.base import ProviderError
        from src.discovery.osm import OpenStreetMapProvider

        provider = OpenStreetMapProvider()
        with patch("src.discovery.discovery.get_provider", return_value=provider), \
                patch("src.discovery.osm.geocode") as point, \
                patch.object(provider._cache, "get", return_value=None), \
                patch.object(provider._http, "post_form", side_effect=ValueError("private detail")), \
                patch.object(provider, "_search_nominatim", return_value=[]):
            point.return_value.bbox = (30, -98, 31, -97)
            with self.assertRaisesRegex(ProviderError, "Location found.*Overpass.*No websites") as error:
                discover_to_seeds([DiscoveryQuery(category="plumber", location="Austin, TX")],
                                  raise_on_error=True)
        self.assertNotIn("private detail", str(error.exception))

    def test_discover_enrich_reindex_and_api_arq_sse_stream(self) -> None:
        # 1) Discovery -> Crawl
        fetcher = _FakeFetcher()
        runtime = self._runtime(
            fetcher=fetcher,
            discovery_fn=lambda _queries, provider="osm", limit=50: [
                SeedRow(
                    url="https://discovered.example.com",
                    business_name="Discovered Plumber",
                    category="plumber",
                    city="Austin",
                    state="TX",
                )
            ],
        )
        disc_job = self.repos.jobs.create_job(
            self.ws_id,
            job_type="discover_and_crawl",
            params={"category": "plumber", "location": "Austin, TX", "limit": 5},
            total_items=5,
        )
        disc_res = asyncio.run(
            discover_and_crawl_job(
                {"runtime": runtime, "job_try": 1, "max_tries": 3},
                workspace_id=self.ws_id,
                job_id=str(disc_job["id"]),
                params=disc_job["params_json"],
            )
        )
        self.assertEqual(disc_res["status"], "completed")
        self.assertIsNotNone(
            self.repos.leads.get_lead_id_by_url(self.ws_id, "https://discovered.example.com")
        )

        # 2) Enrich website-less lead (and ignore unsafe 127.0.0.1 candidate)
        run_id = self.repos.leads.start_run(self.ws_id)
        self.repos.leads.upsert_lead(
            self.ws_id,
            LeadUpsert(
                website_url=None,
                business_name="Oak Hill Roofing",
                city="Austin",
                state="TX",
                category="roofer",
                phone="5125550177",
                run_id=run_id,
            ),
        )
        runtime_enrich = self._runtime(
            enrichment_search=lambda _q: [
                "http://127.0.0.1/evil",
                "https://oakhillroofing.example.com",
            ],
            enrichment_fetcher=lambda url: PageVerification(
                url=url,
                ok=True,
                title="Oak Hill Roofing | Austin TX",
                text="Oak Hill Roofing in Austin TX Call 512-555-0177",
            ),
        )
        enr_job = self.repos.jobs.create_job(
            self.ws_id,
            job_type="enrich_leads",
            params={"limit": 10},
            total_items=1,
        )
        enr_res = asyncio.run(
            enrich_leads_job(
                {"runtime": runtime_enrich, "job_try": 1, "max_tries": 3},
                workspace_id=self.ws_id,
                job_id=str(enr_job["id"]),
                params=enr_job["params_json"],
            )
        )
        self.assertEqual(enr_res["found"], 1)
        self.assertIsNotNone(
            self.repos.leads.get_lead_id_by_url(self.ws_id, "https://oakhillroofing.example.com")
        )

        # 3) Reindex workspace
        reidx_job = self.repos.jobs.create_job(
            self.ws_id, job_type="reindex_workspace", params={"rebuild": True}, total_items=0
        )
        reidx_res = asyncio.run(
            reindex_workspace_job(
                {"runtime": runtime_enrich, "job_try": 1, "max_tries": 3},
                workspace_id=self.ws_id,
                job_id=str(reidx_job["id"]),
                params=reidx_job["params_json"],
            )
        )
        self.assertEqual(reidx_res["status"], "completed")
        self.assertGreaterEqual(reidx_res["indexed"], 2)

        # 4) ArqJobDispatcher enqueues expected ARQ task name + FastAPI SSE streams live Pub/Sub events
        enqueued: list[tuple[str, dict[str, Any]]] = []

        class _FakePool:
            async def enqueue_job(self, name: str, **kwargs: Any) -> str:
                enqueued.append((name, kwargs))
                return kwargs["_job_id"]

            async def aclose(self) -> None:
                return None

        async def _pool_factory(_settings: Any) -> _FakePool:
            return _FakePool()

        dispatcher = ArqJobDispatcher(
            "redis://127.0.0.1:6379/0",
            queue_name="lead:queue",
            pool_factory=_pool_factory,
        )

        async def _fake_subscriber(job_id: str) -> AsyncIterator[dict[str, Any]]:
            yield {
                "job_id": job_id,
                "stage": "crawl",
                "status": "running",
                "processed": 1,
                "total": 1,
            }
            yield {
                "job_id": job_id,
                "stage": "completed",
                "status": "completed",
                "processed": 1,
                "total": 1,
            }

        user = self.repos.workspaces.upsert_user(
            email="sse@example.com", clerk_user_id="user_sse"
        )
        self.repos.workspaces.add_member(self.ws_id, user["id"], role="admin")
        token = jwt.encode(
            {
                "sub": "user_sse",
                "email": "sse@example.com",
                "exp": int(time.time()) + 3600,
                "workspace_id": self.ws_id,
            },
            _JWT_SECRET,
            algorithm="HS256",
        )
        api_settings = ApiSettings(db_path=self.db_path, auth_jwt_secret=_JWT_SECRET)
        container = build_container(
            api_settings,
            repositories=self.repos,
            artifact_store=self.artifacts,
            job_dispatcher=dispatcher,
            pubsub_subscriber=_fake_subscriber,
        )
        client = TestClient(create_app(container=container, settings=api_settings))
        headers = {"Authorization": f"Bearer {token}"}

        r_enr = client.post("/api/v1/jobs/enrich", headers=headers, json={"limit": 10})
        self.assertEqual(r_enr.status_code, 202)
        r_reidx = client.post("/api/v1/jobs/reindex", headers=headers, json={"rebuild": True})
        self.assertEqual(r_reidx.status_code, 202)
        self.assertEqual(
            [name for name, _ in enqueued],
            ["enrich_leads_job", "reindex_workspace_job"],
        )

        # SSE stream forwards Pub/Sub frames for non-terminal jobs
        live_job_id = r_reidx.json()["data"]["id"]
        with client.stream("GET", f"/api/v1/jobs/{live_job_id}/events", headers=headers) as sse:
            self.assertEqual(sse.status_code, 200)
            body = "".join(sse.iter_text())
        self.assertIn("event: progress", body)
        self.assertIn('"stage": "completed"', body)

    def test_enrichment_uses_cache_on_repeat_and_reindexes_search(self) -> None:
        run1 = self.repos.leads.start_run(self.ws_id)
        self.repos.leads.upsert_lead(
            self.ws_id,
            LeadUpsert(
                website_url=None,
                business_name="Cedar Park Bakery",
                city="Austin",
                state="TX",
                category="bakery",
                phone="5125550144",
                run_id=run1,
            ),
        )
        search_calls = 0

        def _search(_q: str) -> list[str]:
            nonlocal search_calls
            search_calls += 1
            return ["https://cedarparkbakery.example.com"]

        runtime = self._runtime(
            enrichment_search=_search,
            enrichment_fetcher=lambda url: PageVerification(
                url=url,
                ok=True,
                title="Cedar Park Bakery | Austin TX",
                text="Cedar Park Bakery Austin TX Call 512-555-0144",
            ),
        )
        job1 = self.repos.jobs.create_job(self.ws_id, job_type="enrich_leads", params={"limit": 10}, total_items=1)
        res1 = asyncio.run(
            enrich_leads_job(
                {"runtime": runtime, "job_try": 1, "max_tries": 1},
                workspace_id=self.ws_id,
                job_id=str(job1["id"]),
                params=job1["params_json"],
            )
        )
        self.assertEqual(res1["found"], 1)
        self.assertEqual(search_calls, 1)

        # Immediately searchable without separate reindex job.
        hits = SearchService(
            db_path=self.db_path,
            config=SearchConfig(embedder="hash", vector_store="sqlite"),
        ).search(SearchQuery(text="Cedar Park Bakery Austin", mode="hybrid", top_k=5))
        self.assertGreaterEqual(len(hits), 1)
        self.assertEqual(hits[0].website_url, "https://cedarparkbakery.example.com")

        # Repeat enrichment for same business identity reuses cache cleanly without calling search again.
        ws2 = self.repos.workspaces.create_workspace(name="WS2", slug="ws2-enr", credit_balance=10)
        ws2_id = str(ws2["id"])
        run2 = self.repos.leads.start_run(ws2_id)
        self.repos.leads.upsert_lead(
            ws2_id,
            LeadUpsert(
                website_url=None,
                business_name="Cedar Park Bakery",
                city="Austin",
                state="TX",
                category="bakery",
                phone="5125550144",
                run_id=run2,
            ),
        )
        job2 = self.repos.jobs.create_job(ws2_id, job_type="enrich_leads", params={"limit": 10}, total_items=1)
        res2 = asyncio.run(
            enrich_leads_job(
                {"runtime": runtime, "job_try": 1, "max_tries": 1},
                workspace_id=ws2_id,
                job_id=str(job2["id"]),
                params=job2["params_json"],
            )
        )
        self.assertEqual(res2["found"], 1)
        self.assertEqual(search_calls, 1)

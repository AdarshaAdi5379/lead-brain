"""FastAPI contract tests for Phase M3 (api/)."""

from __future__ import annotations

import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import jwt
from fastapi.testclient import TestClient

from api.app import create_app
from api.config import ApiSettings
from api.deps import build_container
from api.security import WorkspaceRateLimiter
from src.opportunities.base import Opportunity, OpportunityReport
from src.scoring.base import LeadScore
from src.search.config import SearchConfig
from src.search.search_service import SearchService
from src.storage.artifacts import LocalArtifactStore
from src.storage.leads import LeadUpsert

_JWT_SECRET = "test-only-hs256-secret-that-is-32bytes+"
_WEBHOOK_SECRET = "test-billing-webhook-secret"


def _make_jwt(
    sub: str = "user_owner",
    email: str = "owner@example.com",
    *,
    exp_offset: int = 3600,
    workspace_id: str | None = None,
) -> str:
    payload: dict = {
        "sub": sub,
        "email": email,
        "name": "Owner User",
        "exp": int(time.time()) + exp_offset,
    }
    if workspace_id is not None:
        payload["workspace_id"] = workspace_id
    return jwt.encode(payload, _JWT_SECRET, algorithm="HS256")


def _sign_webhook(body: bytes) -> str:
    return hmac.new(_WEBHOOK_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()


class ApiContractTest(unittest.TestCase):
    def test_duplicate_suggestions_are_review_only(self) -> None:
        leads = self.container.repositories.leads
        key = leads.upsert_lead(self.ws_id, LeadUpsert(
            website_url="https://acme-plumbing.example.com/contact", business_name="Acme Plumbing",
            phone="+1-512-555-0100", city="Austin", state="TX", country="US"))
        candidate_id = leads.get_lead_id_by_url(self.ws_id, key)
        response = self.client.get(f"/api/v1/leads/{self.lead_id}/duplicates", headers=self.owner_headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["lead_id"] for item in response.json()["data"]], [candidate_id])
        self.assertIsNotNone(leads.get_lead(self.ws_id, candidate_id))

    def test_saas_chat_denies_remote_inference_even_with_local_consent(self) -> None:
        import os
        from unittest.mock import patch
        from tests.chat_fixtures import chat_config

        cfg = chat_config(llm_backend="openai", openai_compatible_base_url="https://inference.example/v1",
                          openai_compatible_model="fixture", openai_compatible_api_key="fixture-secret")
        session = self.client.post("/api/v1/chat/sessions", headers=self.owner_headers).json()["data"]["session_id"]
        with patch.dict(os.environ, {"AI_REMOTE_DATA_CONSENT": "1",
                                    "AI_REMOTE_ALLOWED_ORIGINS": "https://inference.example"}), \
             patch("api.routes.search_chat.chat_config_from_settings", return_value=cfg), \
             patch("src.llm.trusted_transport._default_resolver") as resolver:
            response = self.client.post(f"/api/v1/chat/sessions/{session}/messages",
                                        json={"message": "show leads"}, headers=self.owner_headers)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Acme", response.text)
        resolver.assert_not_called()

    def test_chat_total_count_uses_workspace_scoped_query(self) -> None:
        session = self.client.post("/api/v1/chat/sessions", headers=self.owner_headers).json()["data"]["session_id"]
        response = self.client.post(f"/api/v1/chat/sessions/{session}/messages",
                                    json={"message": "How many leads?"}, headers=self.owner_headers)
        self.assertEqual(response.status_code, 200)
        self.assertIn('"text": "1 "', response.text)
        self.assertIn('"text": "leads "', response.text)

        # Check that the tenant id from authentication reaches the repository;
        # SQLite's single-workspace lead storage itself is not tenant isolation.
        from unittest.mock import patch
        repo = self.container.repositories.leads
        with patch.object(repo, "query_lead_ids", wraps=repo.query_lead_ids) as query:
            self.client.post(f"/api/v1/chat/sessions/{session}/messages",
                             json={"message": "How many leads?"}, headers=self.owner_headers)
        self.assertEqual(str(query.call_args.args[0]), str(self.ws_id))

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "api_test.sqlite"
        self.artifacts = LocalArtifactStore(
            self.root / "artifacts", base_url="https://cdn.example.com/artifacts"
        )
        self.dispatched: list[tuple[str, str, str, dict]] = []
        self.settings = ApiSettings(
            db_path=self.db_path,
            auth_jwt_secret=_JWT_SECRET,
            rate_limit_requests=50,
            rate_limit_window_seconds=60,
            max_csv_upload_bytes=1024,
            billing_webhook_secret=_WEBHOOK_SECRET,
        )
        self.container = build_container(
            self.settings,
            artifact_store=self.artifacts,
            job_dispatcher=lambda ws, jid, jtype, params: self.dispatched.append(
                (ws, jid, jtype, params)
            ),
        )
        self.app = create_app(container=self.container, settings=self.settings)
        self.client = TestClient(self.app)
        self.owner_headers = {"Authorization": f"Bearer {_make_jwt()}"}

        # Bootstrap owner workspace + seed one lead with full intelligence.
        me = self.client.get("/api/v1/me", headers=self.owner_headers).json()["data"]
        self.ws_id = me["workspace_id"]
        self._seed_sample_lead()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _seed_sample_lead(self) -> None:
        leads = self.container.repositories.leads
        run_id = leads.start_run(self.ws_id)
        norm = leads.upsert_lead(
            self.ws_id,
            LeadUpsert(
                website_url="https://acme-plumbing.example.com",
                business_name="Acme Plumbing",
                phone="+1-512-555-0100",
                email="hello@acme-plumbing.example.com",
                city="Austin",
                state="TX",
                country="US",
                category="plumber",
                platform="wordpress",
                latitude=30.2672,
                longitude=-97.7431,
                score=85,
                priority="Hot",
                extraction_success=True,
                run_id=run_id,
            ),
        )
        self.lead_id = leads.get_lead_id_by_url(self.ws_id, norm)
        assert self.lead_id is not None
        leads.replace_detections(
            self.ws_id,
            self.lead_id,
            [SimpleNamespace(name="WordPress", category="cms", confidence=95, evidence=("wp",))],
        )
        leads.replace_score(
            self.ws_id,
            self.lead_id,
            LeadScore(
                final_score=87,
                priority_label="Hot",
                dimension_scores={"seo_health": 40},
                dimension_reasons={"seo_health": ["Missing meta description"]},
                top_positive_reasons=["Phone and email present"],
                top_negative_reasons=["Poor SEO"],
                recommended_outreach_angle="Offer responsive SEO rebuild",
            ),
        )
        leads.replace_seo_audit(
            self.ws_id, self.lead_id, {"site_score": 42, "overall_health": "Poor"}, []
        )
        self.artifacts.save_bytes(f"screenshots/{self.lead_id}/desktop.png", b"png")
        leads.replace_visual_audit(
            self.ws_id,
            self.lead_id,
            {"visual_score": 55, "visual_health_label": "Fair"},
            [
                {
                    "url": "https://acme-plumbing.example.com",
                    "page_type": "home",
                    "screenshot_available": 1,
                    "screenshot_path": f"screenshots/{self.lead_id}/desktop.png",
                    "visual_score": 55,
                }
            ],
        )
        leads.replace_opportunities(
            self.ws_id,
            self.lead_id,
            OpportunityReport(
                opportunities=(
                    Opportunity(
                        category="seo_improvement",
                        label="SEO Improvement",
                        score=84,
                        severity="high",
                        confidence=90,
                        evidence=("Missing meta description",),
                        recommended_services=("Local SEO",),
                        business_impact="Higher rank",
                        implementation_effort="Easy",
                    ),
                ),
                opportunity_priority="High Revenue Potential",
                top_opportunity="SEO Improvement",
                top_opportunity_score=84,
                opportunity_count=1,
            ),
        )
        SearchService(
            db_path=self.db_path,
            config=SearchConfig(embedder="hash", vector_store="sqlite"),
        ).index_run(run_id)

    def test_health_and_auth_rejections_401_403(self) -> None:
        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertTrue(health.json()["success"])

        unauth = self.client.get("/api/v1/leads")
        self.assertEqual(unauth.status_code, 401)
        self.assertFalse(unauth.json()["success"])

        expired = self.client.get(
            "/api/v1/me",
            headers={"Authorization": f"Bearer {_make_jwt(exp_offset=-60)}"},
        )
        self.assertEqual(expired.status_code, 401)

        # User B trying to access User A's workspace -> 403 Forbidden.
        other_headers = {"Authorization": f"Bearer {_make_jwt(sub='user_other', email='other@example.com')}"}
        forbidden = self.client.get(
            "/api/v1/leads",
            headers={**other_headers, "X-Workspace-Id": self.ws_id},
        )
        self.assertEqual(forbidden.status_code, 403)
        self.assertFalse(forbidden.json()["success"])

    def test_api_key_lifecycle_and_role_enforcement(self) -> None:
        # Regular member cannot mint API keys -> 403.
        ws_repo = self.container.repositories.workspaces
        assert ws_repo is not None
        member_user = ws_repo.upsert_user(email="member@example.com", clerk_user_id="user_member")
        ws_repo.add_member(self.ws_id, member_user["id"], role="member")
        member_headers = {
            "Authorization": f"Bearer {_make_jwt(sub='user_member', email='member@example.com')}",
            "X-Workspace-Id": self.ws_id,
        }
        denied = self.client.post(
            "/api/v1/api-keys",
            json={"name": "Member Key"},
            headers=member_headers,
        )
        self.assertEqual(denied.status_code, 403)

        # Owner creates key -> works with X-API-Key -> revoke -> 401.
        created = self.client.post(
            "/api/v1/api-keys",
            json={"name": "CI Key"},
            headers=self.owner_headers,
        )
        self.assertEqual(created.status_code, 201)
        key_data = created.json()["data"]
        self.assertTrue(key_data["token"].startswith("lbk_"))

        via_key = self.client.get("/api/v1/me", headers={"X-API-Key": key_data["token"]})
        self.assertEqual(via_key.status_code, 200)
        self.assertEqual(via_key.json()["data"]["auth_type"], "api_key")

        # Cross-workspace header with API key -> 403.
        cross = self.client.get(
            "/api/v1/me",
            headers={
                "X-API-Key": key_data["token"],
                "X-Workspace-Id": "11111111-1111-1111-1111-111111111111",
            },
        )
        self.assertEqual(cross.status_code, 403)

        revoked = self.client.delete(
            f"/api/v1/api-keys/{key_data['id']}",
            headers=self.owner_headers,
        )
        self.assertEqual(revoked.status_code, 200)
        rejected = self.client.get("/api/v1/me", headers={"X-API-Key": key_data["token"]})
        self.assertEqual(rejected.status_code, 401)

    def test_city_discovery_provider_contract(self):
        for provider in ("auto","overture","osm"):
            response = self.client.post("/api/v1/jobs/discover", headers=self.owner_headers,
                json={"category":"plumber","city":"Austin, TX","country":"US","provider":provider,"limit":25})
            self.assertEqual(response.status_code,202)
            params = self.dispatched[-1][3]
            self.assertEqual((params["location"],params["country"],params["provider"],params["limit"]),
                             ("Austin, TX","US",provider,25))
        max_ok = self.client.post("/api/v1/jobs/discover", headers=self.owner_headers,
            json={"category":"plumber","location":"Austin","limit":1000})
        self.assertEqual(max_ok.status_code,202)
        self.assertEqual(self.dispatched[-1][3]["limit"],1000)
        for bad_limit in (0, 1001):
            response = self.client.post("/api/v1/jobs/discover", headers=self.owner_headers,
                json={"category":"plumber","location":"Austin","limit":bad_limit})
            self.assertEqual(response.status_code,422)

    def test_jobs_discover_crawl_csv_ssrf_and_sse(self) -> None:
        # Schema validation (422) on extra field / invalid provider.
        bad = self.client.post(
            "/api/v1/jobs/discover",
            json={"category": "plumber", "location": "Austin, TX", "unexpected": True},
            headers=self.owner_headers,
        )
        self.assertEqual(bad.status_code, 422)
        self.assertFalse(bad.json()["success"])

        # Valid discover job creation.
        disc = self.client.post(
            "/api/v1/jobs/discover",
            json={"category": "plumber", "location": "Austin, TX", "provider": "osm", "limit": 10},
            headers=self.owner_headers,
        )
        self.assertEqual(disc.status_code, 202)
        job_id = disc.json()["data"]["id"]
        self.assertEqual(self.dispatched[-1][1], job_id)

        got = self.client.get(f"/api/v1/jobs/{job_id}", headers=self.owner_headers)
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.json()["data"]["status"], "queued")

        events = self.client.get(f"/api/v1/jobs/{job_id}/events", headers=self.owner_headers)
        self.assertEqual(events.status_code, 200)
        self.assertIn("text/event-stream", events.headers["content-type"])
        self.assertIn("event: progress", events.text)
        self.assertIn("event: status", events.text)

        # SSRF rejection on private URL in JSON crawl.
        ssrf = self.client.post(
            "/api/v1/jobs/crawl",
            json={"urls": ["http://127.0.0.1:8080/secret"]},
            headers=self.owner_headers,
        )
        self.assertEqual(ssrf.status_code, 422)

        # CSV size cap (413) & valid CSV upload (202).
        oversized = b"url,business_name\n" + (b"https://example.com,Co\n" * 100)
        too_big = self.client.post(
            "/api/v1/jobs/crawl",
            files={"file": ("leads.csv", oversized, "text/csv")},
            headers=self.owner_headers,
        )
        self.assertEqual(too_big.status_code, 413)

        csv_ok = self.client.post(
            "/api/v1/jobs/crawl",
            files={"file": ("leads.csv", b"business_name,url\nAcme,https://example.com\n", "text/csv")},
            headers=self.owner_headers,
        )
        self.assertEqual(csv_ok.status_code, 202)
        self.assertEqual(csv_ok.json()["data"]["total_items"], 1)

    def test_leads_crm_map_search_and_chat_endpoints(self) -> None:
        listed = self.client.get("/api/v1/leads?page=1&limit=10&min_score=50", headers=self.owner_headers)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json()["meta"]["total"], 1)
        self.assertEqual(listed.json()["data"][0]["business_name"], "Acme Plumbing")

        detail = self.client.get(f"/api/v1/leads/{self.lead_id}", headers=self.owner_headers)
        self.assertEqual(detail.status_code, 200)
        vis_pages = detail.json()["data"]["visual"]["pages"]
        self.assertEqual(
            vis_pages[0]["screenshot_url"],
            f"https://cdn.example.com/artifacts/screenshots/{self.lead_id}/desktop.png",
        )

        patched = self.client.patch(
            f"/api/v1/leads/{self.lead_id}",
            json={"outreach_sent": True, "notes": "=HYPERLINK(\"http://evil\",\"click\")"},
            headers=self.owner_headers,
        )
        self.assertEqual(patched.status_code, 200)
        self.assertTrue(patched.json()["data"]["outreach_sent"])

        exported = self.client.post(
            "/api/v1/leads/export",
            json={"min_score": 50},
            headers=self.owner_headers,
        )
        self.assertEqual(exported.status_code, 200)
        key = exported.json()["data"]["artifact_key"]
        csv_text = (self.root / "artifacts" / key).read_text(encoding="utf-8")
        self.assertIn("Acme Plumbing", csv_text)

        # CRM routes.
        crm = self.client.get("/api/v1/crm", headers=self.owner_headers)
        self.assertEqual(crm.status_code, 200)
        self.assertEqual(len(crm.json()["data"]), 1)

        bulk = self.client.patch(
            "/api/v1/crm/bulk",
            json={"updates": [{"lead_id": self.lead_id, "status": "Contacted", "assigned_to": "Alex"}]},
            headers=self.owner_headers,
        )
        self.assertEqual(bulk.status_code, 200)
        self.assertEqual(bulk.json()["data"]["updated"], 1)

        crm_exp = self.client.post("/api/v1/crm/export", json={}, headers=self.owner_headers)
        self.assertEqual(crm_exp.status_code, 200)
        self.assertEqual(crm_exp.json()["data"]["row_count"], 1)

        # Map GeoJSON route.
        pins = self.client.get(
            "/api/v1/map/pins?min_lat=29&max_lat=31&min_lon=-99&max_lon=-96&min_score=50",
            headers=self.owner_headers,
        )
        self.assertEqual(pins.status_code, 200)
        geojson = pins.json()["data"]
        self.assertEqual(geojson["type"], "FeatureCollection")
        self.assertEqual(len(geojson["features"]), 1)
        self.assertEqual(geojson["features"][0]["geometry"]["coordinates"], [-97.7431, 30.2672])

        # Search + Grounded Chat SSE routes.
        search_res = self.client.post(
            "/api/v1/search",
            json={"query": "plumber Austin poor SEO", "mode": "hybrid", "top_k": 5},
            headers=self.owner_headers,
        )
        self.assertEqual(search_res.status_code, 200)
        self.assertEqual(search_res.json()["data"][0]["lead_id"], self.lead_id)

        sess = self.client.post("/api/v1/chat/sessions", headers=self.owner_headers)
        self.assertEqual(sess.status_code, 201)
        sid = sess.json()["data"]["session_id"]

        chat_sse = self.client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            json={"message": "Which Austin plumber has weak SEO?"},
            headers=self.owner_headers,
        )
        self.assertEqual(chat_sse.status_code, 200)
        self.assertIn("text/event-stream", chat_sse.headers["content-type"])
        self.assertIn("event: token", chat_sse.text)
        self.assertIn("event: citations", chat_sse.text)
        self.assertIn("Acme Plumbing", chat_sse.text)

    def test_crm_pagination_sorting_filtering_and_export(self) -> None:
        leads = self.container.repositories.leads
        for idx, (name, url, score, priority) in enumerate(
            [
                ("Bravo Heating", "https://bravo-heating.example.com", 92, "Hot"),
                ("Cedar Electric", "https://cedar-electric.example.com", 41, "Cold"),
            ],
            start=1,
        ):
            norm = leads.upsert_lead(
                self.ws_id,
                LeadUpsert(
                    website_url=url,
                    business_name=name,
                    city="Austin",
                    state="TX",
                    country="US",
                    category="contractor",
                    score=score,
                    priority=priority,
                ),
            )
            if idx == 1:
                bravo_id = leads.get_lead_id_by_url(self.ws_id, norm)
                assert bravo_id is not None
                leads.update_crm_fields(self.ws_id, bravo_id, status="Qualified")

        page1 = self.client.get(
            "/api/v1/crm?page=1&limit=2&sort_by=final_score&sort_dir=desc",
            headers=self.owner_headers,
        )
        self.assertEqual(page1.status_code, 200)
        p1_body = page1.json()
        self.assertEqual(p1_body["meta"]["total"], 3)
        self.assertEqual(p1_body["meta"]["page"], 1)
        self.assertEqual(p1_body["meta"]["limit"], 2)
        self.assertEqual(
            [row["business_name"] for row in p1_body["data"]],
            ["Bravo Heating", "Acme Plumbing"],
        )

        page2 = self.client.get(
            "/api/v1/crm?page=2&limit=2&sort_by=final_score&sort_dir=desc",
            headers=self.owner_headers,
        )
        self.assertEqual(page2.status_code, 200)
        p2_body = page2.json()
        self.assertEqual(p2_body["meta"]["total"], 3)
        self.assertEqual(p2_body["meta"]["page"], 2)
        self.assertEqual([row["business_name"] for row in p2_body["data"]], ["Cedar Electric"])

        asc = self.client.get(
            "/api/v1/crm?page=1&limit=2&sort_by=final_score&sort_dir=asc",
            headers=self.owner_headers,
        )
        self.assertEqual(asc.status_code, 200)
        self.assertEqual(
            [row["business_name"] for row in asc.json()["data"]],
            ["Cedar Electric", "Acme Plumbing"],
        )

        filtered = self.client.get(
            "/api/v1/crm?page=1&limit=10&status=Qualified&search=Bravo",
            headers=self.owner_headers,
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.json()["meta"]["total"], 1)
        self.assertEqual(filtered.json()["data"][0]["business_name"], "Bravo Heating")

        exported = self.client.post(
            "/api/v1/crm/export",
            json={"statuses": ["Qualified"], "search": "Bravo", "sort_by": "final_score", "sort_dir": "desc"},
            headers=self.owner_headers,
        )
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(exported.json()["data"]["row_count"], 1)
        csv_text = (self.root / "artifacts" / exported.json()["data"]["artifact_key"]).read_text(encoding="utf-8")
        self.assertIn("Bravo Heating", csv_text)
        self.assertNotIn("Cedar Electric", csv_text)

    def test_billing_summary_checkout_portal_and_hmac_webhook(self) -> None:
        checkout = self.client.post(
            "/api/v1/billing/checkout",
            json={"plan_tier": "pro"},
            headers=self.owner_headers,
        )
        self.assertEqual(checkout.status_code, 200)
        self.assertIn("plan=pro", checkout.json()["data"]["checkout_url"])

        portal = self.client.post(
            "/api/v1/billing/portal",
            json={},
            headers=self.owner_headers,
        )
        self.assertEqual(portal.status_code, 200)

        payload = json.dumps(
            {
                "event_id": "evt_1001",
                "type": "invoice.paid",
                "workspace_id": self.ws_id,
                "plan_tier": "pro",
                "credits": 500,
            }
        ).encode("utf-8")

        bad_sig = self.client.post(
            "/api/v1/webhooks/billing",
            content=payload,
            headers={"X-Billing-Signature": "deadbeef"},
        )
        self.assertEqual(bad_sig.status_code, 401)

        sig = _sign_webhook(payload)
        ok1 = self.client.post(
            "/api/v1/webhooks/billing",
            content=payload,
            headers={"X-Billing-Signature": sig},
        )
        ok2 = self.client.post(
            "/api/v1/webhooks/billing",
            content=payload,
            headers={"X-Billing-Signature": sig},
        )
        self.assertEqual(ok1.status_code, 200)
        self.assertEqual(ok2.status_code, 200)

        summary = self.client.get("/api/v1/billing/summary", headers=self.owner_headers)
        self.assertEqual(summary.status_code, 200)
        # Initial free grant (100) + one idempotent invoice.paid (500) = 600.
        self.assertEqual(summary.json()["data"]["credit_balance"], 600)

    def test_per_workspace_rate_limiter_returns_429(self) -> None:
        self.container.rate_limiter = WorkspaceRateLimiter(max_requests=2, window_seconds=60)
        self.assertEqual(self.client.get("/api/v1/me", headers=self.owner_headers).status_code, 200)
        self.assertEqual(self.client.get("/api/v1/me", headers=self.owner_headers).status_code, 200)
        limited = self.client.get("/api/v1/me", headers=self.owner_headers)
        self.assertEqual(limited.status_code, 429)
        self.assertFalse(limited.json()["success"])
        self.assertIn("Retry-After", limited.headers)

    def test_m5_web_support_endpoints_jobs_members_artifacts_and_outreach_context(self) -> None:
        # Jobs list
        self.client.post(
            "/api/v1/jobs/discover",
            json={"category": "dentist", "location": "Austin, TX", "limit": 5},
            headers=self.owner_headers,
        )
        jobs_res = self.client.get("/api/v1/jobs", headers=self.owner_headers)
        self.assertEqual(jobs_res.status_code, 200)
        self.assertGreaterEqual(len(jobs_res.json()["data"]), 1)

        # Workspace members + invites
        inv = self.client.post(
            "/api/v1/workspaces/invites",
            json={"email": "analyst@example.com", "full_name": "Analyst", "role": "member"},
            headers=self.owner_headers,
        )
        self.assertEqual(inv.status_code, 201)
        members = self.client.get("/api/v1/workspaces/members", headers=self.owner_headers)
        self.assertEqual(members.status_code, 200)
        emails = {m["email"] for m in members.json()["data"]}
        self.assertIn("analyst@example.com", emails)

        # Outreach context attached on lead detail + preset fields on list
        leads = self.client.get("/api/v1/leads", headers=self.owner_headers).json()["data"]
        self.assertIn("visual_weak_mobile", leads[0])
        self.assertIn("status", leads[0])
        detail = self.client.get(f"/api/v1/leads/{self.lead_id}", headers=self.owner_headers).json()["data"]
        self.assertIsNotNone(detail.get("outreach_context"))

        # Tenant-scoped artifact download (200 own workspace, 403 foreign workspace)
        key = f"workspaces/{self.ws_id}/exports/sample.csv"
        self.artifacts.save_bytes(key, b"col1,col2\n1,2\n", content_type="text/csv")
        dl = self.client.get(f"/api/v1/artifacts/download?key={key}", headers=self.owner_headers)
        self.assertEqual(dl.status_code, 200)
        self.assertIn(b"col1,col2", dl.content)

        foreign = self.client.get(
            "/api/v1/artifacts/download?key=workspaces/00000000-0000-0000-0000-000000000000/exports/secret.csv",
            headers=self.owner_headers,
        )
        self.assertEqual(foreign.status_code, 403)


if __name__ == "__main__":
    unittest.main()

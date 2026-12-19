"""Phase 12 uses only isolated loopback services and fake external responses."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch
from urllib.request import Request

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text

from api.app import create_app
from api.config import ApiSettings
from api.deps import build_container
from src.billing import managed, stripe
from src.llm import trusted_transport as transport
from src.storage.factory import create_repositories


DB = "postgresql+psycopg://postgres@127.0.0.1:15491/leadbrain_phase11_test"
QUEUE = "redis://127.0.0.1:16379/14"
ORIGIN = "https://ai.example.org"
ENV = {"LEADBRAIN_MANAGED": "1", "STRIPE_SECRET_KEY": "sk_test_fixture",
       "AI_REMOTE_ALLOWED_ORIGINS": ORIGIN,
       **{"STRIPE_PRICE_" + p.upper(): "price_" + p for p in stripe.PRODUCTS}}


class Safety(unittest.TestCase):
    def test_live_key_and_invalid_config_denied(self):
        with patch.dict(os.environ, {**ENV, "STRIPE_SECRET_KEY": "sk_live_invalid"}):
            with self.assertRaises(stripe.ProviderError):
                stripe.call("customers", {})
            with self.assertRaises(RuntimeError):
                ApiSettings().ensure_valid_for_startup()

    def test_signature_age_and_body(self):
        for stamp in (int(time.time()), int(time.time()) - 360):
            body = b'{"livemode":false,"id":"evt","data":{"object":{}}}'
            digest = hmac.new(b"secret", str(stamp).encode()+b"."+body, hashlib.sha256).hexdigest()
            signature = f"t={stamp},v1={digest}"
            with self.assertRaises(ValueError):
                stripe.notify(None, body+b" ", signature, "secret")
            if stamp < time.time()-300:
                with self.assertRaises(ValueError):
                    stripe.notify(None, body, signature, "secret")
            else:
                self.assertEqual(stripe.notify(None, body, signature, "secret"), "evt")


@unittest.skipUnless(os.getenv("RUN_MANAGED_TESTS") == "1", "requires disposable Phase 12 services")
class Managed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", DB)
        command.upgrade(cfg, "head")
        cls.repos = create_repositories(database_url=DB)
        cls.addClassCleanup(cls.repos.engine.dispose)

    def setUp(self):
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        settings = ApiSettings(environment="production", database_url=DB, redis_url=QUEUE,
            auth_jwks_url="https://issuer.example/keys", auth_jwt_issuer="https://issuer.example",
            auth_jwt_audience="app", artifact_signing_secret="x"*48,
            billing_webhook_secret="whsec_fixture", source_url="https://app.example/source",
            cors_origins=("https://app.example",))
        self.identity = uuid.uuid4().hex
        claims = {"sub": self.identity, "email": self.identity+"@example.org","email_verified": True}
        self.verifier = Mock()
        self.verifier.verify.return_value = claims
        container = build_container(settings, repositories=self.repos, jwt_verifier=self.verifier)
        self.client = TestClient(create_app(container=container), headers={"Authorization":"Bearer fixture"})
        self.addCleanup(self.client.close)
        response = self.client.get("/api/v1/me")
        self.assertEqual(response.status_code, 200, response.text)
        self.me = response.json()["data"]
        self.w = self.me["workspace_id"]
        self.engine = self.repos.engine

    def test_onboarding_and_isolation(self):
        self.assertEqual(self.me["workspace"]["credit_balance"], 25)
        response = self.client.get("/api/v1/billing/summary")
        self.assertEqual(response.json()["data"]["credit_balance"], 25)
        self.assertIn("source", response.headers["link"])
        key = self.client.post("/api/v1/api-keys", json={"name":"worker"}).json()["data"]["token"]
        r = self.client.post("/api/v1/billing/credits", headers={"X-API-Key": key})
        self.assertEqual(r.status_code, 403)
        self.verifier.verify.return_value["sub"] = "other" + self.identity
        self.assertEqual(self.client.get("/api/v1/me").status_code, 403)
        self.verifier.verify.return_value["email"] = "other"+self.identity+"@example.org"
        self.assertEqual(self.client.get("/api/v1/me", headers={"X-Workspace-Id":self.w}).status_code, 403)
        self.verifier.verify.return_value["email_verified"] = False
        self.assertEqual(self.client.get("/api/v1/me").status_code, 403)

    def test_job_and_chat_races(self):
        def admit(i):
            try:
                self.repos.jobs.create_job(self.w, job_type="crawl_urls", total_items=1)
                return 1
            except managed.QuotaExceeded:
                return 0

        def chat(i):
            try:
                managed.reserve(self.engine, self.w, "chats")
                return 1
            except managed.QuotaExceeded:
                return 0

        with self.assertRaises(managed.QuotaExceeded):
            self.repos.jobs.create_job(self.w, job_type="crawl_urls", total_items=51)
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sum(pool.map(admit, range(5))), 1)
            self.assertEqual(sum(pool.map(chat, range(24))), 20)
        self.assertEqual(managed.usage(self.engine, self.w)["chats"], 20)

    def test_inference_consent_budget_and_revocation(self):
        path = "/api/v1/billing/consent"
        with managed.inference_scope(self.engine, self.w), patch.object(
            transport, "_default_resolver", return_value=["8.8.8.8"]
        ), patch("urllib.request.build_opener") as opener:
            def send():
                return transport.open_inference(Request(ORIGIN+"/v1/chat/completions"), timeout=2)
            with self.assertRaises(transport.InferenceBoundaryError):
                send()
            self.assertFalse(opener.called)
            self.assertEqual(self.client.post(path, json={"origin":ORIGIN}).status_code, 200)
            with send():
                with self.assertRaises(transport.InferenceBoundaryError):
                    send()
            with self.engine.begin() as db:
                db.execute(text("UPDATE managed_usage SET requests=20 WHERE workspace_id=:w"), {"w":self.w})
            with self.assertRaises(transport.InferenceBoundaryError):
                send()
            self.assertEqual(self.client.post(path, json={"origin":None}).status_code, 200)
            self.assertIsNone(managed.usage(self.engine, self.w)["consent_origin"])
            with self.assertRaises(transport.InferenceBoundaryError):
                send()
            self.assertEqual(opener.call_count, 1)

    def test_hosted_subscription_and_portal(self):
        def provider(path, params, key=None):
            if path == "customers":
                return {"id": "cus_" + self.identity}
            if path == "subscriptions":
                return {"data": []}
            if path == "billing_portal/sessions":
                self.assertEqual(params["customer"], "cus_" + self.identity)
                return {"url": "https://billing.stripe.com/p/test"}
            self.assertEqual(params["mode"], "subscription")
            self.assertEqual(params["line_items[0][price]"], "price_pro")
            self.assertEqual(params["success_url"], "https://app.example/app/settings/billing?checkout=complete")
            return {"url":"https://checkout.stripe.com/c/pay/test",
                    "id":"cs_" + self.identity, "expires_at":int(time.time())+1800}
        with patch.object(stripe,"call",side_effect=provider):
            checkout = self.client.post("/api/v1/billing/checkout",
                json={"plan_tier":"pro","success_url":"https://invalid.example/"})
            self.assertEqual(checkout.status_code,200)
            self.assertEqual(self.client.post("/api/v1/billing/portal",json={}).status_code,200)
        self.assertEqual(self.repos.workspaces.get_workspace(self.w)["plan_tier"],"free")

    def test_distributed_inference_and_tenant_denial(self):
        other = self.repos.workspaces.create_workspace(name="Other", slug="other-"+self.identity)
        with managed.inference_scope(self.engine, other["id"]):
            with self.assertRaises(managed.QuotaExceeded), managed.inference_slot():
                pass
        managed.set_consent(self.engine, self.w, self.me["user_id"], ORIGIN)
        with managed.inference_scope(self.engine, self.w), managed.inference_slot():
            with managed.inference_scope(self.engine, self.w):
                with self.assertRaises(managed.QuotaExceeded), managed.inference_slot():
                    pass
        managed.set_consent(self.engine, self.w, self.me["user_id"], None)
        with managed.inference_scope(self.engine, self.w):
            with self.assertRaises(managed.QuotaExceeded), managed.inference_slot():
                pass
        self.assertEqual(managed.usage(self.engine, self.w)["requests"],1)

    def test_stripe_checkout_retry_reconciliation(self):
        customer = "cus_" + self.identity
        lines = lambda price: {"data":[{"price":{"id":"price_"+price},"quantity":1}]}
        base = {"customer":customer,"livemode":False}
        sub = dict(base,id="sub_"+self.identity, status="active",items=lines("starter"))
        invoice = dict(base,id="in_"+self.identity, subscription=sub["id"],amount_paid=4900,
                       billing_reason="subscription_create",lines=lines("starter"))
        paid = dict(base,id="cs_fixture",mode="payment",payment_status="paid",amount_total=1000,
                    client_reference_id=self.w,payment_intent="pi_"+self.identity)
        def provider(path, params, key=None):
            if path=="customers":
                return {"id":customer}
            if path=="checkout/sessions" and key:
                self.assertEqual(params["line_items[0][price]"],"price_credits")
                return {"url":"https://checkout.stripe.com/c/pay/test"}
            if params.get("customer", customer) != customer:
                return {"data": [], "has_more": False}
            if path.endswith("line_items"):
                return lines("credits")
            return {"data":{"subscriptions":[sub], "invoices":[invoice], "charges":[],
                            "checkout/sessions":[paid]}[path],"has_more":False}

        with patch.object(stripe,"call",side_effect=provider):
            self.assertEqual(self.client.post("/api/v1/billing/credits").status_code,200)
            body = json.dumps({"id":"evt","livemode":False,"data":{"object":base}}).encode()
            stamp = str(int(time.time()))
            digest = hmac.new(b"whsec_fixture",stamp.encode()+b"."+body,hashlib.sha256).hexdigest()
            for _ in range(2):
                response = self.client.post("/api/v1/webhooks/billing",content=body,
                    headers={"Stripe-Signature":f"t={stamp},v1={digest}"})
                self.assertEqual(response.status_code,200)
                stripe.reconcile(self.repos,self.w)
            with self.engine.begin() as db:
                db.execute(text("UPDATE managed_accounts SET reconcile_after=now()-interval '15 minutes' WHERE workspace_id=:w"),{"w":self.w})
            self.assertEqual(self.client.get("/ready").status_code,503)
            with patch.object(stripe, "call", side_effect=stripe.ProviderError("offline")):
                with self.assertRaises(stripe.ProviderError):
                    stripe.reconcile(self.repos,self.w)
            stripe.sweep(self.repos)
            self.assertEqual(self.client.get("/ready").status_code,200)
            summary = self.repos.workspaces.get_billing_summary(self.w)
            self.assertEqual(summary["credit_balance"],375)
            self.assertEqual(summary["plan_tier"],"starter")
            sub["status"]="canceled"
            stripe.reconcile(self.repos,self.w)
            self.assertEqual(self.repos.workspaces.get_workspace(self.w)["plan_tier"],"free")
            self.assertEqual(self.repos.workspaces.get_workspace(self.w)["credit_balance"],375)

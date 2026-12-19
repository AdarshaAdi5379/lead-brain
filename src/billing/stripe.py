"""Stripe test-mode adapter. Webhooks wake a durable customer reconciliation."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import time
from urllib.parse import urlencode, urlsplit

from sqlalchemy import text

from src.billing.managed import account, enabled
from src.billing.plans import PLAN_MONTHLY_CREDITS

PACK = 100
PRODUCTS = ("starter", "pro", "agency", "credits")


class ProviderError(RuntimeError):
    pass


def prices():
    values = {p: os.getenv("STRIPE_PRICE_" + p.upper(), "") for p in PRODUCTS}
    if len(set(values.values())) != len(values) or not all(
        re.fullmatch("price_[a-zA-Z0-9]+", v) for v in values.values()
    ):
        raise ProviderError("Four distinct Stripe prices required")
    return values


def call(path, params, *, key=None):
    secret = os.getenv("STRIPE_SECRET_KEY", "")
    if not enabled() or not secret.startswith("sk_test_"):
        raise ProviderError("Only Stripe sandbox credentials are accepted")
    headers = {"Authorization": "Bearer " + secret, "Stripe-Version": "2024-06-20"}
    body = urlencode(params)
    if key:
        headers.update({"Idempotency-Key": key, "Content-Type": "application/x-www-form-urlencoded"})
    else:
        path += "?" + body
        body = None
    connection = http.client.HTTPSConnection("api.stripe.com", timeout=8)
    try:
        connection.request("POST" if key else "GET", "/v1/" + path, body, headers)
        response = connection.getresponse()
        if response.status != 200:
            raise ProviderError(f"Stripe returned {response.status}")
        result = json.loads(response.read(4_000_000))
        if result.get("livemode"):
            raise ProviderError("Unexpected live object")
        return result
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise ProviderError("Stripe unavailable") from exc
    finally:
        connection.close()


def session_url(engine, workspace, product, origin):
    return_url = origin + "/app/settings/billing"
    args = {"w": workspace}
    with engine.begin() as db:
        account(db, workspace)
        row = db.execute(text("""SELECT customer_id,pending_checkout,pending_until>now() AS pending
            FROM managed_accounts WHERE workspace_id=:w FOR UPDATE"""), args).mappings().one()
        customer = row["customer_id"]
        if not customer:
            if product == "portal":
                raise ProviderError("Complete checkout first")
            customer = call("customers", {"metadata[workspace]": workspace},
                            key=f"customer:{workspace}")["id"]
            db.execute(text("UPDATE managed_accounts SET customer_id=:c WHERE workspace_id=:w"),
                       dict(args, c=customer))
        bucket = int(time.time()) // 300
        if product == "portal":
            obj = call("billing_portal/sessions", {"customer": customer, "return_url": return_url},
                       key=f"portal:{workspace}:{bucket}")
            host = "billing.stripe.com"
        else:
            recurring = product != "credits"
            if recurring:
                if row["pending"] and row["pending_checkout"]:
                    current = call("checkout/sessions/" + row["pending_checkout"], {})
                    if current["status"] == "open":
                        if current["metadata"]["product"] != product:
                            raise ProviderError("Complete or expire the previous checkout")
                        return checked_url(current, "checkout.stripe.com")
                if call("subscriptions", {"customer": customer, "limit": 1})["data"]:
                    raise ProviderError("Manage the existing subscription in the portal")
            data = {"customer": customer, "client_reference_id": workspace,
                    "metadata[product]": product, "line_items[0][price]": prices()[product],
                    "line_items[0][quantity]": 1, "payment_method_types[0]": "card",
                    "mode": "subscription" if recurring else "payment",
                    "success_url": return_url + "?checkout=complete", "cancel_url": return_url}
            obj = call("checkout/sessions", data, key=f"checkout:{workspace}:{product}:{bucket}")
            host = "checkout.stripe.com"
            if recurring:
                db.execute(text("""UPDATE managed_accounts SET pending_checkout=:id,
                    pending_until=to_timestamp(:expiry) WHERE workspace_id=:w"""),
                           dict(args, id=obj["id"], expiry=obj["expires_at"]))
        return checked_url(obj, host)


def checked_url(obj, host):
    url = obj.get("url") or ""
    if urlsplit(url).scheme != "https" or urlsplit(url).netloc != host:
        raise ProviderError("Invalid hosted URL")
    return url


def notify(engine, body, signature, secret):
    fields = [item.strip().partition("=") for item in (signature or "").split(",")]
    stamp = next((v for k, _, v in fields if k == "t"), "")
    if not secret or not stamp.isdigit() or abs(int(time.time()) - int(stamp)) > 300:
        raise ValueError("Invalid timestamp")
    digest = hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(digest, v) for k, _, v in fields if k == "v1"):
        raise ValueError("Invalid signature")
    event = json.loads(body)
    if event["livemode"] is not False:
        raise ValueError("Live event rejected")
    customer = event["data"]["object"].get("customer")
    if isinstance(customer, str):
        with engine.begin() as db:
            db.execute(text("UPDATE managed_accounts SET reconcile_after=now() WHERE customer_id=:c"),
                       {"c": customer})
    return event["id"]


def records(path, customer, **params):
    params.update(customer=customer, limit=50)
    while True:
        page = call(path, params)
        for item in page["data"]:
            if item.get("customer") != customer or item.get("livemode") is not False:
                raise ProviderError("Invalid Stripe account binding")
            yield item
        if not page["has_more"]:
            return
        params["starting_after"] = page["data"][-1]["id"]


def single_price(lines):
    if lines.get("has_more") or len(lines["data"]) != 1:
        raise ProviderError("Expected one price")
    line = lines["data"][0]
    if line["quantity"] != 1:
        raise ProviderError("Unexpected quantity")
    return line["price"]["id"]


def reconcile(repos, workspace):
    # Coalesce duplicates and out-of-order notifications. A failed pass stays due.
    catalog = prices()
    tiers = {v: k for k, v in catalog.items() if k != "credits"}
    repo = repos.workspaces
    with repos.engine.begin() as db:
        customer = db.scalar(text("""SELECT customer_id FROM managed_accounts
            WHERE workspace_id=:w FOR UPDATE SKIP LOCKED"""), {"w": workspace})
        if not customer:
            return
        subscriptions = list(records("subscriptions", customer, status="all"))
        current = [s for s in subscriptions if s["status"] not in ("canceled", "incomplete_expired")]
        if len(current) > 1:
            raise ProviderError("Multiple subscriptions require review")
        if subscriptions:
            sub = (current or subscriptions)[0]
            tier = tiers[single_price(sub["items"])] if sub["status"] == "active" else "free"
            repo.upsert_subscription(workspace, provider="stripe", plan_tier=tier,
                status=sub["status"], monthly_credits=PLAN_MONTHLY_CREDITS[tier],
                external_customer_id=customer, external_subscription_id=sub["id"])
        # Escalate refunds and disputes for manual review instead of guessing how
        # many credits have already been consumed or reversing an unrelated charge.
        for charge in records("charges", customer):
            if charge.get("disputed") or charge.get("amount_refunded", 0):
                if not repo.has_ledger_idempotency_key(workspace, "review:" + charge["id"]):
                    raise ProviderError("Payment exception requires review")
        for inv in records("invoices", customer, status="paid"):
            if (inv.get("subscription") and inv["amount_paid"] > 0 and
                    inv["billing_reason"] in ("subscription_create", "subscription_cycle")):
                tier = tiers[single_price(inv["lines"])]
                repo.record_credit_delta(workspace, delta=PLAN_MONTHLY_CREDITS[tier],
                    reason="subscription_grant", idempotency_key="stripe:invoice:" + inv["id"])
        for checkout in records("checkout/sessions", customer, status="complete"):
            if checkout["mode"] != "payment" or checkout["payment_status"] != "paid":
                continue
            if checkout.get("client_reference_id") != str(workspace) or checkout["amount_total"] <= 0:
                raise ProviderError("Unexpected payment")
            lines = call("checkout/sessions/" + checkout["id"] + "/line_items", {})
            if single_price(lines) != catalog["credits"]:
                raise ProviderError("Unknown credit pack")
            repo.record_credit_delta(workspace, delta=PACK, reason="credit_purchase",
                idempotency_key="stripe:payment:" + checkout["payment_intent"])
        db.execute(text("""UPDATE managed_accounts SET reconciled_at=now(),
          reconcile_after=now()+interval '1 hour' WHERE workspace_id=:w"""), {"w": workspace})


def sweep(repos):
    with repos.engine.connect() as db:
        due = list(db.scalars(text("""SELECT workspace_id FROM managed_accounts
            WHERE customer_id IS NOT NULL AND reconcile_after<=now() ORDER BY reconcile_after""")))
    failures = 0
    for workspace in due:
        try:
            reconcile(repos, str(workspace))
        except Exception as exc:
            failures += 1
            logging.error("Stripe reconciliation failed workspace=%s error=%s", workspace, type(exc).__name__)
    if failures:
        raise ProviderError(f"{failures} accounts require retry")


if __name__ == "__main__":
    from src.storage.factory import create_repositories

    if not enabled():
        raise SystemExit("Managed mode required")
    sweep(create_repositories(database_url=os.environ["DATABASE_URL"]))

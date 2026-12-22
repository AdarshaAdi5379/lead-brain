# Managed Lead-Brain operations

**Private staging only.** The Phase 12 overlay uses Stripe test mode and Clerk. Public operation and live billing have no approval. Use [the self-host installer](../README.md) for single-owner operation. It has no commercial prerequisites.

## Configuration

Use a separate host or Docker project with fresh volumes, a unique project name and different loopback ports. Never point the managed services at a self-hosted database. The managed overlay inherits the HTTP crawler, egress gateway, resource limits, Valkey AOF, worker recovery, PostgreSQL and artifact storage. A worker runs one task at a time. Database admission limits apply across all workers.

Use a secret manager to render [the environment template](../.env.saas.example) outside the checkout on a protected filesystem, with mode 0600. Restrict host and Docker access. Compose passes runtime secrets in container environments, which Docker administrators can inspect. Do not print expanded Compose configuration, upload env files, include them in images or log bearer tokens, payment payloads or signed URLs. Use a dedicated account for each service. Keep encrypted recovery copies separately.

- Set COMPOSE_PROJECT_NAME to a unique lowercase name. Generate independent 32-byte random hex values for DB_PASSWORD, CRAWLER_INTERNAL_TOKEN and ARTIFACT_SIGNING_SECRET. The base file requires nonempty AUTH_JWT_SECRET and SELF_HOST_PASSWORD placeholders during interpolation. Leave their managed template placeholders in place. The overlay clears both at runtime. Rotate database credentials in PostgreSQL before changing the client secret. Rotate the crawler token on both ends together. Signing-key rotation invalidates outstanding links.
- Set APP_ORIGIN to the exact HTTPS dashboard origin without a trailing slash. Configure [Clerk session claims](https://clerk.com/docs/guides/sessions/customize-session-tokens) with a stable subject, audience, primary email and a boolean email_verified derived from verified identity data. Use AUTH_JWKS_URL, AUTH_JWT_ISSUER and AUTH_JWT_AUDIENCE for that instance. Set NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY and CLERK_SECRET_KEY. Use a test instance. The browser only receives the publishable key. Verify signup, sign-in, workspace changes, sign-out and key rotation against that instance before launch.
- Set MANAGED_SOURCE_URL to a free HTTPS download of the exact running revision, including local modifications, migrations and build scripts. It appears in the dashboard and API Link header. Rebuild web when this or the Clerk public key changes. Test the offer without authentication. Keep notices and [AGPL obligations](LICENSING.md). No source was published as part of Phase 12.
- Set NOMINATIM_URL, OVERPASS_API_URL and OSM_USER_AGENT for approved private or contracted sources. Preserve OSM attribution. Do not use community endpoints for unrestricted commercial workloads.
- For the overlay, DATABASE_URL, REDIS_URL and storage paths come from the base Compose file. Generic SaaS template settings for external storage or databases do not override those values. Keep AI disabled initially.

Validate locally with a private configuration. Only the validation command is shown here.

```bash
docker compose --env-file /run/secrets/lead-managed.env -p leadmanaged \
  -f compose.yaml -f compose.managed.yaml --profile light config -q
```

For authorized private staging, build migrate, web, crawler and egress from the reviewed source. The API and worker reuse the migration image. Run Alembic through head (currently `0012_workflows`) before clients start. Revision `0007_managed` alone lacks the task and workflow tables. Keep the web listener on loopback (WEB_PORT, default 3000). The API loopback listener uses 18080. Terminate HTTPS at the trusted edge. Route only the exact POST /api/v1/webhooks/billing path to the API with unchanged body and Stripe-Signature. Route the dashboard and authenticated browser proxy to web. Reject other hosts, replace forwarded headers, enforce request timeouts, cap webhook bodies at 512000 bytes and uploads at 6 MiB, and rate-limit by source at the edge. Keep readiness private. Validate CSP for the chosen Clerk domain and map provider before public exposure.

## Billing and quotas

Use a dedicated Stripe test account. Supply STRIPE_SECRET_KEY (sk_test_ only), BILLING_WEBHOOK_SECRET (whsec_) and four distinct Stripe Price IDs. Match the dashboard’s monthly USD prices for Starter ($49), Pro ($149) and Agency ($399) to STRIPE_PRICE_STARTER, STRIPE_PRICE_PRO and STRIPE_PRICE_AGENCY. Configure STRIPE_PRICE_CREDITS as one nonrecurring 100-credit pack. Its price is an operator decision and is displayed at checkout. Enable the [customer portal](https://docs.stripe.com/api/customer_portal/sessions/create) for invoices, payment updates and cancellation. Limit subscriptions to a single item, quantity one, with changes at renewal. Disable trials, coupons and prorated changes until verified.

Subscribe the signed endpoint to checkout.session.completed, invoice.paid, invoice.payment_failed, customer.subscription.created, customer.subscription.updated, customer.subscription.deleted, charge.refunded and charge.dispute.created. Keep clocks synchronized. [Signature checks](https://docs.stripe.com/webhooks/signature) use the raw body and a five-minute tolerance. The API records a due time for the mapped customer and acknowledges delivery. A sweep runs each minute, with hourly checks even after missed events. It fetches Stripe state using the 2024-06-20 API version. The ledger deduplicates by invoice or payment intent. A successful redirect never grants credits.

On reconciliation alerts, check Stripe availability, price mapping and affected account history. Correct configuration, then use `python -m src.billing.stripe` inside the API environment to retry due accounts. For a refund or dispute, reconcile consumed credits manually and record an approved adjustment through the existing ledger with idempotency key `review:<charge ID>` before retry. Unreviewed exceptions block that customer’s credit reconciliation. Do not guess the adjustment or edit balances directly. Full history scans suit small test accounts. Measure pagination and rate limits before scaling.

| Tier | Monthly credits | Chats | Inference attempts | Active jobs | Items per job | Concurrent inference |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Free | 25 | 20 | 20 | 1 | 50 | 1 |
| Starter | 250 | 200 | 200 | 2 | 100 | 2 |
| Pro | 1,000 | 1,000 | 1,000 | 4 | 250 | 3 |
| Agency | 5,000 | 5,000 | 5,000 | 8 | 500 | 3 |

Free grants occur on first authenticated use each UTC month. Paid grants follow paid creation and renewal invoices. Unused credits carry over. Route limits may be lower. Each workspace permits 50 members and 10 active keys. Owners add members by verified email and share the signup URL separately. API keys have member access. Revoke keys when staff leave. Apply identity-provider offboarding and verify membership removal before reuse.

Optional managed inference requires AI_ORIGIN (one public HTTPS origin), AI_MODEL, AI_KEY and MANAGED_CHAT=openai and/or MANAGED_EXTRACTION=openai-compatible. Set both selectors to none to disable. An owner or admin must opt in for that exact origin under Billing & Team. Prompts can include customer data. Check provider retention, geography and permission before consent. Revocation blocks new calls. In-flight requests may finish. All attempts including probes consume monthly quota. The overlay limits simultaneous calls globally to two. Use a provider hard spending cap because request counts cannot guarantee a dollar ceiling. No agent inference is enabled.

## Monitoring and recovery

Alert on persistent /ready failures, stale ARQ health, queue growth, reconciliation lag over ten minutes, failed jobs, low disk, backup age and memory pressure. Observe API and worker JSON logs by request and workspace ID. Keep optional SENTRY_DSN empty until redaction, retention and transfer have been approved. Monitor Stripe delivery failures independently.

Before changes, block writes and stop producers and workers. Save a consistent PostgreSQL custom dump, stopped Valkey AOF volume and artifact volume, plus release identifier and separate secret references. Encrypt and checksum snapshots off-host. For recovery, restore into new isolated volumes and an empty database with `pg_restore --single-transaction --no-owner`. Validate AOF with the existing queue helper, migration head, ledger totals, account mappings, artifact access and pending jobs. Start the API and one worker privately. Reconcile outstanding invoices and job reservations before reopening writes. Keep the prior volumes for rollback. Never downgrade a populated managed database to 0006 because it drops payment mappings, consent and usage records. Restore the matched release and snapshot instead. Rehearse complete recovery and establish measured recovery objectives before accepting customers.

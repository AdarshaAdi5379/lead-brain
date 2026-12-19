# Phase 12 — Commercial managed SaaS

**2026-12-14 · Production NO-GO.** Local engineering checks passed after a web correction. No service was purchased, no live charge was enabled and no public deployment was made. Phase 11 approval applies only to its earlier source archive.

## Delivered

- [Managed Compose overlay](compose.managed.yaml) and [operations guide](docs/MANAGED.md) reuse the web app, API, worker, PostgreSQL, Valkey, isolated crawler, egress gateway and artifacts. Self-hosting needs no Clerk, Stripe or remote model. Managed configuration requires verified Clerk identity, HTTPS, credit enforcement and a [corresponding source offer](docs/LICENSING.md).
- [Stripe Checkout](https://docs.stripe.com/api/checkout/sessions/create), 100-credit packs and [customer portal](https://docs.stripe.com/api/customer_portal/sessions/create) use server-selected prices, mapped customers and test credentials only. Signed webhooks schedule reconciliation. PostgreSQL persists outstanding work across restarts. The API retries every minute and checks accounts hourly. Ledger entries deduplicate by invoice or payment intent. Refunds and disputes require operator review.
- Migration 0007_managed adds customer mappings, consent and monthly usage. Tenant controls include verified email, membership checks, member-only API keys, server-side job parameters, batch and active-job caps, shared rate limits, free grants and usage reporting. Workspace switching reloads client state.
- Optional chat and extraction use the existing pinned HTTPS transport with explicit workspace approval for one origin. PostgreSQL counters reserve attempts before send. Transaction locks bound concurrent calls across processes. Attempts include failures and probes. This limits requests, not invoiced dollars. AI stays off by default.

## Consolidated local gate

| Stage | Current evidence |
| --- | --- |
| PostgreSQL and pgvector | 26 passed in 2.829 s including migration and isolation. |
| Managed ARQ with real Valkey and PostgreSQL | 6 passed in 26.685 s including duplicate delivery, crash recovery, cancellation and accounting. |
| Managed tests | 8 passed in 1.291 s. Covered admission races, signature and replay checks, checkout, portal, outage recovery, isolation, consent, limits and revocation. Stripe REST responses, identity claims and inference transport were simulated. |
| API, workers, billing, security, chat and inference regressions | 113 passed in 12.814 s. Total across four Python stages was 153 with no skips. |
| Recovery | Restored a PostgreSQL custom dump into a second empty disposable database in one transaction. Four account rows, three usage rows, aggregate balance 508, twelve ledger rows totaling 498 and one subscription matched. The worker fixture seeded ten credits outside the ledger. |
| Configuration and web | Managed configuration and startup validation passed with synthetic values. Both self-host Compose profiles validated. The first web stage identified a nullable workspace in onboarding. After guarding it, the resumed stage passed TypeScript, five Node tests and a clean-directory standalone Next.js production build with a fixture Clerk key. Next.js warned about the deprecated middleware convention. |

The gate reused existing unittest modules, Docker services with temporary storage, Compose config and web scripts. It was scoped to production paths. No full managed stack, browser acceptance, live AI or external provider test was performed. Prior self-host installation and browser evidence remains historical.

## Operating requirements and remaining gates

Use a dedicated project, operator-controlled secrets, a trusted TLS edge, approved discovery providers and an accessible exact source archive. For a private single-host trial, budget **$58–78/month** using [DigitalOcean’s 4 vCPU, 8 GiB example at $48/month](https://www.digitalocean.com/pricing/droplets) plus an estimated $10–30 for off-host backups and monitoring. This is a planning estimate without redundancy, taxes, egress overages, identity, payment, data-provider or model charges. Production sizing needs load measurements.

1. Verify Clerk signup, invitation, tenant switching and revocation, Stripe sandbox checkout, renewal, failed payment, cancellation, dispute and webhook retries with real provider configurations. Check the pinned API version, price IDs and portal rules. Benchmark history scans. Live keys are rejected.
2. Validate managed ingress, rate limits, alert delivery, key rotation and offboarding. Rehearse coordinated PostgreSQL, Valkey and artifact recovery, including pending jobs. Test sustained multi-tenant load and worker failure. Only database recovery and isolated process recovery have current evidence.
3. Before enabling optional remote AI, verify the provider’s data handling, enforce provider spending caps and exercise revocation and concurrency under load. Keep it disabled otherwise.
4. Verify anonymous download of the exact deployed AGPL source, preserve notices and clear any separate binary redistribution. Obtain explicit release and live-payment authorization.

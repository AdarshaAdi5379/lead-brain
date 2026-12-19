# Lead-Brain Production Deployment & Hardening Runbook

**Phase 4 development only:** [Crawl4AI integration](../PHASE4_CRAWL4AI_INTEGRATION.md) documents the user-approved layered browser containment decision, optional image/overlay, actual execution and gates. That approval supersedes the earlier pending-alternative NO-GO for controlled development, and does not authorize production deployment. Do not deploy fixture overlays or source mounts.

**Phase 3.2 acceptance:** run `.venv/bin/python scripts/verify_phase32.py` against the isolated test database. Read [browser security results and limits](../PHASE32_BROWSER_SECURITY.md) before enabling future engines. Real DNS tests are implemented; CDP decompression monitoring is measured containment, not an exact decoded-byte ceiling. Phase 4 remains NO-GO pending explicit acceptance review.

**Phase 3.1 gate:** `docker-compose.saas.yml` uses a networkless crawler and separate egress gateway. `CRAWLER_INTERNAL_TOKEN` is required. Sandboxed Chromium now starts with the versioned seccomp profile, Bookworm base and 256-PID cap; no host policy change is needed on the tested host. Read [sandbox compatibility and verification](../docs/PHASE31_SANDBOX.md) and the final acceptance status in `bug.md` before deployment. Set `CRAWLER_SERVICE_ENGINE=http` for explicit HTTP-only operation. `docker-compose.crawler-test.yml` is a diagnostic fixture, not a production override.

## 1. Cost-Optimal Production Topology

| Component | Recommended Host | Artifact / Entrypoint | Notes |
| :--- | :--- | :--- | :--- |
| **Web Frontend (`web/`)** | Vercel or Cloudflare Workers/Pages | [web/vercel.json](../web/vercel.json) / [Dockerfile.web](../deploy/Dockerfile.web) | CDN edge SSR, BFF cookie proxy, Clerk session middleware |
| **PostgreSQL + `pgvector`** | Neon or Supabase (PostgreSQL 16+) | `alembic upgrade head` | Composite tenant keys, HNSW `VECTOR(384)`, GIN `tsvector` |
| **Redis** | Upstash or self-hosted Redis | `REDIS_URL=rediss://...` | ARQ queue + live job SSE Pub/Sub fanout |
| **FastAPI Backend (`api/`)** | Fly.io / Railway / Hetzner Docker | [Dockerfile.api](../deploy/Dockerfile.api) / [fly.api.toml](../deploy/fly.api.toml) | Lightweight stateless container (no Chromium) |
| **ARQ Crawl Workers (`workers/`)** | Fly.io / Railway / Hetzner Docker | [Dockerfile.worker](../deploy/Dockerfile.worker) / [fly.worker.toml](../deploy/fly.worker.toml) | Fixed-RAM container (`>= 2 GB`, bounded browser concurrency) |
| **Object Storage** | Cloudflare R2 (zero egress) | `ARTIFACT_STORE_BACKEND=r2` | SigV4 presigned GET URLs (`900s` TTL) |
| **Observability** | Sentry + structured JSON stdout | `SENTRY_DSN`, `NEXT_PUBLIC_SENTRY_DSN` | Secret-scrubbed error capture + `workspace_id` / `job_id` / `token_cost_usd` logs |

## 2. Quick Local SaaS Stack (Docker Compose)

1. Copy [.env.saas.example](../.env.saas.example) to `.env.saas` and set secrets.
2. Validate and launch:
   ```bash
   docker compose --env-file .env.saas -f docker-compose.saas.yml up --build
   ```
3. Verify API liveness and database/Redis readiness:
   ```bash
   curl -fsS http://127.0.0.1:8000/health
   curl -fsS http://127.0.0.1:8000/ready
   ```

## 3. Production Security Checklist

Before setting `ENVIRONMENT=production`:
- Set `AUTH_JWKS_URL` (Clerk RS256 JWKS) or a 32+ character `AUTH_JWT_SECRET`, plus `ARTIFACT_SIGNING_SECRET`.
- Set `API_CORS_ORIGINS` strictly to `https://` origin(s) — wildcard `*` is rejected by `validate_cors_origins()`.
- Leave `API_STRICT_ORIGIN_CHECK=1` (blocks cross-site state-changing requests via `Origin` / `Referer` verification) and `API_ENABLE_HSTS=1`.
- Set `BILLING_WEBHOOK_SECRET` (required for Stripe/Polar HMAC verification).
- Configure Cloudflare R2 bucket CORS to allow `GET` requests from `NEXT_PUBLIC_APP_URL` only, with object lifecycle rules for temporary CSV exports (e.g. 7-day expiry).
- Tune `API_AUTH_RATE_LIMIT_REQUESTS` (`60/min` per IP), `API_JOB_RATE_LIMIT_REQUESTS` (`20/min` per workspace), and `API_WEBHOOK_RATE_LIMIT_REQUESTS` (`120/min` per IP).

## 4. Packaging Desktop (Tauri v2) & Mobile (Capacitor)

See [deploy/PACKAGING.md](../deploy/PACKAGING.md).

# Lead-Brain Release Notes — v1.1.0 (Self-Hosted Source-Only Release Candidate)

**Date:** 2026-12-22
**License:** AGPL-3.0-only for Lead-Brain-owned code (see [LICENSE](LICENSE), [NOTICE](NOTICE), and [docs/LICENSING.md](docs/LICENSING.md))
**Scope:** Self-hosted source-only distribution (`./leadbrain`). Managed SaaS and live payments remain **NO-GO**. Prebuilt container images and binaries are deferred.

## Highlights

- **Universal tasks & scheduled workflows (Phases 1–6):** durable document acquisition, bounded subprocess extraction (HTML, JSON-LD, XML, tables, CSV, PDF up to 20 pages), versioned workspace datasets and exports (CSV, JSON, JSONL, Markdown, report, raw ZIP), lexical content search, task planning/clarification, research reports, and scheduled recurring workflows. Requires Alembic head `0012_workflows`.
- **Search reliability (Stage 1):** workspace-scoped persistent search caching, bounded daily provider allowances, fallback diagnostics, partial SearXNG result retention (`yahoo`, `bing`), robots-aware verification, and optional Brave/Tavily adapters (`BRAVE_STORAGE_ALLOWED=1` required before Brave stores results).
- **Browser lifecycle & endurance hardening (Stage 2):** bounded browser admission, scheduled in-process recycling (`context_limit`) with fresh sandbox preflight, draining, and pre-send socket wait across scheduled container restarts (`CRAWLER_BROWSER_LIFETIME_S`). Verified over a 2-hour isolated fixture endurance run (`720/720` renders, `36/36` negative controls, `0` errors, `5` clean restarts, peak `450.9 MiB`, `0` OOM, `0` orphan Chrome).
- **Task privacy & optional local AI (Stage 3):** workspace-level `access` control (`offline`, `direct`, `providers`), atomic partial updates to `PATCH /api/v1/task-settings`, opt-in task assistance (`ai_mode`: `disabled` by default, optional local CPU Ollama `qwen2.5:0.5b` separate from chat/legacy/browser agents), and UTC daily reservation caps (`ai_daily`).
- **Release hardening (Stage 4):** hashed `pip 26.3.1` bootstrap (`deploy/pip-bootstrap.txt`) fixing 6 installer advisories, `pip` removed from the `egress` runtime image, updated pinned base image digests (`python:3.12-slim-trixie`, `python:3.12-slim-bookworm`, `valkey:8.1-alpine`, `node:22-alpine` with `busybox>=1.38.0-r13`), logger preservation in `migrations/env.py`, and restricted Pillow screenshot decoding (`PNG`/`JPEG`/`WEBP` with pixel cap) in `src/visual/`.

## Installation & Upgrade

- **Fresh self-host install:** unpack the source archive, run `./leadbrain install light` (default HTTP crawler) or `./leadbrain install full` (sandboxed Chromium), then `./leadbrain password` and open `http://127.0.0.1:3000/login`. See [README.md](README.md#run-the-dashboard-on-your-computer).
- **Upgrading from an existing Valkey installation:** back up first, preserve `.selfhost/`, replace the source files, and run `./leadbrain update`. Migrations upgrade automatically to `0012_workflows`. Keep API, worker, and web revisions aligned.
- **Upgrading from Redis 7.4.12:** do **not** attach Redis 7.4 volumes directly to Valkey 8.1. Follow [README.md#upgrading-from-redis-7412](README.md#upgrading-from-redis-7412) (`./leadbrain restore DIRECTORY --from-redis`).
- **Rollback:** stop the stack, restore the matching prior source, images, `.selfhost/config`, and preserved volumes (or restore a verified backup directory with `./leadbrain restore DIRECTORY`). Never downgrade a live PostgreSQL database in place.

## Dependency & Licensing Changes

Refreshed inventory in [docs/phase11-dependencies.tsv](docs/phase11-dependencies.tsv) (`2026-12-22`): `333` Python occurrences across five environments and `170` unchanged web entries.

- Added `duckdb 2.0.1` (`MIT`) to the self-hosted `app` lockfile for bounded Overture GeoParquet discovery.
- Added `pypdf 7.3.1` (`BSD-3-Clause`) to `requirements.txt`, `requirements-api.txt`, and `requirements-selfhost.lock.txt` for PDF extraction.
- Upgraded build-time `pip` from `25.0.1` to `26.3.1` (`MIT`) via hashed bootstrap `deploy/pip-bootstrap.txt`; removed `pip` from the `egress` runtime image.
- Preserved notices for AGPL-3.0-only, Crawl4AI 0.9.6 (`NOTICE.crawl4ai`), Playwright seccomp adaptation (`NOTICE`), Valkey 8.1.13 (`BSD-3-Clause`), and optional Browser Use 0.11.13 (`MIT`).

## Known Limitations & Residual Security Risks

- **Pillow `13.0.0` (`CVE-2026-137940`, `GHSA-rr9w-vmjp-9cg9`):** no upstream fix listed at release time. The vulnerability affects `PIL.ImageMath` integer divide/modulo on signed 32-bit mode-`I` images (e.g., crafted TIFF). Lead-Brain never imports or calls `ImageMath`, and `src/visual/` now restricts `Image.open()` to `PNG`, `JPEG`, and `WEBP` with a 30 MP pixel cap.
- **PostgreSQL container OS advisories (`pgvector/pgvector:pg16`):** `14` Debian bookworm package matches have newer versions (`glibc`, `libzstd`, `pam`, `shadow`, `util-linux`, `zlib`, all Debian `not yet assigned` urgency) plus `334` open advisories (`191 not yet assigned`, `142 unimportant`, `1 low`). The newer upstream `pg16` tag retained those OS packages while bumping `pgvector` from `0.8.7` to `1.0.0`, so the pin was retained. Exposure is reduced by running PostgreSQL exclusively on the internal `backend` network with zero published ports, password auth, and no shell/PAM login path. Re-evaluate when upstream publishes updated bookworm layers matching `pgvector 0.8.x`.
- **Docker/OS base packages:** `app`, `crawler-browser`, `egress`, `web`, and `redis` had `0` newer Debian/Alpine security fixes listed at audit time; Chromium internals, optional model/search images, and native packaging are outside the scanned scope.
- **External providers & storage rights:** public Nominatim is rate-limited; search fallback can share queries with configured engines; Brave requires explicit `BRAVE_STORAGE_ALLOWED=1`. Data © OpenStreetMap contributors (ODbL) and Overture Maps contributors retain their own terms.
- **Managed SaaS & cloud AI:** private beta and public SaaS production remain **NO-GO** pending real Clerk/Stripe sandbox acceptance, coordinated recovery rehearsal, alerting, source-offer verification, load testing, and authorized cloud inference testing.
- **Extraction limits:** PDF extraction supports up to 20 pages without OCR; encrypted PDFs are unsupported. Offline `access` mode governs universal tasks and workflows, not all host traffic.

# AGENTS.md

**Current handoff**

The local full profile now runs search, browser recovery and task privacy Stages 1–3. Keep AI off by default. The optional local Ollama task model is separate from chat and browser agents. See [session notes](session.md) and [task privacy](docs/UNIVERSAL_TASKS.md#task-privacy-and-assistance). The two-hour browser test stopped early. Cloud inference has not been authorized or verified.

Phase 12 managed SaaS is implemented for private testing. **Production and live payments remain NO-GO.** See [Phase 12 results](PHASE12_MANAGED_SAAS.md) and [operations](docs/MANAGED.md). The next task is private acceptance with real Clerk and Stripe sandbox configuration, followed by load, recovery and source-offer verification. No purchase, publication, live processing, public deployment or commit is authorized. Preserve modified and untracked work.

Universal task Phases 1–3 are also implemented in the existing PostgreSQL/ARQ/API path. Phase 3 adds workspace datasets and exports with migration 0010. See [task contracts, extraction formats, limits and API examples](docs/UNIVERSAL_TASKS.md). Apply migrations and update API/worker images together. Its 21 focused tests used a disposable PostgreSQL database and controlled document payloads. Live crawling and ARQ transport were not revalidated for Phase 3.

The managed overlay uses PostgreSQL migration 0007_managed, Valkey, ARQ, the existing isolated crawler and the Clerk dashboard. Stripe accepts test keys only. Workspace AI requires explicit consent and shared budgets. Keep managed credentials and volumes separate from the local Python and single-owner self-host paths. The scoped gate passed 153 Python tests, five web tests, TypeScript, a staged production web build, configuration and database restore checks. External services were simulated. The Phase 11 source-only GO applies to its original archive.

See [Phase 11 results](PHASE11_RELEASE_READINESS.md) and [licensing](docs/LICENSING.md). Six isolated ARQ tests, cache and event probes, synthetic queue conversion and package checks passed. Valkey 8.1.13 retains the Redis protocol. Never attach Redis 7.4 volumes directly. Follow the [upgrade procedure](README.md#upgrading-from-redis-7412). The earlier 1,256-test run with 21 skips, clean installation and fresh Chromium build predate Valkey. AI stays disabled by default. Keep the Actor roadmap separate.

Read the current session and project context, bug.md and the Phase 9–11 reports before working on these paths.

The late-November Phase 21 commits concern the Apify Actor/discovery product roadmap (filters, OSM/Nominatim fallback, actor assets and screenshots). That is separate from the numbered SaaS/self-hosted Phase 9–11 sequence and does not imply SaaS Phase 21. Keep the two roadmaps distinct.

The two independently runnable paths are the original local Python/SQLite/Streamlit workflow, and the self-hosted single-owner Docker distribution (`./leadbrain`) using the web UI, API, PostgreSQL, Valkey/ARQ worker, isolated crawler/egress gateway, and persistent artifacts. The Docker distribution defaults to the light HTTP profile; full enables sandboxed Chromium. Search, exports, billing/job services and AI/crawler integrations are optional or profile/configuration dependent. See README and Phase 10 report for supported operation and limits. Do not describe the repo only as the older CSV → SQLite pipeline.

**Bug tracker:** `bug.md` at repo root — the full audit backlog (severity, file:line, repro, fix). Check it before touching pipeline/storage/engine code; keep it current when you fix something.

## Local Python workflow commands

These commands target the developer SQLite/Streamlit path. The supported self-hosted install/update/backup workflow is documented in README and `PHASE10_SELF_HOSTED_DISTRIBUTION.md`; do not substitute local database commands for the Docker deployment workflow.

- Tests: `.venv/bin/python -m unittest discover -s tests` (stdlib `unittest`, no pytest). Single file: `.venv/bin/python -m unittest tests.test_scoring_dimensions`.
- No linters, formatters, or type checkers are configured. Verification = full test suite + `.venv/bin/python -m compileall -q main.py dashboard.py src` + a smoke run.
- Offline smoke (no API key, no crawl): `.venv/bin/python main.py --input business_urls.sample.csv --limit 3 --no-crawl --log-file none`
- Init/migrate DB: `.venv/bin/python -m src.storage.init_db`
- Dashboard: `streamlit run dashboard.py`
- Playwright (needed for browser-backed local fetching): `python -m playwright install --with-deps chromium`. For isolated/self-hosted crawling and profile requirements, follow the Compose deployment documentation.
- Search: the engine defaults to a stdlib hash embedder + SQLite store — zero extra deps. `requirements-search.txt` (sentence-transformers, chromadb) is optional; opt in via `.env` `SEARCH_EMBEDDER=sentence` / `SEARCH_VECTOR_STORE=chroma` ("auto" enables them when importable). Indexing runs at the end of every pipeline run — skip with `--no-index`, force a rebuild with `--rebuild-index`.

## Architecture

- The local Python/SQLite/Streamlit path remains available for development and single-user use. Its `main.py` pipeline and dashboard are not the whole product architecture.
- The self-hosted path is installed with `./leadbrain` and orchestrated by `compose.yaml`; the web app and API use PostgreSQL, Valkey/ARQ workers, isolated crawler/egress services, and persistent artifacts. The light HTTP and full browser profiles have different runtime capabilities; consult the Phase 10 report before changing deployment behavior.
- Storage/repository boundaries are shared by pipeline and API services. Business identity is a stable business ID scoped to the workspace, not a unique website URL. Field-level observations are resolved for publication; consumers use the published intelligence projections. Preserve transaction, retry, recovery, billing and workspace boundaries when changing publication code.
- Crawler engines and AI providers are optional/configurable. Browser Use is a restricted candidate task capability, not the default crawler. Never weaken URL admission, destination validation, browser isolation, inference transport, or artifact authorization as a side effect of feature work.
- The Apify Actor/discovery code (`src/apify_entry.py`, `src/discovery/`) is a separate product surface and roadmap. Its Phase 21 commits are not SaaS Phase 21.
- Treat detailed lower-level notes in older reports and `bug.md` as checkpoint-specific. Check current source and the report for the component being changed; do not copy stale URL-keyed SQLite or legacy-only assumptions into new code.

## DB conventions

- SQLite remains the local workflow store; PostgreSQL/Alembic is used by the self-hosted distribution. Follow the repository/repository-factory path and the relevant migration conventions for the store being changed.
- Preserve stable business IDs, workspace scoping, existing foreign keys and historical data. Website URLs are mutable lookup attributes and can be shared by branches; ambiguous URL lookups must not select or merge a lead silently.
- Phase 9 publication resolves observations before scoring and materializes derived records transactionally. Partial/failed reruns retain prior publication; a successful complete result can clear stale derived rows. Refer to `PHASE9_BUSINESS_INTELLIGENCE.md` before editing identity/evidence/publication.
- Derived output and artifacts should be linked through persisted lead/business identity, not by reconstructing identity from the seed URL. Keep SQLite and PostgreSQL behavior aligned where both are supported.

## Repo conventions

- Commit style: `feat(<area>): ...` (see recent Git history); keep user-requested commit wording verbatim.
- Never commit generated/private files: `data/`, `exports/`, `logs/`, `.env`, `business_urls.csv` (all gitignored). Exception: `src/fingerprinting/data/` ships in the repo (`.gitignore` un-hides it) — the fingerprint catalog is code.
- Python source files follow the future-annotations convention where applicable; web assets and non-Python files have their own conventions.
- AI providers and transports are configuration-dependent. Follow `src/llm/` and `src/chat/` boundaries; do not assume a provider, API key, remote endpoint, or model is enabled by default.
- Tests use stdlib `unittest`. Offline unit tests should not require network, browser startup, API keys, or external services. Integration tests may be gated and require the documented disposable PostgreSQL/Redis/Docker/local-model setup; check the test/report before running.
- Weekly CI exists (`.github/workflows/weekly.yml`) — runs the full pipeline with `business_urls.csv`; not part of the local dev loop.

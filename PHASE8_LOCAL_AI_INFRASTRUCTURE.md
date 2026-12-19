# Phase 8 — AI infrastructure status

## Single-user remote inference continuation

The authorized scope is now the single-user self-hosted edition. Local SQLite
pipeline and chat entry points can send inference data to an HTTPS endpoint
only after explicit operator consent and exact-origin allowlisting. Each remote
request re-resolves DNS, rejects mixed unauthorized answers, dials a validated
IP, verifies the TLS certificate and hostname, disables proxies and rejects
redirects. Exact private IPs may be authorized separately; loopback, link-local,
reserved and metadata destinations remain prohibited on this remote path.
Loopback Ollama remains supported. AI-free execution remains the default.

`AI_MAX_REQUESTS`, `AI_MAX_CONCURRENCY` and `AI_MAX_REQUEST_SECONDS` provide
basic per-process request, concurrency and socket timeout limits. They include
probes and retries, reset on restart, and are not durable spending or token
quotas. DNS resolution and slow streaming do not have a strict total deadline.
Browser-agent inference remains loopback-only with its existing task budgets.
SaaS remote calls remain denied because SaaS execution does not enter the
single-user context. Multi-tenant consent and distributed inference budgets are
deferred to Phase 12; production remains NO-GO. Local forwarding proxies can
send data elsewhere outside the application's visibility.

Actual verification: 101 focused tests passed, including a real controlled
local TLS fixture through SQLite crawl, extraction and SQLite chat, Ollama
OpenAI-compatible transport, DNS changes, hostname verification, revoked
consent, redirects and process budgets. Test-only DNS/public-address patches
allow a loopback fixture; they do not alter production policy. A separate SaaS
API chat test passed and showed no DNS lookup despite local consent being set.
An API/worker/pipeline suite ran 44 tests: 43 passed, one skipped because
`TEST_DATABASE_URL` was not configured. These tests do not prove real provider
model quality or production readiness. No model weights or paid inference were
used. Configuration details are in README.md.

## Latest continuation: structured grounding and offline embeddings

- Extraction rejects unsupported fields and non-string identity/contact fields instead of coercing objects or lists into strings; `extraction_success` must be a boolean when present. Identity and email candidates must match complete tokens in the source, not substrings of longer names or email addresses. This remains a conservative source-presence check, not verified business identity or field-level provenance.
- Synthesized chat answers containing additional written quantities or common Unicode fractions fall back to deterministic summaries. This heuristic does not prove all numerical or other claims are grounded.
- The optional sentence-transformers backend loads only locally available model files with remote model code disabled, including on its fallback path. This changes behavior for installations that previously relied on automatic model downloads; the hash default is unchanged. Older sentence-transformers versions that lack these constructor options may no longer load.
- The affected offline suites passed **111** and **86** tests, respectively, with overlap between suites. Scoped compilation and tracked whitespace checks passed. The optional embedding test uses a controlled constructor fixture; it does not establish compatibility with every installed sentence-transformers version. No model, paid inference, remote inference or final integration gate was run.
- **Phase 8 remains incomplete; Phase 9 and production remain NO-GO.** Workspace-scoped consent and revocation, authorized destination-pinned remote inference, shared durable budgets and cross-worker concurrency, complete claim grounding and the final integration gate remain outstanding. The current loopback-only boundary remains active. Actual worker, API and cancellation-aware agent paths need trusted workspace and task context before remote inference can be enabled without bypassing those controls.

## Latest continuation: fail-closed inference boundary

- `src/llm/trusted_transport.py` now admits only local loopback destinations, rewrites `localhost` to `127.0.0.1`, disables ambient proxies and redirects, and bounds JSON response reads to 1 MiB. Cloud provider identifiers are denied even when configured with a loopback proxy. Extraction, chat and visual calls use this boundary; the specialized Browser Use client applies the same local destination validation while retaining its cancellation-aware transport. Remote inference is intentionally disabled until workspace consent, destination pinning and durable accounting are implemented. This is a compatibility change for previously configured remote and cloud providers.
- Controlled tests verify denial before connecting, cloud-provider denial through a loopback proxy, bounded response reads and a real local HTTP redirect that did not forward a request body or authorization header. The expanded affected suite passed **162 tests** (`/tmp/lead-phase8-enforcement-expanded.log`); the later response-limit focused suite passed **110 tests** (`/tmp/lead-phase8-boundary-final2.log`). Some legacy provider tests mock the new boundary to preserve retry semantics; they do not prove external access is authorized. Real sandboxed browser tests for prohibited actions and cancellation/workspace context passed **2 tests** (`/tmp/lead-phase8-agent-security-integration.log`) using scripted model responses and cached images. Real PostgreSQL/Redis ARQ tests for AI-free publication and provider-failure recovery passed **2 tests** (`/tmp/lead-phase8-boundary-arq.log`). An existing local Ollama service responded to a health probe through the boundary; no model was loaded or downloaded by that probe.
- The first test-container startup failed because its test token was too short; rerunning with a valid-length token succeeded. Test crawler, egress and Redis containers were removed afterward. Compilation and whitespace checks passed.
- **Phase 8 remains incomplete; Phase 9 and production remain NO-GO.** Workspace-scoped consent and revocation, authorized destination-pinned remote inference, shared durable budgets and cross-worker concurrency, and complete grounding remain unimplemented. The current boundary is a restrictive interim safeguard, not an implementation of those requirements. Optional embedding libraries are outside this network boundary and may access model repositories when explicitly selected. The optional Ollama container itself was not started because its image was not cached. The final Phase 8 integration gate was not run because the mandatory requirements remain open.

## Latest continuation: not complete

The current continuation inspected the actual extraction, chat, visual and agent paths. An initial shared-provider consent prototype was removed after focused tests exposed incompatible legacy paths and showed that visual and direct transport calls would bypass the proposed boundary. It was not left enabled or represented as a security control. Workspace-scoped consent and revocation, pinned remote transport, durable shared budgets and cross-worker concurrency remain unimplemented.

After removing the prototype, **130 affected extraction, provider, chat, API, agent and AI-free SQLite tests passed** (`/tmp/lead-phase8-continuation-reverified.log`); compilation and tracked whitespace checks passed. The optional Ollama Compose configuration validated, but its image is not locally cached, so the container was not started and no image or model weights were downloaded. The final integration gate was not run because the required implementation is incomplete. Phase 9 and production remain **NO-GO**.

## Latest implementation continuation

- Optional CPU-only Ollama deployment: `docker-compose.ollama.yml` uses the official `ollama/ollama:0.18.3` image, a `local-ai` profile, a persistent model volume, loopback-only host binding, and configurable CPU/memory limits. `docker compose -f docker-compose.ollama.yml --profile local-ai up -d` starts it; model installation remains an explicit `docker compose -f docker-compose.ollama.yml --profile local-ai exec ollama ollama pull MODEL` operation. `docker compose ... config -q` passed and the official image manifest was inspected without pulling the image or model weights. Container startup, resource limits, GPU support, and inference through this container were not tested. Image and model storage consume disk and compute resources.
- Structured extraction now keeps a model-proposed name, phone or email only when the source text contains matching evidence and retains the actual fetched URL. Model-proposed technology, complexity and load-speed values become unknown; deterministic fingerprinting remains available. These checks are conservative and do not establish business identity or field-level provenance.
- Exact unfiltered “how many leads?” questions now use SQLite's full lead count locally and the existing workspace-scoped repository count in the SaaS API; no model is called. This does not implement filtered counts, averages, percentages or rankings.
- Targeted extraction, provider, chat, API, agent and AI-free SQLite regression suite: **130 tests passed** (`/tmp/lead-phase8-continuation-final.log`). Compilation, tracked whitespace and Compose syntax checks passed. No paid inference, model weights or container image were downloaded.
- Phase 8 remains **incomplete; Phase 9 and production are NO-GO**. Workspace-scoped consent and revocation, safe remote inference transport and DNS pinning, shared durable budgets and cross-worker concurrency, complete structured/numeric grounding and the final integration gate remain outstanding. Current remote inference must not be treated as satisfying these security requirements. No final Phase 8 gate was run because the required implementation remains incomplete.

**Incomplete. Phase 9: NO-GO. Production: NO-GO.**

## Verified work

- Phase 8.1 provides default AI-free extraction, hash embeddings, retrieval chat, optional provider interfaces, and deterministic fallback. Its earlier integration evidence is recorded in `PHASE81_AI_PROVIDER_FOUNDATION.md`.
- Phase 8.2 fixed cross-provider credential fallback and removed provider response bodies from extraction error messages. Agent inference is temporarily restricted to literal loopback. Details and limitations are recorded in `PHASE82_REMOTE_CLOUD_AI.md`.
- This continuation answers the exact question “how many retrieved leads?” deterministically, scoped to the returned result set rather than the full database. Other numerical questions are not implemented as database aggregates. Chat HTTP errors now omit server response bodies, preventing those bodies from being included in chat exception messages.
- Targeted regression: **82 tests passed** (`/tmp/lead-phase8-final-targeted.log`), covering affected chat, credential, agent and AI-free SQLite paths. Scoped compilation and whitespace checks passed. The new deterministic-count and chat-error tests were first run against the prior behavior and failed as expected.

## Required work outstanding

- Workspace/provider/model/task-scoped external-data consent and revocation are not implemented. Extraction, visual and chat transports need a shared, enforceable authorization boundary, including background workers and every retry.
- Remote endpoint policy, connection-level DNS pinning, secure redirects and SSRF protections for inference are not implemented. Existing agent inference is limited to literal loopback; explicitly authorized remote agents are not supported.
- Shared durable inference budgets, cross-worker concurrency and rate-limit accounting are not implemented. Data minimization and credential isolation across all outbound paths need further work.
- Full structured-output evidence validation, database-wide counts/averages/rankings and complete numerical grounding remain unimplemented. The retrieved-set count is deliberately narrow.
- Optional Docker Ollama deployment and hardware-aware resource scheduling are not implemented. Hash embedding remains the default.
- No final Phase 8 integration gate was run. Previous Phase 8.1 gate results are historical and do not verify the current Phase 8 work. No paid inference or model download was performed.

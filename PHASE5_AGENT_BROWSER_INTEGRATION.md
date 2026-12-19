# Phase 5: restricted local agent browser integration

Completed 2026-12-09. **GO for a separately authorized Phase 6 controlled-development task; NO-GO for production.** No public deployment occurred. Stop after Phase 5.

## Software decision

Browser Use 1.0.12 (current stable at review) was rejected: `agent/loop.py` always registers a Python REPL, and its tool documentation says built-in Python cannot be excluded. Its model-facing prompt permits Python, subprocess and raw CDP. This violates the requested action boundary.

The optional image instead pins actual **Browser Use 0.11.13**, MIT licensed, and retains **Crawl4AI 0.9.6**, **Patchright 1.64.4**, **Playwright 1.65.3** and existing **Chromium 156.0.8078.4** on Python **3.12.16 / Bookworm**. Browser Use's real `Agent.get_model_output` and real action registry execute. Lead-Brain coordinates a restricted loop; upstream `Agent.run`, browser lifecycle, broad controller, Python agent, cloud, skills and filesystem actions are not invoked. This is intentionally narrower than the upstream general-purpose agent.

Sources: [current release](https://github.com/browser-use/browser-use/releases/tag/1.0.12), [selected release](https://github.com/browser-use/browser-use/releases/tag/0.11.13), [official source](https://github.com/browser-use/browser-use), [documentation](https://docs.browser-use.com/). The published `allowed_domains` advisory GHSA-x39x-9qw5-ghrf affects <=0.1.44 and was fixed in 0.1.45; this integration independently enforces origin, URL and destination restrictions.

`requirements-agent-browser.lock.txt` records the actual combined optional dependency set (148 packages). The 0.13.14 evaluation was rejected after its exact AnyIO/MCP/Pillow/pypdf pins matched published advisories. The 0.11.13 dependency ranges permit patched AnyIO 4.16.0, MCP 2.3.0, Pillow 13.0.0 and pypdf 7.3.1 without an upstream source or metadata fork. Upstream also omits its imported `pydantic-settings` runtime dependency; 2.15.0 is explicitly installed and image builds verify `from browser_use import Agent`. `pip check` passed, and the exact final set returned no OSV matches. The full rejected/selected review is saved in `docs/phase5-dependency-review.json`; absence of a match is not proof of safety. The standalone Crawl4AI image and its lock remain unchanged.

The MIT copyright/license is retained in `docs/licenses/Browser-Use-0.11.13-LICENSE.txt` and `/opt/Browser-Use-LICENSE.txt` in the image. Crawl4AI's existing Apache/attribution notices are inherited. Exact Python/package versions and available license metadata are archived in `docs/phase5-installed-software.json`; missing metadata is not treated as a completed transitive redistribution audit. The local Qwen2.5 1.5B model is Apache-2.0 ([official model card](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct), [Ollama model details](https://ollama.com/library/qwen2.5:1.5b)). No model is baked into the image or fetched at crawler startup.

## Boundary and task contract

The optional `docker-compose.agent-browser.yml` inherits the existing networkless, non-root, read-only, seccomp, sandbox, 1536 MiB / 256 PID / 1.5 CPU boundary. It installs no second browser and exposes no ports or CDP endpoint. Telemetry/version checking are disabled. Existing egress, TLS validation, decoded monitoring and hard containment remain; the accepted development-only decompression limitation has not changed.

Tasks are enumerated contact, services, contact pathways, internal pages and missing-observation collection. No arbitrary autonomous instructions, customer JS, endpoint, model, proxy, profile or browser arguments are accepted. Browser Use receives a replacement registry containing one constrained action, whose arguments are an action enum and an observed element index. It cannot express Python, JS, shell, CDP, uploads, forms, authentication, purchases or messaging. Only fresh contexts are used.

Missing-observation requests have an enumerated `observation_key`: email (default), phone, services, opening hours, address or contact pathway. Workspace ID is trusted caller context, not a tenant authorization credential. There is no public agent endpoint and no way to select or reuse another task's browser session.

Model requests travel over the authenticated Unix RPC to the trusted caller, which invokes an operator-configured Ollama/OpenAI-compatible server. The networkless browser gains no inference-network route. The fixed model prompt/schema, message size, action count, model calls, tokens and deadline are checked outside the model. No cloud account or paid API is required. A host CLI can use a read/write-only `docker exec` relay to the same authenticated socket without exposing ports.

All outputs are evidence-backed **candidates**, with `publication_eligible=false`. Failed/partial tasks return no evidence. Deterministic contact validation uses the existing extractor in the trusted caller. This phase adds no direct database writes, automatic routing or new credit charges; accepted candidates require a later explicit evidence/publication workflow.

The networkless crawler cannot resolve external DNS directly. Agent admission therefore performs URL syntax/literal-address checks, as appropriate for this boundary; the existing browser request guard and **mandatory gateway** validate every real destination, and the gateway connects to its validated IP. No cached admission decision is treated as authorization. A fixture-only Python DNS bootstrap used during initial development was removed after it masked the strict-prevalidation compatibility problem. Final service tests use the actual production entry point and only the pre-existing gateway fixture policy. A failed/missing gateway fails closed.

## Allowed interaction surface

The model can select `expand`, `navigate`, `scroll`, `read`, `screenshot` or `finish`, plus an integer in 0–49. It supplies no code, URL, selector, text input or file path. Normal local inference constrains the JSON schema further to currently observed choices; this improves small-model reliability and is not the security boundary. The actual action executor independently checks every verb/index and rechecks live DOM attributes before acting.

Only visible disclosure summaries, collapsed ARIA buttons and service tabs outside forms can be expanded. Navigation uses observed, same-origin, query-free links and excludes known authentication/mutation paths. No new tab, cross-origin navigation or unapproved main-frame redirect is admitted. Ordinary GET/HEAD same-origin subresources can load through the existing guard and gateway; non-GET requests, form navigation, WebSockets, service workers and downloads are blocked/cancelled. Fixed developer scripts read text/HTML, roles/ARIA labels and scroll state; no model-supplied JavaScript executes. Form submission prevention is also installed defensively.

Website JavaScript remains untrusted. It can change its own DOM and handlers, and GET endpoints can have server-defined side effects. These controls do not establish a universal semantic guarantee that an arbitrary website is read-only. Fresh anonymous contexts, narrow controls, blocked form/non-GET traffic and network isolation reduce the exposed surface. Model instructions alone are never used to authorize an action.

## Budgets and completion

| Limit | Default | Hard request ceiling |
|---|---:|---:|
| Actions | 6 | 12 |
| Model round trips | 6 | 12 |
| Total task time | 45 seconds | 45 seconds |
| Visited pages | 3 | 5 |
| Observed per-response encoded/decoded bytes | 1,000,000 | 1,000,000 |
| Aggregate observed navigation bytes | 4,000,000 | 4,000,000 |
| Cumulative extracted HTML characters | 40,000 | 80,000 |
| Screenshot output bytes | 500,000 | 500,000 |
| Provider-reported tokens | 24,000 | 48,000 |
| Retries | 0 | 0 |

Agent tasks are serialized by a service semaphore; each gets one fresh context and one page, within the existing browser semaphore. Deployment response/decode/navigation/HTML/deadline/screenshot limits can only tighten task limits. Screenshot viewport is at most 1280×720, further reduced by configured dimensions. The outer RPC deadline is 49 seconds, including queueing. An overloaded queued request fails rather than navigating indefinitely.

The trusted inference client fixes the provider/model/prompt/schema, caps input at 12,000 UTF-8 bytes, output at 256 generation tokens/128 KB HTTP JSON, context at 4096 tokens and each model request at 30 seconds. It reserves tokens conservatively before dispatch, uses provider usage afterward, disables ambient HTTP proxies and redirects, retains TLS verification, closes sockets on cancellation and never retries. A caller disconnect cancels the active task and closes its context; no SSE/history persistence is added for these manual candidate tasks. Interrupted inference may still incur provider work before the connection closes; exact interrupted usage is unavailable and is not invented.

Response completion is checked before keeping navigation evidence. A real misleading-length fixture also exposed Chromium returning an empty rendered page without a completion error; empty business pages are now rejected as incomplete. Resource violations, timeouts, denied access and failed/incomplete navigation retain no candidate evidence or screenshot. There is no conversion from an agent result to a production `CrawlResponse`; the registry capability explicitly rejects ordinary crawl execution. A test-only projection exists solely to reuse the established security corpus.

Page/context cleanup is shielded against competing cancellations before releasing its semaphore. A new regression cancels once during operation and again while closing a page, and verifies context/resource cleanup. Combined escaped-Unicode HTML and screenshot output is also capped at the RPC boundary; oversized results become a structured partial resource failure with no evidence/image.

## Local inference and measured usefulness

The tested path is **Ollama 0.18.3**, **Qwen2.5:1.5b**, 1.54B parameters, Q4_K_M, digest `65ec06548149b04c096a120e4a6da9d4017ea809c91734ea5631e89f96ddc57b`. The model download is 986,061,892 bytes. Host: Intel Core i5-12450H, 12 logical CPUs, about 16 GiB RAM, CPU inference with no GPU acceleration enabled. This is an executable development configuration, not a minimum-hardware certification. Allow RAM for the model, OS, browser, application and optional database; the image/model/build cache also require substantial disk space.

Real local-model tasks ran on expandable contacts, service tabs, a dynamic menu, lazy content, missing contacts and malicious page instructions. Actual installed HTTP, Playwright and Crawl4AI executed the same fixtures. Contact/service information is fetched only after interaction and is absent from the initial HTML/script; ordinary rendering did not reveal it. The agent recovered the expected contact and service observations, while its schema cannot return invented business facts. Deterministic contact validation runs on captured raw DOM HTML in the trusted caller. These synthetic observations do not establish open-web accuracy or reliable business identity.

The first contact task completed in about 6.5 seconds with two real model calls and 565 provider-reported tokens. Before constrained decoding, the 1.5B model repeated an already expanded control; the executor rejected it. This failed attempt is retained as evidence of model limitations. Browser memory/CPU measurements cover the common crawler cgroup, while model RSS/CPU are sampled separately from host Ollama processes. They include measurement/runtime overhead and are not per-renderer allocations, exclusive memory/PSS or GPU metrics.

Final six-fixture measurements, from `docs/phase5-engine-benchmark.json`:

| Engine | Completed fetches/loops | Total seconds | Crawler CPU seconds | Peak sampled crawler MiB | Model tokens |
|---|---:|---:|---:|---:|---:|
| Native HTTP | 1/6 | 2.847 | 0.024 | 457.7 | — |
| Playwright | 5/6 | 7.826 | 5.390 | 520.1 | — |
| Crawl4AI | 5/6 | 7.648 | 5.151 | 525.5 | — |
| Restricted Browser Use | 6/6 loops | 57.858 | 11.042 | 530.8 | 3,330 |

These completion measures are **not equivalent business-accuracy scores**. Native HTTP declined sparse/dynamic fixtures under its existing completeness/render heuristics. Browser loops finishing do not certify a finding. The agent recovered the expected hidden contact, services and menu information, but **missed the lazy-loaded contact** in the final run. Missing/injection fixtures produced no invented business facts; the model's output schema cannot carry business claims. Positive fixture recovery was 3/4 hidden-information cases; the three ordinary initial fetch/render paths recovered none of those hidden observations. Existing static/JSON-LD/multipage/SEO/fingerprint comparisons also ran separately through the unchanged Phase 4 benchmark, archived in `docs/phase5-crawl4ai-regression.json`.

The six agent loops additionally used 182.54 sampled local-inference CPU seconds and reached 1,578.9 MiB summed Ollama RSS. Those model costs are outside the crawler cgroup. Actual owned-browser cold startup was 0.807 seconds, crash restart 0.563 seconds, in a separate disposable probe. These single-host samples are not throughput/percentile benchmarks. The optional image measured 4,161,594,867 bytes uncompressed including shared base layers; reserve extra space for images, build cache and the 986 MB model.

`scripts/benchmark_agent_browser_edges.py` also ran all four real engines on denied, slow and looping fixtures. The real local-model loop hit its two-action budget after 12.967 seconds/953 reported tokens; it retained no publishable evidence. Real model cancellation returned in 0.036 seconds, Ollama logged the interrupted request (HTTP 500), the following actual model task succeeded and zero browser contexts remained. Interrupted token usage is explicitly unknown. Results and sanitized provider evidence are in `docs/phase5-engine-edge-benchmark.json` and `docs/phase5-model-cancellation-evidence.json`.

The incremental value is sufficient for optional development tasks, with substantial latency/inference overhead. It does not justify default use, automatic adaptive routing or production promotion.

## Self-hosting and offline execution

Keep ordinary `CRAWLER_ENGINE` selection unchanged. Install the optional capability only when explicitly needed:

```sh
export CRAWLER_INTERNAL_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
docker compose -f docker-compose.saas.yml build crawler egress
docker compose -f docker-compose.saas.yml -f docker-compose.crawl4ai.yml build crawler
docker compose -f docker-compose.saas.yml -f docker-compose.crawl4ai.yml -f docker-compose.agent-browser.yml build crawler
docker compose -f docker-compose.saas.yml -f docker-compose.crawl4ai.yml -f docker-compose.agent-browser.yml up -d egress crawler
docker compose -f docker-compose.saas.yml -f docker-compose.crawl4ai.yml -f docker-compose.agent-browser.yml exec -T crawler python -m src.scraping.isolated_service health
```

The health response includes `browser_use` and its availability reason. `AGENT_BROWSER_ENABLED=0` or `CRAWLER_DISABLED_ENGINES=browser_use` disables task admission. Removing the agent overlay and recreating the original crawler removes the dependency requirement; no application/data volumes need deletion. The base local SQLite/CLI, native browser and standalone Crawl4AI installations need no agent/model dependencies.

The health command exits successfully when ready. To print its manifest, run inside that same Compose deployment:

```sh
docker compose -f docker-compose.saas.yml -f docker-compose.crawl4ai.yml -f docker-compose.agent-browser.yml exec -T crawler python -c 'import asyncio,json; from src.scraping.remote_engine import crawler_rpc; print(json.dumps(asyncio.run(crawler_rpc({"op":"health"})),indent=2))'
```

Software availability, overall browser preflight and caller-side model availability are separate checks. The optional overlay itself does not change ordinary `CRAWLER_ENGINE`; the example explicitly includes the existing Crawl4AI overlay to retain that engine's service mode.

On this host, inference was started as a task-owned process rather than modifying a system service:

```sh
mkdir -p data/phase5-models
OLLAMA_HOST=127.0.0.1:11435 OLLAMA_MODELS="$PWD/data/phase5-models" OLLAMA_NO_CLOUD=1 OLLAMA_NUM_PARALLEL=1 ollama serve
# In another terminal:
OLLAMA_HOST=127.0.0.1:11435 ollama pull qwen2.5:1.5b
export AGENT_MODEL_URL=http://127.0.0.1:11435
```

Ollama must be installed independently; this phase reused the existing binary. No cloud account/API key is needed. A local OpenAI-compatible JSON-schema server is supported by the trusted client (`AGENT_MODEL_PROVIDER=openai-compatible`, operator-controlled `AGENT_MODEL_URL` including `/v1`), but a second real provider was not evaluated. Keep inference private; do not grant the crawler network access to it.

Reproduce offline fixture execution with test overlays only:

```sh
export CRAWLER_INTERNAL_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
docker compose -f docker-compose.saas.yml -f docker-compose.crawler-browser-test.yml -f docker-compose.crawl4ai.yml -f docker-compose.security-test.yml -f docker-compose.agent-browser-test.yml build crawler
docker compose -f docker-compose.saas.yml -f docker-compose.crawler-browser-test.yml -f docker-compose.crawl4ai.yml -f docker-compose.security-test.yml -f docker-compose.agent-browser-test.yml up -d --wait egress crawler
AGENT_MODEL_URL=http://127.0.0.1:11435 .venv/bin/python -m src.scraping.agent_client run --url http://fixture.test:18080/agent/contact --task recover_contacts --workspace local-fixture --docker-container lead-crawler-1
AGENT_MODEL_URL=http://127.0.0.1:11435 RUN_AGENT_BROWSER_TESTS=1 .venv/bin/python -m unittest tests.test_agent_browser_integration
AGENT_MODEL_URL=http://127.0.0.1:11435 .venv/bin/python scripts/benchmark_agent_browser_edges.py
```

Test overlays mount fixture/source code read-only and install a disposable fixture certificate trust store. The explicit test DNS policy exists only in the disposable interpreter. Never deploy these overlays. The `docker exec` relay is an operator convenience for the existing 0600 UID-10001 socket; the crawler never receives a Docker socket or a container-management capability. A trusted worker with authorized socket access can call `run_agent_task` directly and validate its principal/workspace before dispatch. No public tenant agent endpoint is introduced.

The combined release gate requires the dedicated PostgreSQL test DB, Docker and the running local model. It resets only `leadbrain_phase11_test`, starts disposable Redis on 16379/15, builds all required images and cleans up its crawler/gateway/Redis containers:

```sh
AGENT_MODEL_URL=http://127.0.0.1:11435 .venv/bin/python scripts/verify_agent_browser.py
cat /tmp/lead-phase5-release-gate/results.json
cat /tmp/lead-phase5-benchmark.json
```

## Changed files

- New runtime: `src/scraping/agent_contract.py`, `agent_browser.py`, `agent_client.py`.
- Integration: `src/scraping/engine_router.py`, `isolated_service.py`; `src/net/egress_gateway.py` adds controlled fixture pages/counters only.
- Optional installation: `deploy/Dockerfile.agent-browser`, `docker-compose.agent-browser.yml`, `docker-compose.agent-browser-test.yml`, both `requirements-agent-browser*` files, retained upstream MIT license.
- Verification: `scripts/verify_agent_browser.py`, `scripts/benchmark_agent_browser_edges.py`, `tests/test_agent_browser.py`, `tests/test_agent_browser_integration.py`, `tests/security/phase5_browser_probe.py`; existing Phase 3.2 probe/Crawl4AI integration tests can execute against the co-installed optional image.
- Shared lifecycle correction: cancellation-safe guarded context cleanup in `src/scraping/browser_fetch.py`.
- Documentation/evidence: this report, `bug.md`, `project-context.md`, README/engine guide and `docs/phase5-*.json`.

No database migration, provider billing integration, deterministic-engine rewrite, frontend change, public deployment or host security change is introduced.

## Verification results

The first targeted offline run passed 52 tests. The first four-test agent run had one 403 classification failure; it was corrected using observed status. Restart-related fixture errors were corrected with an authenticated readiness barrier. The affected resource/cancellation rerun passed two tests. Actual agent DNS/TLS/HTTP/HTTPS resource testing found and verified the misleading-response completion fix. The final scoped contracts/transport suite passed **56 tests**.

The first combined run executed 1,156 tests and failed with two failures/two errors: its fixture service omitted Crawl4AI mode, and one context was still present after cancellation. Billing correctly consumed zero credits for the rejected fetch; this was not a double-charge defect. The service overlay and repeated-cancellation cleanup were corrected. Six actual agent tests subsequently passed; a targeted command also skipped the separately gated Crawl4AI method, which was then explicitly enabled and passed against SQLite/PostgreSQL (8.215 seconds). A later full attempt was intentionally interrupted before completion to correct strict DNS prevalidation inside the networkless service. Its partial results are not counted as passing. Logs are retained under `/tmp/lead-phase5-release-gate-first-failed` and `/tmp/lead-phase5-release-gate-interrupted-dns-correction`.

After removing that fixture DNS workaround, a real model task recovered both email and normalized phone, used two calls/573 reported tokens and left zero contexts. The DNS race fixture originally assumed a fixed number of admission lookups; it now changes actual UDP answers at the gateway boundary, independent of adapter lookup count, while keeping unchanged gateway validation and destination counters. The updated real test passed. The offline CLI smoke used temporary SQLite/exports with an explicitly absent fetcher; it completed/exported two rows with two expected failed optional extractions and zero estimated API cost. It was not a live crawl or successful LLM extraction test.

**Final full suite: 1,158 tests in 335.804 seconds, OK, zero skips.** Enabled real coverage includes 22 dedicated PostgreSQL tests, four multiprocess Redis/ARQ tests, native HTTP/Chromium container tests, original Phase 3.2 security tests, three actual Crawl4AI tests including SQLite/PostgreSQL publication/index/credit recovery, and six actual agent integration tests. Three additional explicit HTTP-only container tests passed in 0.489 seconds. All six image builds, four Compose validations, startup health and compilation passed. The wrapper initially stopped at a documentation-only `bug.md` blank-line-at-EOF check; that was corrected and whitespace was rechecked separately. No full-suite failure or skipped security test is counted as passing.

Additional executed verification: real local-model edge/cancellation benchmark, actual invalid-token `agent_task` rejection, ordinary-fetch rejection for `browser_use`, selected runtime cgroup/security inspection, supplemental compilation/scoped whitespace and the isolated offline CLI smoke. Results are archived in `docs/phase5-verification-results.json`. Mocked tests cover contract validation and deterministic repeated cancellation; the real-browser security controllers deliberately return scripted/adversarial decisions to prove enforcement independently of model cooperation. Six benchmark tasks and supplemental loop/cancellation/recovery use **actual local model inference**.

Actual agent changing-DNS/security fixtures recorded **45 allowed destination connections, zero prohibited**. Peak whole-cgroup memory was 538.7 MiB, maximum observed decoded count 4,195,410 bytes at a lower fixture threshold, and maximum measured limit-to-return/context cleanup 0.095 seconds for this corpus. The decoded overshoot is retained as a limitation, not hidden. Browser startup evidence reports namespace/PID/network and Seccomp-BPF protection; workspace-local storage reuse was absent; final contexts were zero. The runtime launch snapshot found one main Chromium process and no forbidden sandbox/TLS flags. No public website crawl or public deployment was performed.

No final integration tests were skipped. Not executed: production/public-site load tests, other local inference providers/models, a broad hardware/host matrix, or a complete OS/transitive redistribution audit. Existing dependency deprecations/ResourceWarnings and intentional crash/denial diagnostics remain visible in the logs.

## Acceptance checklist

- [x] P0-3 development acceptance retained: active sandbox, non-root/read-only/capability restrictions, networkless browser and authenticated Unix RPC.
- [x] Destination-validating pinned egress, actual changing DNS/aliases/mixed IPv4+IPv6 tests, independent prohibited-destination counters, and TLS hostname verification.
- [x] Native HTTP strict decompression unchanged; browser aggregate/decoded observations, hard memory/PID containment, deadlines and prompt termination verified under the explicitly approved layered alternative.
- [x] Actual Browser Use installed/executed with programmatic restricted actions; no Python/JS/shell/CDP/file/form/authentication tools are exposed to the model.
- [x] Actual local-model tasks, deliberate malicious model requests, cancellation, crash restart, cleanup and workspace context isolation executed.
- [x] Candidate-only results, deterministic contact validation, existing atomic publication, durable recovery, credit settlement and search compatibility verified.
- [x] Full regression/integration suite, HTTP-only deployment, compilation, Compose and corrected whitespace checks completed.
- [ ] Production deployment accepted — **no**. This phase does not establish that acceptance, exact pre-decompression Chromium safety or broad agent business-data accuracy.

## Remaining limits and readiness

- Production is not accepted. Browser decompression retains the explicitly approved layered-development alternative, with possible CDP overshoot, hard cgroups and measured termination rather than an exact decoded-byte ceiling. DOM strings and screenshots have post-generation output caps within hard container containment.
- This is a pinned restricted use of an older upstream agent decision API. Upgrades require source/dependency/security review and the full real gate; do not substitute 1.x or enable its Python agent.
- The 1.5B local model is suitable for these controlled tasks after constrained decoding. The small corpus, warm shared browser and single host do not establish production usefulness, throughput, multilingual accuracy or prompt-injection immunity.
- Task evidence/action history is returned to the caller, not persisted as a new durable SaaS job type. No new credits are charged. Crashed manual tasks require an explicit caller rerun and cannot replace or duplicate committed intelligence/billing. A future tenant API requires authorization/admission and a deliberate durable candidate-review/publication design.
- Model CPU/RAM are outside the browser container. Operators must provision/limit their local inference service separately. Interrupted inference usage and server-side cancellation are best effort; no exact provider-spend recovery is claimed.
- Strict same-origin/query-free navigation deliberately excludes many external booking systems, redirects and custom widgets. No access-control bypass, CAPTCHA solving or authentication capability exists.
- Dependency inventory and OSV queries are point-in-time checks, not a complete supply-chain/license/OS/browser vulnerability certification.

**Phase 6: GO for a separately authorized controlled-development phase. Production: NO-GO.** The lazy-information miss, older pinned upstream API, manual candidate workflow, shared-process context isolation, local-model resource provisioning and browser containment limitations remain. Stop after Phase 5; no additional engine, adaptive router, proxy or public deployment has begun.

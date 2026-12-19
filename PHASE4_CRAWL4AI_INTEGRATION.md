# Phase 4: live optional Crawl4AI integration

Reviewed: 2026-12-08; final verification completed 2026-12-09. Scope: controlled development; no public deployment or uncontrolled public crawl.

## Revised Phase 3 acceptance

The user explicitly approved layered browser containment for development. This supersedes the earlier pending-approval NO-GO, while retaining strict native HTTP decompression limits. Chromium still does not provide an exact pre-decompression cap. Sandbox, non-root execution, seccomp/AppArmor, networkless crawler, pinned-destination egress, TLS verification, aggregate transfer/CDP budgets, hard memory/PID limits, deadlines, cancellation, cleanup and publication/accounting guards remain mandatory. Production deployment is not approved.

## Exact software, license and security review

Installed **Crawl4AI 0.9.6**, the stable release reported by PyPI and GitHub at review time. Its Python >=3.10 requirement is met by the existing Python 3.12 Bookworm image. Existing Patchright 1.64.4, Playwright 1.65.3 and Patchright-installed Chromium revision 1248 / 156.0.8078.4 were retained. The browser dependency floors introduced for security are satisfied.

All 97 installed Python versions are pinned in `requirements-crawl4ai.lock.txt`; the direct selection is in `requirements-crawl4ai.txt`. Key dependencies include Brotli 1.2.1, NumPy 2.5.5, lxml 6.2.1 and unclecode-litellm 1.81.13. Its transitive OpenAI SDK is confined to the optional image; no paid API, LLM extraction strategy, cloud client or account is invoked by the adapter. Core application requirements and stdlib LLM calls are unchanged. `pip check` passed. Installed versions are also available at `/opt/lead-crawl4ai-dependencies.txt`.

An OSV query for the exact 97 PyPI names/versions returned no advisory matches. That does not cover every vendor fork, browser or OS package and does not prove absence of vulnerabilities. Upstream 0.9.6 fixes vulnerable Brotli floors, unbounded sitemap following and server-side context/hook isolation issues; earlier releases fixed TLS/sandbox flags, config injection, proxy SSRF and computed-field execution. Those findings informed the choice of the patched library and avoidance of its Docker API server.

Sources: [release](https://github.com/unclecode/crawl4ai/releases/tag/v0.9.6), [documentation](https://docs.crawl4ai.com/), [changelog](https://github.com/unclecode/crawl4ai/blob/v0.9.6/CHANGELOG.md), [security policy](https://github.com/unclecode/crawl4ai/blob/v0.9.6/SECURITY.md). Relevant advisories include GHSA-phmg-6873-j3gj, GHSA-8x85-mx8f-wj4v, GHSA-9xxj-3r64-qw54 and GHSA-j2qh-f73r-mg3q.

The wheel contains Apache-2.0 terms **plus an explicit attribution requirement**. Its complete license is retained in `docs/licenses/Crawl4AI-0.9.6-LICENSE.txt`. `NOTICE.crawl4ai` and the optional image retain notices; no upstream source was modified. A future public web/CLI distribution must also satisfy the license's prominent Credits/About/help attribution provisions.

This product includes software developed by UncleCode (https://x.com/unclecode) as part of the Crawl4AI project (https://github.com/unclecode/crawl4ai).

## Actual architecture and capabilities

Trusted worker/CLI selection `CRAWLER_ENGINE=crawl4ai` uses `RemoteCrawl4AIEngine` and the existing authenticated Unix RPC. The optional networkless service invokes actual `AsyncWebCrawler.arun` and `AsyncPlaywrightCrawlerStrategy` on a Lead-Brain-owned guarded page. A narrow page-provider facade replaces upstream browser lifecycle/pooling; upstream navigation and HTML/Markdown processing really execute. Lead-Brain owns sandbox launch, routing, monitoring, context isolation and cleanup. No browser TCP port or independently networked browser is introduced.

No customer browser arguments, JavaScript, hooks, schemas, local/file URLs, managed profiles, proxy rotation, seeder or PDF execution are exposed. Cache mode is BYPASS and library working files use /tmp. Upstream anti-bot detection stays enabled, with zero default retries and no fallback callback. Access restrictions map to `access_denied`; explicit engine failures do not select another engine.

The inspected upstream BrowserConfig defaults `ignore_https_errors=True`, and its browser manager keeps `--no-sandbox` unless `CRAWL4AI_CHROMIUM_SANDBOX=true`. Lead-Brain explicitly sets TLS verification on, disables stealth, sets the sandbox opt-in defensively, and never invokes that upstream launcher. Actual runtime inspection found one owned Chromium browser, the controlled loopback proxy flag and none of `--no-sandbox`, `--disable-setuid-sandbox`, `--ignore-certificate-errors` or `--disable-web-security` on its launch command.

The normalized response preserves requested/final URLs, observed main-frame status/redirects, raw rendered HTML, visible text, UTC timestamp, duration, actual version, provenance and known byte observations. Markdown is an additive optional field. Missing observations remain unavailable. Limit violations return structured partial failures with no HTML; failed/incomplete output cannot become publication-eligible. Existing focused crawling and deterministic contact, SEO, fingerprint, visual, score and opportunity engines consume the same raw evidence.

Crawl4AI advertises HTML, browser, JavaScript, Markdown and redirect validation. Visual analysis uses the existing guarded native screenshot RPC rather than upstream screenshot configuration. The existing registry defaults stay HTTP/browser; Crawl4AI is explicit and optional. Missing dependencies, mismatched versions, disabled engines and missing isolated service produce actionable errors. The local default CLI remains functional without installing Crawl4AI. No database migration or direct Crawl4AI access to application storage was added.

## Docker and self-hosting commands

`deploy/Dockerfile.crawl4ai` extends the reviewed local `lead-crawler` image and installs the dependency lock and notices. `docker-compose.crawl4ai.yml` selects the optional image/service engine and the trusted worker engine, inheriting all base security controls. The tested limits remain 1536 MiB memory, 256 PIDs, 1.5 CPU, private 512 MiB shared memory, read-only root and bounded /tmp. The initial optional image measured about 3.88 GB uncompressed including its shared base; allow additional build-cache space and host RAM for the OS and optional application/database services. No zero-infrastructure-cost claim is made.

Set `CRAWLER_INTERNAL_TOKEN` to a random value of at least 32 characters:

```sh
docker compose -f docker-compose.saas.yml build crawler egress
docker compose -f docker-compose.saas.yml -f docker-compose.crawl4ai.yml build crawler
docker compose -f docker-compose.saas.yml -f docker-compose.crawl4ai.yml up -d egress crawler
docker compose -f docker-compose.saas.yml -f docker-compose.crawl4ai.yml exec -T crawler python -m src.scraping.isolated_service health
```

The worker overlay sets `CRAWLER_ENGINE=crawl4ai` and shares the socket. Host CLI selection requires authorized access to that Unix socket; UID-10001/0600 permissions are not automatically exposed to a host user. Default local SQLite/CLI requires neither this service nor the optional dependency. The fixture pipeline test bridges the host test to the actual container-owned socket with `docker exec`, without opening a port or mocking crawler responses.

Controlled comparison without public crawling or a paid API:

```sh
docker compose -f docker-compose.saas.yml -f docker-compose.crawler-browser-test.yml -f docker-compose.security-test.yml -f docker-compose.crawl4ai-test.yml build crawler
docker compose -f docker-compose.saas.yml -f docker-compose.crawler-browser-test.yml -f docker-compose.security-test.yml -f docker-compose.crawl4ai-test.yml run --rm --no-deps -T crawler python /fixtures/phase4_benchmark.py
```

Test overlays mount synthetic fixture/source code read-only and use a disposable peer certificate store; do not deploy them. To disable/remove Crawl4AI, recreate crawler/worker from the base Compose file without the optional overlay and restore the prior worker engine selection. The registry also honors `CRAWLER_DISABLED_ENGINES=crawl4ai` where configured. Disabled selected engines fail rather than silently downgrade. Optional images can be removed after their containers stop; application data volumes must be preserved.

Verification commands reset only the isolated `leadbrain_phase11_test` database:

```sh
.venv/bin/python scripts/verify_phase32.py
.venv/bin/python scripts/verify_crawl4ai.py
```

## Real execution and comparisons

The first real authenticated RPC returned engine `crawl4ai`, version `0.9.6`, HTTP 200, 619 HTML characters and 460 Markdown characters. The actual adapter passed the changing-DNS/HTTP/HTTPS probe, including destination-side prohibited-connection counters, hostname mismatch rejection, compressed limits, cancellation, context cleanup and recovery.

The ten comparison fixtures cover static and JavaScript business sites, contact, JSON-LD, redirects, empty/malformed content, denial, oversize and timeouts. Additional checks exercise three-page focused crawling, screenshots, cancellation and browser crash/restart. Measurements include duration, driver/cgroup CPU, cgroup memory, fixture payload bytes, available transfer telemetry, content sizes and startup overhead. All engines run serially in one environment with a shared owned browser, so startup/memory figures are not independent cold-process comparisons. HTTP shell fetch success does not imply JavaScript contact extraction.

Static contacts, WordPress detection, SEO parity and focused scoring parity are asserted through the existing deterministic engines. The real worker test uses actual RPC/audits/publication/indexing with SQLite and PostgreSQL; only optional LLM extraction is replaced by an offline fixture and visual LLM is disabled. PostgreSQL retry checks durable billing and workspace isolation. SQLite retains its existing single-user semantics.

### Final measured comparison

| Engine | Successful fetches / ten fixtures | Adapter setup seconds | Total fixture seconds | Cgroup CPU seconds | Peak cgroup MiB |
| --- | --- | --- | --- | --- | --- |
| Native HTTP | 6 / 10 | 0.0000 | 2.055 | 0.734 | 303.3 |
| Existing browser | 6 / 10 | 1.0019 | 15.345 | 20.107 | 388.9 |
| Crawl4AI 0.9.6 | 6 / 10 | 1.3920 | 16.256 | 20.347 | 416.5 |

Four fixtures intentionally fail (empty, denied, oversized, timeout); all engines rejected them. HTTP fetched the JavaScript shell but recovered no rendered email; browser and Crawl4AI recovered the expected email. Static/contact/JSON-LD emails and phones matched across engines. The static fixture retained 2,586 HTML characters in every engine; Crawl4AI additionally returned 2,103 Markdown characters. Static SEO was 25 and focused lead score 41 for all three engines, with WordPress detection and three-page focused crawling. The existing screenshot path returned a 5,472-byte PNG. Known HTTP 403 status/final URL were retained by Crawl4AI on the denial fixture.

The adapter-setup column is measured within one process: browser starts first and Crawl4AI then imports/uses that owned browser. Memory includes the common test driver and fixture server. CPU is whole-cgroup CPU, not isolated crawler CPU. Positive cases use a ten-second fixture deadline; the intentional timeout retains a two-second budget. No production deadline, byte cap or container limit was increased. These single-pass measurements do not justify changing the default engine.

Final Crawl4AI security evidence recorded **45 allowed and zero prohibited destination connections**, TLS hostname rejection, active sandbox protection, compressed HTTP/HTTPS violations, cancellation and recovery. Peak security-probe cgroup memory was 433.6 MiB and maximum observed limit-detection-to-return/context-cleanup was 0.098 seconds for that corpus. These are measurements, not universal latency or decoded-byte ceilings.

Artifacts: `docs/phase4-engine-benchmark.json`, `docs/phase4-crawl4ai-security.json`, `docs/phase4-browser-launch.json` and `docs/phase4-dependency-review.json`. Zero Counter entries are omitted from the destination JSON; the test explicitly asserts the prohibited counter equals zero.

### Final verification results

- Existing Phase 3.2 gate: **1,139 tests, OK, three skipped** (100.408 seconds). The skipped methods were the optional Crawl4AI integration tests, subsequently executed in the optional gate. Explicit HTTP-only mode separately passed three container tests in 0.592 seconds. Base/security builds and four Compose validations passed.
- Final optional gate after the HTTP-status correction: **1,139 tests in 300.594 seconds, OK, zero skips**. It includes six new contract tests, all three actual Crawl4AI integration methods, existing real container/Chromium and changing-DNS/HTTP/HTTPS tests, 22 dedicated PostgreSQL tests and four multiprocess Redis/ARQ tests. The new real RPC pipeline additionally exercised both SQLite and PostgreSQL, actual search visibility, workspace isolation and idempotent PostgreSQL credit settlement.
- Base, optional and fixture images built; dependency check, startup health, Compose validation, compilation and whitespace checks passed. The gate removed its crawler/gateway/Redis containers and preserved existing PostgreSQL. The last run resumed across the session pause; the reported duration is the test runner's execution timer, not elapsed calendar time.
- Earlier attempts failed a test lookup that omitted repository URL normalization, then a two-second positive benchmark deadline under load. The lookup and fixture deadline were corrected and rerun; intentional timeout coverage remained. A targeted test also initially ran before service readiness; the gate now waits for healthy startup. Earlier failures are not counted as passes. The final contract assertion verifies HTTP 403 metadata retention.
- Logs contain SQLite ResourceWarnings, dependency deprecation warnings and occasional upstream/Patchright target-close warnings. Passing tests are not a warning-free or production-readiness claim. Cache cleanup was not needed for final verification; the attempted cleanup was not executed after approval review hit a usage limit. No application images or data volumes were removed.

## Phase 5 readiness decision

**GO for a separately authorized Phase 5 controlled-development task. NO-GO for production deployment.** P0-3 is satisfied only under the user's revised development containment criteria. Exact Chromium pre-decompression enforcement is not claimed. One real optional external crawler is installed, exercised and integrated through the existing trusted publication/accounting boundary. No further engine or service is automatically authorized by this decision; stop after Phase 4.

## Changed files and remaining limits

Install/configuration: `requirements-crawl4ai.txt`, `requirements-crawl4ai.lock.txt`, `deploy/Dockerfile.crawl4ai`, `docker-compose.crawl4ai.yml`, license and NOTICE. Adapter/contracts: `src/scraping/crawl4ai_engine.py`, `engine_contract.py`, `engine_router.py`, `remote_engine.py`, `isolated_service.py`, `src/services/pipeline_service.py`. Verification: new Crawl4AI contract/integration tests, `tests/security/phase4_benchmark.py`, `docker-compose.crawl4ai-test.yml`, `scripts/verify_crawl4ai.py`, and extensions to existing security fixtures/test-image base selection. Gateway changes are confined to its explicitly enabled synthetic fixture body. Documentation includes this report, revised acceptance, bug tracker, context, engine/deployment docs and README attribution.

The facade is pinned to the upstream 0.9.6 strategy interface; upgrades require compatibility/security retesting. The dependency tree is large and includes unused AI libraries. Browser decoded overshoot and worker/OOPIF observation limits remain covered only by the approved development containment decision. Source image tags still need digest pinning for byte-identical OS rebuilds. Upstream/Patchright can log target-close warnings during cleanup. The small synthetic corpus does not justify changing the default engine or claiming production accuracy, sustained load, live-site behavior or managed-service readiness.

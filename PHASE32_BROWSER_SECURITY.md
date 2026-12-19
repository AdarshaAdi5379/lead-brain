# Phase 3.2 browser security acceptance

**Revised decision for Phase 4 (2026-12-08):** the user explicitly approved layered browser resource containment for controlled development integration. The hard egress/cgroup bounds, decoded monitoring, deadlines, cleanup and rejection of incomplete intelligence remain required. Native HTTP retains strict streaming decompression limits. This supersedes the earlier pending-approval decision below for development only; it does not assert an exact Chromium pre-decompression cap or approve production deployment.

Date: 2026-12-08. Scope: the current working tree. No external crawler, public proxy, AI service, host security change or container resource increase was introduced. No public site was crawled. The final acceptance decision is **P0-3 incomplete; Phase 4 NO-GO** pending explicit review of the alternative decompression acceptance criteria below.

## 1. DNS behavior and independent evidence

`tests/security/phase32_fixture.py` implements a real UDP DNS fixture with A, AAAA and CNAME responses and zero TTL. It runs on an independent serving thread, so synchronous URL admission checks cannot block DNS replies. The sandboxed browser and the existing egress gateway run in a disposable networkless crawler container with the production seccomp, UID, read-only filesystem and resource settings. Fixtures bind allowed addresses `127.0.0.2`/`::1` and prohibited `127.0.0.3`, with separate accepted-connection counters incremented before HTTP parsing.

The test interpreter explicitly permits only those allowed fixture addresses. Its DNS client sends and parses actual UDP packets instead of returning mock DNS answers. The production resolver selection/validation/connect code remains unchanged; production never permits these loopback fixtures. The test substitutes a UDP DNS client for the OS resolver, so this is not a test of every platform's libc resolver/cache behavior. Chromium still navigates through the real gateway and TLS stack. Destination-side counters independently verify that denied connections do not reach the prohibited listener.

Verified scenarios: previously permitted hostname changed to a prohibited address; fresh resolution on separate connections; redirect to prohibited DNS; CNAME alias to a prohibited address; mixed allowed/denied IPv4 answers; allowed IPv4 plus prohibited IPv4-mapped IPv6; permitted IPv6 navigation; DNS changing after application validation but before the gateway's resolution; and subresources after DNS changes. One scenario deliberately leaves a stale browser admission decision in place while requiring the gateway to resolve again. Another changes answers between the browser's A/AAAA queries and gateway A/AAAA queries. Neither scenario replaces gateway destination validation. Final counter values and query counts are recorded in the evidence artifact below.

## 2. Response enforcement design

`src/scraping/browser_limits.py` attaches a Chromium CDP Network observer before navigation. `Network.dataReceived.dataLength` accumulates observed decoded bytes per request and per navigation. Encoded observations use `encodedDataLength`; `loadingFinished` fills in wire/framing totals without double counting. A violation records its classification synchronously and schedules closure of the entire affected context, including subresources. The fetch adapter returns `limit_exceeded`, `partial=true`, no HTML/content and the available byte observations. Cache is disabled for these managed contexts. A zero encoded observation on an aborted response is represented as unavailable, not evidence of zero downloaded bytes.

The request contract's existing `max_response_bytes` and `max_decompressed_bytes` feed the observer. `CRAWLER_MAX_NAVIGATION_BYTES` defaults to 16,000,000 and caps observed encoded and decoded aggregates independently. Screenshots use the same observer, withhold files on violations and retain their separate dimensions/output limits. Failed navigation, malformed/truncated responses and Chromium internal denial pages cannot become complete intelligence results. Partial salvage carries a failure classification. Contexts are closed after cancellation or limits, and subsequent fixture requests verify recovery.

| Quantity | Enforcement | Timing and guarantee |
| --- | --- | --- |
| Connection wire bytes | Existing gateway connection cap, default 4 MB | Streaming, before forwarding bytes past the cap; HTTPS includes TLS traffic and may multiplex HTTP responses. |
| Crawler lifetime wire bytes | Existing shared bridge budget, default 64 MB | Aggregate across connections before forwarding; retained unchanged. |
| Response encoded bytes | CDP per-request observations | Monitored during transfer or at completion; not an exact gateway HTTP-response boundary for TLS. |
| Response decoded bytes | CDP per-request data lengths | Observed after Chromium has processed data; may substantially overshoot before context closure. |
| Navigation aggregate | CDP sums over managed-page network events | Observed encoded/decoded budgets; context closes on violation. |
| Process memory, CPU and PIDs | Existing Docker cgroups | Hard containment: 1536 MiB memory, 1.5 CPUs, 256 PIDs; unchanged. |
| DOM and extracted HTML | Existing DOM-length/output checks | After rendering; cannot prevent earlier allocation or JavaScript DOM growth. |
| Screenshot | Existing dimensions and PNG byte checks | Dimensions bounded before capture; output byte check after encoding. |

CDP observation is not a pre-decompression guard. It is also not an independent security boundary for a compromised renderer or proof of complete coverage of every worker/OOPIF target. The gateway and cgroup remain the boundaries covering all processes. A page can decompress faster than the browser delivers observer events. No TLS interception, custom CA, ignored certificate errors or certificate-verification bypass was added.

Protocol references reviewed: [CDP Network](https://chromedevtools.github.io/devtools-protocol/tot/Network/) and [Playwright CDPSession](https://playwright.dev/python/docs/api/class-cdpsession).

## 3. HTTP and HTTPS fixtures

The fixture-only `deploy/Dockerfile.security-test` extends the already built crawler image with OpenSSL/NSS tooling; production gains no new dependency. Each run generates a server leaf with `CA:FALSE`, trusts that exact leaf as an NSS peer in the disposable test container, and serves it directly. There is no signing CA, interception proxy or production trust-store change. A mismatched hostname must fail, proving certificate verification remains enabled. Production gateway TLS tunnels remain opaque.

Both HTTP and HTTPS exercise normal gzip, 8 MB highly compressible main documents, chunked gzip, absent Content-Length, misleading Content-Length, oversized fetch subresources, two simultaneous compressed responses, cumulative navigation exhaustion, cancellation during HTTPS response processing and recovery after each violation. The test lowers the decoded threshold to 160,000 bytes and aggregate threshold to 240,000; it does not raise container limits. Truncated/misleading responses must be unsuccessful or explicitly partial. Limit violations must return the structured limit classification and no HTML, and leave no browser contexts.

Measurements sample cgroup memory every 20 ms and also sum browser-process RSS. Summed RSS double counts shared pages and must not be interpreted as cgroup-exclusive memory. Cgroup values include the fixture server, compression buffers and test driver. Gateway byte instrumentation counts actual reads of response-direction socket data, including TLS; fixture payload-written counters exclude headers/TLS and can include residual in-flight writes. CDP encoded values can be unavailable when a context closes before loadingFinished. These quantities are intentionally reported separately.

## 4. Verification and measurements

The reproducible command is:

```sh
.venv/bin/python scripts/verify_phase32.py
```

It requires Docker and the isolated PostgreSQL database `leadbrain_phase11_test`; the database/process tests reset that database. It creates disposable Redis on loopback port 16379/database 15. It builds and validates production/browser/security/HTTP Compose configurations, runs the complete Python suite with all real integration opt-ins, checks explicit HTTP-only mode, compiles Python and checks whitespace. It removes its test crawler/gateway/Redis containers and preserves existing PostgreSQL. Logs and stage exit codes are under `/tmp/lead-phase32-release-gate/`; measured JSON is `/tmp/lead-phase32-evidence.json`. A test failure stops the gate and is not counted as a pass.

The final release gate exited 0. The full suite ran **1,130 tests in 100.080 seconds: OK, zero skips**. Real integration opt-ins were all enabled in the same run: 22 PostgreSQL tests, four multiprocess Redis/ARQ tests, three existing Docker isolation/RPC tests, both existing sandboxed Chromium tests, and the new Phase 3.2 DNS/HTTP/HTTPS test. Explicit HTTP-only mode then passed three container tests in 0.701 seconds. Both container builds, four Compose configurations, compilation and tracked whitespace checks passed; the newly added Phase 3.2 files also passed a separate scoped whitespace check. The gate removed its crawler, gateway and Redis containers; pre-existing PostgreSQL remained running.

The initial full-gate run executed 1,130 tests and failed one offline concurrency test because its fake context lacked `new_cdp_session`. The fake was updated to implement the required interface; its targeted regression passed, and the complete gate was rerun successfully. Production CDP enforcement was not bypassed. Initial fixture setup errors (import path and blocking DNS fixture design) were corrected before the successful gate. These failed attempts are not counted as passes.

The final measured evidence is archived in [docs/phase32-security-evidence.json](docs/phase32-security-evidence.json). It records nine DNS scenarios, 45 allowed destination connections and **zero prohibited connections** (asserted against the destination-side counter; zero Counter entries are omitted from JSON). Both TLS trust and hostname rejection checks passed. Fourteen response cases cover seven paths over each transport, followed by successful recovery requests and HTTPS processing cancellation.

| Measurement from the final gate | Result |
| --- | --- |
| Lowered decoded-response threshold | 160,000 bytes |
| Lowered aggregate navigation threshold | 240,000 bytes |
| Largest reported decoded navigation total on a limit result | 2,559,476 bytes |
| Request start to result across response fixtures | 0.330–1.056 seconds |
| Maximum observed limit detection to result/context cleanup | 0.099 seconds |
| Peak whole-cgroup memory during the probe | 449,105,920 bytes (428.3 MiB) |
| Peak summed browser RSS, with shared pages double counted | 1,209,065,472 bytes |
| Hard memory and PID caps | 1,610,612,736 bytes / 256 PIDs, unchanged |

These measurements show substantial decoded overshoot and bounded termination for this corpus. Earlier successful fixture runs observed totals up to about 4.2 MB, so the final run's smaller maximum must not be treated as a guaranteed ceiling. TLS encoded observations can lag or be unavailable on aborted responses; the independently measured gateway-read counts remain in each JSON row. This gate did not stress the container to OOM or prove a universal termination-latency bound.

## 5. Publication and accounting

The trusted worker continues to own database writes, publication and credits. `test_resource_limit_never_reaches_publication` verifies a structured limit response reaches neither audits nor the publication callback. The real PostgreSQL regression `test_browser_resource_limit_preserves_publication_and_reconciles_without_charge` verifies an existing score remains intact, consumption stays zero across repeated execution, reservation settlement remains idempotent, and the credit balance is unchanged. The browser response in that database regression is injected; real Chromium resource enforcement is tested separately. No billing or durable-job implementation was rewritten.

## 6. Changed files

- Production: new `src/scraping/browser_limits.py`; `src/scraping/browser_fetch.py`; `src/scraping/engine_adapters.py`; `.env.saas.example`; `docker-compose.saas.yml` (navigation budget configuration only).
- Fixtures/gate: new `deploy/Dockerfile.security-test`; `docker-compose.security-test.yml`; `tests/security/phase32_fixture.py`; `tests/security/phase32_probe.py`; `tests/test_phase32_browser.py`; `tests/test_browser_resource_budget.py`; `scripts/verify_phase32.py`.
- Regressions: `tests/test_crawler_engines.py`; `tests/test_postgres_integration.py`; `tests/test_workers_m4.py` (fake CDP interface).
- Documentation: this report, `docs/phase32-security-evidence.json`, `bug.md`, `project-context.md`, deployment/engine/security documentation and README links. No database migration or host policy change.

## 7. P0-3 checklist and decision

- [x] Real sandbox, seccomp, non-root identity, networkless crawler, authenticated RPC and existing resource caps retained.
- [x] Real changing-DNS browser scenarios with independent prohibited-destination counters.
- [x] HTTP/HTTPS compressed-response detection, structured failures, cleanup and subsequent-request recovery.
- [x] Durable publication and credit-accounting regressions for resource failures.
- [ ] Exact pre-decompression decoded-byte enforcement for browser responses. CDP does not supply it.
- [ ] Explicit approval of alternative acceptance based on hard containment and measured termination.
- [ ] P0-3 accepted / Phase 4 authorized.

Proposed alternative for review: retain the hard gateway/lifetime wire limits and existing cgroups; require managed navigations to close on CDP response/aggregate violations, with measured termination and memory behavior across this controlled corpus; always reject incomplete output before publication and billing. This alternative accepts decoded overshoot and therefore changes the original interpretation of a strict decoded-byte limit. Passing tests does not approve that change. Until the user explicitly reviews and approves it, **P0-3 remains incomplete and Phase 4 remains NO-GO**. The fixture corpus is not a worst-case memory/latency proof, and no general production-readiness claim is made.

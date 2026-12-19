# Phase 6: Built-in Self-Hosted Proxy and Network Management

Completed 2026-12-09. **Phase 7: GO only for a separately authorized controlled-development phase. Production deployment: NO-GO.** Stop after Phase 6.

---

## 1. Existing Proxy Capability Inventory

Before Phase 6, Lead-Brain had an isolated Unix-socket forwarding skeleton built during Phase 3 and extended for fixture telemetry in Phases 3.2–5, with no full proxy management, upstream policy profiles, observability, or transient failure recovery:

- `src/net/url_guard.py`: Enforced scheme (`http`/`https`), rejected embedded URL credentials, checked literal IPv4/IPv6 ranges, and resolved DNS via `_default_resolver` / `resolve_public_target` while blocking loopback, private, link-local, reserved, multicast, unspecified, and IPv4-mapped non-public addresses.
- `src/net/limited_http.py`: Bounded stdlib HTTP/HTTPS client routing requests over a local loopback HTTP proxy (`http://127.0.0.1:<port>`) with separate wire/decompressed caps, connect/read/total deadlines, and manual per-hop redirect validation.
- `src/net/egress_gateway.py`: Minimal asyncio Unix-socket proxy (`/run/egress/gateway.sock`) handling `GET`/`HEAD`/`CONNECT` on ports `80`/`443` by calling `resolve_public_target` per request and tunneling bytes cleanly via `_relay`. It had no connection pooling, no global or per-host/per-IP concurrency caps, no aggregate byte quota, no header/connect/idle deadlines, no network policy modes, no upstream proxy support, no sanitized telemetry/control socket, and no graceful connection-draining shutdown.
- `src/scraping/isolated_service.py`: In-container authenticated Unix-socket RPC service (`CRAWLER_RPC_SOCKET=/run/crawler/crawler.sock`) exposing a local TCP loopback bridge (`http://127.0.0.1:8888` -> `/run/egress/gateway.sock`) bounded only by a process-lifetime `TransferBudget` (`64_000_000` bytes).
- `src/scraping/engine_router.py`: `CrawlerRouter.execute` explicitly rejected any `CrawlRequest.proxy` override and performed zero bounded retry/backoff/throttle/circuit-breaking recovery for transient network failures.

No external proxy daemon, commercial proxy client, public proxy scraper, or IP-rotation system existed in the repository.

---

## 2. Selected Architecture and Justification

We evaluated three options against Lead-Brain's Phases 3–5 security invariants:

| Criterion | Option 1: Extend `src/net/egress_gateway.py` (Selected) | Option 2: Tinyproxy (`tinyproxy/tinyproxy`, `tinyproxy.github.io`) | Option 3: Squid (`squid-cache.org`) |
|---|---|---|---|
| **Security compatibility** | Direct native compatibility with `network_mode: none` crawler + `0600` Unix-socket bridge (`/run/egress/gateway.sock`); zero TCP listening port between crawler & gateway. | Requires TCP listener or extra sidecar wrapper; cannot bind/authenticate `crawler_outbound` <-> `network_mode: none` Unix-socket directly. | Same TCP/wrapper mismatch; broad caching surface unnecessary inside ephemeral crawler egress. |
| **Destination validation** | Every request passes `resolve_public_target` before dialing/pooling; validates resolved IPv4/IPv6 against `url_guard` and redirects. | Domain/ACL filtering is static config-based; lacks native post-resolution private-IP/DNS-rebind guard on dynamic targets without custom patches. | ACL `dst` / `dstdomain` rules exist, but dynamic per-request DNS resolution race checks and Python `url_guard` parity cannot be preserved without external helpers. |
| **DNS handling** | Zero DNS success cache; resolves fresh per request and dials the exact pinned IP (or sends pinned IP in `authorized_upstream` `pinned_ip` mode). | Relies on standard libc DNS lookup at connect time without IP-pinned socket handoff from `url_guard`. | Maintains its own DNS cache by default (`ipcache`), directly conflicting with Lead-Brain's anti-rebinding fresh-resolution guarantee. |
| **HTTP & HTTPS CONNECT** | Native `GET`/`HEAD` HTTP forwarding and transparent `CONNECT :443` tunneling without TLS MITM or custom CAs. | Supports HTTP & `CONNECT` (when SSL port enabled). | Supports HTTP & `CONNECT`; heavy feature set centered on caching/SSL-Bump (undesired). |
| **Resource consumption** | Fits well within existing `128 MiB` RAM / `64` PID / `0.5` CPU `egress` container; zero extra container needed (`python:3.12-slim` stdlib). | Small C footprint (~few MiB), but would still require Python `egress_gateway` or Unix bridge in front to preserve socket isolation (two daemons). | Large memory footprint (caches, worker processes, helpers) poorly matched to a `128 MiB` / `64` PID container. |
| **Connection management** | Custom global/per-host/per-IP caps, connect/header/idle/tunnel timeouts, per-connection & aggregate budgets, `(ip, port)`-keyed idle pool, `SIGTERM` drain. | MaxClients/Timeout config supported, no aggregate Lead-Brain byte latch or per-validated-IP pool semantics. | Complex `http_access`/delay-pools config; overkill and difficult to reconcile with Lead-Brain per-run budgets. |
| **Authentication & isolation** | Crawler reaches gateway only via rootless mounted `0600` UID-`10001` socket; optional upstream `Proxy-Authorization` isolated strictly in `egress` env. | Downstream basic auth is weaker than filesystem/namespace Unix-socket isolation; chaining upstream auth adds double-proxy complexity. | Supports upstream `cache_peer` login, but config generation and credential isolation would duplicate `network_policy.py`. |
| **Maintenance** | Pure Python stdlib in `src/net/`; unit-tested offline without compiling C packages or tracking upstream proxy CVEs. | Requires pinning Debian/source builds of C daemon + tracking upstream advisories. | Large C++ codebase with frequent security advisories and complex `squid.conf` templating. |
| **License & redistribution** | Project Python source + Python `3.12-slim` (`PSF-2.0`); **zero new copyleft/external dependencies**. | `GPL-2.0-or-later` binary redistribution/source-offer obligations in Docker images. | `GPL-2.0-or-later` binary redistribution/source-offer obligations in Docker images. |
| **4-engine compatibility** | Transparently serves Native HTTP, Playwright, Crawl4AI `0.9.6`, and Browser Use `0.11.13` via `http://127.0.0.1:8888`. | Would require wrapping behind Unix bridge anyway to work with `network_mode: none`. | Would require wrapping behind Unix bridge anyway to work with `network_mode: none`. |

**Decision:** Selected **Option 1 (Extend the existing Lead-Brain egress gateway)**. Installing Tinyproxy or Squid adds no security or functional advantage and weakens DNS-pinning parity while introducing `GPL-2.0-or-later` C/C++ packages.

---

## 3. Exact Installed Software Versions

Phase 6 introduces **zero** external proxy packages (`egress` runs Python stdlib only inside `python:3.12-slim`). Relevant verified software pinned across the deployment images:

- **Egress container (`deploy/Dockerfile.egress`):** `python:3.12-slim` (stdlib `asyncio`, `ssl`, `ipaddress`, `hmac`).
- **Base & Browser Crawler containers (`requirements-crawler.txt`):** Python `3.12.16` (Debian Bookworm), `patchright==1.64.4`, `playwright==1.65.3`, Chromium `156.0.8078.4`.
- **Optional Crawl4AI image (`requirements-crawl4ai.txt`, `requirements-crawl4ai.lock.txt`):** `crawl4ai==0.9.6`, `httpx==0.29.0`, `httpcore==1.0.9`, `anyio==4.16.0`, `pydantic==2.14.4`.
- **Optional Agent Browser image (`requirements-agent-browser.txt`, `requirements-agent-browser.lock.txt`):** `browser-use==0.11.13`, `pydantic-settings==2.15.0`, `uvicorn==0.56.0`, `mcp==2.3.0`, `ollama==0.6.5`.
- **Host local model used in Phase 6 gate:** Ollama `0.18.3` serving `qwen2.5:1.5b` (Q4_K_M, digest `65ec06548149b04c096a120e4a6da9d4017ea809c91734ea5631e89f96ddc57b`).

---

## 4. License and Redistribution Review

- **Phase 6 proxy & network layer (`src/net/*`):** Authored first-party Python code running on CPython (`PSF-2.0`). No external proxy software was bundled or linked.
- **Evaluated and rejected alternatives:** Tinyproxy (`GPL-2.0-or-later`) and Squid (`GPL-2.0-or-later`) were not installed; consequently, no new copyleft source-offer or binary redistribution obligations were incurred.
- **Preserved existing image notices:**
  - `Crawl4AI 0.9.6` (`Apache-2.0` + UncleCode attribution): retained in `NOTICE.crawl4ai` and `docs/licenses/Crawl4AI-0.9.6-LICENSE.txt` (`/opt/Crawl4AI-LICENSE.txt` inside the optional image).
  - `Browser Use 0.11.13` (`MIT`): retained in `docs/licenses/Browser-Use-0.11.13-LICENSE.txt` (`/opt/Browser-Use-LICENSE.txt` inside the optional image).
  - `Qwen2.5:1.5b` (`Apache-2.0`): stored external to container images (`data/phase5-models`).

---

## 5. Changed Files

**New runtime modules:**
- `src/net/network_policy.py` — `NetworkMode`, `UpstreamTrustPolicy`, `NetworkConfigError`, `EgressLimits`, `UpstreamProxyConfig`, `NetworkProfile`, `validate_local_proxy_url`.
- `src/net/proxy_metrics.py` — `ProxyMetrics` sanitized operational counters and averages (never stores URLs, headers, IPs, or secrets).
- `src/net/recovery.py` — `NetworkRecoveryConfig`, `parse_retry_after`, `wait_with_cancellation`, `HostThrottle`, `HostCircuitBreaker`, `compute_backoff_delay`, `is_retryable_failure`.

**Modified runtime modules:**
- `src/net/egress_gateway.py` — Upgraded `EgressGateway`, `_UpstreamConnectionPool`, `_MeteredReader`, `_LimitState`, `query_egress_control`, `health`/`metrics` CLI subcommands, `SIGTERM`/`SIGINT` graceful shutdown.
- `src/net/limited_http.py` — `validate_local_proxy_url`, `_classify_proxy_failure` (`X-Lead-Egress-Error` header and CONNECT status mapping), IPv6 authority brackets.
- `src/settings.py` — Added `CRAWLER_NETWORK_MODE`, `CRAWLER_TRANSIENT_MAX_RETRIES`, `CRAWLER_RETRY_BACKOFF_BASE_S`, `CRAWLER_RETRY_BACKOFF_MAX_S`, `CRAWLER_MAX_RETRY_AFTER_S`, `CRAWLER_HOST_MIN_INTERVAL_S`, `CRAWLER_CIRCUIT_BREAKER_THRESHOLD`, `CRAWLER_CIRCUIT_BREAKER_RESET_S`.
- `src/scraping/browser_fetch.py` — `validate_local_proxy_url` enforcement, `proxy_url` config support on `PlaywrightFetcher`, non-challenge `502`/`503`/`504` transient mapping with preserved headers, `X-Lead-Egress-Error` classification, and shielded `new_context()` cleanup inside `try/finally` under cancellation in `_guarded_page`.
- `src/scraping/engine_adapters.py` — Forwarded `proxy_url` on `PlaywrightCrawlerEngine`.
- `src/scraping/engine_router.py` — Integrated `HostThrottle`, `HostCircuitBreaker`, `NetworkRecoveryConfig` bounded transient retry, `Retry-After` recording, and `UniversalFetcher.network_health()`.
- `src/scraping/isolated_service.py` — Queried `/run/egress/control.sock` during `op: "health"` to expose sanitized `egress` health alongside engine availability.
- `src/scraping/remote_engine.py` — Cached `last_health` from `IsolatedCrawlerEngine.check_health()`.
- `src/scraping/crawl4ai_engine.py` — Preserved `X-Lead-Egress-Error` and non-challenge `502`/`503`/`504` transient classification.
- `src/scraping/agent_browser.py` — Mapped `X-Lead-Egress-Error` on main-frame navigation failures.

**Docker and environment configuration:**
- `deploy/Dockerfile.egress` — Added `HEALTHCHECK` running `python -m src.net.egress_gateway health`.
- `docker-compose.saas.yml` — Added `stop_grace_period: 10s`, control socket & bounded gateway limits on `egress`, isolated `CRAWLER_UPSTREAM_PROXY_*` injection on `egress` only, and recovery config defaults on `crawler`.
- `.env.saas.example` — Added documented Phase 6 network profile, gateway limit, and recovery variables.

**Tests, probes, benchmarks, and verification:**
- `tests/test_network_proxy.py` (10 tests)
- `tests/test_network_recovery.py` (9 tests)
- `tests/test_phase6_network_integration.py` (3 real Docker container tests)
- `tests/test_agent_browser.py` (added `test_cancellation_during_new_context_closes_created_context`)
- `tests/security/phase6_network_probe.py` (inside-container probe exercising DNS rebinding, TLS leaf verification, private redirects, and all 4 engines under `built_in_egress` and `authorized_upstream`)
- `scripts/benchmark_network_proxy.py`
- `scripts/verify_phase6_network.py`

**Evidence & documentation artifacts:**
- `docs/phase6-network-benchmark.json`
- `docs/phase6-network-evidence.json`
- `docs/phase6-verification-results.json`
- `PHASE6_NETWORK_PROXY_INTEGRATION.md`
- `bug.md`
- `project-context.md`

---

## 6. Actual Docker Networking Configuration

Verified in `docker-compose.saas.yml` and inspected via `RealPhase6NetworkIntegrationTests.test_egress_and_crawler_container_hardening_and_health`:

- **`crawler` service (`deploy/Dockerfile.crawler`, plus optional `crawl4ai` / `agent-browser` overlays):**
  - `network_mode: none` — zero network interfaces beyond loopback; direct TCP/UDP egress fails with `ENETUNREACH`.
  - `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, `seccomp=./deploy/security/chromium-seccomp-v1.json`, `init: true`, non-root UID/GID `10001:10001`.
  - Hard limits: `pids_limit: 256` (`CRAWLER_PIDS_LIMIT`), `mem_limit: 1536m` (`CRAWLER_MEM_LIMIT`), `cpus: 1.5` (`CRAWLER_CPU_LIMIT`), `shm_size: 512m`, `tmpfs: ["/tmp:rw,nosuid,size=256m"]`.
  - Volumes: `egress_socket:/run/egress`, `crawler_rpc:/run/crawler`.
  - Environment: `CRAWLER_EGRESS_PROXY=http://127.0.0.1:8888`, `CRAWLER_EGRESS_SOCKET=/run/egress/gateway.sock`, `CRAWLER_EGRESS_CONTROL_SOCKET=/run/egress/control.sock`, `CRAWLER_RPC_SOCKET=/run/crawler/crawler.sock`, `CRAWLER_INTERNAL_TOKEN`, and bounded recovery config (`CRAWLER_TRANSIENT_MAX_RETRIES`, `CRAWLER_HOST_MIN_INTERVAL_S`, `CRAWLER_CIRCUIT_BREAKER_THRESHOLD`). **Never receives `CRAWLER_UPSTREAM_PROXY_*` credentials.**
- **`egress` service (`deploy/Dockerfile.egress`):**
  - Networks: `[crawler_outbound]` only — isolated from internal `backend` (PostgreSQL/Redis) and `web_api` networks.
  - Hardening: `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, non-root UID/GID `10001:10001`, `pids_limit: 64`, `mem_limit: 128m`, `cpus: 0.5`, `tmpfs: ["/tmp:rw,noexec,nosuid,size=16m"]`, `stop_grace_period: 10s`.
  - Zero published host ports (`ports: []`). Shares `egress_socket:/run/egress` containing `0600` Unix sockets `/run/egress/gateway.sock` and `/run/egress/control.sock`.
  - Healthcheck: `python -m src.net.egress_gateway health` every 10s (`3s` timeout, `5s` start-period, `3` retries).
- **`worker` & `api` services:** Communicate with `crawler` solely over `crawler_rpc:/run/crawler/crawler.sock` authenticated by `CRAWLER_INTERNAL_TOKEN`.

---

## 7. Built-in Proxy Functionality

Implemented across `src/net/egress_gateway.py`, `src/net/network_policy.py`, `src/net/proxy_metrics.py`, `src/net/recovery.py`, and `src/scraping/engine_router.py`:

- **Protocol & TLS Handling:** Supports HTTP `GET`/`HEAD` requests (ports `80`/`443`) and HTTPS `CONNECT :443` tunnels without TLS interception, custom certificate authorities, or `--ignore-certificate-errors`. Origin server certificates and hostnames continue to be verified end-to-end by `limited_http.py` and Chromium/Patchright.
- **Connection & Host Bounds (`EgressLimits`):**
  - Global concurrent connection cap (`CRAWLER_EGRESS_MAX_CONNECTIONS`, default `64`).
  - Per-hostname and per-resolved-IP concurrent connection cap (`CRAWLER_EGRESS_MAX_HOST_CONNECTIONS`, default `8`).
  - Timeouts: header read (`5.0s`), TCP/upstream connect (`5.0s`), keep-alive idle (`15.0s`), and tunnel/request connection deadline (`60.0s`).
  - Transfer budgets: per-connection bidirectional cap (`16_000_000` bytes default in `EgressLimits`, overridden in Compose to `4_000_000`) plus persistent-latched gateway aggregate cap (`CRAWLER_EGRESS_MAX_AGGREGATE_BYTES`, default `536_870_912` / 512 MiB). Once aggregate exhaustion latches (`_aggregate_exhausted_flag`), new requests are rejected (`429` `limit_exceeded`) and `health_snapshot()["ok"]` turns `False` so orchestrators can recycle the container.
- **DNS-Validated Connection Pooling (`_UpstreamConnectionPool`):** Reuses HTTP keep-alive connections (`pool_max_idle=16`, `pool_max_per_host=2`, `pool_idle_ttl_s=10.0s`) strictly keyed by validated `(ip, port)` **after** running fresh per-request `_target` / `resolve_public_target` DNS validation. If DNS changes to a prohibited or different IP, the pooled socket for the old IP is never reused for the disallowed IP. Non-poolable responses (`Transfer-Encoding: chunked`, `Connection: close`, status `>= 400`, missing `Content-Length`, or `authorized_upstream` requests) close upstream sockets immediately and propagate `Connection: close`. Idle client keep-alive read timeouts (`request_index > 0`) close cleanly without emitting an unsolicited `504`.
- **Header Hygiene & Structured Errors:** Strips hop-by-hop, `proxy-*`, and `x-lead-egress-*` headers (`_STRIP_REQ_HEADER_PREFIXES` / `_STRIP_RESP_HEADER_PREFIXES`), rejects duplicate or conflicting `Content-Length` + `Transfer-Encoding` framing headers, and classifies proxy failures via `X-Lead-Egress-Error` (`policy_denied` `403`, `limit_exceeded` `429`, `timeout` `504`, `malformed` `400`, `connect_failed` `502`, `shutting_down` `503`).
- **Observability & Graceful Shutdown:** `ProxyMetrics` tracks `active_connections`, `total_connections`, `connection_successes`, `connection_failures`, `request_timeouts`, `policy_denials`, `resource_limit_violations`, `bytes_sent`, `bytes_received`, `total_transfer_bytes`, `pool_reused_connections`, `pool_idle_connections`, `avg_request_duration_ms`, `avg_connect_duration_ms`, `gateway_available`, `draining`, `network_mode`, `upstream_enabled`, and `upstream_policy`. `/run/egress/control.sock` serves `health` and `metrics` operations with zero URLs, headers, IP addresses, or credentials, and `isolated_service.py` (`op: "health"`) and `UniversalFetcher.network_health()` propagate it. On `SIGTERM`/`SIGINT`, `EgressGateway.shutdown()` enters draining mode, awaits in-flight connections up to `shutdown_grace_s` (`5.0s`), closes idle pooled sockets, and unlinks `/run/egress/*.sock`.
- **Bounded Recovery (`src/net/recovery.py`):** `CrawlerRouter` enforces bounded retries (`CRAWLER_TRANSIENT_MAX_RETRIES`, capped at 3, default 2) strictly for `FailureKind.TRANSIENT` errors using exponential backoff floored by parsed/clamped `Retry-After` headers (429/503), per-host spacing (`HostThrottle`), immediate cancellation awareness (`wait_with_cancellation`), and per-host circuit breaking (`HostCircuitBreaker`, default threshold `5`, never opening on HTTP 401/403). `FailureKind.POLICY_DENIED` and `FailureKind.ACCESS_DENIED` (including challenge 403/503 HTML) terminate immediately with zero retry and zero alternative routing/fallback.

---

## 8. Optional Upstream Support and Limitations

Three operator-configured network profiles are supported via `CRAWLER_NETWORK_MODE` (`NetworkProfile.from_env` in `src/net/network_policy.py`):

1. `built_in_egress` (default): Standalone self-hosted operation via `EgressGateway` with zero external proxy.
2. `disabled_upstream`: Standalone built-in operation that **fails closed** (`NetworkConfigError`) if `CRAWLER_UPSTREAM_PROXY_URL` is non-empty.
3. `authorized_upstream`: Optional integration with an operator-owned external HTTP/HTTPS proxy. Fails closed unless all of the following hold:
   - `CRAWLER_UPSTREAM_PROXY_URL` uses `http://` or `https://` with an explicit valid port and no path, query, fragment, or invalid characters.
   - `CRAWLER_UPSTREAM_PROXY_POLICY=pinned_ip`.
   - `CRAWLER_UPSTREAM_PROXY_ACKNOWLEDGED=1`.

**Security Analysis & Why `delegate_dns` Remains Permanently Disabled:**
- Allowing an external upstream proxy to resolve DNS (`delegate_dns`) delegates destination-IP selection outside Lead-Brain's `url_guard` boundary. An external proxy could resolve a permitted hostname directly to RFC1918/loopback/cloud-metadata addresses on its network or suffer DNS rebinding without Lead-Brain visibility. `NetworkProfile.from_env` explicitly raises `NetworkConfigError` for `CRAWLER_UPSTREAM_PROXY_POLICY=delegate_dns`.
- Under `pinned_ip`, Lead-Brain resolves and validates DNS locally via `resolve_public_target` on ports `80`/`443` before forwarding (`CONNECT <pinned_ip>:<port>` for TLS, or origin HTTP request on `<pinned_ip>`), keeps `CRAWLER_UPSTREAM_PROXY_USERNAME` / `CRAWLER_UPSTREAM_PROXY_PASSWORD` exclusively in the `egress` container, injects `Proxy-Authorization` only on the hop to `upstream.host:upstream.port`, and strips `Proxy-*` headers cleanly. Crawlers and browser agents remain bound to `http://127.0.0.1:8888`, reject arbitrary `CrawlRequest.proxy` values, and reject non-loopback `validate_local_proxy_url` values.
- **Residual Upstream Limitation:** Even with `pinned_ip`, Lead-Brain can only verify the address literal placed in the proxy request; it cannot inspect the external proxy's own outbound kernel socket peer or prevent a misconfigured external proxy from honoring internal redirects or overriding target routing. Consequently, `authorized_upstream` must only be enabled with trusted, operator-controlled upstream infrastructure and remains **disabled by default**.

---

## 9. Security Verification Evidence

Verified across `tests/test_network_proxy.py` (10 tests), `tests/test_network_recovery.py` (9 tests), `tests/test_phase6_network_integration.py` (3 Docker container tests), `tests/security/phase6_network_probe.py` (`docs/phase6-network-evidence.json`), `tests/test_phase32_browser.py` (`/tmp/lead-phase32-evidence.json`), and `tests/test_container_security_integration.py`:

- **Profile fail-closed & credential isolation:** Rejected invalid network modes, `disabled_upstream` with configured URL, missing acknowledgment / non-`pinned_ip` / `delegate_dns` in `authorized_upstream`, non-loopback `validate_local_proxy_url`, and verified upstream credentials are absent from `egress` health JSON, `crawler` container env (`test_egress_and_crawler_container_hardening_and_health`), and origin HTTP requests (`test_authorized_upstream_pinned_ip_isolates_credentials_and_blocks_private_targets`).
- **DNS rebinding, private IPv4/IPv6 & redirect blocking:**
  - `phase6_network_probe.py` (real isolated crawler container): across HTTP & HTTPS in both `built_in_egress` and `authorized_upstream` (`pinned_ip`), changing UDP DNS `127.0.0.2` -> `127.0.0.3` blocked `http`, `browser`, `crawl4ai`, and `browser_use`, **including when adapter-level `validate_public_http_url` / `_route_request_allowed` checks were mocked to return allowed** (proving independent gateway enforcement). Destination counters: **`allowed: 17`, `prohibited: 0`**; `_LocalUpstreamFixture` observed **`upstream_prohibited_targets: 0`** across 8 upstream requests. Private `302` redirect -> `http://127.0.0.1:5432/` blocked (`private_redirect_blocked: true`); TLS hostname mismatch (`mismatch.other.test`) rejected (`tls_hostname_mismatch_rejected: true`).
  - Phase 3.2 real browser security probe (`test_phase32_browser`, executed inside the Phase 6 gate): all 9 DNS scenarios passed (`45` allowed destination connections, **`0` prohibited connections**), active Chromium `156.0.8078.4` namespace/PID/network + Seccomp-BPF sandbox confirmed, HTTP/HTTPS response limits & cancellation passed (peak whole-cgroup memory `387,624,960` bytes / `369.7 MiB`).
- **Limits, malformed inputs, slow timeouts, exhaustion & recovery (`test_network_proxy.py`, `test_network_recovery.py`):** Verified global concurrency exhaustion, per-host/per-IP exhaustion (`429` `limit_exceeded`), aggregate byte cap latch (`health["ok"] == False`), oversized/redirect loops, slow header/idle timeouts (`504` `timeout`), malformed HTTP requests/framing (`400` `malformed`), graceful drain (`503` `shutting_down` after draining closes), real `docker stop`/`start` recovery of `lead-egress-1`, challenge 403/503 terminal `ACCESS_DENIED` without retry/fallback, `Retry-After` backoff respecting cancellation, and `HostCircuitBreaker` isolation from 403s.

---

## 10. Compatibility Results for All Four Engines

Measured inside the hardened container (`docs/phase6-network-evidence.json` via `tests/security/phase6_network_probe.py`) and end-to-end across `lead-crawler-1` -> `lead-egress-1` (`tests/test_phase6_network_integration.py`, `tests/test_crawl4ai_integration.py`, `tests/test_agent_browser_integration.py`):

| Engine | `built_in_egress` HTTP | `built_in_egress` HTTPS | `authorized_upstream` (`pinned_ip`) HTTP | `authorized_upstream` (`pinned_ip`) HTTPS | Stale-Adapter DNS Rebind Block | Docker Container `stop`/`start` Recovery |
|---|---|---|---|---|---|---|
| **Native HTTP (`http`)** | `success=true` (200) | `success=true` (200) | `success=true` (200) | `success=true` (200) | Blocked (`0` prohibited) | Recovered cleanly (200) |
| **Playwright (`browser`, 1.65.3 / Patchright 1.64.4)** | `success=true` (200) | `success=true` (200) | `success=true` (200) | `success=true` (200) | Blocked (`0` prohibited) | Recovered cleanly (200) |
| **Crawl4AI (`crawl4ai`, 0.9.6)** | `success=true` (200) | `success=true` (200) | `success=true` (200) | `success=true` (200) | Blocked (`0` prohibited) | Recovered cleanly (200) |
| **Browser Use (`browser_use`, 0.11.13)** | `success=true` (200, `publication_eligible=false`) | `success=true` (200, `publication_eligible=false`) | `success=true` (200, `publication_eligible=false`) | `success=true` (200, `publication_eligible=false`) | Blocked (`0` prohibited) | Verified candidate boundary + 6 real Ollama loops (`test_agent_browser_integration`) |

All four engines route exclusively over the enforced proxy/egress boundary, preserve sandbox/seccomp/non-root/networkless invariants, expose no proxy or upstream credentials to the agent/browser, and emit normalized contract results (`publication_eligible=false` retained for `browser_use`).

---

## 11. Network Performance Benchmarks

Measured via `.venv/bin/python scripts/benchmark_network_proxy.py` and saved in `docs/phase6-network-benchmark.json` (`environment: "offline_loopback_fixture"`). Each profile executed identical loopback workloads (20 sequential HTTP fetches, 10 sequential HTTPS `CONNECT` fetches, 10×100 KiB HTTP transfers, 8-way concurrent burst, shutdown+restart recovery) under `max_connections=32` (`legacy_unpooled` with `pool=0`, `host_max=8`; Phase 6 profiles with `host_max=4`, `built_in_egress` with `pool=16/4`):

| Metric | `legacy_unpooled` | `phase6_built_in_egress` | `phase6_authorized_upstream_pinned` |
|---|---:|---:|---:|
| Cold HTTP latency (`ms`) | `6.007` | `4.703` | `5.090` |
| Warm HTTP avg latency (`ms`) | `5.866` | `4.346` | `6.879` |
| HTTP p95 latency (`ms`) | `6.963` | `5.115` | `8.444` |
| HTTPS CONNECT avg latency (`ms`) | `15.060` | `12.027` | `12.319` |
| HTTPS CONNECT p95 latency (`ms`) | `31.846` | `19.299` | `15.876` |
| Avg gateway connect (`ms`) | `1.514` | `1.344` | `1.076` |
| Origin connections (20 HTTP reqs) | `20` | `1` | `20` |
| Pool reused connections | `0` | `30` | `0` |
| Transfer throughput (`MiB/s`) | `11.307` | `15.455` | `12.930` |
| 8-way burst (ok / limited) | `8 / 0` | `4 / 4` | `4 / 4` |
| CPU seconds | `0.381` | `0.2895` | `0.3573` |
| Peak `tracemalloc` (bytes) | `1,080,560` | `928,385` | `1,387,790` |
| Process max RSS (`KiB`) | `40,820` | `41,076` | `42,228` |
| Restart recovery time (`ms`) | `3.478` | `2.622` | `3.202` |
| Total metered transfer bytes | `1,082,686` | `1,079,728` | `1,081,428` |

*Scope note:* These numbers reflect a single-host offline loopback fixture (`127.0.0.1` / `127.0.0.2`), measuring relative gateway overhead and keep-alive reuse rather than open-internet latency or production scale capacity. In `phase6_built_in_egress`, keep-alive pooling reduced 20 sequential HTTP origin dials from `20` to `1` (`30` total pool reuses across HTTP sequential + throughput stages), cutting warm HTTP latency by ~26% (`5.866 ms` -> `4.346 ms`) and raising throughput (`11.307` -> `15.455 MiB/s`).

---

## 12. Complete Regression Results

Final combined release gate run via `AGENT_MODEL_URL=http://127.0.0.1:11435 .venv/bin/python scripts/verify_phase6_network.py` (archived in `docs/phase6-verification-results.json`):

- **Gate stages executed (17/17 exit code `0`):** `base-build`, `crawl4ai-build`, `agent-build`, `native-fixture-build`, `crawl4ai-fixture-build`, `agent-fixture-build`, `base-compose`, `http-compose`, `agent-compose`, `agent-fixture-compose`, `startup`, `redis`, `full-suite`, `http-only-startup`, `http-only-tests`, `compile`, `whitespace`.
- **Full Python suite (`full-suite`):** **1,181 executed, 1,181 passed, 0 failed, 0 errors, 0 skipped** in `348.392s`, including:
  - `tests.test_postgres_integration` (real PostgreSQL): **22 passed**
  - `tests.test_phase11_arq_integration` (real multiprocess Redis/ARQ + PostgreSQL): **4 passed**
  - `tests.test_container_security_integration` (real Docker crawler + sandboxed Chromium): **5 passed**
  - `tests.test_phase32_browser` (real Chromium DNS rebinding + HTTP/HTTPS resource limits): **1 passed**
  - `tests.test_crawl4ai_integration` (real Crawl4AI `0.9.6` + PostgreSQL/SQLite/search pipeline): **3 passed**
  - `tests.test_agent_browser_integration` (real Browser Use `0.11.13` + Ollama `qwen2.5:1.5b`): **6 passed**
  - `tests.test_network_proxy` (built-in proxy & upstream fixtures): **10 passed**
  - `tests.test_network_recovery` (retry, `Retry-After`, throttle, circuit breaker, cancellation): **9 passed**
  - `tests.test_phase6_network_integration` (real `egress` + `crawler` hardening, 4-engine gateway recovery, inside-container security probe): **3 passed**
- **Explicit HTTP-only Docker deployment (`http-only-tests`):** **3 executed, 3 passed, 0 failed, 0 skipped** (`RealCrawlerContainerTests`) in `0.563s`.
- **Earlier gate runs resolved during Phase 6 (recorded cleanly, not counted as passing):**
  1. Initial gate run had 3 failures before fixing persistent aggregate-budget health latching, silent closure of idle keep-alive timeouts when `request_index > 0`, and Chromium host-concurrency defaults (`64`/`8`).
  2. Subsequent run hit 1 intermittent cancellation race in `tests.test_phase32_browser`, resolved by shielding `self._browser.new_context(...)` inside `try/finally` in `PlaywrightFetcher._guarded_page` (`src/scraping/browser_fetch.py`) and adding `test_cancellation_during_new_context_closes_created_context` in `tests/test_agent_browser.py`.
  3. One build run stopped on host disk exhaustion (`No space left on device`), resolved by pruning stale Docker build cache/images (`27.89 GiB` reclaimed, leaving `24 GiB` free) before the final green rerun.
- **Cleanup verified:** Disposable `lead-crawler-1`, `lead-egress-1`, `lead-phase6-redis`, and the temporary `127.0.0.1:11435` Ollama server were stopped/removed after verification; pre-existing `lead-postgres-1` and model/images remain intact.

---

## 13. Self-Hosting and Configuration Commands

### Default Built-in Self-Hosted Egress (Recommended)

```sh
export CRAWLER_INTERNAL_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export CRAWLER_NETWORK_MODE=built_in_egress

docker compose -f docker-compose.saas.yml build egress crawler
docker compose -f docker-compose.saas.yml up -d --wait egress crawler
```

To include optional Crawl4AI and restricted Browser Use in the isolated `crawler` service, append `-f docker-compose.crawl4ai.yml -f docker-compose.agent-browser.yml` to the Compose commands above.

### Health, Metrics, and Strict Disabled-Upstream Profile

```sh
# Inspect sanitized egress health & operational counters (zero URLs/headers/secrets)
docker compose -f docker-compose.saas.yml exec -T egress python -m src.net.egress_gateway health
docker compose -f docker-compose.saas.yml exec -T egress python -m src.net.egress_gateway metrics

# Inspect combined crawler + egress health over authenticated crawler Unix RPC
docker compose -f docker-compose.saas.yml exec -T crawler python -m src.scraping.isolated_service health

# Strict built-in-only mode (fails closed if any CRAWLER_UPSTREAM_PROXY_URL is set)
export CRAWLER_NETWORK_MODE=disabled_upstream
```

### Optional Operator-Authorized Upstream (`pinned_ip` Only)

Configure only on trusted operator-owned proxies (`CRAWLER_UPSTREAM_PROXY_*` variables are mounted only into `egress`, never `crawler`):

```sh
export CRAWLER_NETWORK_MODE=authorized_upstream
export CRAWLER_UPSTREAM_PROXY_URL="https://proxy.operator.internal:8443"
export CRAWLER_UPSTREAM_PROXY_POLICY=pinned_ip
export CRAWLER_UPSTREAM_PROXY_ACKNOWLEDGED=1
export CRAWLER_UPSTREAM_PROXY_USERNAME="svc-egress"
export CRAWLER_UPSTREAM_PROXY_PASSWORD="<operator-secret>"
docker compose -f docker-compose.saas.yml up -d --wait egress crawler
```

Setting `CRAWLER_UPSTREAM_PROXY_POLICY=delegate_dns` or omitting `CRAWLER_UPSTREAM_PROXY_ACKNOWLEDGED=1` fails gateway startup immediately (`exit code 2`).

### Reproduce Benchmarks and Verification Gate

```sh
# Offline proxy performance benchmark -> docs/phase6-network-benchmark.json
.venv/bin/python scripts/benchmark_network_proxy.py

# Full Phase 6 release gate (requires leadbrain_phase11_test DB, Docker, and local Ollama qwen2.5:1.5b)
AGENT_MODEL_URL=http://127.0.0.1:11435 .venv/bin/python scripts/verify_phase6_network.py
```

---

## 14. Remaining Limitations

1. **Controlled offline/fixture evidence vs public web:** Latency, throughput, circuit-breaking, and 4-engine compatibility were verified on controlled loopback/UDP-DNS/Docker fixtures, not live public-site crawl matrices, CDN edge cases, or sustained multi-tenant load.
2. **External upstream verification boundary:** Under `authorized_upstream` (`pinned_ip`), Lead-Brain pins resolved IPs in its outgoing proxy request and isolates credentials in `egress`, but cannot cryptographically verify an external proxy's own outbound socket peer or internal redirect handling. `delegate_dns` stays permanently disabled.
3. **Browser decompression containment:** Chromium CDP byte monitoring remains the approved development-only layered containment model (measured termination + cgroup bounds) rather than an exact pre-decompression byte cap; native HTTP retains exact stream-level byte enforcement.
4. **Intentionally excluded capabilities:** Adaptive multi-engine routing, public proxy list scraping, IP rotation, residential proxy services, CAPTCHA bypass, TLS MITM inspection, and public internet deployment were deliberately not implemented.

---

## 15. Explicit Decision for Phase 7

- **Phase 7 (separately authorized controlled development):** **GO** — all self-hosted built-in proxy bounds, network profiles, operational observability, transient failure recovery, Docker isolation, 4-engine compatibility, benchmarks, and 1,181 + 3 regression checks passed without weakening Phases 3–5 security invariants.
- **Production deployment:** **NO-GO** — public production rollout remains unapproved due to development-only browser decompression containment, offline-fixture-only network validation, and remaining Phases 1–5 SaaS operational prerequisites. **Stop after Phase 6.**

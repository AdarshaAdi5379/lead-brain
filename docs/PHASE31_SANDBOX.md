# Phase 3.1 sandbox compatibility and verification

Follow-up: [Phase 3.2 browser security](../PHASE32_BROWSER_SECURITY.md) records the real changing-DNS fixture, decompression monitoring, measurements and current Phase 4 decision. The Phase 3.1 results below are historical checkpoints.

## Diagnosis (2026-12-08)

Host: Ubuntu 24.04.5, Linux 7.0.0-44-generic x86_64. Docker Engine 29.8.2, containerd 2.3.6, runc 1.5.1; rootful Docker, cgroup v2, Docker AppArmor and seccomp enabled. `systemd-detect-virt` returned `none`. No nested virtualization restriction was observed. Host shell UID 1000 had no effective capabilities or seccomp filter. The container runs UID/GID 10001, no capabilities, no-new-privileges, `docker-default (enforce)`, private shared memory 512 MiB, and no network interface except loopback. SELinux is not in the active LSM list.

The earlier attribution of all failures to host AppArmor was incorrect. Two independent operations were observed:

- Host `strace unshare -Ur true`: `unshare(CLONE_NEWUSER)=0`, then UID-map write returned EPERM. The kernel audit log showed transition from `unconfined` to `unprivileged_userns` and an AppArmor `sys_admin` denial. This explains the host CLI probe, not the container failure.
- Container with Docker's built-in seccomp: `unshare -Ur` failed at namespace creation. With the versioned Playwright profile it succeeded, including mapping UID 10001 to namespace UID 0, while `docker-default` stayed enforced. The original container namespace blocker was seccomp.

The original floating Debian Trixie image (glibc 2.41) then crashed in the zygote after successful namespace creation/mapping. Kernel logs and a syscall trace showed SIGSEGV in libc after a clone using CLONE_SETTLS. The precise libc defect was not established. An explicit Bookworm base removed that observed crash and exposed `sys_chroot("/proc/self/fdinfo/")` denial. Playwright's profile gates chroot on CAP_SYS_CHROOT, which Lead-Brain deliberately drops. Permitting the syscall without granting a host capability lets Chromium chroot inside its own user namespace. Finally, the full browser exceeded the old 128-PID cgroup limit; `pids.events` recorded exhaustion. The bounded default is now 256.

## Small correction and provenance

`deploy/security/chromium-seccomp-v1.json` derives from Playwright revision `ae935a43d9e376e4759548f6b3c6905c7b282333`, with only `chroot` added to its unconditional namespace syscall group. The profile retains default-deny behavior and the upstream capability conditions for other privileged syscalls. Chroot outside a user namespace still requires kernel capabilities the container does not have. No SYS_ADMIN or SYS_CHROOT capability is granted. AppArmor remains Docker's enforcing default; no host policy or sysctl was changed.

The crawler image uses explicit `python:3.12-slim-bookworm`, Patchright 1.64.4 and Playwright 1.65.3. Browser installation is performed by Patchright; its matching installed revision is 1248, Chromium 156.0.8078.4. Isolated mode launches that full Chromium (`channel=chromium`) through the selected library. A separately selected Playwright installation must install its own matching browser; the two libraries are not interchangeable binary revisions. The image base tag still needs a digest pin for byte-identical future builds.

Sources reviewed: [Playwright Docker guidance](https://playwright.dev/docs/docker), [pinned official seccomp profile](https://github.com/microsoft/playwright/blob/ae935a43d9e376e4759548f6b3c6905c7b282333/utils/docker/seccomp_profile.json), [Chromium AppArmor guidance](https://chromium.googlesource.com/chromium/src/+/main/docs/security/apparmor-userns-restrictions.md). Lead-Brain retains private IPC/shared memory and zero capabilities instead of adopting host IPC or development SYS_ADMIN suggestions. Chromium's unconfined AppArmor example is not used.

## Startup and administrator checks

The service probes the actual sandbox status page, JavaScript and a PNG screenshot, then closes the probe context before reporting browser availability. It requires namespace, PID/network namespace and Seccomp-BPF status. A failed probe leaves the authenticated health endpoint available with a registry reason and unhealthy browser status; it does not repeatedly launch a broken browser on each request. The CLI probe exits nonzero with a classified failure. No unsandboxed fallback exists in isolated mode.

```sh
docker compose -f docker-compose.saas.yml build crawler egress
docker compose -f docker-compose.saas.yml up -d egress crawler
docker compose -f docker-compose.saas.yml run --rm --no-deps -T crawler python -m src.scraping.sandbox_probe
docker compose -f docker-compose.saas.yml exec crawler sh -c 'cat /sys/fs/cgroup/pids.events /sys/fs/cgroup/memory.events'
```

Set a random CRAWLER_INTERNAL_TOKEN of at least 32 characters before Compose commands. Docker validates a required token even for unrelated service operations. For explicit HTTP-only self-hosting, set `CRAWLER_SERVICE_ENGINE=http`; the worker still selects `isolated`. Rendering and screenshots then report unsupported, while ordinary HTTP fetches remain usable. There is no implicit downgrade of a rendering request.

Run the standalone probe in its own disposable container. Executing a second browser probe inside an already running browser service failed with `browser_runtime_failure` during this session; that combined workload is not a verified diagnostic mode within the existing PID budget. The service itself probes before accepting work, and its authenticated health endpoint reports that result without launching another browser.

Supported hosts need Linux user/PID/network namespaces, seccomp-BPF, cgroup resource limits, an enforcing container policy allowing namespace creation, and the versioned seccomp profile. The current host can initialize the sandbox under this configuration; no administrator host change is proposed. If another host denies the container under AppArmor, collect its actual audit records before designing a narrow policy. Do not apply a blanket userns sysctl change.

Free VM alternative: use a dedicated Debian 12 x86_64 VM with Docker/Compose, 4 vCPUs, at least 4 GiB RAM and 20 GiB free disk, then run this same Compose and controlled fixture suite. KVM device access and QEMU 8.2.2 are available on the current machine, but a guest was not installed or booted. A VM is an available deployment option, not verified guest evidence. Keep crawler network separation inside the guest and avoid host port forwarding to private services.

Rollback: stop the crawler, restore the previous image/Compose/profile from a reviewed version, and restart in explicit HTTP-only mode. Removing the seccomp profile reintroduces the browser namespace denial; it does not enable an unsafe browser. There is no host policy to unload or global security setting to restore.

## Resource bounds and limits

The gateway caps individual connections, including HTTPS tunnels. The service bridge additionally caps aggregate bytes delivered over all connections during a crawler process lifetime (default 64 MB, `CRAWLER_MAX_LIFETIME_TRANSFER_BYTES`). This is a coarse upper bound for any one page and for concurrent pages; it is not a separate decoded-byte budget per browser response. Overflow stops forwarding, marks fetches partial/failed, withholds screenshots and fails health checks. Reset requires a crawler restart; the configured lifetime restart also resets it. Browser HTTP/2 multiplexing and TLS remain opaque to the gateway. Decompression and JavaScript-generated DOM are bounded by the cgroup memory ceiling, not by post-render text length checks. CPU, 256 PIDs, private 512 MiB shm, 1536 MiB memory and context semaphores provide additional bounds. RPC operations have a 50-second deadline; fetch and screenshot navigation have tighter configured deadlines.

Rendered DOM and screenshot caps bound returned evidence. They do not prove that Chromium avoided allocating larger intermediate objects. Incomplete browser responses and internal error documents cannot be published as successful pages. Existing worker guards reject partial/failed crawls before replacing committed intelligence. The trusted worker still owns database publication and billing.

## Verification

Direct real sandbox evidence: Chromium 156.0.8078.4 reported `Layer 1 Sandbox Namespace`, PID namespaces Yes, Network namespaces Yes, Seccomp-BPF sandbox Yes and adequate sandbox protection under non-root, read-only, capability-free, networkless Docker execution. Final suite and remaining acceptance gaps are recorded in `bug.md`; passing startup alone is not Phase 4 approval.

The complete regression run executed 1,124 tests in 53.582 seconds, OK with two separately gated browser tests skipped. Those two real browser tests were explicitly run again after strengthening download/aggregate-byte assertions and passed in 20.589 seconds. They exercised authenticated rendered fixture navigation and a disposable container probe covering sandbox status, JavaScript, screenshots, controlled redirects, prohibited script/frame/image/WebSocket targets, service worker restrictions, actual download cancellation, cancellation/context cleanup, screenshot limits, oversized results, concurrency, browser crash/restart, aggregate transfer exhaustion and direct network denial. PostgreSQL (21 tests) and multiprocess Redis/ARQ (four tests) ran against real isolated services using offline crawling fixtures. Explicit HTTP-only Docker mode separately passed all three container integration tests in 0.598 seconds. Compilation, scoped whitespace and production/fixture Compose configurations passed.

Changed implementation files: `src/scraping/browser_fetch.py`, `engine_adapters.py`, `isolated_service.py`, `remote_engine.py`, new `sandbox_probe.py`, and `src/net/egress_gateway.py` (test-only fixture routes). Deployment changes: `deploy/Dockerfile.crawler`, new `deploy/security/chromium-seccomp-v1.json`, `requirements-crawler.txt`, `docker-compose.saas.yml`, `.env.saas.example`. Tests: new `tests/test_sandbox_preflight.py`, new `tests/browser_security_probe.py`, extended `tests/test_container_security_integration.py`. Updated engineering context: `README.md`, `deploy/README.md`, `bug.md`, `project-context.md`, `saas_migration_plan.md`, `docs/PHASE3_SECURITY.md`, and this document. No database migration was added.

**P0-3 incomplete; Phase 4 NO-GO.** A real changing-DNS/rebinding browser fixture remains unverified; deterministic resolver tests are not equivalent evidence. Browser TLS response decompression remains bounded by cgroups rather than an exact per-response decoded-byte cap. Real browser startup is now verified, which removes the original blocker, but does not close every required acceptance test.

# Phase 11 — Final stabilization and open-source release readiness

## Current decision — 2026-12-14

**GO for the reviewed self-hosted source archive only. NO-GO for prebuilt distributions and public production.** This decision supersedes the licensing and release decisions below. This checkpoint preceded the separate [Phase 12 managed work](PHASE12_MANAGED_SAAS.md).

### Source terms and distribution boundary

- Applied the owner’s authorization to Lead-Brain-owned code under [AGPL-3.0-only](LICENSE), preserving the contributor copyright in [NOTICE](NOTICE). Version 3 only was chosen because no later-version grant was requested. Other rights holders retain their terms. The [distribution guide](docs/LICENSING.md) covers notices, changes and the remote source offer for modified versions.
- The [inventory](docs/phase11-dependencies.tsv) covers 331 Python and 170 web package occurrences. The archive ships recipes and lockfiles. It includes Apache terms and the modification notice for the Playwright sandbox profile, both Valkey BSD notices, the Browser Use MIT text and the [Crawl4AI terms](docs/licenses/Crawl4AI-0.9.6-LICENSE.txt). UncleCode credit appears in NOTICE, NOTICE.crawl4ai, README, installer, Python and agent help and dashboard credits. Preserve credit for public use and publications. [AGPL section 7(b)](https://opensource.org/license/agpl-v3) allows reasonable attribution. The separate adapter ships without upstream Crawl4AI code. No conflicting dependency identified in this source scope.
- Defer prebuilt web bundles, executables and container images. Review exact native and OS payloads, optional integration terms and attribution, corresponding source, LGPL relinking, MPL files, browser and codec rights before any such release. Earlier Widevine-bearing layers remain excluded. Discovery data has separate provider terms. The Actor release and its Phase 21 roadmap remain separate.

### Valkey replacement and targeted evidence

Compose, SaaS CI and disposable verification services now pin [Valkey 8.1](https://valkey.io/topics/releases/) Alpine by digest in [Compose](compose.yaml). The actual server reported 8.1.13 GA. It uses [BSD-3-Clause](docs/licenses/Valkey-COPYING.txt). The Redis protocol, Python client, service alias and ARQ settings remain. Normal installation no longer fetches a Redis server. The optional offline converter requires the operator’s existing pinned Redis 7.4.12 image with pulls disabled.

| Targeted check | Current result |
| --- | --- |
| Real PostgreSQL and Valkey, disposable storage | All six tests in tests.test_phase11_arq_integration passed in 24.605 seconds. Covered duplicate delivery, publication and accounting, unavailable provider, two process recovery paths and cancellation/refund. |
| Cache and live events | Conditional writes, readback and positive TTL passed. A real Pub/Sub subscriber received the JobEventPublisher payload unchanged. |
| [Redis 7.4 compatibility](https://valkey.io/topics/migration/) | Direct AOF loading rejected RDB version 12. Converted a synthetic backup in an isolated memory filesystem by rewriting the base as commands. Valkey read the payload, sorted queue score and cache hash across two starts. TTL fell from 3,595 to 3,594 seconds. Native backup validation also passed. |
| Installer protection | The extracted installer refused legacy startup and unconverted RDB-backed AOF. Explicit conversion passed queue validation and stopped at a deliberately invalid PostgreSQL dump. Config stayed unchanged and no project volumes were created. |
| Source package | Reused the previous 535-file selection plus NOTICE, licensing guide, Apache and Valkey texts and queue helper. All 540 extracted files matched their selected working-tree bytes. Executable installer, shell syntax, three CLI credits, dashboard credit in source, license copies, inventory count, documentation links, SHA-256 and light, full and developer Compose configuration passed. The adjacent SHA256SUMS identifies the archive. |

**Operational limits.** Follow [the offline upgrade procedure](README.md#upgrading-from-redis-7412) for trusted self-host AOF backups. New volumes isolate old queues. No real installation was migrated. Custom commands, standalone RDBs and a full populated stack cutover were outside these tests. Valkey warned about host memory overcommit during the fixture. No host setting was changed. Allow headroom for rewriting. The earlier clean installation, browser build and broad runtime gates used earlier revisions. No new image build, web rendering test or full suite was run for this change. AI stays off by default.

## Historical verification before relicensing — 2026-12-14

**Open-source release and public production remain NO-GO.** This entry supersedes the earlier installation and storage notes. The project license is unchanged.

- Clean installation passed from a fresh extraction of the 535-file private source archive (SHA-256 `21d9e7981412e10c7b52fc3a8d8c9ccbeeb9b6b0bd9f4f32edfcc523371a198a`). Ran `./leadbrain install light` with a unique Compose project, empty application volumes and loopback port 18487. The installer exited successfully, migration exited 0 and all seven long-running services reached healthy status. Stopped the test stack and retained its volumes. This used the normal build cache policy. Earlier runtime tests were not repeated.
- Pruned only unused default BuildKit cache older than 24 hours. Usable space on the system partition rose from 506 MB to 2.39 GB before installation. The 10 GB usable-space target was **not reached**. After the clean install about 226 MB remained. The system partition reserves about 10.8 GB. Large older cache layers still have newer dependent records. Further age-filtered pruning returned only 20 KB. Docker's data partition had about 73 GB free, so the browser build used an isolated builder there. No general Docker prune was run. All 34 original image references, nine container IDs and 60 volume names were present after the installation.

- Fresh Chromium build passed from the same extracted archive using `docker buildx build --no-cache --target browser`, the Python Bookworm digest from compose.yaml and the packaged deploy/Dockerfile.crawler. The first registry DNS lookup timed out. Connecting the isolated builder to a dedicated Docker bridge resolved it. All nine build steps and the OCI export completed. The manifest digest is `sha256:2e0b663fe194d5df8bec3bb56ef9329f8830d178e10d4b2f1b32968e7b40da36`. The image runs as 10001:10001 and contains the Chromium 1248 executable (Chrome for Testing 156.0.8078.4). All 12 layer SHA-256 digests matched. A case-insensitive scan of all 10,839 tar entries found zero Widevine names or link targets, including in lower layers. This verifies the build and archive layout. The earlier runtime probes were not repeated. Optional derived images still require fresh builds before binary release.
- Stopped the isolated builder. Final inventory retained every original image reference, container ID and volume name. Final usable space was **208 MB on the system partition** and 73.6 GB on the separate data partition. The installation and builder created additional images, cache and volumes. Preserve newer cache until it qualifies under the approved age limit.

### Historical licensing decisions before the source-only change

1. The personal-use restrictions conflict with AGPL redistribution. Confirm rights to relicense contributions and authorize compatible terms before changing LICENSE or offering an open-source release.
2. [Redis 7.4.12](https://github.com/redis/redis/blob/7.4/LICENSE.txt) is separately pulled by Compose. Its server license choices are RSALv2 and SSPLv1. Under RSALv2, pass on the agreement, retain notices, mark modifications and respect the restriction on distributing or serving Redis functionality to third parties. Under SSPLv1, comply with conveyance and corresponding source requirements. Offering Redis functionality as a service can also require service-management source under section 13. Keep the server separate and review the chosen terms before bundling or hosting it. Redis 8's AGPL option does not apply to the pinned image.
3. [Crawl4AI's additional clause](docs/licenses/Crawl4AI-0.9.6-LICENSE.txt) requires prominent UncleCode attribution. Keep the existing README, NOTICE and license text. Resolve placement in CLI help and web credits and confirm the scope of public-use and publication obligations against [AGPL section 7](https://opensource.org/license/agpl-3-0) before distributing the optional integration.
4. Complete the third-party notices and corresponding source arrangements for any binary distribution, including native libraries and OS packages. Do not ship earlier Widevine-bearing images or derivatives.

## Original release assessment (historical)

**Open-source release NO-GO. Public production NO-GO.** The [personal use license](LICENSE) restricts distribution, repackaging and hosted use. This conflicts with free redistribution and distribution of derived works in the [Open Source Definition](https://opensource.org/osd). Rights holders need to authorize suitable terms and align the README and contribution rules before any open-source release. No license change is implied.

## Scope

The release candidate is the current working tree for local, single-owner Linux Docker use. Require a reproducible install, update and recovery, light HTTP and full Chromium fixture runs, accurate identity and evidence publication, fresh search and export, and review of security, licensing, discovery terms and package hygiene. Measure quality, latency and resources on existing fixtures. Keep AI off by default and document optional coverage separately. Use focused checks during fixes and one consolidated gate. Preserve the SQLite workflow and separate Actor roadmap. No publication, public deployment or Phase 12.

## Changes and evidence from 2026-12-13

- A fresh light install failed at npm ci with missing bundled @emnapi packages. Regenerated web/package-lock.json with the Node 22 Alpine builder's npm 10.9.9. The retry installed 110 packages, built Next.js and started the healthy loopback stack. npm reported zero vulnerabilities in that install. The middleware deprecation remains.
- A PostgreSQL rebuild previously cleared the workspace index before embedding and left completed, pending seeds invisible even after rebuilding. Both rebuild and score refresh now lock each lead and commit its document and pending markers together. Index-only rebuild preserves scores. The integration regression injects a write failure, checks the old hash and hidden state, then verifies keyword and vector recovery. Four focused tests passed including SQLite rollback and identity checks.
- Restore now validates the volume suffix and checks the dump in a networkless one-shot PostgreSQL container before starting database services. Restore only from trusted backups. No schema change.
- One consolidated gate used .venv/bin/python -m unittest discover -s tests with TEST_DATABASE_URL pointing to a disposable pgvector database named leadbrain_phase11_test, TEST_REDIS_URL on loopback port 16379 database 15 and RUN_PHASE11_PROCESS_TESTS=1. **1,277 discovered, 1,256 passed, 21 skipped** in 100.382 seconds. This includes real migration, publication, recovery and ARQ process coverage. The separately gated container, browser, model and network suites were not all enabled. SQLite ResourceWarnings remain. npm --prefix web run test:unit passed 5/5.

## Measurements

The Docker gate used a private working-tree copy and a unique Compose project. The light update completed its automatic backup and migration. With the offline gateway override, tests.test_selfhost_integration passed 2/2 in light and 2/2 in full. Both checked service isolation, login rejection, missing Origin rejection, owner login, crawl, score refresh, hybrid search and signed CSV score consistency. The populated backup restored into fresh volumes after stop and retained the fixture email. An invalid backup directory was rejected. One visual audit was present after full. The first shell wrapper ended after update and the first standalone override lacked COMPOSE_PROFILES. The remaining steps ran from a script with the profile supplied. Disposable services were stopped.

Free space fell below 1 GB during builds. Full used a cached Phase 10 browser image after comparing its Python files with the current crawler source and copying the only difference, src/settings.py. A clean full build remains unverified. Crawl4AI ran in the benchmark only. Optional agent tasks, Ollama and remote inference were not exercised in this gate. Earlier phase results are historical. Other hosts, public crawling, sustained load and production migration remain unverified. Before release, assemble a clean source package including all required untracked files and confirm clean builds with adequate disk.

Existing tests/security/phase7_benchmark_probe.py ran with the Phase 7 Compose overlays, cached security image, current mounted source, offline gateway and 26 fixtures including five holdouts. Each mode had 34 expected contact fields. All reported zero false positives and zero false business observations. Website accuracy measures expected fetch outcomes. Memory is sampled for the shared benchmark container including loaded engines. Timings are single-host measurements with concurrent build activity.

| Mode | Contacts | Recall | Website accuracy | Median / p95 ms | CPU s | Peak MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Legacy | 24 | 70.6% | 92.3% | 1249 / 1707 | 45.48 | 843 |
| HTTP | 18 | 52.9% | 100% | 20 / 85 | 1.46 | 770 |
| Browser | 24 | 70.6% | 92.3% | 1365 / 6089 | 65.04 | 837 |
| Crawl4AI | 24 | 70.6% | 96.2% | 1546 / 5194 | 63.24 | 853 |
| Adaptive fast | 18 | 52.9% | 100% | 35 / 101 | 1.04 | 745 |
| Adaptive balanced | 32 | 94.1% | 100% | 67 / 2892 | 16.44 | 811 |
| Adaptive deep | 32 | 94.1% | 100% | 73 / 2915 | 15.48 | 812 |

The probe observed a zero-transfer fresh cache hit, successful 304 revalidation, changed email recovery and zero remaining contexts after cancellation and recovery. Patchright logged target-closed warnings. The probe exited successfully. These numbers cannot establish open-web accuracy or standalone light memory requirements.

The existing SQLite test_release_duplicates labeled pairs produced 7 true matches, 8 correct separations, zero false merges and 2 missed matches. Accuracy was 15/17 (88.2%), precision 100% and recall 77.8%. Keep ambiguous branches separate.

## Distribution review

- The worktree includes required untracked files such as compose.yaml, leadbrain, migrations, web, API, workers, locks and license notices. A checkout of HEAD alone cannot reproduce this candidate. Before distribution, review a complete source manifest and test a clean package. Git and Docker exclusions cover private config, backups, data and build output. Filename checks found the sample CSV and example environment file. This was not a history-wide secret scan.
- Metadata review of the installed app image found LGPL psycopg and psycopg-binary and MPL certifi alongside permissive dependencies. The web lock includes MPL, LGPL and CC-BY entries. Retain applicable notices, inspect bundled assets, native binaries and corresponding source obligations before redistribution. Crawl4AI and Browser Use notices are in docs/licenses. No complete OS image, model or transitive license clearance is claimed.
- For [Nominatim](https://operations.osmfoundation.org/policies/nominatim/), keep user-initiated location lookups cached, identified and limited to one request per second across the installation. The public host is excluded from systematic POI fallback. Use authorized infrastructure for bulk workloads. Respect [Overpass capacity](https://dev.overpass-api.de/overpass-doc/en/preface/commons.html), [tile requirements](https://operations.osmfoundation.org/policies/tiles/) and [OSM attribution](https://www.openstreetmap.org/copyright) when exporting or sharing data. The web map declares attribution and sends the origin across sites. No live discovery or public crawl was run.

## Release follow-up on 2026-12-13

**Open-source release and public production remain NO-GO.** This review leaves LICENSE unchanged. The following evidence supersedes the earlier coverage limits only for the checks actually run here.

### Redistribution and proposed AGPL-3.0

The [dependency inventory](docs/phase11-dependencies.tsv) records 501 package occurrences, including repeats across images, installer tooling and platform alternatives. Installed name/version comparisons matched all 74 self-host, 97 Crawl4AI and 148 agent lock entries. Browser and HTTP image metadata were inspected separately. The web lock has 10 direct runtime, 7 direct development and 153 other entries. Python “declared” denotes a name in the corresponding input requirements, including explicit compatibility pins. “Resolved” covers other installed dependencies. Metadata labels are evidence for review, not the license texts. This scope excludes separate Actor, desktop, mobile and optional developer environments.

| Component | Finding and action before redistribution |
| --- | --- |
| Lead-Brain | The current restrictions on redistribution, sale and hosting conflict with [AGPLv3](https://opensource.org/license/agpl-3.0) sections 5, 6 and 10. Confirm rights to relicense every contribution, including grants under CONTRIBUTING.md. Only after authorization choose only or later terms, update notices and remove conflicting restrictions. Convey covered source, modifications and build and installation scripts. For object code comply with section 6, including installation information where applicable. Section 13 requires a prominent no-charge source offer to remote users of modified network versions. |
| Permissive dependencies | MIT, BSD, ISC, PSF, W3C and similar declarations present no obvious blanket conflict. Preserve applicable copyright, permission, disclaimer and attribution texts, including bundled code. [Apache 2.0](https://www.apache.org/licenses/LICENSE-2.0) components such as Playwright and Patchright require license and applicable NOTICE retention and marking changed files. Preserve alternative and conjunctive terms individually. |
| Crawl4AI 0.9.6 and Browser Use 0.11.13 | Review the [extra attribution clause](docs/licenses/Crawl4AI-0.9.6-LICENSE.txt) beyond the Apache metadata. README and NOTICE.crawl4ai carry credit. CLI help and web credits lack the specified wording. AGPL section 7(b) permits reasonable attribution, but the broader publication and placement language needs clarification before bundling. Preserve the [Browser Use MIT notice](docs/licenses/Browser-Use-0.11.13-LICENSE.txt). |
| psycopg, psycopg-binary and sharp/libvips | [LGPLv3](https://spdx.org/licenses/LGPL-3.0-only.html) can coexist with AGPL when its conditions are met. Preserve library notices, GPL and LGPL texts, library source including modifications, replacement or relinking rights and debugging rights. Inspect native wheel and sharp payloads separately. Personal-use restrictions cannot override library rights. |
| certifi, tqdm, lightningcss, caniuse-lite | Preserve [MPL file-level source availability](https://www.mozilla.org/en-US/MPL/2.0/FAQ/) and notices, including MIT terms where combined. Check secondary-license exclusions before combining covered files. Keep CC BY 4.0 data attribution, license link and change indications for redistributed caniuse-lite data. Build dependencies may be absent from runtime output. |
| Redis | The exact Compose digest returned 7.4.12. [Redis 7.4 terms](https://redis.io/legal/licenses/) offer RSALv2 or SSPLv1, without the Redis 8 AGPL option. Operating a separate protocol service does not automatically relicense the client. Do not incorporate Redis code into an AGPL work or describe this stack as entirely open source. Review service and redistribution restrictions separately before shipping server images. |
| Container OS and browser | Debian inventories contained 87 packages in the app and 209 in each sampled browser and agent image. Debian copyright files and Alpine web metadata include GPL and LGPL, including GPL-2.0-only. Separate programs can be aggregated under their own terms. GPLv2-only code cannot simply be linked into an AGPLv3 work. Provide the required matching source and notices for conveyed binaries. Review Chromium, FFmpeg, base images, compiled web assets and bundled native code before binary distribution. No model weights are part of the source archive. |

No blanket AGPL compatibility clearance follows from the application package metadata. Prefer a reviewed source package while binary redistribution obligations remain unresolved. Discovery data continues to have its own attribution and usage terms.

### Storage and Chromium

Docker initially reported 688 MiB free on the host, 28.4 GB of build cache including 21.96 GB private and 6.438 GB shared. Images accounted for 12.37 GB with 5.555 GB reported reclaimable. Volumes accounted for 561.9 MB with 404.5 MB reported reclaimable. These figures overlap and do not establish that any image or volume is disposable. The first cleanup candidate is unused private BuildKit cache older than 24 hours. With approval, target 10 GB free using `docker buildx prune --filter until=24h --min-free-space 10gb` and recheck disk space. No cache prune, image removal or existing data deletion was performed.

The cached browser image contained chromium-1248/chrome-linux64/WidevineCdm, including libwidevinecdm.so and a license requiring a separate Google agreement. Do not redistribute that image or derived layers. Shell-only installation failed the isolated launch because the explicit Chromium channel requires the full executable. The revised Dockerfile excludes Widevine in the same installation layer and checks for remaining names. With just that directory masked in the cached image, all ten browser_security_probe checks passed, including sandbox, screenshot, context cleanup, restart and network denial. This is runtime evidence only. Before release build the pinned browser target without cache on a larger disk, inspect its layers, check the browser distribution terms and rerun the affected browser probe on that image.

### Clean package and skipped coverage

Created a private 535-file self-host source tarball from tracked and nonignored untracked files. Excluded the Actor packaging and assets, CI, internal handoffs and planning notes. Kept runtime source, version locks, tests, migration files, deployment recipes and notices. Every extracted file matched the selected source bytes, the installer retained execute permission and its help ran. README, contribution and report relative file links resolved. Both Compose profiles validated. BuildKit checks for web, migration, gateway, HTTP and browser passed, including a fresh configuration check of the changed Chromium recipe. These checks do not execute a complete build. The working tree must still be captured in a reviewed release revision.

Reconciled the 21 historical skips against their opt-ins. The two self-host cases already passed in both profiles during the original gate. Ran only the other 19 from the extracted package with the Phase 7 fixture overlays, unique Compose project, cached images, an isolated PostgreSQL database migrated to head and the existing local model. No public endpoints were deployed. The 19-case run ended with **18 passed and one failure** in 523.965 seconds. The new project name triggered an automatic native image build, interrupted to avoid exhausting disk. The affected native runtime case passed alone in 33.293 seconds with a local image alias. No original skip lacks a passing result across these runs. There is no claim of one zero-skip full run.

| Test module | Count | Evidence and release relevance |
| --- | ---: | --- |
| test_selfhost_integration | 2 | Earlier gate, both profiles. Owner access, private services, publication, search and CSV. |
| test_container_security_integration | 5 | Three isolation, gateway and RPC cases, two real browser cases including the standalone retry. Required for core and full. |
| test_phase32_browser | 1 | Real DNS changes, TLS and resource bounds for full. Existing browser containment limits still apply. |
| test_crawl4ai_integration | 3 | Optional engine security, comparison, RPC, SQLite and PostgreSQL publication, indexing and retry billing. |
| test_agent_browser_integration | 6 | Optional agent model, denial, cancellation, isolation, crash recovery and resource checks. |
| test_phase6_network_integration | 3 | Gateway hardening, four-engine restart recovery and DNS, TLS and upstream controls. |
| test_phase7_adaptive_integration | 1 | Adaptive profile availability and isolated routing. |

Browser Use 0.11.13 ran against CPU Ollama with the existing Qwen2.5 1.5B Q4_K_M model. Five of six loops completed. It recovered two of four hidden facts (contact and services), missed the lazy contact and returned policy_denied for the menu. The passing assertions only require the contact and services positives. Keep this capability optional and candidate-only. No model download or change to AI-free defaults occurred. Ollama's optional Compose container was not tested.

**Remaining gates** are rights-holder approval and license alignment, Crawl4AI attribution resolution, binary/source notice completeness if distributing images, and a clean build and inspection of the revised browser and derived images with sufficient disk. A clean end-to-end install from the final archive is still outstanding. The disposable crawler, gateway, database and model processes were stopped. Existing installations were left alone.

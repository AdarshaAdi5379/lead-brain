# Phase 10 — Self-hosted Docker distribution

Complete for local single-owner use. Public deployment remains NO-GO. Phase 11 has not started.

[Installation and recovery](README.md#run-the-dashboard-on-your-computer) use `./leadbrain` and `compose.yaml`. The installer generates private credentials, builds the existing web, API and isolated crawler services, and shares the API runtime with one ARQ worker. PostgreSQL readiness gates Alembic. API and worker startup require a successful migration and healthy storage. The crawler reaches the egress gateway through Unix sockets. Only the web port binds to host loopback.

## Verified on Linux with Docker Compose 5.6.0

- Installed light with fresh credentials and empty named volumes. All seven long-running services became healthy and the migration exited successfully. A wrong password returned 401. Chromium signed in and rendered Workspace Overview and Leads.
- Submitted the controlled fixture through the web API proxy, Redis queue, worker, networkless crawler and gateway in light and full. Both jobs completed with one processed item and zero failures. The scores were 36 and 39 respectively. Full passed Chromium sandbox checks and produced visual evidence. Hybrid search returned the fixture and signed CSV download included its contact.
- Ran `update` on a populated revision 0005 fixture. Revision 0006 preserved lead ID 1, email and score and populated the business ID. A same-version update retained the existing business ID and six observations.
- Backed up PostgreSQL, Redis AOF and artifacts. Restored into new volumes, including a restore from the pre-upgrade backup. Verified the migrated lead, search and export. The restored 1,747-byte CSV matched its backup byte for byte.
- Both opt-in tests in `tests.test_selfhost_integration` passed with `RUN_SELFHOST_FIXTURE=1` on a disposable light stack using `docker-compose.crawler-test.yml`. The fixture override is excluded from normal startup.

## Limits

The crawl target was an offline gateway fixture. Crawl4AI, restricted Browser Use and Ollama passed Compose configuration checks only. The Ollama image manifest was verified without fetching a model. Local inference is optional for extraction. Chat stays deterministic. Existing application quotas still apply. Other host platforms and live external sites were not tested. Maintenance pauses the stack. Backups exclude secrets and model weights, and retained volumes consume disk space.

"""Real ARQ worker entrypoint for isolated Phase 1.1 process tests.

The Redis and PostgreSQL connections are real. Website fetching and discovery
are deterministic local fixtures; this module never opens a public website.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from src.storage.artifacts import LocalArtifactStore
from src.url_loader import SeedRow
from tests.test_workers_m4 import _FakeFetcher, _resolver
from workers.tasks import WorkerSettings as ProductionSettings
from workers.tasks import crawl_urls_job, discover_and_crawl_job
from workers.tasks import shutdown as production_shutdown
from workers.tasks import startup as production_startup


def _discover(queries, *, provider, limit):
    del provider
    time.sleep(float(os.environ.get("PHASE11_DISCOVERY_DELAY_S", "0")))
    location = str(queries[0].location).lower().replace(" ", "-")
    return [SeedRow(f"Fixture {i}", "dentist", f"https://phase11-{location}-{i}.example.com", "Austin", "TX")
            for i in range(min(int(limit), 2))]


async def startup(ctx):
    await production_startup(ctx)
    runtime = ctx["runtime"]
    runtime.fetcher_factory = lambda: _FakeFetcher(
        delay_s=float(os.environ.get("PHASE11_FETCH_DELAY_S", "0")))
    runtime.url_resolver = _resolver
    runtime.discovery_fn = _discover
    artifact_dir = os.environ.get("PHASE11_ARTIFACT_DIR")
    if artifact_dir:
        runtime.artifact_store = LocalArtifactStore(Path(artifact_dir))


class WorkerSettings(ProductionSettings):
    functions = [crawl_urls_job, discover_and_crawl_job]
    on_startup = startup
    on_shutdown = production_shutdown
    queue_name = os.environ.get("ARQ_QUEUE_NAME", "lead:phase11:queue")
    max_tries = 3
    job_timeout = 60
    poll_delay = 0.1

    redis_settings = ProductionSettings.redis_settings()

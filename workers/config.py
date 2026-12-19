from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from src import settings as core_settings


@dataclass(frozen=True)
class WorkerSettings:
    """Configuration for the ARQ async crawl/enrichment worker pool."""

    database_url: Optional[str] = None
    db_path: Path = core_settings.DB_PATH
    pgvector_dimensions: int = core_settings.PGVECTOR_DIMENSIONS
    redis_url: Optional[str] = core_settings.REDIS_URL
    arq_queue_name: str = core_settings.ARQ_QUEUE_NAME
    max_concurrent_browsers: int = core_settings.WORKER_BROWSER_CONCURRENCY
    job_max_tries: int = 3
    job_timeout_s: int = 900
    retry_delay_s: int = 5
    max_pages_per_site: int = 5
    crawl_batch_size: int = 50
    batch_time_budget_s: int = 360
    max_seed_attempts: int = 3
    enforce_credits: bool = True
    bulk_llm_model: str = "openrouter/free"
    max_job_llm_cost_usd: Optional[float] = None

    @classmethod
    def from_env(cls) -> "WorkerSettings":
        return cls(
            database_url=(
                os.environ.get("DATABASE_URL", "").strip()
                or core_settings.DATABASE_URL
                or None
            ),
            db_path=Path(os.environ.get("DB_PATH", str(core_settings.DB_PATH))),
            pgvector_dimensions=int(
                os.environ.get(
                    "PGVECTOR_DIMENSIONS", str(core_settings.PGVECTOR_DIMENSIONS)
                )
            ),
            redis_url=(
                os.environ.get("REDIS_URL", "").strip()
                or core_settings.REDIS_URL
                or None
            ),
            arq_queue_name=(
                os.environ.get("ARQ_QUEUE_NAME", core_settings.ARQ_QUEUE_NAME).strip()
                or core_settings.ARQ_QUEUE_NAME
            ),
            max_concurrent_browsers=max(
                1,
                int(
                    os.environ.get(
                        "WORKER_BROWSER_CONCURRENCY",
                        str(core_settings.WORKER_BROWSER_CONCURRENCY),
                    )
                ),
            ),
            job_max_tries=max(1, int(os.environ.get("WORKER_JOB_MAX_TRIES", "3"))),
            job_timeout_s=max(30, int(os.environ.get("WORKER_JOB_TIMEOUT_S", "900"))),
            retry_delay_s=max(1, int(os.environ.get("WORKER_RETRY_DELAY_S", "5"))),
            max_pages_per_site=max(
                1, int(os.environ.get("WORKER_MAX_PAGES_PER_SITE", "5"))
            ),
            crawl_batch_size=max(
                1, min(200, int(os.environ.get("WORKER_CRAWL_BATCH_SIZE", "50")))
            ),
            batch_time_budget_s=max(
                30, int(os.environ.get("WORKER_BATCH_TIME_BUDGET_S", "360"))
            ),
            max_seed_attempts=max(
                1, int(os.environ.get("WORKER_MAX_SEED_ATTEMPTS", "3"))
            ),
            enforce_credits=os.environ.get("WORKER_ENFORCE_CREDITS", "1")
            .strip()
            .lower()
            not in {"0", "false", "no", "off"},
            bulk_llm_model=(
                os.environ.get("WORKER_BULK_LLM_MODEL", "openrouter/free").strip()
                or "openrouter/free"
            ),
            max_job_llm_cost_usd=_optional_float_env("WORKER_MAX_JOB_LLM_COST_USD"),
        )


def _optional_float_env(name: str) -> Optional[float]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None

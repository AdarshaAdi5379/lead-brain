from __future__ import annotations

from workers.tasks import WorkerSettings as Tasks


class WorkerSettings:
    """ARQ reads settings directly from the class dictionary."""

    functions = Tasks.functions
    on_startup = Tasks.on_startup
    on_shutdown = Tasks.on_shutdown
    queue_name = Tasks.queue_name
    max_tries = Tasks.max_tries
    job_timeout = Tasks.job_timeout
    redis_settings = Tasks.redis_settings()
    max_jobs = 1
    health_check_interval = 10

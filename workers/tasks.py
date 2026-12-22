from __future__ import annotations

import logging
import asyncio
import time
from contextlib import suppress
from typing import Any

from arq import Retry

from src.observability import (
    capture_exception,
    configure_structured_logging,
    init_sentry,
    log_structured,
)
from workers.config import WorkerSettings as AppWorkerSettings
from workers.credits import InsufficientCreditsError, TransientWorkerError
from workers.maintenance import execute_enrich_leads, execute_reindex_workspace
from workers.pipeline import (
    WorkerRuntime,
    execute_crawl_urls,
    execute_discover_and_crawl,
)
from src.storage.job_seeds import PostgresJobSeedRepository
from src.storage.artifact_lifecycle import PostgresArtifactLifecycle
from workers.credits import reconcile_job_credits
from workers.dispatcher import JOB_TASK_MAP
from workers.universal import execute_acquire_documents
from src.storage.acquisition import abandoned


_LOGGER = logging.getLogger("lead.worker.tasks")
_ACTIVE_JOBS: set[str] = set()


async def _run_task_with_retry(
    ctx: dict[str, Any],
    *,
    workspace_id: str,
    job_id: str,
    params: dict[str, Any],
    handler: Any,
) -> dict[str, Any]:
    runtime: WorkerRuntime = ctx["runtime"]
    job_try = max(1, int(ctx.get("job_try", 1)))
    max_tries = max(1, int(ctx.get("max_tries", runtime.settings.job_max_tries)))
    retry_delay = int(ctx.get("retry_delay_s", runtime.settings.retry_delay_s))

    is_final_attempt = job_try >= max_tries
    started = time.monotonic()
    active_key = f"{workspace_id}:{job_id}"
    if active_key in _ACTIVE_JOBS:
        log_structured(
            _LOGGER,
            logging.INFO,
            "Skipping duplicate concurrent task for active job",
            event="worker.task.deduped",
            workspace_id=workspace_id,
            job_id=job_id,
            job_type=handler.__name__,
        )
        return {"status": "running", "deduped_in_worker": True}
    _ACTIVE_JOBS.add(active_key)
    try:
        kwargs: dict[str, Any] = {
            "workspace_id": workspace_id,
            "job_id": job_id,
            "params": params,
        }
        if handler in (execute_crawl_urls, execute_discover_and_crawl):
            kwargs["is_final_attempt"] = is_final_attempt
        from src.billing import managed
        if managed.enabled():
            job = runtime.repositories.jobs.get_job(workspace_id, job_id)
            if not job or JOB_TASK_MAP.get(job["job_type"]) != handler.__name__.removeprefix("execute_") + "_job":
                raise ValueError("Invalid task binding")
            kwargs["params"] = job["params_json"]
            with managed.inference_scope(runtime.repositories.engine, workspace_id):
                result = await handler(runtime, **kwargs)
        else:
            result = await handler(runtime, **kwargs)
        log_structured(
            _LOGGER,
            logging.INFO,
            "Worker task finished",
            event="worker.task.completed",
            workspace_id=workspace_id,
            job_id=job_id,
            job_type=handler.__name__,
            latency_ms=round((time.monotonic() - started) * 1000.0, 2),
            status=result.get("status", "completed") if isinstance(result, dict) else "completed",
            token_cost_usd=result.get("llm_cost_usd", 0.0) if isinstance(result, dict) else 0.0,
        )
        return result
    except TransientWorkerError as exc:
        if not is_final_attempt:
            log_structured(
                _LOGGER,
                logging.WARNING,
                "Worker task transient error; scheduling retry",
                event="worker.task.retrying",
                workspace_id=workspace_id,
                job_id=job_id,
                job_type=handler.__name__,
                latency_ms=round((time.monotonic() - started) * 1000.0, 2),
                attempt=job_try,
            )
            await runtime.publisher.emit(
                workspace_id,
                job_id,
                stage="retrying",
                status="running",
                attempt=job_try,
                error=str(exc),
                message=f"Transient error (attempt {job_try}/{max_tries}); retrying",
            )
            raise Retry(defer=retry_delay) from exc

        capture_exception(
            exc,
            tags={"workspace_id": workspace_id, "job_id": job_id, "job_type": handler.__name__},
            extra={"job_try": job_try, "max_tries": max_tries},
        )
        await runtime.publisher.emit(
            workspace_id,
            job_id,
            stage="failed",
            status="failed",
            attempt=job_try,
            error=str(exc),
            message=f"Job failed after {job_try} attempts",
        )
        raise
    except InsufficientCreditsError:
        # execute_crawl_seeds already reconciled credits and marked job failed.
        return {"status": "failed", "reason": "insufficient_credits"}
    except Exception as exc:
        capture_exception(
            exc,
            tags={"workspace_id": workspace_id, "job_id": job_id, "job_type": handler.__name__},
            extra={"job_try": job_try, "max_tries": max_tries},
        )
        log_structured(
            _LOGGER,
            logging.ERROR,
            f"Worker task failed: {type(exc).__name__}",
            event="worker.task.failed",
            workspace_id=workspace_id,
            job_id=job_id,
            job_type=handler.__name__,
            latency_ms=round((time.monotonic() - started) * 1000.0, 2),
        )
        raise
    finally:
        _ACTIVE_JOBS.discard(active_key)


async def discover_and_crawl_job(
    ctx: dict[str, Any],
    *,
    workspace_id: str,
    job_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """ARQ task: discover leads via OSM/Overture and run crawl/audit pipeline."""
    return await _run_task_with_retry(
        ctx,
        workspace_id=workspace_id,
        job_id=job_id,
        params=params,
        handler=execute_discover_and_crawl,
    )


async def acquire_documents_job(ctx, *, workspace_id, job_id, params):
    return await _run_task_with_retry(ctx, workspace_id=workspace_id, job_id=job_id,
                                      params={}, handler=execute_acquire_documents)


async def crawl_urls_job(
    ctx: dict[str, Any],
    *,
    workspace_id: str,
    job_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """ARQ task: crawl/audit explicit URLs or uploaded CSV seeds."""
    return await _run_task_with_retry(
        ctx,
        workspace_id=workspace_id,
        job_id=job_id,
        params=params,
        handler=execute_crawl_urls,
    )


async def enrich_leads_job(
    ctx: dict[str, Any],
    *,
    workspace_id: str,
    job_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """ARQ task: discover official websites for website-less workspace leads."""
    return await _run_task_with_retry(
        ctx,
        workspace_id=workspace_id,
        job_id=job_id,
        params=params,
        handler=execute_enrich_leads,
    )


async def reindex_workspace_job(
    ctx: dict[str, Any],
    *,
    workspace_id: str,
    job_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """ARQ task: rebuild semantic + FTS index for a workspace."""
    return await _run_task_with_retry(
        ctx,
        workspace_id=workspace_id,
        job_id=job_id,
        params=params,
        handler=execute_reindex_workspace,
    )


async def startup(ctx: dict[str, Any]) -> None:
    """ARQ worker startup hook constructing runtime, repositories, and Redis."""
    from src import settings as app_settings
    from src.enrichment.config import from_settings
    from src.sources.acquisition import providers_for
    from src.sources.search_state import publish_config
    publish_config(providers_for(from_settings(app_settings)))
    configure_structured_logging(service="lead-worker")
    init_sentry(service_name="lead-worker")
    settings = ctx.get("worker_settings") or AppWorkerSettings.from_env()
    from src.billing import managed
    if managed.enabled():
        managed.validate_inference()
    if managed.enabled() and (not settings.enforce_credits or not settings.database_url
                              or not settings.redis_url):
        raise RuntimeError("Managed worker requires credit enforcement and shared storage")
    redis_client = ctx.get("redis")
    if redis_client is None and settings.redis_url:
        import redis.asyncio as aioredis

        redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)
        ctx["_owned_redis"] = redis_client

    continuation_enqueuer = None
    if redis_client is not None and callable(getattr(redis_client, "enqueue_job", None)):
        async def _enqueue_continuation(
            workspace_id: str,
            job_id: str,
            job_type: str,
            params: dict[str, Any],
            *,
            continuation_id: str,
            defer_s: int = 1,
        ) -> Any:
            task_name = JOB_TASK_MAP.get(job_type)
            if not task_name:
                raise ValueError(f"Unsupported worker job_type: {job_type!r}")
            return await redis_client.enqueue_job(
                task_name,
                workspace_id=str(workspace_id),
                job_id=str(job_id),
                params=dict(params),
                _job_id=continuation_id,
                _queue_name=settings.arq_queue_name,
                _defer_by=max(0, int(defer_s)),
            )

        continuation_enqueuer = _enqueue_continuation

    ctx["runtime"] = WorkerRuntime.from_settings(
        settings,
        redis_client=redis_client,
        continuation_enqueuer=continuation_enqueuer,
    )
    runtime = ctx["runtime"]
    if runtime.repositories.backend == "postgres":
        await asyncio.to_thread(_reconcile_once, runtime)
        if redis_client is not None:
            ctx["_recovery_task"] = asyncio.create_task(_recovery_loop(ctx))


def _reconcile_once(runtime: WorkerRuntime) -> None:
    execution = PostgresJobSeedRepository(runtime.repositories.engine)
    for ws, job, reserved, status in execution.terminal_reservations():
        try:
            snapshot = runtime.repositories.jobs.get_job(ws, job)
            if snapshot and snapshot["job_type"] == "acquire_documents":
                reconcile_job_credits(runtime.repositories.workspaces, ws, job, reserved=reserved,
                                      consumed=snapshot["processed_items"] - snapshot["failed_items"])
                continue
            if status == "canceled":
                execution.cancel_unfinished(ws, job)
            elif status == "failed":
                execution.fail_unfinished(ws, job)
            summary = execution.summary(ws, job)
            reconcile_job_credits(runtime.repositories.workspaces, ws, job,
                                  reserved=reserved, consumed=summary["consumed"])
        except Exception as exc:
            _LOGGER.warning("Credit reconciliation failed for job %s: %s", job, exc)
    for ws, job, key, lead_id in execution.pending_indexes():
        try:
            runtime.make_search_service(ws).index_lead(lead_id)
        except Exception as exc:
            _LOGGER.warning("Pending index recovery failed for lead %s: %s", lead_id, exc)
        else:
            execution.mark_indexed(ws, job, key)
    try:
        PostgresArtifactLifecycle(runtime.repositories.engine).cleanup(runtime.artifact_store)
    except Exception as exc:
        _LOGGER.warning("Screenshot cleanup failed: %s", exc)


async def _recover_once(ctx: dict[str, Any]) -> int:
    """Requeue abandoned crawl jobs; seed claims fence duplicate queue deliveries."""
    runtime: WorkerRuntime = ctx["runtime"]
    redis_client = ctx.get("redis") or ctx.get("_owned_redis")
    if runtime.repositories.backend != "postgres" or redis_client is None:
        return 0
    jobs = await asyncio.to_thread(PostgresJobSeedRepository(runtime.repositories.engine).recoverable_jobs)
    jobs.extend(await asyncio.to_thread(abandoned, runtime.repositories.engine))
    from src.tasks.workflows import sweep
    try:
        jobs.extend(await asyncio.to_thread(sweep, runtime.repositories.engine))
    except Exception as exc:
        _LOGGER.warning("Workflow recovery failed (%s)", type(exc).__name__)
    queued = 0
    minute_bucket = int(time.time() // 60)
    for workspace_id, job_id, job_type, params in jobs:
        try:
            result = await redis_client.enqueue_job(
                JOB_TASK_MAP[job_type], workspace_id=workspace_id, job_id=job_id,
                params=params, _job_id=f"recovery:{job_id}:{minute_bucket}",
                _queue_name=runtime.settings.arq_queue_name,
            )
            queued += result is not None
        except Exception as exc:
            _LOGGER.warning("Could not requeue crawl job %s: %s", job_id, exc)
    return queued


async def _recovery_loop(ctx: dict[str, Any]) -> None:
    while True:
        try:
            await _recover_once(ctx)
            runtime: WorkerRuntime = ctx["runtime"]
            await asyncio.to_thread(_reconcile_once, runtime)
        except Exception as exc:
            _LOGGER.warning("Crawl recovery scan failed: %s", exc)
        await asyncio.sleep(60)


async def shutdown(ctx: dict[str, Any]) -> None:
    """ARQ worker shutdown hook cleaning up owned Redis connections."""
    recovery = ctx.pop("_recovery_task", None)
    if recovery is not None:
        recovery.cancel()
        with suppress(asyncio.CancelledError):
            await recovery
    owned_redis = ctx.pop("_owned_redis", None)
    if owned_redis is not None:
        await owned_redis.aclose()


class WorkerSettings:
    """ARQ WorkerSettings entrypoint (`python -m arq workers.tasks.WorkerSettings`)."""

    functions = [
        discover_and_crawl_job,
        crawl_urls_job,
        acquire_documents_job,
        enrich_leads_job,
        reindex_workspace_job,
    ]
    on_startup = startup
    on_shutdown = shutdown
    queue_name = AppWorkerSettings.from_env().arq_queue_name
    max_tries = AppWorkerSettings.from_env().job_max_tries
    job_timeout = AppWorkerSettings.from_env().job_timeout_s

    @staticmethod
    def redis_settings():
        from arq.connections import RedisSettings

        url = AppWorkerSettings.from_env().redis_url or "redis://127.0.0.1:6379/0"
        return RedisSettings.from_dsn(url)

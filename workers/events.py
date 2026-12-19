from __future__ import annotations

import inspect
import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from src.storage.repositories import JobRepository

CHANNEL_PREFIX = "lead:job_events:"
_LOGGER = logging.getLogger("lead.worker.events")


def job_events_channel(job_id: str) -> str:
    """Redis Pub/Sub channel carrying live heartbeats/progress for ``job_id``."""
    return f"{CHANNEL_PREFIX}{job_id}"


class JobEventPublisher:
    """Persists job progress heartbeats to the DB and publishes via Redis Pub/Sub."""

    def __init__(
        self,
        jobs: JobRepository,
        *,
        redis_client: Optional[Any] = None,
        mirror_store: Optional[dict[str, list[dict[str, Any]]]] = None,
    ) -> None:
        self._jobs = jobs
        self._redis = redis_client
        self._mirror = mirror_store

    async def emit(
        self,
        workspace_id: str,
        job_id: str,
        *,
        stage: str,
        status: str = "running",
        total: Optional[int] = None,
        processed: Optional[int] = None,
        failed: Optional[int] = None,
        message: str = "",
        seed_url: Optional[str] = None,
        business_name: Optional[str] = None,
        attempt: Optional[int] = None,
        error: Optional[str] = None,
        extra: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Persist a progress heartbeat and fan it out over Redis Pub/Sub."""
        durable = getattr(self._jobs, "emit_durable_event", None)
        if durable is not None:
            payload = durable(
                workspace_id, job_id, stage=stage, status=status, total=total,
                processed=processed, failed=failed, message=message,
                seed_url=seed_url, business_name=business_name, attempt=attempt,
                error=error, extra=extra,
            )
            if payload is None or payload.get("event_id") is None:
                return payload or {}
        else:
            db_row = self._jobs.update_job_progress(
                workspace_id, job_id, status=status, total_items=total,
                processed_items=processed, failed_items=failed, error=error,
            )
            payload = {
                "job_id": str(job_id), "workspace_id": str(workspace_id),
                "stage": stage, "status": db_row["status"] if db_row is not None else status,
                "total": int(total if total is not None else (db_row.get("total_items", 0) if db_row else 0)),
                "processed": int(processed if processed is not None else (db_row.get("processed_items", 0) if db_row else 0)),
                "failed": int(failed if failed is not None else (db_row.get("failed_items", 0) if db_row else 0)),
                "message": message, "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            if seed_url is not None:
                payload["seed_url"] = seed_url
            if business_name is not None:
                payload["business_name"] = business_name
            if attempt is not None:
                payload["attempt"] = int(attempt)
            if error is not None:
                payload["error"] = error
            if extra:
                payload["extra"] = dict(extra)

        if self._mirror is not None:
            self._mirror.setdefault(str(job_id), []).append(payload)

        if self._redis is not None:
            try:
                result = self._redis.publish(
                    job_events_channel(str(job_id)),
                    json.dumps(payload),
                )
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # pragma: no cover - best-effort fanout
                _LOGGER.debug("Redis pubsub emit failed for job %s: %s", job_id, exc)

        return payload

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

from arq import create_pool
from arq.connections import RedisSettings

from workers.events import job_events_channel

JOB_TASK_MAP: dict[str, str] = {
    "discover_and_crawl": "discover_and_crawl_job",
    "acquire_documents": "acquire_documents_job",
    "crawl_urls": "crawl_urls_job",
    "enrich_leads": "enrich_leads_job",
    "reindex_workspace": "reindex_workspace_job",
}


class ArqJobDispatcher:
    """Enqueue API jobs into Redis/ARQ using ``arq.create_pool``."""

    def __init__(
        self,
        redis_url: str,
        *,
        queue_name: str = "lead:queue",
        pool_factory: Optional[Callable[[RedisSettings], Awaitable[Any]]] = None,
    ) -> None:
        self._redis_url = redis_url
        self._queue_name = queue_name
        self._pool_factory = pool_factory or create_pool

    async def __call__(
        self,
        workspace_id: str,
        job_id: str,
        job_type: str,
        params: dict[str, Any],
    ) -> Any:
        task_name = JOB_TASK_MAP.get(job_type)
        if not task_name:
            raise ValueError(f"Unsupported worker job_type: {job_type!r}")
        pool = await self._pool_factory(RedisSettings.from_dsn(self._redis_url))
        try:
            return await pool.enqueue_job(
                task_name,
                workspace_id=str(workspace_id),
                job_id=str(job_id),
                params=dict(params),
                _job_id=(f"decision:{job_id}:{params['round']}" if params.get("round") else str(job_id)),
                _queue_name=self._queue_name,
            )
        finally:
            await pool.aclose()


async def subscribe_redis_job_events(
    redis_url: str,
    job_id: str,
    *,
    timeout_s: float = 300.0,
) -> AsyncIterator[dict[str, Any]]:
    """Yield decoded progress events published on Redis Pub/Sub for ``job_id``."""
    import redis.asyncio as aioredis

    client = aioredis.from_url(redis_url, decode_responses=True)
    pubsub = client.pubsub()
    channel = job_events_channel(str(job_id))
    deadline = asyncio.get_running_loop().time() + max(0.5, float(timeout_s))
    try:
        await pubsub.subscribe(channel)
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            msg = await pubsub.get_message(
                ignore_subscribe_messages=True,
                timeout=min(1.0, remaining),
            )
            if msg is None:
                await asyncio.sleep(0.05)
                continue
            raw = msg.get("data")
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            if not isinstance(raw, str):
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if isinstance(event, dict):
                yield event
                if event.get("status") in ("completed", "failed", "canceled"):
                    break
    finally:
        try:
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()
        finally:
            await client.aclose()

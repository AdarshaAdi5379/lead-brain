from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Optional, Union

from api.config import ApiSettings
from api.security import JwtVerifier, WorkspaceRateLimiter
from src.search.config import from_settings as search_config_from_settings
from src.search.search_service import SearchService
from src.storage.artifacts import ArtifactStore, artifact_store_from_settings
from src.storage.factory import RepositoryBundle, create_repositories
from workers.dispatcher import ArqJobDispatcher, subscribe_redis_job_events

JobDispatcher = Union[
    Callable[[str, str, str, dict[str, Any]], None],
    Callable[[str, str, str, dict[str, Any]], Awaitable[Any]],
]
EventSubscriber = Callable[[str], AsyncIterator[dict[str, Any]]]


def _default_job_dispatcher(
    workspace_id: str, job_id: str, job_type: str, params: dict[str, Any]
) -> None:
    """Default no-op dispatcher until ARQ Redis workers are attached in Phase M4."""
    del workspace_id, job_id, job_type, params


@dataclass
class ApiContainer:
    """Dependency container wired on ``app.state.container``."""

    settings: ApiSettings
    repositories: RepositoryBundle
    artifact_store: ArtifactStore
    jwt_verifier: JwtVerifier
    rate_limiter: WorkspaceRateLimiter
    auth_rate_limiter: WorkspaceRateLimiter = field(
        default_factory=lambda: WorkspaceRateLimiter(max_requests=60, window_seconds=60)
    )
    job_rate_limiter: WorkspaceRateLimiter = field(
        default_factory=lambda: WorkspaceRateLimiter(max_requests=20, window_seconds=60)
    )
    webhook_rate_limiter: WorkspaceRateLimiter = field(
        default_factory=lambda: WorkspaceRateLimiter(max_requests=120, window_seconds=60)
    )
    job_dispatcher: JobDispatcher = _default_job_dispatcher
    pubsub_subscriber: Optional[EventSubscriber] = None
    job_events: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    @property
    def can_dispatch_jobs(self) -> bool:
        return self.job_dispatcher is not _default_job_dispatcher

    async def dispatch_job(
        self, workspace_id: str, job_id: str, job_type: str, params: dict[str, Any]
    ) -> Any:
        result = self.job_dispatcher(workspace_id, job_id, job_type, params)
        if inspect.isawaitable(result):
            return await result
        return result

    def subscribe_job_events(self, job_id: str) -> Optional[AsyncIterator[dict[str, Any]]]:
        if self.pubsub_subscriber is not None:
            return self.pubsub_subscriber(job_id)
        if self.settings.redis_url:
            return subscribe_redis_job_events(
                self.settings.redis_url,
                job_id,
                timeout_s=self.settings.sse_timeout_s,
            )
        return None

    def search_service(self, workspace_id: str) -> SearchService:
        cfg = search_config_from_settings()
        if self.repositories.backend == "postgres":
            return SearchService(
                pg_engine=self.repositories.engine,
                workspace_id=workspace_id,
                pg_dimensions=self.settings.pgvector_dimensions,
                config=cfg,
            )
        return SearchService(db_path=self.settings.db_path, config=cfg, workspace_id=workspace_id)

    def push_job_event(self, job_id: str, event: dict[str, Any]) -> None:
        self.job_events.setdefault(str(job_id), []).append(event)


def build_container(
    settings: Optional[ApiSettings] = None,
    *,
    repositories: Optional[RepositoryBundle] = None,
    artifact_store: Optional[ArtifactStore] = None,
    jwt_verifier: Optional[JwtVerifier] = None,
    rate_limiter: Optional[WorkspaceRateLimiter] = None,
    job_dispatcher: Optional[JobDispatcher] = None,
    pubsub_subscriber: Optional[EventSubscriber] = None,
) -> ApiContainer:
    cfg = settings or ApiSettings.from_env()
    repos = repositories or create_repositories(
        db_path=cfg.db_path, database_url=cfg.database_url
    )
    store = artifact_store or artifact_store_from_settings()
    verifier = jwt_verifier or JwtVerifier(cfg)
    limiter = rate_limiter or WorkspaceRateLimiter(
        max_requests=cfg.rate_limit_requests,
        window_seconds=cfg.rate_limit_window_seconds,
        redis_url=cfg.redis_url,
        key_prefix="lb:rl:api",
    )
    auth_limiter = WorkspaceRateLimiter(
        max_requests=cfg.auth_rate_limit_requests,
        window_seconds=cfg.auth_rate_limit_window_seconds,
        redis_url=cfg.redis_url,
        key_prefix="lb:rl:auth",
    )
    job_limiter = WorkspaceRateLimiter(
        max_requests=cfg.job_rate_limit_requests,
        window_seconds=cfg.job_rate_limit_window_seconds,
        redis_url=cfg.redis_url,
        key_prefix="lb:rl:job",
    )
    webhook_limiter = WorkspaceRateLimiter(
        max_requests=cfg.webhook_rate_limit_requests,
        window_seconds=cfg.webhook_rate_limit_window_seconds,
        redis_url=cfg.redis_url,
        key_prefix="lb:rl:webhook",
    )
    dispatcher = job_dispatcher
    if dispatcher is None:
        if cfg.redis_url:
            dispatcher = ArqJobDispatcher(
                cfg.redis_url, queue_name=cfg.arq_queue_name
            )
        else:
            dispatcher = _default_job_dispatcher
    return ApiContainer(
        settings=cfg,
        repositories=repos,
        artifact_store=store,
        jwt_verifier=verifier,
        rate_limiter=limiter,
        auth_rate_limiter=auth_limiter,
        job_rate_limiter=job_limiter,
        webhook_rate_limiter=webhook_limiter,
        job_dispatcher=dispatcher,
        pubsub_subscriber=pubsub_subscriber,
    )

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from src import settings as settings_module
from src.storage.repositories import (
    ChatRepository,
    JobRepository,
    LeadRepository,
    WorkspaceRepository,
)


@dataclass(frozen=True)
class RepositoryBundle:
    """Active storage repositories for either SQLite (CLI) or PostgreSQL (SaaS)."""

    backend: str
    leads: LeadRepository
    chat: ChatRepository
    workspaces: Optional[WorkspaceRepository] = None
    jobs: Optional[JobRepository] = None
    engine: Optional[Any] = None


def create_repositories(
    *,
    db_path: Optional[Path] = None,
    database_url: Optional[str] = None,
) -> RepositoryBundle:
    """Select PostgreSQL repositories when ``database_url`` is configured, else SQLite."""
    resolved_url = (
        (database_url or "").strip()
        or (getattr(settings_module, "DATABASE_URL", None) or "").strip()
    )
    if resolved_url:
        from src.storage.postgres import PostgresLeadRepository, create_pg_engine
        from src.storage.postgres_tenancy import (
            PostgresChatRepository,
            PostgresJobRepository,
            PostgresWorkspaceRepository,
        )

        engine = create_pg_engine(resolved_url)
        return RepositoryBundle(
            backend="postgres",
            leads=PostgresLeadRepository(engine),
            chat=PostgresChatRepository(engine),
            workspaces=PostgresWorkspaceRepository(engine),
            jobs=PostgresJobRepository(engine),
            engine=engine,
        )

    from src.storage.local_tenancy import (
        InMemoryJobRepository,
        InMemoryWorkspaceRepository,
    )
    from src.storage.sqlite_repo import SqliteChatRepository, SqliteLeadRepository

    resolved_path = Path(db_path) if db_path is not None else Path(settings_module.DB_PATH)
    return RepositoryBundle(
        backend="sqlite",
        leads=SqliteLeadRepository(resolved_path),
        chat=SqliteChatRepository(resolved_path),
        workspaces=InMemoryWorkspaceRepository(),
        jobs=InMemoryJobRepository(),
    )

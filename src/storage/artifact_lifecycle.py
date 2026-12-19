from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import Engine, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import sessionmaker

from src.storage.artifacts import ArtifactStore, validate_artifact_key
from src.storage.models import ArtifactStage, JobSeed, VisualPageAudit
from src.storage.postgres_tenancy import coerce_uuid


def _screenshot_key(workspace_id: str, key: str) -> str:
    ws = str(coerce_uuid(workspace_id))
    safe = validate_artifact_key(key)
    if not safe.startswith(f"workspaces/{ws}/screenshots/") or not safe.endswith(".png"):
        raise ValueError("Screenshot key does not belong to workspace")
    return safe


def lock_artifact_key(session: Any, key: str) -> None:
    session.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"artifact:{key}"))))


class PostgresArtifactLifecycle:
    """Tracks uploaded screenshots until a committed visual audit references them."""

    def __init__(self, engine: Engine) -> None:
        self._sessions = sessionmaker(bind=engine, expire_on_commit=False)

    def stage(self, workspace_id: str, key: str) -> None:
        ws, safe, now = coerce_uuid(workspace_id), _screenshot_key(workspace_id, key), datetime.now(timezone.utc)
        with self._sessions.begin() as session:
            lock_artifact_key(session, safe)
            session.execute(pg_insert(ArtifactStage).values(
                key=safe, workspace_id=ws, staged_at=now, last_checked_at=None,
            ).on_conflict_do_update(
                index_elements=["key"],
                set_={"staged_at": now, "last_checked_at": None},
            ))

    def cleanup(self, artifact_store: ArtifactStore, *, grace_hours: int = 24,
                limit: int = 100) -> dict[str, int]:
        """Delete only aged, unreferenced, tenant-scoped staged objects."""
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=max(1, int(grace_hours)))
        checked = deleted = 0
        with self._sessions() as session:
            keys = session.execute(select(ArtifactStage.key).where(
                ArtifactStage.staged_at < cutoff,
            ).order_by(ArtifactStage.last_checked_at.asc().nullsfirst(),
                       ArtifactStage.staged_at.asc()).limit(max(1, min(1000, int(limit))))).scalars().all()
        for key in keys:
            with self._sessions.begin() as session:
                lock_artifact_key(session, key)
                row = session.execute(select(ArtifactStage).where(
                    ArtifactStage.key == key
                ).with_for_update()).scalar_one_or_none()
                if row is None or row.staged_at >= cutoff:
                    continue
                safe = _screenshot_key(str(row.workspace_id), key)
                checked += 1
                referenced = session.execute(select(VisualPageAudit.id).where(or_(
                    VisualPageAudit.screenshot_path == safe,
                    VisualPageAudit.mobile_screenshot_path == safe,
                )).limit(1)).scalar_one_or_none()
                active = session.execute(select(JobSeed.id).where(
                    JobSeed.workspace_id == row.workspace_id,
                    JobSeed.status == "running", JobSeed.lease_expires_at > now,
                ).limit(1)).scalar_one_or_none()
                if referenced is not None or active is not None:
                    row.last_checked_at = now
                    continue
                artifact_store.delete(safe)
                session.delete(row)
                deleted += 1
        return {"checked": checked, "deleted": deleted}

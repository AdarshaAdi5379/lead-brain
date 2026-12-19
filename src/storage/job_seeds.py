from __future__ import annotations

import hashlib
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from sqlalchemy import String, cast, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, aliased, sessionmaker

from src.storage.models import CreditLedgerEntry, Job, JobEvent, JobSeed
from src.storage.identity import branch_identity, exact_business_dedupe_key
from src.storage.normalization import normalize_url_for_dedupe
from src.storage.postgres_tenancy import coerce_uuid


def seed_key(index: int, url: Optional[str], name: str) -> str:
    """Stable within a job, even for duplicate input rows and empty URLs."""
    digest = hashlib.sha256(f"{index}\0{url or ''}\0{name}".encode()).hexdigest()[:32]
    return f"{index}:{digest}"


class LostSeedClaim(RuntimeError):
    """The worker's lease expired or another worker claimed this seed."""


class PostgresJobSeedRepository:
    def __init__(self, engine: Any) -> None:
        self._sessions = sessionmaker(bind=engine, expire_on_commit=False)

    def ensure(self, workspace_id: str, job_id: str, seeds: list[Any]) -> None:
        ws, job = coerce_uuid(workspace_id), coerce_uuid(job_id)
        with self._sessions.begin() as session:
            if session.execute(select(Job.id).where(Job.id == job, Job.workspace_id == ws)).scalar_one_or_none() is None:
                raise ValueError("Job does not belong to workspace")
            for index, seed in enumerate(seeds):
                statement = pg_insert(JobSeed).values(
                    id=uuid.uuid4(), workspace_id=ws, job_id=job,
                    seed_key=seed_key(index, seed.url, seed.business_name), seed_index=index,
                    seed_json=asdict(seed),
                    status="pending", attempts=0, billable=False, extraction_ok=False,
                    cost_usd=0.0, input_tokens=0, output_tokens=0, llm_skipped=False,
                ).on_conflict_do_nothing(constraint="ux_job_seed_identity")
                session.execute(statement)

    def load_seeds(self, workspace_id: str, job_id: str) -> list[Any]:
        from src.url_loader import SeedRow

        with self._sessions() as session:
            rows = session.execute(select(JobSeed).where(
                JobSeed.workspace_id == coerce_uuid(workspace_id), JobSeed.job_id == coerce_uuid(job_id)
            ).order_by(JobSeed.seed_index)).scalars().all()
            return [SeedRow(**row.seed_json) for row in rows]

    def discovery_done(self, workspace_id: str, job_id: str) -> bool:
        with self._sessions() as session:
            row = session.execute(select(Job.discovery_status).where(
                Job.workspace_id == coerce_uuid(workspace_id), Job.id == coerce_uuid(job_id)
            )).scalar_one_or_none()
            return row == "completed"

    def claim_discovery(self, workspace_id: str, job_id: str, *, lease_s: int = 1200) -> Optional[str]:
        ws, job, now = coerce_uuid(workspace_id), coerce_uuid(job_id), datetime.now(timezone.utc)
        with self._sessions.begin() as session:
            row = session.execute(select(Job).where(
                Job.workspace_id == ws, Job.id == job, Job.job_type == "discover_and_crawl"
            ).with_for_update(skip_locked=True)).scalar_one_or_none()
            if row is None or row.status not in ("queued", "running") or row.discovery_status == "completed":
                return None
            if row.discovery_status == "running" and row.discovery_lease_expires_at and row.discovery_lease_expires_at > now:
                return None
            token = uuid.uuid4()
            row.discovery_status = "running"
            row.discovery_claim_token = token
            row.discovery_lease_expires_at = now + timedelta(seconds=lease_s)
            return str(token)

    def renew_discovery(self, workspace_id: str, job_id: str, token: str, *, lease_s: int = 1200) -> bool:
        now = datetime.now(timezone.utc)
        with self._sessions.begin() as session:
            result = session.execute(update(Job).where(
                Job.workspace_id == coerce_uuid(workspace_id), Job.id == coerce_uuid(job_id),
                Job.discovery_claim_token == coerce_uuid(token), Job.discovery_status == "running",
                Job.discovery_lease_expires_at > now,
                Job.status.notin_(("completed", "failed", "canceled")),
            ).values(discovery_lease_expires_at=now + timedelta(seconds=lease_s)))
            return bool(result.rowcount)

    def checkpoint_screen(self, workspace_id, job_id, token, state, report, *, release=None):
        """Fence the evidence, candidate cursor and optional pause under one lease."""
        now = datetime.now(timezone.utc)
        with self._sessions.begin() as session:
            row = session.scalar(select(Job).where(
                Job.workspace_id == coerce_uuid(workspace_id), Job.id == coerce_uuid(job_id)
            ).with_for_update())
            if (not row or row.status not in ("queued", "running")
                    or row.discovery_claim_token != coerce_uuid(token)
                    or not row.discovery_lease_expires_at or row.discovery_lease_expires_at <= now):
                return False
            row.params_json = dict(row.params_json, _screen=state, qualification=report)
            if release:
                row.discovery_claim_token = row.discovery_lease_expires_at = None
                row.discovery_status = None
                if release == "pause":
                    row.status = "awaiting_user_decision"
                    session.add(JobEvent(workspace_id=row.workspace_id, job_id=row.id, payload_json={
                        "job_id": str(row.id), "workspace_id": str(row.workspace_id),
                        "stage": "qualification", "status": row.status, "message": report["reason"],
                        "total": row.total_items, "processed": 0, "failed": 0, "timestamp": now.isoformat(),
                    }))
            return True

    def complete_discovery(self, workspace_id: str, job_id: str, token: str, seeds: list[Any]) -> bool:
        """Persist the whole discovered set and completion marker atomically."""
        ws, job, now = coerce_uuid(workspace_id), coerce_uuid(job_id), datetime.now(timezone.utc)
        with self._sessions.begin() as session:
            row = session.execute(select(Job).where(
                Job.workspace_id == ws, Job.id == job
            ).with_for_update()).scalar_one()
            if (row.status in ("completed", "failed", "canceled") or row.discovery_status != "running"
                    or row.discovery_claim_token != coerce_uuid(token)
                    or row.discovery_lease_expires_at is None or row.discovery_lease_expires_at <= now):
                return False
            seen: set[str] = set()
            seen_exact: set[str] = set()
            unique: list[Any] = []
            for seed in seeds:
                identity = branch_identity(seed) + "|" + (normalize_url_for_dedupe(seed.url or "") or "")
                if identity in seen:
                    continue
                exact_key = exact_business_dedupe_key(
                    business_name=getattr(seed, "business_name", None),
                    address=getattr(seed, "address", None),
                    phone=getattr(seed, "phone", None),
                    url=getattr(seed, "url", None),
                    latitude=getattr(seed, "latitude", None),
                    longitude=getattr(seed, "longitude", None),
                    state=getattr(seed, "state", None),
                    country=getattr(seed, "country", None),
                )
                if exact_key and exact_key in seen_exact:
                    continue
                seen.add(identity)
                if exact_key:
                    seen_exact.add(exact_key)
                unique.append(seed)
            for index, seed in enumerate(unique):
                session.execute(pg_insert(JobSeed).values(
                    id=uuid.uuid4(), workspace_id=ws, job_id=job,
                    seed_key=seed_key(index, seed.url, seed.business_name), seed_index=index,
                    seed_json=asdict(seed), status="pending", attempts=0,
                    billable=False, extraction_ok=False, cost_usd=0.0,
                    input_tokens=0, output_tokens=0, llm_skipped=False,
                ).on_conflict_do_nothing(constraint="ux_job_seed_identity"))
            if "_screen" in row.params_json:
                row.params_json = {k: v for k, v in row.params_json.items() if k != "_screen"}
            row.discovery_status = "completed"
            row.discovery_claim_token = None
            row.discovery_lease_expires_at = None
            row.total_items = len(unique)
            return True

    def fail_discovery(self, workspace_id: str, job_id: str, token: str) -> bool:
        with self._sessions.begin() as session:
            result = session.execute(update(Job).where(
                Job.workspace_id == coerce_uuid(workspace_id), Job.id == coerce_uuid(job_id),
                Job.discovery_claim_token == coerce_uuid(token), Job.discovery_status == "running"
            ).values(discovery_status="retryable_failure", discovery_claim_token=None,
                     discovery_lease_expires_at=None))
            return bool(result.rowcount)

    def reserved(self, workspace_id: str, job_id: str) -> int:
        with self._sessions() as session:
            row = session.execute(select(CreditLedgerEntry.delta).where(
                CreditLedgerEntry.workspace_id == coerce_uuid(workspace_id),
                CreditLedgerEntry.job_id == coerce_uuid(job_id),
                CreditLedgerEntry.idempotency_key == f"reserve:{job_id}",
            )).scalar_one_or_none()
            return abs(int(row or 0))

    def terminal_reservations(self) -> list[tuple[str, str, int, str]]:
        """Find terminal jobs whose reservations may need reconciliation after a crash."""
        with self._sessions() as session:
            refund = aliased(CreditLedgerEntry)
            refund_exists = exists(select(refund.id).where(
                refund.workspace_id == Job.workspace_id,
                refund.job_id == Job.id,
                refund.idempotency_key == ("refund:" + cast(Job.id, String)),
            ))
            rows = session.execute(select(CreditLedgerEntry.workspace_id, CreditLedgerEntry.job_id,
                                          CreditLedgerEntry.delta, Job.status).join(
                Job, Job.id == CreditLedgerEntry.job_id
            ).where(CreditLedgerEntry.reason == "job_reserve",
                    Job.status.in_(("completed", "failed", "canceled")),
                    ~refund_exists)).all()
            return [(str(ws), str(job), abs(int(delta)), status) for ws, job, delta, status in rows]

    def recoverable_jobs(self) -> list[tuple[str, str, str, dict[str, Any]]]:
        """Jobs without an active seed lease can be safely requeued."""
        now = datetime.now(timezone.utc)
        with self._sessions() as session:
            active = exists(select(JobSeed.id).where(
                JobSeed.job_id == Job.id, JobSeed.workspace_id == Job.workspace_id,
                JobSeed.status == "running", JobSeed.lease_expires_at > now,
            ))
            seeded = exists(select(JobSeed.id).where(
                JobSeed.job_id == Job.id, JobSeed.workspace_id == Job.workspace_id,
            ))
            recent_event = exists(select(JobEvent.id).where(
                JobEvent.job_id == Job.id, JobEvent.workspace_id == Job.workspace_id,
                JobEvent.created_at > now - timedelta(minutes=2),
            ))
            rows = session.execute(select(Job).where(
                Job.status.in_(("queued", "running")),
                Job.job_type.in_(("crawl_urls", "discover_and_crawl")),
                (Job.job_type == "crawl_urls") | seeded |
                ((Job.job_type == "discover_and_crawl") &
                 ((Job.discovery_status == "completed") |
                  ((Job.discovery_status.is_distinct_from("completed")) &
                   ((Job.discovery_lease_expires_at.is_(None)) | (Job.discovery_lease_expires_at <= now))))),
                ~active,
                ~recent_event,
                Job.created_at < now - timedelta(minutes=5),
            )).scalars().all()
            return [
                (str(row.workspace_id), str(row.id), row.job_type,
                 {k: v for k, v in row.params_json.items() if k != "_screen"})
                for row in rows
            ]

    def terminate(self, workspace_id: str, job_id: str, status: str, *, error: Optional[str] = None) -> str:
        """Fence publication and settle unfinished seed states in one DB transaction."""
        if status not in ("completed", "failed", "canceled"):
            raise ValueError(f"Invalid terminal status: {status}")
        ws, job = coerce_uuid(workspace_id), coerce_uuid(job_id)
        with self._sessions.begin() as session:
            row = session.execute(select(Job).where(
                Job.workspace_id == ws, Job.id == job
            ).with_for_update()).scalar_one()
            if row.status in ("completed", "failed", "canceled"):
                return row.status
            if row.status == "awaiting_user_decision" and status != "canceled":
                return row.status
            if status == "completed":
                unfinished = session.execute(select(JobSeed.id).where(
                    JobSeed.workspace_id == ws, JobSeed.job_id == job,
                    JobSeed.status.notin_(("completed", "permanent_failure", "canceled"))
                ).limit(1)).scalar_one_or_none()
                if unfinished is not None:
                    return row.status
            else:
                session.execute(update(JobSeed).where(
                    JobSeed.workspace_id == ws, JobSeed.job_id == job,
                    JobSeed.status.notin_(("completed", "permanent_failure", "canceled"))
                ).values(status="canceled" if status == "canceled" else "permanent_failure",
                         claim_token=None, lease_expires_at=None))
                if row.discovery_status == "running":
                    row.discovery_status = "canceled" if status == "canceled" else "failed"
                    row.discovery_claim_token = None
                    row.discovery_lease_expires_at = None
            row.status = status
            row.finished_at = datetime.now(timezone.utc)
            if error is not None:
                row.error = error[:1000]
            return status

    def pending_indexes(self) -> list[tuple[str, str, str, int]]:
        with self._sessions() as session:
            rows = session.execute(select(JobSeed.workspace_id, JobSeed.job_id,
                                          JobSeed.seed_key, JobSeed.lead_id).where(
                JobSeed.status == "completed", JobSeed.lead_id.is_not(None),
                JobSeed.indexed_at.is_(None)
            )).all()
            return [(str(ws), str(job), key, int(lead_id)) for ws, job, key, lead_id in rows]

    def claim(self, workspace_id: str, job_id: str, key: str, *, lease_s: int = 1200) -> Optional[str]:
        ws, job, now = coerce_uuid(workspace_id), coerce_uuid(job_id), datetime.now(timezone.utc)
        token = uuid.uuid4()
        with self._sessions.begin() as session:
            row = session.execute(
                select(JobSeed).join(Job, Job.id == JobSeed.job_id).where(
                    JobSeed.workspace_id == ws, JobSeed.job_id == job, JobSeed.seed_key == key,
                    Job.status.notin_(("failed", "canceled", "completed")),
                ).with_for_update(skip_locked=True)
            ).scalar_one_or_none()
            if row is None or row.status in ("completed", "permanent_failure", "canceled"):
                return None
            if row.status == "running" and row.lease_expires_at and row.lease_expires_at > now:
                return None
            row.status = "running"
            row.attempts += 1
            row.claim_token = token
            row.lease_expires_at = now + timedelta(seconds=lease_s)
            row.last_error = None
            return str(token)

    def record_cost(self, workspace_id: str, job_id: str, key: str, token: str, *,
                    cost_usd: float, input_tokens: int, output_tokens: int) -> bool:
        """Checkpoint observed attempt spend once, before result publication."""
        ws, job, claim = coerce_uuid(workspace_id), coerce_uuid(job_id), coerce_uuid(token)
        with self._sessions.begin() as session:
            row = session.execute(select(JobSeed).where(
                JobSeed.workspace_id == ws, JobSeed.job_id == job,
                JobSeed.seed_key == key).with_for_update()).scalar_one_or_none()
            if row is None or row.status != "running" or row.claim_token != claim:
                return False
            if row.cost_recorded_token == claim:
                return True
            row.cost_usd += max(0.0, float(cost_usd))
            row.input_tokens += max(0, int(input_tokens))
            row.output_tokens += max(0, int(output_tokens))
            row.cost_recorded_token = claim
            return True

    def renew(self, workspace_id: str, job_id: str, key: str, token: str, *, lease_s: int = 1200) -> bool:
        now = datetime.now(timezone.utc)
        with self._sessions.begin() as session:
            result = session.execute(update(JobSeed).where(
                JobSeed.workspace_id == coerce_uuid(workspace_id), JobSeed.job_id == coerce_uuid(job_id),
                JobSeed.seed_key == key, JobSeed.claim_token == coerce_uuid(token),
                JobSeed.status == "running", JobSeed.lease_expires_at > now,
            ).values(lease_expires_at=now + timedelta(seconds=lease_s)))
            return bool(result.rowcount)

    def publish(self, workspace_id: str, job_id: str, key: str, token: str,
                lead_repo: Any, writer: Optional[Callable[[], Optional[int]]], *,
                billable: bool, extraction_ok: bool, cost_usd: float,
                input_tokens: int, output_tokens: int, llm_skipped: bool) -> bool:
        """Fence the claim and commit all lead writes with completion in one transaction."""
        ws, job, now = coerce_uuid(workspace_id), coerce_uuid(job_id), datetime.now(timezone.utc)
        with self._sessions.begin() as session:
            job_row = session.execute(select(Job).where(Job.id == job, Job.workspace_id == ws).with_for_update()).scalar_one()
            if job_row.status in ("failed", "canceled", "completed"):
                raise LostSeedClaim(key)
            row = session.execute(select(JobSeed).where(
                JobSeed.workspace_id == ws, JobSeed.job_id == job, JobSeed.seed_key == key
            ).with_for_update()).scalar_one_or_none()
            if row is None or row.status != "running" or row.claim_token != coerce_uuid(token) or not row.lease_expires_at or row.lease_expires_at <= now:
                raise LostSeedClaim(key)
            with lead_repo.publication_session(session):
                lead_id = writer() if writer is not None else None
            row.status = "completed"
            row.billable = bool(billable)
            row.extraction_ok = bool(extraction_ok)
            if row.cost_recorded_token != row.claim_token:
                row.cost_usd += max(0.0, float(cost_usd))
                row.input_tokens += max(0, int(input_tokens))
                row.output_tokens += max(0, int(output_tokens))
                row.cost_recorded_token = row.claim_token
            row.llm_skipped = bool(llm_skipped)
            row.lead_id = lead_id
            row.published_at = now if lead_id is not None else None
            row.claim_token = None
            row.lease_expires_at = None
            return True

    def fail(self, workspace_id: str, job_id: str, key: str, token: str, *, retryable: bool, error: str) -> bool:
        with self._sessions.begin() as session:
            row = session.execute(select(JobSeed).where(
                JobSeed.workspace_id == coerce_uuid(workspace_id), JobSeed.job_id == coerce_uuid(job_id),
                JobSeed.seed_key == key).with_for_update()).scalar_one_or_none()
            if row is None or row.status != "running" or row.claim_token != coerce_uuid(token):
                return False
            row.status = "retryable_failure" if retryable else "permanent_failure"
            row.last_error = str(error)[:1000]
            row.claim_token = None
            row.lease_expires_at = None
            return True

    def cancel_unfinished(self, workspace_id: str, job_id: str) -> None:
        with self._sessions.begin() as session:
            session.execute(update(JobSeed).where(
                JobSeed.workspace_id == coerce_uuid(workspace_id), JobSeed.job_id == coerce_uuid(job_id),
                JobSeed.status.notin_(("completed", "permanent_failure", "canceled"))
            ).values(status="canceled", claim_token=None, lease_expires_at=None))

    def fail_unfinished(self, workspace_id: str, job_id: str) -> None:
        with self._sessions.begin() as session:
            session.execute(update(JobSeed).where(
                JobSeed.workspace_id == coerce_uuid(workspace_id), JobSeed.job_id == coerce_uuid(job_id),
                JobSeed.status.notin_(("completed", "permanent_failure", "canceled"))
            ).values(status="permanent_failure", claim_token=None, lease_expires_at=None))

    def summary(self, workspace_id: str, job_id: str) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        with self._sessions() as session:
            # Project lightweight columns rather than full seed_json blobs so 1,000-seed
            # batched jobs avoid transferring ~1 MB of JSONB on every per-seed progress update.
            rows = session.execute(
                select(
                    JobSeed.seed_key,
                    JobSeed.seed_index,
                    JobSeed.status,
                    JobSeed.attempts,
                    JobSeed.billable,
                    JobSeed.extraction_ok,
                    JobSeed.cost_usd,
                    JobSeed.input_tokens,
                    JobSeed.output_tokens,
                    JobSeed.llm_skipped,
                    JobSeed.lead_id,
                    JobSeed.indexed_at,
                    JobSeed.lease_expires_at,
                    JobSeed.seed_json["url"].as_string().label("seed_url"),
                    JobSeed.seed_json["url_error"].as_string().label("seed_url_error"),
                    JobSeed.seed_json["business_name"].as_string().label("seed_business_name"),
                ).where(
                    JobSeed.workspace_id == coerce_uuid(workspace_id),
                    JobSeed.job_id == coerce_uuid(job_id),
                )
            ).all()
            terminal = {"completed", "permanent_failure", "canceled"}
            return {
                "total": len(rows),
                "processed": sum(r.status in terminal for r in rows),
                # A map listing without a website is a valid unaudited lead.
                "failed": sum(
                    r.status in ("permanent_failure", "canceled")
                    or (r.status == "completed" and not r.extraction_ok
                        and bool(r.seed_url or r.seed_url_error or not r.seed_business_name))
                    for r in rows
                ),
                "ok": sum(r.status == "completed" and r.extraction_ok for r in rows),
                "consumed": sum(r.status == "completed" and r.billable for r in rows),
                "planned": sum(bool(r.seed_url) and not r.seed_url_error for r in rows),
                "cost_usd": round(sum(r.cost_usd for r in rows), 6),
                "input_tokens": sum(r.input_tokens for r in rows),
                "output_tokens": sum(r.output_tokens for r in rows),
                "llm_skipped": sum(r.llm_skipped for r in rows),
                "total_attempts": sum(int(r.attempts or 0) for r in rows),
                "unfinished": sum(r.status not in terminal for r in rows),
                "claimable": sum(
                    r.status not in terminal
                    and not (r.status == "running" and r.lease_expires_at is not None and r.lease_expires_at > now)
                    for r in rows
                ),
                "attempts_by_index": {
                    int(r.seed_index): int(r.attempts or 0)
                    for r in rows
                    if r.status not in terminal
                },
                "pending_index": [(r.seed_key, r.lead_id) for r in rows if r.status == "completed" and r.lead_id and r.indexed_at is None],
                "remaining": {r.seed_index for r in rows if r.status not in terminal},
            }

    def mark_indexed(self, workspace_id: str, job_id: str, key: str) -> None:
        with self._sessions.begin() as session:
            session.execute(update(JobSeed).where(
                JobSeed.workspace_id == coerce_uuid(workspace_id), JobSeed.job_id == coerce_uuid(job_id),
                JobSeed.seed_key == key, JobSeed.status == "completed"
            ).values(indexed_at=datetime.now(timezone.utc)))

from __future__ import annotations

from typing import Optional

from src.storage.repositories import WorkspaceRepository


class InsufficientCreditsError(RuntimeError):
    """Raised when a workspace lacks sufficient credits for a queued job."""


class TransientWorkerError(RuntimeError):
    """Raised for transient fetch/infrastructure failures that ARQ should retry."""


def reserve_job_credits(
    workspaces: WorkspaceRepository,
    workspace_id: str,
    job_id: str,
    *,
    count: int,
) -> int:
    """Atomically reserve ``count`` credits in the ledger (idempotent per job).

    Returns the positive number of credits reserved (handles retry calls without
    double-charging via ``idempotency_key="reserve:<job_id>"``).
    """
    planned = max(0, int(count))
    if planned == 0:
        return 0
    try:
        entry = workspaces.record_credit_delta(
            workspace_id,
            delta=-planned,
            reason="job_reserve",
            job_id=job_id,
            idempotency_key=f"reserve:{job_id}",
            metadata={"planned_credits": planned},
        )
    except ValueError as exc:
        raise InsufficientCreditsError(str(exc)) from exc
    return abs(int(entry.get("delta") or 0))


def reconcile_job_credits(
    workspaces: WorkspaceRepository,
    workspace_id: str,
    job_id: str,
    *,
    reserved: int,
    consumed: int,
    reason: str = "job_refund",
    extra_metadata: Optional[dict[str, int | str]] = None,
) -> int:
    """Refund unused reserved credits on completion or terminal failure.

    Idempotent across retries via ``idempotency_key="refund:<job_id>"``.
    Returns the refunded credit count.
    """
    reserved_clean = max(0, int(reserved))
    consumed_clean = max(0, min(reserved_clean, int(consumed)))
    refund = reserved_clean - consumed_clean
    metadata: dict[str, int | str] = {
        "reserved": reserved_clean,
        "consumed": consumed_clean,
        "refunded": refund,
    }
    if extra_metadata:
        metadata.update(extra_metadata)
    entry = workspaces.record_credit_delta(
        workspace_id,
        delta=refund,
        reason=reason,
        job_id=job_id,
        idempotency_key=f"refund:{job_id}",
        metadata=metadata,
    )
    return max(0, int(entry.get("delta") or 0))

from __future__ import annotations

import csv
import asyncio
import io
import json
import logging
import time
import uuid
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from api.schemas import (
    ApiEnvelope,
    CrawlUrlsJobRequest,
    DiscoverJobRequest,
    DiscoveryDecision,
    EnrichJobRequest,
    ReindexJobRequest,
    ok_response,
)
from api.security import AuthContext, enforce_job_rate_limit, get_auth_context
from src.billing.plans import get_plan_quota
from src.net.url_guard import UnsafeUrlError, validate_public_http_url
from src.storage.job_seeds import PostgresJobSeedRepository
from src.url_loader import _validated_seed_url
from workers.credits import InsufficientCreditsError, reconcile_job_credits, reserve_job_credits
from workers.events import JobEventPublisher

router = APIRouter(prefix="/jobs", tags=["jobs"])


def _serialize_job(job: dict[str, Any]) -> dict[str, Any]:
    params = job.get("params_json") or {}
    error = job.get("error")
    if job.get("task_spec") is not None:
        error = "Task failed" if error else None
        public = {"category", "location", "country", "provider", "mode", "limit", "batch_size",
                  "new_percent", "round", "qualification", "crawl_profile", "adaptive"}
        params = {key: value for key, value in params.items() if key in public}
    return {
        "id": str(job["id"]),
        "workspace_id": str(job["workspace_id"]),
        "job_type": job["job_type"],
        "status": job["status"],
        "total_items": int(job.get("total_items") or 0),
        "processed_items": int(job.get("processed_items") or 0),
        "failed_items": int(job.get("failed_items") or 0),
        "error": error,
        "params": {k: v for k, v in params.items() if k != "_screen"},
        "created_at": job["created_at"].isoformat() if job.get("created_at") else None,
        "started_at": job["started_at"].isoformat() if job.get("started_at") else None,
        "finished_at": job["finished_at"].isoformat() if job.get("finished_at") else None,
    }


_HTTP_422 = 422


def _validate_urls(raw_urls: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in raw_urls:
        url, err = _validated_seed_url(raw)
        if err or not url:
            raise HTTPException(
                status_code=_HTTP_422,
                detail=f"Invalid or unsafe URL {raw!r}: {err or 'rejected or empty'}",
            )
        try:
            validate_public_http_url(url, resolve_dns=False)
        except UnsafeUrlError as exc:
            raise HTTPException(
                status_code=_HTTP_422,
                detail=f"Unsafe URL {raw!r}: {exc}",
            ) from exc
        cleaned.append(url)
    return cleaned


def _parse_csv_upload(raw_bytes: bytes) -> list[dict[str, Any]]:
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=_HTTP_422,
            detail="CSV file must be valid UTF-8.",
        ) from exc
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise HTTPException(
            status_code=_HTTP_422,
            detail="CSV file is missing a header row.",
        )
    normalized_headers = {h.strip().lower(): h for h in reader.fieldnames if h}
    if not any(col in normalized_headers for col in ("url", "website", "website_url", "business_name", "name")):
        raise HTTPException(
            status_code=_HTTP_422,
            detail="CSV must include 'url' or 'business_name' columns.",
        )
    seeds: list[dict[str, Any]] = []
    for row in reader:
        if len(seeds) >= 500:
            from src.billing.managed import enabled
            if enabled():
                raise HTTPException(413, "CSV exceeds maximum batch size")
        lowered = {str(k).strip().lower(): (v or "").strip() for k, v in row.items() if k}
        raw_url = lowered.get("url") or lowered.get("website") or lowered.get("website_url") or ""
        biz_name = lowered.get("business_name") or lowered.get("name") or ""
        if not raw_url and not biz_name:
            continue
        clean_url = None
        if raw_url:
            clean_url = _validate_urls([raw_url])[0]
        seeds.append(
            {
                "business_name": biz_name,
                "category": lowered.get("category") or "",
                "url": clean_url,
                "city": lowered.get("city") or "",
                "state": lowered.get("state") or "",
                **{field: lowered[field] for field in ("address", "postal_code", "country", "phone",
                                                       "email", "osm_id", "osm_type") if lowered.get(field)},
            }
        )
    if not seeds:
        raise HTTPException(
            status_code=_HTTP_422,
            detail="CSV file contains no valid seed rows.",
        )
    return seeds


def _estimated_crawl_credits(job_type: str, params: dict[str, Any]) -> int:
    if job_type != "crawl_urls":
        return 0
    raw_seeds = params.get("seeds")
    if isinstance(raw_seeds, list):
        return sum(1 for item in raw_seeds if isinstance(item, dict) and (item.get("url") or "").strip())
    return sum(1 for url in (params.get("urls") or []) if str(url).strip())


async def _queue_and_dispatch(
    request: Request,
    ctx: AuthContext,
    *,
    job_type: str,
    params: dict[str, Any],
    total_items: int,
    task_spec: dict[str, Any] | None = None,
    clarification_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    container = request.app.state.container
    ws = container.repositories.workspaces.get_workspace(ctx.workspace_id)
    quota = get_plan_quota(ws["plan_tier"] if ws else None)

    resolved_params = dict(params)
    if "max_pages_per_site" in resolved_params and resolved_params["max_pages_per_site"] is not None:
        resolved_params["max_pages_per_site"] = min(
            quota.max_pages_per_site, max(1, int(resolved_params["max_pages_per_site"]))
        )
    elif job_type in ("crawl_urls", "discover_and_crawl"):
        resolved_params["max_pages_per_site"] = quota.max_pages_per_site
    resolved_params["plan_tier"] = quota.tier
    resolved_params["max_llm_cost_usd"] = quota.max_job_llm_cost_usd

    estimated_credits = _estimated_crawl_credits(job_type, resolved_params)
    if job_type == "acquire_documents" and task_spec:
        from src.billing import managed
        if managed.enabled() and task_spec["sources"][0]["type"] != "stored":
            estimated_credits = total_items
            resolved_params["document_reservation"] = total_items
    job = container.repositories.jobs.create_job(
        ctx.workspace_id,
        job_type=job_type,
        params=resolved_params,
        **({"clarification_id": clarification_id} if clarification_id else {}),
        **({"task_spec": task_spec} if task_spec is not None else {}),
        total_items=total_items,
        created_by_user_id=ctx.user_id,
    )
    job_id = str(job["id"])

    reserved = 0
    if container.settings.enforce_credits and estimated_credits > 0:
        try:
            reserved = reserve_job_credits(
                container.repositories.workspaces,
                ctx.workspace_id,
                job_id,
                count=estimated_credits,
            )
        except InsufficientCreditsError as exc:
            container.repositories.jobs.update_job_progress(
                ctx.workspace_id, job_id, status="failed", error=str(exc)
            )
            await JobEventPublisher(container.repositories.jobs, mirror_store=container.job_events).emit(
                ctx.workspace_id, job_id, stage="failed", status="failed",
                error=str(exc), message="Insufficient credits",
            )
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail=str(exc),
            ) from exc

    await JobEventPublisher(container.repositories.jobs, mirror_store=container.job_events).emit(
        ctx.workspace_id, job_id, stage="queued", status="queued",
        total=total_items, processed=0, failed=0,
    )
    try:
        await container.dispatch_job(ctx.workspace_id, job_id, job_type, {} if job_type == "acquire_documents" else resolved_params)
    except Exception:
        if job_type == "acquire_documents":
            logging.getLogger(__name__).warning("Task queued for periodic recovery")
            return ok_response(_serialize_job(job), meta={"credits_reserved": reserved})
        container.repositories.jobs.update_job_progress(
            ctx.workspace_id, job_id, status="failed", error="Job dispatch failed"
        )
        await JobEventPublisher(container.repositories.jobs, mirror_store=container.job_events).emit(
            ctx.workspace_id, job_id, stage="failed", status="failed",
            error="Job dispatch failed", message="Job dispatch failed",
        )
        if reserved > 0:
            reconcile_job_credits(
                container.repositories.workspaces,
                ctx.workspace_id,
                job_id,
                reserved=reserved,
                consumed=0,
                reason="dispatch_refund",
            )
        raise
    return ok_response(_serialize_job(job), meta={"credits_reserved": reserved})


@router.post(
    "/discover",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ApiEnvelope[dict[str, Any]],
)
async def create_discover_job(
    body: DiscoverJobRequest,
    request: Request,
    ctx: AuthContext = Depends(enforce_job_rate_limit),
) -> dict[str, Any]:
    if request.app.state.container.settings.environment == "selfhost" and body.provider not in {"auto", "osm", "overture"}:
        raise HTTPException(status_code=422, detail="Choose automatic discovery, Overture Maps or OpenStreetMap.")
    if body.mode != "general" and body.provider == "google":
        raise HTTPException(422, "Qualified discovery uses Overture or OpenStreetMap.")
    return await _queue_and_dispatch(
        request,
        ctx,
        job_type="discover_and_crawl",
        params=body.model_dump(exclude_none=True),
        total_items=body.limit,
    )


@router.post(
    "/crawl",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ApiEnvelope[dict[str, Any]],
)
async def create_crawl_job(
    request: Request,
    ctx: AuthContext = Depends(enforce_job_rate_limit),
) -> dict[str, Any]:
    container = request.app.state.container
    content_type = (request.headers.get("content-type") or "").lower()

    if "multipart/form-data" in content_type:
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(
                status_code=_HTTP_422,
                detail="Multipart upload must include a 'file' CSV field.",
            )
        max_bytes = container.settings.max_csv_upload_bytes
        try:
            raw = await upload.read(max_bytes + 1)
        finally:
            await upload.close()
        if len(raw) > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"CSV upload exceeds maximum allowed size ({max_bytes} bytes).",
            )
        seeds = _parse_csv_upload(raw)
        params: dict[str, Any] = {"seeds": seeds, "source": "csv_upload"}
        total_items = len(seeds)
    else:
        try:
            payload = await request.json()
            body = CrawlUrlsJobRequest.model_validate(payload)
        except ValidationError as exc:
            raise HTTPException(
                status_code=_HTTP_422,
                detail=exc.errors(),
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=_HTTP_422,
                detail="Invalid JSON payload.",
            ) from exc
        urls = _validate_urls(body.urls)
        params = {
            "urls": urls,
            "max_pages_per_site": body.max_pages_per_site,
            "source": "urls",
        }
        if body.crawl_profile is not None:
            params["crawl_profile"] = body.crawl_profile
        if body.adaptive is not None:
            params["adaptive"] = body.adaptive
        total_items = len(urls)

    return await _queue_and_dispatch(
        request,
        ctx,
        job_type="crawl_urls",
        params=params,
        total_items=total_items,
    )


@router.post(
    "/enrich",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ApiEnvelope[dict[str, Any]],
)
async def create_enrich_job(
    body: EnrichJobRequest,
    request: Request,
    ctx: AuthContext = Depends(enforce_job_rate_limit),
) -> dict[str, Any]:
    return await _queue_and_dispatch(
        request,
        ctx,
        job_type="enrich_leads",
        params=body.model_dump(),
        total_items=len(body.lead_ids) if body.lead_ids else body.limit,
    )


@router.post(
    "/reindex",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ApiEnvelope[dict[str, Any]],
)
async def create_reindex_job(
    body: ReindexJobRequest,
    request: Request,
    ctx: AuthContext = Depends(enforce_job_rate_limit),
) -> dict[str, Any]:
    return await _queue_and_dispatch(
        request,
        ctx,
        job_type="reindex_workspace",
        params=body.model_dump(),
        total_items=0,
    )


@router.get("", response_model=ApiEnvelope[list[dict[str, Any]]])
def list_jobs(
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    limit: int = Query(default=25, ge=1, le=200),
    lead_jobs_only: bool = False,
) -> dict[str, Any]:
    rows = request.app.state.container.repositories.jobs.list_jobs(
        ctx.workspace_id, limit=limit, lead_jobs_only=lead_jobs_only
    )
    return ok_response([_serialize_job(row) for row in rows], meta={"total": len(rows)})


@router.get("/{job_id}", response_model=ApiEnvelope[dict[str, Any]])
def get_job(
    job_id: str,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    try:
        clean_id = str(uuid.UUID(job_id))
    except ValueError as exc:
        raise HTTPException(
            status_code=_HTTP_422,
            detail="job_id must be a valid UUID.",
        ) from exc
    job = request.app.state.container.repositories.jobs.get_job(ctx.workspace_id, clean_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found.")
    return ok_response(_serialize_job(job))


@router.post("/{job_id}/decision", response_model=ApiEnvelope[dict[str, Any]])
async def decide_discovery(
    job_id: uuid.UUID, body: DiscoveryDecision, request: Request,
    ctx: AuthContext = Depends(enforce_job_rate_limit),
) -> dict[str, Any]:
    container = request.app.state.container
    if container.repositories.backend != "postgres":
        raise HTTPException(409, "Resumable discovery requires PostgreSQL.")
    try:
        params = container.repositories.jobs.resume_discovery(
            ctx.workspace_id, job_id, **body.model_dump())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if params is None:
        raise HTTPException(409, "This round is no longer waiting. Reopen the job.")
    # A committed queued job is recoverable even if Redis is temporarily down.
    try:
        await container.dispatch_job(ctx.workspace_id, str(job_id), "discover_and_crawl", params)
    except Exception as exc:
        logging.getLogger(__name__).warning("Decision saved for recovery after dispatch failed (%s)", type(exc).__name__)
    job = container.repositories.jobs.get_job(ctx.workspace_id, str(job_id))
    return ok_response(_serialize_job(job))


@router.post("/{job_id}/cancel", response_model=ApiEnvelope[dict[str, Any]])
async def cancel_job(
    job_id: str,
    request: Request,
    ctx: AuthContext = Depends(enforce_job_rate_limit),
) -> dict[str, Any]:
    try:
        clean_id = str(uuid.UUID(job_id))
    except ValueError as exc:
        raise HTTPException(status_code=_HTTP_422, detail="job_id must be a valid UUID.") from exc
    container = request.app.state.container
    job = container.repositories.jobs.get_job(ctx.workspace_id, clean_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found.")
    if job["status"] in ("completed", "failed", "canceled"):
        return ok_response(_serialize_job(job))
    if job["job_type"] == "acquire_documents":
        from src.storage.acquisition import control, LostLease
        try:
            control(container.repositories.engine, ctx.workspace_id, clean_id, "cancel")
        except LostLease:
            pass
        return ok_response(_serialize_job(container.repositories.jobs.get_job(ctx.workspace_id, clean_id)))
    if container.repositories.backend == "postgres":
        execution = PostgresJobSeedRepository(container.repositories.engine)
        terminal = execution.terminate(ctx.workspace_id, clean_id, "canceled")
        if terminal != "canceled":
            return ok_response(_serialize_job(container.repositories.jobs.get_job(ctx.workspace_id, clean_id)))
        summary = execution.summary(ctx.workspace_id, clean_id)
        reserved = execution.reserved(ctx.workspace_id, clean_id)
        if reserved:
            reconcile_job_credits(container.repositories.workspaces, ctx.workspace_id, clean_id,
                                  reserved=reserved, consumed=summary["consumed"])
        container.repositories.jobs.update_job_progress(
            ctx.workspace_id, clean_id, processed_items=summary["processed"], failed_items=summary["failed"]
        )
    else:
        container.repositories.jobs.update_job_progress(ctx.workspace_id, clean_id, status="canceled")
        reserved = _estimated_crawl_credits(job["job_type"], job.get("params_json") or {})
        if reserved and container.repositories.workspaces.has_ledger_idempotency_key(ctx.workspace_id, f"reserve:{clean_id}"):
            reconcile_job_credits(container.repositories.workspaces, ctx.workspace_id, clean_id,
                                  reserved=reserved, consumed=0)
    await JobEventPublisher(container.repositories.jobs, mirror_store=container.job_events).emit(
        ctx.workspace_id, clean_id, stage="canceled", status="canceled",
        message="Job canceled",
    )
    return ok_response(_serialize_job(container.repositories.jobs.get_job(ctx.workspace_id, clean_id)))


@router.get("/{job_id}/events")
def stream_job_events(
    job_id: str,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> StreamingResponse:
    try:
        clean_id = str(uuid.UUID(job_id))
    except ValueError as exc:
        raise HTTPException(
            status_code=_HTTP_422,
            detail="job_id must be a valid UUID.",
        ) from exc
    container = request.app.state.container
    job = container.repositories.jobs.get_job(ctx.workspace_id, clean_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found.")

    if container.repositories.backend == "postgres":
        raw_cursor = request.headers.get("last-event-id", "0").strip()
        try:
            cursor = int(raw_cursor)
            if not 0 <= cursor <= 2**63-1:
                raise ValueError("negative cursor")
        except ValueError as exc:
            raise HTTPException(status_code=_HTTP_422, detail="Last-Event-ID must be a non-negative integer.") from exc

        async def _durable_sse() -> AsyncIterator[str]:
            nonlocal cursor
            deadline = time.monotonic() + max(0.5, float(container.settings.sse_timeout_s))
            sent_snapshot = False
            while True:
                batch = await asyncio.to_thread(
                    container.repositories.jobs.list_events, ctx.workspace_id, clean_id,
                    after_id=cursor, limit=200,
                )
                for item in batch:
                    cursor = int(item["event_id"])
                    yield f"id: {cursor}\nevent: progress\ndata: {json.dumps(item)}\n\n"
                if len(batch) == 200:
                    continue
                latest = await asyncio.to_thread(container.repositories.jobs.get_job, ctx.workspace_id, clean_id)
                if latest is None:
                    break
                terminal = latest["status"] in ("completed", "failed", "canceled", "awaiting_user_decision", "paused")
                if terminal:
                    # A terminal transition may have committed between the two reads.
                    tail = await asyncio.to_thread(container.repositories.jobs.list_events,
                                                   ctx.workspace_id, clean_id, after_id=cursor, limit=1)
                    if tail:
                        continue
                if not sent_snapshot or terminal:
                    yield f"event: status\ndata: {json.dumps(_serialize_job(latest))}\n\n"
                    sent_snapshot = True
                if terminal or time.monotonic() >= deadline or await request.is_disconnected():
                    break
                await asyncio.sleep(0.5)

        return StreamingResponse(_durable_sse(), media_type="text/event-stream")

    events = list(container.job_events.get(clean_id) or [])
    sub = container.subscribe_job_events(clean_id)

    async def _sse_iter() -> AsyncIterator[str]:
        seq = 0
        for item in events:
            seq += 1
            yield f"id: {seq}\nevent: progress\ndata: {json.dumps(item)}\n\n"
        snapshot = _serialize_job(job)
        yield f"event: status\ndata: {json.dumps(snapshot)}\n\n"

        if sub is not None and job.get("status") not in ("completed", "failed", "canceled"):
            async for live_item in sub:
                seq += 1
                yield f"id: {seq}\nevent: progress\ndata: {json.dumps(live_item)}\n\n"
                if live_item.get("status") in ("completed", "failed", "canceled"):
                    break
            latest = container.repositories.jobs.get_job(ctx.workspace_id, clean_id)
            if latest is not None:
                yield f"event: status\ndata: {json.dumps(_serialize_job(latest))}\n\n"

    return StreamingResponse(_sse_iter(), media_type="text/event-stream")

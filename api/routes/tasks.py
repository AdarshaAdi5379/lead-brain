"""Manual tasks share job IDs, membership, submission limits and event streams."""
from __future__ import annotations

from uuid import UUID
from typing import Literal
import logging

from src.billing import managed
from src.storage.acquisition import control, LostLease

from sqlalchemy import text
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from api.routes.jobs import _queue_and_dispatch
from api.schemas import DiscoverJobRequest, ok_response
from api.security import AuthContext, enforce_job_rate_limit, get_auth_context
from src import settings
from src.tasks.compiler import REGISTRY, CompiledTask, compile_manual
from src.tasks.contracts import ManualTask
from src.tasks.planning import Clarify, EXAMPLES, Instruction, plan

router = APIRouter(prefix="/tasks", tags=["tasks"])


def _snapshot(job):
    if job["job_type"] == "task_clarification":
        return dict(id=job["id"], status=job["status"], clarification=job["task_spec"],
                    resolved_task=job["params_json"].get("resolved_task"))
    return _public(job, ManualTask.model_validate(job["task_spec"]))


def _public(job: dict, spec: ManualTask) -> dict:
    state = job.get("params_json", {}).get("_acquisition", {})
    summary = dict(state.get("summary", {}), **state)
    summary.update(checked=job["processed_items"], retrieved=job["processed_items"]-job["failed_items"],
                   remaining_bytes=state.get("remaining"), round=state.get("round", 0))
    progress = {name: summary[name] for name in ("gap", "queries", "conflicts", "ai_attempts", "ai_steps", "highlights", "possible_conflict", "strategy", "checked", "retrieved", "remaining_bytes", "reason",
                                                "stage", "attempts", "retry_at", "round", "decision", "exports", "deadline",
                                                "dataset_id", "version", "records", "valid", "parse_failures")
                if name in summary}
    if "sources" in summary:
        progress["sources"] = [{k: value for k, value in entry.items() if k in {"provider", "status", "accepted", "cached", "requested"}}
                               for entry in summary["sources"]]
    result = {key: job[key] for key in ("id", "status", "total_items", "processed_items",
                                         "failed_items", "created_at", "finished_at")}
    if spec.type == "research" and job["status"] == "awaiting_user_decision":
        reason = state.get("reason")
        questions = {
            "provider_unavailable": ("Search is unavailable. Retry or skip this query?", ["retry", "skip"]),
            "conflicting_evidence": ("Sources disagree. Keep both accounts and continue?", ["keep_conflicts"]),
            "budget": ("The resource limit was reached. Accept available evidence or cancel?", []),
        }
        question, actions = questions.get(reason, ("The requested evidence is incomplete. Accept partial results or cancel?", []))
        if state.get("records"):
            actions.append("accept")
        elif not actions:
            question = "No supported result was found. Cancel and submit a revised topic or source."
        result["clarification"] = dict(question=question, actions=actions + ["cancel"])
    if spec.type in {"crawl", "extract", "research"}:
        result["progress"] = progress
    result["spec"] = spec.model_dump(mode="json", exclude_none=True)
    return result


def _limits(body, request, ctx):
    from src.tasks.workflows import constrain, preferences
    repos = request.app.state.container.repositories
    if repos.backend != "postgres":
        return body
    try:
        with repos.engine.connect() as db:
            return constrain(body, preferences(db, ctx.workspace_id))
    except ValueError as exc:
        raise HTTPException(422, str(exc))


def _compile(body: ManualTask) -> CompiledTask:
    try:
        return compile_manual(body, search_enabled=settings.ENRICHMENT_SEARCH_ENABLED)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/search-health")
def search_health(ctx: AuthContext = Depends(get_auth_context)):
    from src.sources.search_state import snapshot
    return ok_response(snapshot())


@router.get("/capabilities")
def capabilities(request: Request, ctx: AuthContext = Depends(get_auth_context)):
    container = request.app.state.container
    dispatch = container.can_dispatch_jobs and container.repositories.backend == "postgres"
    return ok_response(dict(version=1, ai=False, optional_ai=["research", "extract"] if dispatch else [],
                            qualified_search=dispatch and settings.ENRICHMENT_SEARCH_ENABLED,
                            types={name: dispatch and binding is not None for name, binding in REGISTRY.items()}))


def _references(body, repos, ws):
    if body.type not in {"extract", "research"} or (
            body.sources[0].type != "stored" and not body.extraction.dataset_id):
        return
    if repos.backend != "postgres":
        raise HTTPException(409, "Dataset storage requires PostgreSQL.")
    source = body.sources[0]
    if source.type == "stored":
        job = repos.jobs.get_job(ws, UUID(source.job_id))
        if not job or job["job_type"] != "acquire_documents" or job["status"] not in {
                "completed", "awaiting_user_decision", "failed"} or not job.get("task_spec") or (
                job["task_spec"]["sources"][0]["type"] == "stored") or (
                job["status"] == "awaiting_user_decision" and
                job["params_json"].get("_acquisition", {}).get("reason") in
                {"provider_unavailable", "conflicting_evidence"}):
            raise HTTPException(404, "Acquired documents unavailable.")
    if body.extraction.dataset_id:
        with repos.engine.connect() as db:
            if not db.scalar(text("SELECT 1 FROM datasets WHERE workspace_id=:ws AND id=:id"),
                             dict(ws=ws, id=body.extraction.dataset_id)):
                raise HTTPException(404, "Dataset not found.")


@router.post("/validate")
def validate_task(body: ManualTask, request: Request, ctx: AuthContext = Depends(get_auth_context)):
    body = _limits(body, request, ctx)
    _compile(body)
    _references(body, request.app.state.container.repositories, ctx.workspace_id)
    return ok_response(body.model_dump(mode="json", exclude_none=True))


@router.post("", status_code=202)
async def create_task(body: ManualTask, request: Request, ctx: AuthContext = Depends(enforce_job_rate_limit)):
    return await _submit(body, request, ctx)


async def _submit(body, request, ctx, clarification_id=None):
    body = _limits(body, request, ctx)
    plan = _compile(body)
    container = request.app.state.container
    if container.repositories.backend != "postgres":
        raise HTTPException(409, "Task execution requires PostgreSQL.")
    if not container.can_dispatch_jobs:
        raise HTTPException(503, "Task dispatch is unavailable.")
    _references(body, container.repositories, ctx.workspace_id)
    # Validate against the original handler contract before creating any job.
    params = (DiscoverJobRequest.model_validate(plan.params).model_dump(exclude_none=True)
              if body.type == "lead_finder" else plan.params)
    result = await _queue_and_dispatch(request, ctx, job_type=plan.job_type, params=params,
                                       total_items=plan.total_items, clarification_id=clarification_id,
                                       task_spec=body.model_dump(mode="json", exclude_none=True))
    return ok_response(_public(result["data"], body))


@router.get("")
def list_tasks(request: Request, limit: int = Query(50, ge=1, le=100),
               ctx: AuthContext = Depends(get_auth_context)):
    rows = request.app.state.container.repositories.jobs.list_jobs(ctx.workspace_id, limit=limit, tasks_only=True)
    return ok_response([_snapshot(row) for row in rows])


@router.get("/templates")
def templates(ctx: AuthContext = Depends(get_auth_context)):
    return ok_response(EXAMPLES)


def _instruction(body, request, ctx):
    try:
        task = plan(body)
    except Clarify:
        raise
    except ValueError:
        raise HTTPException(422, "Invalid task parameters or source.")
    task = _limits(task, request, ctx)
    _compile(task)
    _references(task, request.app.state.container.repositories, ctx.workspace_id)
    return task


@router.post("/plan")
def preview(body: Instruction, request: Request, ctx: AuthContext = Depends(get_auth_context)):
    try:
        return ok_response(_instruction(body, request, ctx).model_dump(mode="json", exclude_none=True))
    except Clarify as exc:
        return ok_response(dict(question=str(exc)))


@router.post("/instruct", status_code=202)
async def instruct(body: Instruction, request: Request, ctx: AuthContext = Depends(enforce_job_rate_limit)):
    try:
        task = _instruction(body, request, ctx)
    except Clarify as exc:
        repos = request.app.state.container.repositories
        if repos.backend != "postgres":
            raise HTTPException(409, "Clarification requires PostgreSQL.")
        row = repos.jobs.create_job(ctx.workspace_id, job_type="task_clarification",
                                    created_by_user_id=ctx.user_id,
                                    task_spec=dict(question=str(exc), request=body.model_dump(mode="json", exclude_unset=True)))
        return ok_response(_snapshot(row))
    return await _submit(task, request, ctx)


@router.post("/{task_id}/clarify", status_code=202)
async def clarify(task_id: UUID, body: Instruction, request: Request,
                  ctx: AuthContext = Depends(enforce_job_rate_limit)):
    repos = request.app.state.container.repositories
    row = repos.jobs.get_job(ctx.workspace_id, task_id)
    if not row or row["job_type"] != "task_clarification":
        raise HTTPException(404, "Clarification not found.")
    if row["status"] != "awaiting_user_decision":
        raise HTTPException(409, "Already resolved.")
    # A replacement instruction inherits prior explicit constraints.
    values = dict(row["task_spec"]["request"])
    for key, value in body.model_dump(mode="json", exclude_unset=True).items():
        if key in {"scope", "execution", "ai", "target_records"} and key in values and value != values[key]:
            raise HTTPException(422, "Submit a new task to change existing constraints.")
        values[key] = value
    try:
        task = _instruction(Instruction.model_validate(values), request, ctx)
        return await _submit(task, request, ctx, task_id)
    except Clarify as exc:
        raise HTTPException(422, str(exc))
    except LookupError:
        raise HTTPException(409, "Already resolved.")


@router.get("/{task_id}")
def get_task(task_id: UUID, request: Request, ctx: AuthContext = Depends(get_auth_context)):
    row = request.app.state.container.repositories.jobs.get_job(ctx.workspace_id, task_id)
    if not row or row.get("task_spec") is None:
        raise HTTPException(404, "Task not found.")
    return ok_response(_snapshot(row))

@router.get("/{task_id}/documents")
def documents(task_id: UUID, request: Request, after: int = Query(0, ge=0),
              limit: int = Query(50, ge=1, le=100), ctx: AuthContext = Depends(get_auth_context)):
    from src.storage.acquisition import Acquisition
    repos = request.app.state.container.repositories
    row = repos.jobs.get_job(ctx.workspace_id, task_id)
    if not row or row["job_type"] != "acquire_documents":
        raise HTTPException(404, "Crawl task not found.")
    return ok_response(Acquisition(repos.engine, ctx.workspace_id, task_id).documents(after, limit))


@router.post("/{task_id}/{action}")
async def change_task(task_id: UUID, action: Literal["pause", "resume", "accept", "retry", "skip", "keep_conflicts", "cancel"],
                      request: Request, round: int | None = Query(None, ge=0),
                      ctx: AuthContext = Depends(enforce_job_rate_limit)):
    container = request.app.state.container
    if container.repositories.backend != "postgres":
        raise HTTPException(409, "Task controls require PostgreSQL.")
    try:
        revision = control(container.repositories.engine, ctx.workspace_id, task_id, action, round)
    except LookupError:
        raise HTTPException(404, "Document task not found.")
    except LostLease:
        raise HTTPException(409, "Decision expired or unavailable.")
    except managed.QuotaExceeded:
        raise HTTPException(429, "Workspace limit reached.")
    if action in ("resume", "retry", "skip", "keep_conflicts"):
        try:
            await container.dispatch_job(ctx.workspace_id, str(task_id), "acquire_documents", {"round": revision})
        except Exception:
            logging.getLogger(__name__).warning("Task queued for periodic recovery")
    return get_task(task_id, request, ctx)


@router.get("/{task_id}/history")
def history(task_id: UUID, request: Request, ctx: AuthContext = Depends(get_auth_context)):
    repos = request.app.state.container.repositories
    job = repos.jobs.get_job(ctx.workspace_id, task_id)
    if not job or not job.get("task_spec"):
        raise HTTPException(404, "Task not found.")
    with repos.engine.connect() as db:
        rows = db.execute(text("""SELECT id AS event_id, created_at AS timestamp,
            payload_json->>'stage' AS stage,payload_json->>'processed' AS processed
            FROM job_events WHERE workspace_id=:w AND job_id=:j ORDER BY id DESC LIMIT 100"""),
            dict(w=ctx.workspace_id,j=task_id))
        return ok_response([dict(r) for r in rows.mappings()])

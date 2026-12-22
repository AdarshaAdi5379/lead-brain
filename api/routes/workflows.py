from __future__ import annotations

import logging
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field
from sqlalchemy import text

from api.routes.tasks import _compile, _references
from api.schemas import ok_response
from api.security import enforce_job_rate_limit, get_auth_context, require_admin_role
from src.tasks import assistance
from src.tasks.contracts import Contract, ManualTask
from src.tasks.workflows import Preferences, allocate, constrain, preferences, settle, validate_schedule
from workers.credits import InsufficientCreditsError

router = APIRouter(tags=["tasks"])


class Schedule(Contract):
    minutes: Literal[0, 60, 1440, 10080] = 0


class Definition(Schedule):
    name: str = Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f]+$")
    spec: ManualTask


class Run(Contract):
    request_id: UUID = Field(strict=False)


def engine(request):
    repos = request.app.state.container.repositories
    if repos.backend != "postgres":
        raise HTTPException(409, "PostgreSQL required.")
    return repos.engine


@router.get("/task-settings")
def read_settings(request: Request, ctx=Depends(get_auth_context)):
    with engine(request).connect() as db:
        return ok_response(dict(local_model=assistance.local_model(), cloud=assistance.cloud_origin(),
                                used=assistance.daily(db, ctx.workspace_id),
                                config=preferences(db, ctx.workspace_id).model_dump(),
                                admin=ctx.role in ("owner", "admin") and bool(ctx.user_id)))


@router.patch("/task-settings")
def update_settings(body: Preferences, request: Request, ctx=Depends(require_admin_role)):
    if not ctx.user_id:
        raise HTTPException(403, "User required.")
    with engine(request).begin() as db:
        # Merge under the upsert lock so concurrent partial edits cannot reset privacy limits.
        config = db.scalar(text("""INSERT INTO task_settings VALUES (:w,CAST(:c AS jsonb))
            ON CONFLICT(workspace_id) DO UPDATE SET config=task_settings.config || excluded.config
            RETURNING config"""), dict(w=ctx.workspace_id, c=body.model_dump_json(exclude_unset=True)))
        updated = Preferences.model_validate(config)
        if updated.ai_mode == "cloud" and (updated.access != "providers" or not assistance.cloud_origin()):
            raise HTTPException(422, "Cloud AI requires an approved provider and provider access.")
        if updated.ai_mode == "local" and not assistance.local_model():
            raise HTTPException(422, "No local model configured.")
    return ok_response(updated.model_dump())


@router.get("/workflows")
def listing(request: Request, ctx=Depends(get_auth_context)):
    with engine(request).begin() as db:
        flows = [dict(f) for f in db.execute(text("""SELECT * FROM workflows WHERE workspace_id=:w
            ORDER BY created_at DESC LIMIT 100 FOR UPDATE"""), dict(w=ctx.workspace_id)).mappings()]
        for flow in flows:
            settle(db, flow)
            flow["runs"] = [dict(r) for r in db.execute(text("""SELECT r.job_id,r.created_at,j.status,r.change
                FROM workflow_runs r JOIN jobs j ON r.workspace_id=j.workspace_id AND r.job_id=j.id
                WHERE r.workspace_id=:w AND r.workflow_id=:f ORDER BY r.created_at DESC LIMIT 10"""),
                dict(w=ctx.workspace_id, f=flow["id"])).mappings()]
    return ok_response(flows)


@router.post("/workflows", dependencies=[Depends(enforce_job_rate_limit)])
def create(body: Definition, request: Request, ctx=Depends(require_admin_role)):
    if not ctx.user_id:
        raise HTTPException(403, "User required.")
    _compile(body.spec)
    _references(body.spec, request.app.state.container.repositories, ctx.workspace_id)
    fid = uuid4()
    with engine(request).begin() as db:
        try:
            validate_schedule(body.spec, body.minutes)
            spec = constrain(body.spec, preferences(db, ctx.workspace_id))
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        db.execute(text("""INSERT INTO workflows(id,workspace_id,owner_id,name,spec,minutes,due)
            VALUES (:id,:w,:u,:name,CAST(:s AS jsonb),:m,
            CASE WHEN :m>0 THEN now()+make_interval(mins=>:m) END)"""),
            dict(id=fid, w=ctx.workspace_id, u=ctx.user_id, name=body.name,
                 s=spec.model_dump_json(exclude_none=True), m=body.minutes))
    return ok_response(dict(id=fid))


@router.patch("/workflows/{fid}")
def schedule(fid: UUID, body: Schedule, request: Request, ctx=Depends(require_admin_role)):
    if not ctx.user_id:
        raise HTTPException(403, "User required.")
    with engine(request).begin() as db:
        args = dict(w=ctx.workspace_id, f=fid, m=body.minutes, u=ctx.user_id)
        spec = db.scalar(text("SELECT spec FROM workflows WHERE workspace_id=:w AND id=:f FOR UPDATE"), args)
        if not spec:
            raise HTTPException(404, "Workflow unavailable.")
        try:
            validate_schedule(ManualTask.model_validate(spec), body.minutes)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        db.execute(text("""UPDATE workflows SET minutes=:m,owner_id=:u,error=NULL,
            due=CASE WHEN :m>0 THEN now()+make_interval(mins=>:m) END WHERE workspace_id=:w AND id=:f"""), args)
    return ok_response(dict(id=fid))


@router.post("/workflows/{fid}/run", dependencies=[Depends(enforce_job_rate_limit)])
async def run(fid: UUID, body: Run, request: Request, ctx=Depends(require_admin_role)):
    container = request.app.state.container
    if not ctx.user_id or not container.can_dispatch_jobs:
        raise HTTPException(409, "Execution unavailable.")
    try:
        job, created = allocate(engine(request), ctx.workspace_id, fid, request_id=body.request_id, actor=ctx.user_id)
    except LookupError:
        raise HTTPException(404, "Workflow unavailable.")
    except InsufficientCreditsError:
        raise HTTPException(402, "Insufficient credits.")
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    row = container.repositories.jobs.get_job(ctx.workspace_id, job)
    if created and row["status"] == "queued":
        try:
            await container.dispatch_job(ctx.workspace_id, job, row["job_type"],
                                         {} if row["job_type"] == "acquire_documents" else {k: v for k, v in row["params_json"].items() if k != "_workflow_request"})
        except Exception:
            logging.getLogger(__name__).warning("Workflow queued for recovery")
    return ok_response(dict(id=job))

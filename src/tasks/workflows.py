"""Allocate one ordinary job per workflow slot, inside a PostgreSQL transaction."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Literal, NamedTuple

from pydantic import Field
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from src import settings
from src.billing import managed
from src.billing.plans import get_plan_quota
from src.storage.postgres_tenancy import PostgresJobRepository, PostgresWorkspaceRepository
from src.tasks.compiler import compile_manual
from src.tasks.contracts import Contract, ManualTask
from workers.credits import reserve_job_credits, InsufficientCreditsError


class Allocation(NamedTuple):
    job_id: str
    created: bool


class Preferences(Contract):
    provider: Literal["auto", "osm", "overture"] = "auto"
    pages: int = Field(default=100, ge=1, le=100)
    seconds: int = Field(default=3600, ge=1, le=3600)
    megabytes: int = Field(default=100, ge=1, le=100)
    history_days: int = Field(default=0, ge=0, le=3650)
    allow_ai: bool = True
    ai_mode: Literal["disabled", "local", "cloud"] = "disabled"
    ai_daily: int = Field(default=10, ge=0, le=100)
    access: Literal["offline", "direct", "providers"] = "providers"


def preferences(db, ws):
    return Preferences(**(db.scalar(text("SELECT config FROM task_settings WHERE workspace_id=:w"),
                                    dict(w=ws)) or {}))


def permits(task, prefs):
    if prefs.access == "offline":
        return all(source.type == "stored" for source in task.sources)
    if prefs.access == "direct":
        return all(source.type in {"url", "rss", "sitemap", "document", "stored"}
                   for source in task.sources)
    return True


def constrain(task, prefs):
    if not permits(task, prefs):
        raise ValueError("Workspace privacy limits sources to stored documents or permitted direct URLs.")
    task = task.model_copy(deep=True)
    for source in task.sources:
        if source.type in ("business", "maps") and source.provider == "auto":
            source.provider = prefs.provider
    if task.type == "lead_finder":
        return task
    if task.ai.mode == "optional":
        if not prefs.allow_ai or prefs.ai_mode == "disabled" or (
                prefs.ai_mode == "cloud" and prefs.access != "providers"):
            raise ValueError("Optional AI is disabled in workspace settings.")
        if task.ai.destination and task.ai.destination != prefs.ai_mode:
            raise ValueError("AI destination changed. Review this task again.")
        task.ai.destination = prefs.ai_mode
    budget = task.execution
    for key, default, ceiling in [
        ("max_pages", compile_manual(task, search_enabled=True).total_items, prefs.pages),
        ("max_duration_seconds", 600, prefs.seconds),
        ("max_download_bytes", 32000000, prefs.megabytes * 1000000),
    ]:
        explicit = getattr(budget, key)
        if explicit and explicit > ceiling:
            raise ValueError("Task exceeds workspace limits. Reduce the budget in the task.")
        if not explicit and default > ceiling:
            setattr(budget, key, ceiling)
    return task


def validate_schedule(spec, minutes):
    if minutes and any(s.type in ("maps", "business") for s in spec.sources):
        raise ValueError("Geographic discovery requires a manual run.")


def settle(db, flow):
    if not flow["last_job"]:
        return True
    params = dict(w=flow["workspace_id"], j=flow["last_job"], f=flow["id"])
    run = db.execute(text("""SELECT r.change,j.status,j.job_type FROM workflow_runs r JOIN jobs j
        ON j.workspace_id=r.workspace_id AND j.id=r.job_id
        WHERE r.workspace_id=:w AND r.job_id=:j"""), params).mappings().first()
    if not run or run["change"]:
        return True
    if run["status"] not in ("completed", "failed", "canceled"):
        return False
    change, digest = run["status"], None
    if change == "completed":
        # Ignore timestamps, row IDs, evidence locators and retrieval order.
        digest = db.scalar(text("""SELECT encode(sha256(convert_to(coalesce(string_agg(value, '' ORDER BY value),''),'UTF8')),'hex')
            FROM (
                SELECT encode(sha256(convert_to(jsonb_build_array(data,issues)::text,'UTF8')),'hex') value
                FROM dataset_records WHERE workspace_id=:w AND job_id=:j
                UNION ALL
                SELECT encode(sha256(convert_to(jsonb_build_array(final_url,status,
                    coalesce(freshness->'rendered'->>'content_hash',content_hash))::text,'UTF8')),'hex')
                FROM documents WHERE workspace_id=:w AND job_id=:j
                AND NOT EXISTS (SELECT FROM dataset_versions WHERE workspace_id=:w AND job_id=:j)
                UNION ALL
                SELECT encode(sha256(convert_to(lead_id::text,'UTF8')),'hex') FROM job_seeds
                WHERE workspace_id=:w AND job_id=:j AND lead_id IS NOT NULL
            ) AS fingerprints"""), params)
        change = ("baseline" if flow["last_digest"] is None else
                  "unchanged" if digest == flow["last_digest"] else "changed")
        db.execute(text("UPDATE workflows SET last_digest=:digest WHERE workspace_id=:w AND id=:f"),
                   dict(params, digest=digest))
    db.execute(text("UPDATE workflow_runs SET change=:change,digest=:digest WHERE workspace_id=:w AND job_id=:j"),
               dict(params, change=change, digest=digest))
    return True


def allocate(engine, ws, workflow, *, request_id=None, actor=None):
    with engine.begin() as db:
        flow = db.execute(text("""SELECT * FROM workflows WHERE workspace_id=:w AND id=:f FOR UPDATE"""),
                          dict(w=ws, f=workflow)).mappings().first()
        if not flow:
            raise LookupError
        now = datetime.now(timezone.utc)
        if not request_id and (not flow["due"] or flow["due"] > now):
            return None
        slot = str(request_id) if request_id else flow["due"].isoformat()
        prior = db.scalar(text("SELECT job_id FROM workflow_runs WHERE workflow_id=:f AND slot=:s"),
                          dict(f=workflow, s=slot))
        if not prior and request_id:
            # Old links can expire. Retained jobs still fence manual retries.
            prior = db.scalar(text("""SELECT id FROM jobs WHERE workspace_id=:w
                AND params_json->>'_workflow_request'=:key LIMIT 1"""),
                dict(w=ws, key=f"{workflow}/{slot}"))
        if prior:
            return Allocation(str(prior), False)
        if not settle(db, flow):
            raise ValueError("A previous run is still open.")
        user = actor or flow["owner_id"]
        if not db.scalar(text("""SELECT 1 FROM workspace_members WHERE workspace_id=:w AND user_id=:u
                                AND role IN ('owner','admin') FOR SHARE"""), dict(w=ws, u=user)):
            raise ValueError("An active workspace administrator is required.")
        task = constrain(ManualTask.model_validate(flow["spec"]), preferences(db, ws))
        validate_schedule(task, flow["minutes"])
        plan = compile_manual(task, search_enabled=settings.ENRICHMENT_SEARCH_ENABLED)
        if task.type == "extract" and flow["last_job"]:
            dataset = db.scalar(text("""SELECT v.dataset_id FROM dataset_versions v JOIN workflow_runs r
                USING(workspace_id,job_id) WHERE r.workspace_id=:w AND r.workflow_id=:f
                ORDER BY r.created_at DESC LIMIT 1"""), dict(w=ws, f=workflow))
            if dataset:
                task.extraction.dataset_id = str(dataset)
        sessions = sessionmaker(bind=db, expire_on_commit=False, join_transaction_mode="create_savepoint")
        workspaces = PostgresWorkspaceRepository(sessions)
        quota = get_plan_quota(workspaces.get_workspace(ws)["plan_tier"])
        params = dict(plan.params, plan_tier=quota.tier, max_llm_cost_usd=quota.max_job_llm_cost_usd)
        if task.type == "lead_finder":
            from api.schemas import DiscoverJobRequest
            params.update(DiscoverJobRequest.model_validate(plan.params).model_dump(exclude_none=True))
            params["max_pages_per_site"] = quota.max_pages_per_site
        if request_id:
            params["_workflow_request"] = f"{workflow}/{slot}"
        charge = managed.enabled() and task.type != "lead_finder" and task.sources[0].type != "stored"
        if charge:
            params["document_reservation"] = plan.total_items
        job = PostgresJobRepository(sessions).create_job(
            ws, job_type=plan.job_type, params=params, total_items=plan.total_items,
            task_spec=task.model_dump(mode="json", exclude_none=True), created_by_user_id=user)
        jid = str(job["id"])
        if charge:
            reserve_job_credits(workspaces, str(ws), jid, count=plan.total_items)
        db.execute(text("""INSERT INTO workflow_runs(workspace_id,workflow_id,slot,job_id)
                           VALUES (:w,:f,:s,:j)"""), dict(w=ws, f=workflow, s=slot, j=jid))
        due = flow["due"]
        if not request_id:
            step = timedelta(minutes=flow["minutes"])
            due += (1 + (now-due)//step)*step
        db.execute(text("UPDATE workflows SET last_job=:j,due=:due,error=NULL WHERE workspace_id=:w AND id=:f"),
                   dict(w=ws, f=workflow, j=jid, due=due))
        return Allocation(jid, True)


def sweep(engine):
    queued = []
    with engine.begin() as db:
        flows = db.execute(text("""SELECT f.* FROM workflows f LEFT JOIN workflow_runs r ON r.job_id=f.last_job
            LEFT JOIN jobs j ON j.id=f.last_job
            WHERE (f.due<=now() AND (j.id IS NULL OR j.status IN ('completed','failed','canceled')))
               OR (r.change IS NULL AND j.status IN ('completed','failed','canceled'))
            ORDER BY f.due NULLS LAST LIMIT 25 FOR UPDATE OF f SKIP LOCKED""")).mappings().all()
        for flow in flows:
            settle(db, flow)
        db.execute(text("""DELETE FROM workflow_runs WHERE job_id IN (
            SELECT r.job_id FROM workflow_runs r JOIN workflows f ON f.id=r.workflow_id
            JOIN task_settings s ON s.workspace_id=r.workspace_id
            WHERE r.job_id<>f.last_job AND r.change IS NOT NULL AND (s.config->>'history_days')::int>0
            AND r.created_at < now()-make_interval(days=>(s.config->>'history_days')::int) LIMIT 100)"""))
    for flow in flows:
        ws, fid = flow["workspace_id"], flow["id"]
        try:
            job = allocate(engine, ws, fid)
            if job and job.created:
                queued.append((str(ws), job.job_id, "acquire_documents", {}))
        except (ValueError, InsufficientCreditsError):
            with engine.begin() as db:
                db.execute(text("""UPDATE workflows SET error='Check limits, permissions or credits',
                    due=now()+interval '5 minutes' WHERE id=:f AND due<=now()"""), dict(f=fid))
    return queued

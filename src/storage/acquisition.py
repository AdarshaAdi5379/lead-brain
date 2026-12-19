"""A single expiring, fenced job lease covers a bounded batch of URL items."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from copy import deepcopy
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from src.billing import managed
from src.storage.models import CreditLedgerEntry, Job, JobEvent, Workspace


def checkpoint(db, row, state, stage):
    now = datetime.now(timezone.utc)
    state["stage"] = stage
    state.pop("work", None)
    payload = dict(job_id=str(row.id), workspace_id=str(row.workspace_id), stage=stage,
                   status=row.status, processed=row.processed_items, failed=row.failed_items,
                   total=row.total_items, timestamp=now.isoformat(), message=stage,
                   extra={k: state[k] for k in ("valid", "records", "remaining", "version",
                                                "dataset_id", "reason", "round", "retry_at", "exports")
                          if k in state})
    db.add(JobEvent(workspace_id=row.workspace_id, job_id=row.id, payload_json=payload))


def release(db, row, state, status, stage, delay=0):
    now = datetime.now(timezone.utc)
    row.discovery_claim_token = None
    row.discovery_lease_expires_at = now + timedelta(seconds=delay) if delay else None
    row.discovery_status = "pending" if status in ("queued", "running") else status
    row.status = status
    if status in ("completed", "canceled", "failed"):
        row.finished_at = now
    if status in ("paused", "awaiting_user_decision"):
        state["paused_at"] = now.timestamp()
    if status == "queued" and state.get("retry_at", 0) > now.timestamp():
        row.discovery_lease_expires_at = datetime.fromtimestamp(state["retry_at"], timezone.utc)
    if delay:
        state["retry_at"] = now.timestamp() + delay
    checkpoint(db, row, state, stage)


def publish_exports(db, row, state):
    path = f"/api/v1/datasets/{state['dataset_id']}/export?version={state['version']}"
    state["exports"] = {fmt: f"{path}&format={fmt}" for fmt in row.task_spec["outputs"]}
    checkpoint(db, row, state, "exports")


def control(engine, ws, job, action, expected=None):
    """Lock in the same order as managed job admission."""
    with Session(engine) as db, db.begin():
        ws = UUID(str(ws))
        if managed.enabled() and action in ("resume", "retry", "skip", "keep_conflicts"):
            workspace = db.get(Workspace, ws, with_for_update=True)
            caps = managed.limits(workspace.plan_tier)
            active = db.scalar(text("""SELECT count(*) FROM jobs WHERE workspace_id=:ws
                                    AND status IN ('queued','running','retrying')"""), {"ws": ws})
            if active >= caps["active_jobs"]:
                raise managed.QuotaExceeded("Workspace job limit reached")
        row = db.scalar(select(Job).where(Job.workspace_id == ws, Job.id == UUID(str(job)),
                                         Job.job_type == "acquire_documents").with_for_update())
        if not row:
            raise LookupError
        state = deepcopy(row.params_json.get("_acquisition", {}))
        current = state.get("round", 0)
        waiting = row.status == "awaiting_user_decision"
        if expected is not None and expected != current:
            raise LostLease
        if action == "cancel" and row.status not in ("completed", "failed", "canceled"):
            status = "canceled"
        elif action == "pause" and row.status in ("queued", "running"):
            status = "paused"
        elif action == "accept" and waiting and state.get("records", row.processed_items-row.failed_items):
            status = "completed"
            if state.get("dataset_id"):
                publish_exports(db, row, state)
        elif ((action == "resume" and row.status == "paused") or
              (action in ("retry", "skip") and waiting and state.get("reason") == "provider_unavailable") or
              (action == "keep_conflicts" and waiting and state.get("reason") == "conflicting_evidence")):
            if managed.enabled() and row.total_items > caps["batch"]:
                raise managed.QuotaExceeded("Workspace batch limit reached")
            status = "queued"
            now = datetime.now(timezone.utc).timestamp()
            if "deadline" in state:
                state["deadline"] += max(0, now-state.pop("paused_at", now))
            if action in ("retry", "skip"):
                state["source_tries"] = 0
            if action == "skip":
                state["index"] = state.get("index", 0) + 1
            if action == "keep_conflicts":
                state["keep_conflicts"] = True
        else:
            raise LostLease
        if status == "queued" and state.get("reason") == "batch":
            state.pop("retry_at", None)
        state.update(round=current+1, decision=action)
        release(db, row, state, status, action)
        row.params_json = dict(row.params_json, _acquisition=state)
        return current+1



class LostLease(Exception):
    pass


class Acquisition:
    def __init__(self, engine, workspace, job):
        self.engine = engine
        self.ids = dict(ws=UUID(str(workspace)), job=UUID(str(job)))
        self.token = uuid4()

    @contextmanager
    def transaction(self, claim=False):
        with Session(self.engine) as session, session.begin():
            row = session.scalar(select(Job).where(
                Job.id == self.ids["job"], Job.workspace_id == self.ids["ws"],
                Job.job_type == "acquire_documents").with_for_update())
            now = datetime.now(timezone.utc)
            if not row or row.status not in ("queued", "running"):
                raise LostLease
            active = row.discovery_lease_expires_at and row.discovery_lease_expires_at > now
            if claim:
                if active:
                    raise LostLease
                planned = row.params_json.get("document_reservation")
                if planned and not session.scalar(select(CreditLedgerEntry.id).where(
                        CreditLedgerEntry.workspace_id == row.workspace_id,
                        CreditLedgerEntry.job_id == row.id,
                        CreditLedgerEntry.idempotency_key == f"reserve:{row.id}",
                        CreditLedgerEntry.delta == -planned)):
                    raise LostLease
                row.discovery_claim_token = self.token
                row.discovery_status = "running"
                row.status = "running"
                row.started_at = row.started_at or now
            elif not active or row.discovery_claim_token != self.token:
                raise LostLease
            row.discovery_lease_expires_at = now + timedelta(seconds=100)
            state = deepcopy(row.params_json.get("_acquisition", {}))
            if claim:
                state.pop("retry_at", None)
                state.pop("work", None)
            yield session, row, state
            row.params_json = dict(row.params_json, _acquisition=state)

    def enqueue(self, session, state, urls, depth, source):
        remaining = state["pages"] * 3 - state.get("queued", 0)
        for url in dict.fromkeys(urls):
            if remaining <= 0:
                break
            if not url:
                continue
            result = session.execute(text("""
                INSERT INTO crawl_frontier(workspace_id,job_id,url,depth,source)
                SELECT :ws,:job,:url,:depth,CAST(:source AS jsonb)
                WHERE NOT EXISTS (SELECT FROM documents WHERE workspace_id=:ws AND job_id=:job
                                  AND final_url=:url AND status='retrieved')
                ON CONFLICT (workspace_id,job_id,url) DO NOTHING
            """), dict(self.ids, url=url, depth=depth, source=json.dumps(source)))
            remaining -= result.rowcount
            state["queued"] = state.get("queued", 0) + result.rowcount

    def next_item(self):
        with self.transaction() as (session, row, state):
            item = session.execute(text("""
                UPDATE crawl_frontier SET attempts=attempts+1 WHERE id=(
                    SELECT id FROM crawl_frontier WHERE workspace_id=:ws AND job_id=:job
                    AND status='pending' ORDER BY depth,id LIMIT 1)
                RETURNING id,url,depth,source,attempts
            """), self.ids).mappings().first()
            if item:
                self.lease(state, "crawl", item["id"])
            return item

    def lease(self, state, stage, item):
        # Each job runs one item at a time. The job expiry fences this item too.
        state.update(stage=stage, work=dict(stage=stage, item=item, token=str(self.token)))
        state["attempts"] = state.get("attempts", 0) + 1

    def finish_item(self, state, stage, item):
        if state.pop("work", None) != dict(stage=stage, item=item, token=str(self.token)):
            raise LostLease


    def reserve(self, amount):
        with self.transaction() as (_, row, state):
            if state["deadline"] <= datetime.now(timezone.utc).timestamp():
                return 0
            limit = min(amount, state["remaining"])
            state["remaining"] -= limit
            return limit

    def refund(self, amount):
        with self.transaction() as (_, row, state):
            state["remaining"] += amount

    def publish(self, item, doc, links):
        with self.transaction() as (session, row, state):
            self.finish_item(state, "crawl", item["id"])
            values = dict(self.ids, item=item["id"], **doc)
            values.setdefault("search_text", "")
            values["freshness"] = json.dumps(doc["freshness"])
            session.execute(text("""
                INSERT INTO documents(workspace_id,job_id,item_id,final_url,status,http_status,
                                      media_type,content_hash,size_bytes,artifact_key,freshness,title,engine,search_text)
                VALUES (:ws,:job,:item,:final_url,:status,:http_status,:media_type,:content_hash,
                        :size_bytes,:artifact_key,CAST(:freshness AS jsonb),:title,:engine,:search_text)
            """), values)
            session.execute(text("""
                UPDATE crawl_frontier SET status=:status WHERE workspace_id=:ws AND job_id=:job AND id=:item
            """), values)
            if doc["status"] == "retrieved" and doc["final_url"] != item["url"]:
                session.execute(text("""
                    UPDATE crawl_frontier SET status='duplicate' WHERE workspace_id=:ws AND job_id=:job
                    AND url=:final_url AND status='pending'
                """), values)
            self.enqueue(session, state, links, item["depth"] + 1, dict(type="link", parent=item["id"]))
            row.processed_items += 1
            row.failed_items += int(doc["status"] != "retrieved")
            checkpoint(session, row, state, "acquisition")
            return row.processed_items, row.failed_items

    def documents(self, after, limit):
        with self.engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT d.item_id, f.url, f.depth, f.source, d.final_url,d.retrieved_at,d.status,
                       d.http_status,d.media_type,d.content_hash,d.size_bytes,d.artifact_key,
                       d.freshness,d.title,d.engine,d.freshness->'rendered' AS rendered
                FROM documents d JOIN crawl_frontier f ON f.id=d.item_id
                WHERE d.workspace_id=:ws AND d.job_id=:job AND d.item_id>:after
                ORDER BY d.item_id LIMIT :limit
            """), dict(self.ids, after=after, limit=limit))
            return [dict(r) for r in rows.mappings()]


def abandoned(engine):
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT workspace_id,id FROM jobs WHERE job_type='acquire_documents'
            AND status IN ('queued','running') AND
            COALESCE(discovery_lease_expires_at, created_at + interval '60 seconds') < now()
            ORDER BY created_at LIMIT 100
        """))
        return [(str(ws), str(job), "acquire_documents", {}) for ws, job in rows]

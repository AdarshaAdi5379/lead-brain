"""Workspace datasets, immutable version selection and streamed downloads."""
from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import text

from api.schemas import ok_response
from api.security import AuthContext, get_auth_context
from src.datasets.exports import archive, render

router = APIRouter(prefix="/datasets", tags=["datasets"])


def engine(request):
    repos = request.app.state.container.repositories
    if repos.backend != "postgres":
        raise HTTPException(409, "Dataset storage requires PostgreSQL.")
    return repos.engine


VERSIONS = """
    SELECT v.dataset_id,v.job_id,v.version,v.created_at,v.schema_json AS schema,j.status,
           j.task_spec->>'objective' AS objective, j.params_json->'_acquisition'->>'reason' AS reason,
           j.params_json->'_acquisition'->'conflicts' AS conflicts,
           j.params_json->'_acquisition'->'gap' AS gap
    FROM dataset_versions v JOIN jobs j ON j.workspace_id=v.workspace_id AND j.id=v.job_id
    WHERE v.workspace_id=:ws
"""


def query(request, sql, **params):
    with engine(request).connect() as db:
        return [dict(row) for row in db.execute(text(sql), params).mappings()]


@router.get("")
def datasets(request: Request, limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0),
             ctx: AuthContext = Depends(get_auth_context)):
    return ok_response(query(request, """
        SELECT d.id,d.latest,d.created_at,coalesce(j.task_spec->>'objective',v.schema_json->>'name') AS name
        FROM datasets d JOIN dataset_versions v ON v.workspace_id=d.workspace_id AND v.dataset_id=d.id
            AND v.version=d.latest JOIN jobs j ON j.id=v.job_id AND j.workspace_id=v.workspace_id
        WHERE d.workspace_id=:ws
        ORDER BY d.created_at DESC,id LIMIT :limit OFFSET :offset
    """, ws=ctx.workspace_id, limit=limit, offset=offset))


@router.get("/{dataset_id}")
def versions(dataset_id: UUID, request: Request, limit: int = Query(25, ge=1, le=100),
             offset: int = Query(0, ge=0), ctx: AuthContext = Depends(get_auth_context)):
    rows = query(request, VERSIONS + " AND v.dataset_id=:id ORDER BY version DESC LIMIT :limit OFFSET :offset",
                 ws=ctx.workspace_id, id=dataset_id, limit=limit, offset=offset)
    if not rows and not offset:
        raise HTTPException(404, "Dataset not found.")
    return ok_response(rows)


def version_info(request, ws, dataset_id, version, progressive=False):
    rows = query(request, VERSIONS + """
        AND v.dataset_id=:id AND (CAST(:version AS integer) IS NULL OR v.version=:version)
        AND (j.status IN ('completed','failed') OR (:progressive AND v.version=:version)
             OR (j.status='awaiting_user_decision' AND (:progressive OR
                 COALESCE(j.params_json->'_acquisition'->>'reason','') NOT IN
                 ('provider_unavailable','conflicting_evidence'))))
        ORDER BY version DESC LIMIT 1
    """, ws=ws, id=dataset_id, version=version, progressive=progressive)
    if not rows:
        raise HTTPException(404, "Dataset version unavailable.")
    row = rows[0]
    sources = query(request, """
        SELECT d.item_id,d.job_id,d.final_url,d.retrieved_at,d.content_hash,d.media_type,d.size_bytes,
               d.artifact_key,d.freshness->'rendered' AS rendered,p.status
        FROM dataset_documents p JOIN documents d ON d.workspace_id=p.workspace_id AND d.item_id=p.item_id
        WHERE p.workspace_id=:ws AND p.job_id=:job ORDER BY d.item_id
    """, ws=ws, job=row["job_id"])
    return row, [f["name"] for f in row["schema"]["fields"]], sources


RECORDS = """
    SELECT id,data,status,issues,evidence FROM dataset_records WHERE workspace_id=:ws AND job_id=:job
"""


@router.get("/{dataset_id}/records")
def records(dataset_id: UUID, request: Request, version: int | None = Query(None, ge=1, le=2147483647),
            field: str | None = None, value: str | None = Query(None, max_length=16000, pattern=r"^[^\x00]*$"),
            status: Literal["valid", "incomplete"] | None = None, sort: str | None = None,
            direction: Literal["asc", "desc"] = "asc", limit: int = Query(25, ge=1, le=100),
            offset: int = Query(0, ge=0), ctx: AuthContext = Depends(get_auth_context)):
    info, fields, docs = version_info(request, ctx.workspace_id, dataset_id, version, progressive=True)
    if (field is None) != (value is None) or any(f is not None and f not in fields for f in (field, sort)):
        raise HTTPException(422, "Invalid field or filter.")
    sql = RECORDS
    if field:
        sql += " AND data->>CAST(:field AS text)=:value"
    if status:
        sql += " AND status=:status"
    order = "NULLIF(data->CAST(:sort AS text), 'null'::jsonb)" if sort else "id"
    sql += f" ORDER BY {order} {direction} NULLS LAST,id LIMIT :limit OFFSET :offset"
    rows = query(request, sql, ws=ctx.workspace_id, job=info["job_id"], field=field, value=value,
                 status=status, sort=sort, limit=limit, offset=offset)
    for doc in docs:
        doc.pop("artifact_key")
    return ok_response(dict(version=info["version"], sources=docs, records=rows))


FORMATS = dict(csv="text/csv", json="application/json", jsonl="application/x-ndjson",
               markdown="text/markdown", report="text/markdown", raw="application/zip")


@router.get("/{dataset_id}/export")
def export(dataset_id: UUID, request: Request, format: Literal["csv", "json", "jsonl", "markdown", "report", "raw"],
           version: int | None = Query(None, ge=1, le=2147483647), ctx: AuthContext = Depends(get_auth_context)):
    ws = ctx.workspace_id
    info, fields, docs = version_info(request, ws, dataset_id, version)

    def pages():
        after = 0
        while True:
            rows = query(request, RECORDS + " AND id>:after ORDER BY id LIMIT 16",
                         ws=ws, job=info["job_id"], after=after)
            if not rows:
                return
            yield from rows
            after = rows[-1]["id"]

    if format == "report" and info.get("objective"):
        from src.datasets.exports import research_report
        return StreamingResponse(research_report(info, pages(), docs), media_type=FORMATS["report"], headers={
            "Content-Disposition": f'attachment; filename="{dataset_id}-v{info["version"]}.report.md"',
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        })
    ext = {"report": "report.md", "markdown": "md", "raw": "zip"}.get(format, format)
    stream = (archive(request.app.state.container.artifact_store, ws, docs) if format == "raw"
              else render(format, fields, pages(), docs, info["version"]))
    return StreamingResponse(stream, media_type=FORMATS[format], headers={
        "Content-Disposition": f'attachment; filename="{dataset_id}-v{info["version"]}.{ext}"',
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    })

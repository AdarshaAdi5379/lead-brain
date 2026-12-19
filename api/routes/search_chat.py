from __future__ import annotations

import json
import uuid
from dataclasses import asdict
from typing import Any, Iterator

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import text
from typing import Literal
from fastapi.responses import StreamingResponse

from api.schemas import ApiEnvelope, ChatMessageRequest, SearchRequest, ok_response
from api.security import AuthContext, get_auth_context
from src.billing.plans import current_month_start, get_plan_quota
from src.chat.base import (
    ChatMode,
    ChatResponse,
    Intent,
    IntentRoute,
    RetrievalStrategy,
    RetrievedContext,
    RetrievedLead,
)
from src.chat.config import from_settings as chat_config_from_settings
from src.chat.response import ResponseGenerator, make_backend
from src.chat.router import is_total_lead_count, route_query
from src.search.query import SearchError, SearchQuery

router = APIRouter(tags=["search", "chat"])


@router.post("/search", response_model=ApiEnvelope[list[dict[str, Any]]])
def search_leads(
    body: SearchRequest,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    svc = request.app.state.container.search_service(ctx.workspace_id)
    try:
        results = svc.search(
            SearchQuery(
                text=body.query,
                mode=body.mode,
                top_k=body.top_k,
                offset=body.offset,
                filters=body.filters,
            )
        )
    except (SearchError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from exc
    return ok_response(
        [asdict(item) for item in results],
        meta={"total": len(results), "mode": body.mode},
    )


@router.post(
    "/chat/sessions",
    status_code=status.HTTP_201_CREATED,
    response_model=ApiEnvelope[dict[str, Any]],
)
def create_chat_session(
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    session_id = str(uuid.uuid4())
    request.app.state.container.repositories.chat.create_session(
        ctx.workspace_id, session_id
    )
    return ok_response({"session_id": session_id, "workspace_id": ctx.workspace_id})


def _retrieve_workspace_context(
    container: Any,
    workspace_id: str,
    query: str,
    *,
    filters: dict[str, Any],
    lead_id: int | None,
) -> tuple[IntentRoute, RetrievedContext]:
    route = route_query(query)
    leads_repo = container.repositories.leads

    if lead_id is not None:
        intel = leads_repo.lead_intelligence(workspace_id, int(lead_id))
        if intel is None:
            return route, RetrievedContext(
                query=query,
                intent=Intent.DETAIL,
                strategy=RetrievalStrategy.NONE,
                filters_used=filters,
            )
        return route, RetrievedContext(
            query=query,
            intent=Intent.DETAIL,
            strategy=RetrievalStrategy.LEAD_DETAIL,
            retrieved_leads=(
                RetrievedLead(
                    lead_id=int(lead_id),
                    intel=intel,
                    rationale="Requested lead detail",
                ),
            ),
            filters_used=filters,
        )

    retrieved: list[RetrievedLead] = []
    strategy = RetrievalStrategy.SQL_FILTERS
    svc = container.search_service(workspace_id)
    try:
        if svc.count() > 0:
            hits = svc.search(
                SearchQuery(text=query, mode="hybrid", top_k=8, filters=filters)
            )
            hit_ids = [int(hit.lead_id) for hit in hits]
            if hit_ids:
                intel_map = leads_repo.leads_intelligence(workspace_id, lead_ids=hit_ids)
                for hit in hits:
                    intel = intel_map.get(int(hit.lead_id))
                    if intel is not None:
                        retrieved.append(
                            RetrievedLead(
                                lead_id=hit.lead_id,
                                intel=intel,
                                rationale=", ".join(hit.top_reasons[:2]) or "Semantic match",
                                similarity=hit.similarity,
                            )
                        )
            if retrieved:
                strategy = RetrievalStrategy.SEMANTIC_SEARCH
    except Exception:
        retrieved = []

    if not retrieved:
        fallback_rows = leads_repo.list_leads(workspace_id, limit=50)
        fallback_ids = [int(row["id"]) for row in fallback_rows]
        if fallback_ids:
            intel_map = leads_repo.leads_intelligence(workspace_id, lead_ids=fallback_ids)
            scored = sorted(
                intel_map.items(),
                key=lambda kv: int(
                    (kv[1].get("score") or {}).get("final_score")
                    or (kv[1].get("lead") or {}).get("score")
                    or 0
                ),
                reverse=True,
            )[:8]
            for lid, intel in scored:
                retrieved.append(
                    RetrievedLead(
                        lead_id=lid,
                        intel=intel,
                        rationale="Workspace intelligence fallback",
                    )
                )

    if not retrieved:
        strategy = RetrievalStrategy.NONE

    return route, RetrievedContext(
        query=query,
        intent=route.intent,
        strategy=strategy,
        retrieved_leads=tuple(retrieved),
        filters_used=filters,
    )


@router.post("/chat/sessions/{session_id}/messages")
def post_chat_message(
    session_id: str,
    body: ChatMessageRequest,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> StreamingResponse:
    container = request.app.state.container
    ws = container.repositories.workspaces.get_workspace(ctx.workspace_id)
    quota = get_plan_quota(ws["plan_tier"] if ws else None)
    chat_repo = container.repositories.chat
    used_chats = chat_repo.count_monthly_assistant_messages(
        ctx.workspace_id, since=current_month_start()
    )
    if used_chats >= quota.monthly_chat_quota:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"Monthly AI chat quota reached ({used_chats}/{quota.monthly_chat_quota}) "
                f"for {quota.tier} plan."
            ),
        )
    from src.billing import managed
    if managed.enabled():
        managed.reserve(container.repositories.engine, ctx.workspace_id, "chats")
    chat_repo.create_session(ctx.workspace_id, session_id)

    cfg = chat_config_from_settings()
    if is_total_lead_count(body.message) and not body.filters and body.lead_id is None:
        _, total = container.repositories.leads.query_lead_ids(ctx.workspace_id, page=1, limit=1)
        response = ChatResponse(answer=f"There are {total} leads in this workspace.",
                                mode=ChatMode.RETRIEVAL_SUMMARY, intent=Intent.SEARCH,
                                strategy=RetrievalStrategy.SQL_FILTERS, grounded=True)
    else:
        route, context = _retrieve_workspace_context(
            container,
            ctx.workspace_id,
            body.message,
            filters=body.filters,
            lead_id=body.lead_id,
        )
        with managed.inference_scope(container.repositories.engine, ctx.workspace_id):
            generator = ResponseGenerator(make_backend(cfg), cfg)
            response = generator.generate(route, context)

    chat_repo.append_message(
        ctx.workspace_id,
        session_id=session_id,
        role="user",
        message=body.message,
        retrieved_lead_ids=response.retrieved_lead_ids,
        intent=response.intent.value,
    )
    chat_repo.append_message(
        ctx.workspace_id,
        session_id=session_id,
        role="assistant",
        message=response.answer,
        retrieved_lead_ids=response.retrieved_lead_ids,
        intent=response.intent.value,
    )
    chat_repo.touch_session(ctx.workspace_id, session_id)

    def _sse_stream() -> Iterator[str]:
        words = response.answer.split(" ")
        for idx, word in enumerate(words):
            chunk = word if idx == len(words) - 1 else word + " "
            yield f"event: token\ndata: {json.dumps({'text': chunk})}\n\n"
        yield (
            "event: citations\ndata: "
            + json.dumps(
                {
                    "lead_ids": response.retrieved_lead_ids,
                    "sources": response.sources,
                    "mode": response.mode.value,
                    "grounded": response.grounded,
                }
            )
            + "\n\n"
        )
        yield f"event: done\ndata: {json.dumps({'session_id': session_id})}\n\n"

    return StreamingResponse(_sse_stream(), media_type="text/event-stream")


@router.get("/search/content")
def search_content(request: Request, q: str = Query(min_length=1, max_length=256, pattern=r"^[^\x00]+$"),
                   kind: Literal["all", "document", "record"] = "all",
                   limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0, le=10000),
                   ctx: AuthContext = Depends(get_auth_context)):
    repos = request.app.state.container.repositories
    if repos.backend != "postgres":
        raise HTTPException(409, "Content search requires PostgreSQL.")
    with repos.engine.connect() as db:
        hits = db.execute(text("""
            WITH terms AS (SELECT plainto_tsquery('simple', :q) AS query), corpus AS (
                SELECT 'document' AS kind, item_id AS id, job_id, NULL::uuid AS dataset_id,
                       NULL::integer AS version, final_url AS url, title,
                       to_tsvector('simple', coalesce(title,'') || ' ' || final_url || ' ' || search_text) AS tokens
                FROM documents WHERE workspace_id=:ws AND status='retrieved' AND :kind <> 'record'
                UNION ALL
                SELECT 'record', r.id, r.job_id, v.dataset_id, v.version, NULL, left(r.data::text, 512),
                       to_tsvector('simple', r.data)
                FROM dataset_records r JOIN dataset_versions v USING(workspace_id,job_id)
                WHERE r.workspace_id=:ws AND :kind <> 'document'
            )
            SELECT kind,id,job_id,dataset_id,version,url,title,ts_rank(tokens,query) AS score
            FROM corpus CROSS JOIN terms WHERE tokens @@ query
            ORDER BY score DESC,kind,id LIMIT :limit OFFSET :offset
        """), dict(q=q, ws=ctx.workspace_id, kind=kind, limit=limit, offset=offset))
        return ok_response([dict(hit) for hit in hits.mappings()])

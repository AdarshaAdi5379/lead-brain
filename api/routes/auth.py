from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from api.schemas import (
    ApiEnvelope,
    ApiKeyCreateRequest,
    WorkspaceInviteRequest,
    WorkspaceSelectRequest,
    ok_response,
)
from api.security import (
    AuthContext,
    enforce_auth_ip_rate_limit,
    generate_api_key,
    get_auth_context,
    require_admin_role,
)

router = APIRouter(
    tags=["auth"],
    dependencies=[Depends(enforce_auth_ip_rate_limit)],
)


def _serialize_workspace(ws: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(ws["id"]),
        "name": ws["name"],
        "slug": ws["slug"],
        "plan_tier": ws["plan_tier"],
        "credit_balance": int(ws["credit_balance"]),
        "role": ws.get("role"),
    }


@router.get("/me", response_model=ApiEnvelope[dict[str, Any]])
def get_me(
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    ws_repo = request.app.state.container.repositories.workspaces
    workspace = ws_repo.get_workspace(ctx.workspace_id)
    workspaces = (
        [_serialize_workspace(w) for w in ws_repo.list_user_workspaces(ctx.user_id)]
        if ctx.user_id
        else ([_serialize_workspace(workspace)] if workspace else [])
    )
    return ok_response(
        {
            "user_id": ctx.user_id,
            "email": ctx.email,
            "workspace_id": ctx.workspace_id,
            "role": ctx.role,
            "auth_type": ctx.auth_type,
            "workspace": _serialize_workspace(workspace) if workspace else None,
            "workspaces": workspaces,
        }
    )


@router.post("/workspaces/select", response_model=ApiEnvelope[dict[str, Any]])
def select_workspace(
    body: WorkspaceSelectRequest,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    if not ctx.user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="API keys are pinned to a single workspace.",
        )
    try:
        target_uuid = str(uuid.UUID(body.workspace_id))
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="workspace_id must be a valid UUID.",
        ) from exc
    ws_repo = request.app.state.container.repositories.workspaces
    membership = ws_repo.get_membership(target_uuid, ctx.user_id)
    if membership is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not belong to that workspace.",
        )
    workspace = ws_repo.get_workspace(target_uuid)
    if workspace is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found.")
    return ok_response(
        {
            "workspace": _serialize_workspace(dict(workspace, role=membership["role"])),
        }
    )


@router.get("/api-keys", response_model=ApiEnvelope[list[dict[str, Any]]])
def list_api_keys(
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    ws_repo = request.app.state.container.repositories.workspaces
    from src.billing.managed import enabled
    if enabled() and ctx.role not in ("owner", "admin"):
        return ok_response([])
    rows = ws_repo.list_api_keys(ctx.workspace_id)
    payload = [
        {
            "id": str(row["id"]),
            "name": row["name"],
            "key_prefix": row["key_prefix"],
            "revoked_at": row["revoked_at"].isoformat() if row.get("revoked_at") else None,
            "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        }
        for row in rows
    ]
    return ok_response(payload)


@router.post(
    "/api-keys",
    status_code=status.HTTP_201_CREATED,
    response_model=ApiEnvelope[dict[str, Any]],
)
def create_api_key(
    body: ApiKeyCreateRequest,
    request: Request,
    ctx: AuthContext = Depends(require_admin_role),
) -> dict[str, Any]:
    raw_token, prefix, key_hash = generate_api_key()
    ws_repo = request.app.state.container.repositories.workspaces
    row = ws_repo.create_api_key(
        ctx.workspace_id,
        name=body.name,
        key_prefix=prefix,
        key_hash=key_hash,
        created_by_user_id=ctx.user_id,
    )
    return ok_response(
        {
            "id": str(row["id"]),
            "name": row["name"],
            "key_prefix": row["key_prefix"],
            "token": raw_token,
            "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        }
    )


@router.delete("/api-keys/{key_id}", response_model=ApiEnvelope[dict[str, Any]])
def revoke_api_key(
    key_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_admin_role),
) -> dict[str, Any]:
    try:
        clean_id = str(uuid.UUID(key_id))
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail="key_id must be a valid UUID.",
        ) from exc
    ws_repo = request.app.state.container.repositories.workspaces
    revoked = ws_repo.revoke_api_key(ctx.workspace_id, clean_id)
    if not revoked:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found.")
    return ok_response({"id": clean_id, "revoked": True})


@router.get("/workspaces/members", response_model=ApiEnvelope[list[dict[str, Any]]])
def list_members(
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> dict[str, Any]:
    ws_repo = request.app.state.container.repositories.workspaces
    from src.billing.managed import enabled
    if enabled() and ctx.auth_type == "api_key":
        return ok_response([])
    members = ws_repo.list_workspace_members(ctx.workspace_id)
    payload = [
        {
            "user_id": str(m["user_id"]),
            "email": m["email"],
            "full_name": m.get("full_name"),
            "role": m["role"],
            "created_at": m["created_at"].isoformat() if m.get("created_at") else None,
        }
        for m in members
    ]
    return ok_response(payload)


@router.post(
    "/workspaces/invites",
    status_code=status.HTTP_201_CREATED,
    response_model=ApiEnvelope[dict[str, Any]],
)
def invite_member(
    body: WorkspaceInviteRequest,
    request: Request,
    ctx: AuthContext = Depends(require_admin_role),
) -> dict[str, Any]:
    email = body.email.strip().lower()
    if "@" not in email or "." not in email.split("@", 1)[-1]:
        raise HTTPException(status_code=422, detail="A valid email address is required.")
    ws_repo = request.app.state.container.repositories.workspaces
    from src.billing.managed import enabled
    if enabled() and ctx.role != "owner":
        raise HTTPException(403, "Only the owner can add members")
    user = ws_repo.upsert_user(email=email, full_name=None if enabled() else body.full_name)
    if enabled() and ws_repo.get_membership(ctx.workspace_id, user["id"]):
        raise HTTPException(409, "Already a member")
    member = ws_repo.add_member(ctx.workspace_id, user["id"], role=body.role)
    return ok_response(
        {
            "user_id": str(user["id"]),
            "email": user["email"],
            "full_name": user.get("full_name"),
            "role": member["role"],
            "workspace_id": ctx.workspace_id,
        }
    )

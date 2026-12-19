from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status

from api.security import get_auth_context
from src.storage.artifacts import (
    ArtifactError,
    sign_artifact_download_path,
    validate_artifact_key,
    verify_artifact_download_signature,
)

router = APIRouter(prefix="/artifacts", tags=["artifacts"])


def resolve_screenshot_url(
    store: Any,
    raw_path: Optional[str],
    *,
    workspace_id: str,
    ttl_s: int = 900,
    signing_secret: Optional[str] = None,
) -> Optional[str]:
    """Return presigned R2/CDN URL or signed workspace download endpoint."""
    if not raw_path:
        return None
    text = str(raw_path).strip()
    from src.billing.managed import enabled
    if enabled() and (not text.startswith(f"workspaces/{workspace_id}/")
                      or ".." in text.split("/") or "\\" in text):
        return None
    if not text:
        return None
    if text.startswith(("http://", "https://")):
        return text
    if not Path(text).is_absolute():
        try:
            resolved = store.get_url(text, expires_in_s=ttl_s)
            if isinstance(resolved, str) and resolved.startswith(("http://", "https://")):
                return resolved
        except Exception:
            return text
        if signing_secret and text.startswith(f"workspaces/{workspace_id}/"):
            try:
                signed_path = sign_artifact_download_path(
                    text,
                    workspace_id=workspace_id,
                    secret=signing_secret,
                    expires_in_s=ttl_s,
                )
                return f"/api/v1{signed_path}"
            except ArtifactError:
                pass
        return f"/api/v1/artifacts/download?key={quote(text, safe='')}"
    return text


def build_export_payload(
    container: Any,
    workspace_id: str,
    *,
    key: str,
    uri: str,
    row_count: int,
) -> dict[str, Any]:
    """Build export metadata including presigned/signed download URLs."""
    ttl = int(container.settings.artifact_url_ttl_s)
    secret = container.settings.artifact_signing_secret or container.settings.auth_jwt_secret
    download_url = container.artifact_store.get_url(key, expires_in_s=ttl)
    if secret and key.startswith(f"workspaces/{workspace_id}/"):
        api_download_path = sign_artifact_download_path(
            key, workspace_id=workspace_id, secret=secret, expires_in_s=ttl
        )
    else:
        api_download_path = f"/artifacts/download?key={quote(key, safe='')}"
    return {
        "artifact_key": key,
        "location": uri,
        "download_url": download_url,
        "api_download_path": api_download_path,
        "row_count": int(row_count),
    }


@router.get("/download")
def download_artifact(
    request: Request,
    key: str = Query(min_length=1, max_length=512),
    ws: Optional[str] = Query(default=None),
    exp: Optional[int] = Query(default=None),
    sig: Optional[str] = Query(default=None),
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    x_workspace_id: Optional[str] = Header(default=None, alias="X-Workspace-Id"),
) -> Response:
    """Serve workspace-scoped artifacts via signed URL params or workspace auth."""
    try:
        safe_key = validate_artifact_key(key)
    except ArtifactError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    container = request.app.state.container
    has_sig_params = sig is not None or exp is not None or ws is not None
    if has_sig_params and not (authorization or x_api_key):
        if not ws or exp is None or not sig:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Signed artifact URL requires ws, exp, and sig parameters.",
            )
        secret = (
            container.settings.artifact_signing_secret
            or container.settings.auth_jwt_secret
            or ""
        )
        ok, err = verify_artifact_download_signature(
            safe_key,
            workspace_id=ws,
            exp=exp,
            sig=sig,
            secret=secret,
        )
        if not ok:
            code = (
                status.HTTP_403_FORBIDDEN
                if err and "workspace" in err.lower()
                else status.HTTP_401_UNAUTHORIZED
            )
            raise HTTPException(status_code=code, detail=err or "Invalid signed artifact URL.")
        request.state.workspace_id = ws
    else:
        ctx = get_auth_context(
            request,
            authorization=authorization,
            x_api_key=x_api_key,
            x_workspace_id=x_workspace_id,
        )
        expected_prefix = f"workspaces/{ctx.workspace_id}/"
        if not safe_key.startswith(expected_prefix):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Artifact does not belong to active workspace.",
            )

    store = container.artifact_store
    try:
        payload = store.read_bytes(safe_key)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Artifact not found.",
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Artifact unavailable.",
        ) from exc

    filename = Path(safe_key).name or "download"
    media_type, _ = mimetypes.guess_type(filename)
    headers: dict[str, str] = {"X-Content-Type-Options": "nosniff"}
    if filename.endswith(".csv"):
        media_type = "text/csv; charset=utf-8"
        headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return Response(
        content=payload,
        media_type=media_type or "application/octet-stream",
        headers=headers,
    )

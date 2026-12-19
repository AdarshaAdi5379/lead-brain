from __future__ import annotations

from src.billing import managed
import hashlib
import hmac
import secrets
import time
import uuid
from collections import deque
from dataclasses import dataclass
from threading import Lock
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import jwt
from fastapi import Depends, Header, HTTPException, Request, status

from api.config import ApiSettings


@dataclass(frozen=True)
class AuthContext:
    """Verified identity + tenant scope injected per request."""

    workspace_id: str
    role: str
    auth_type: str  # "jwt" | "api_key"
    user_id: Optional[str] = None
    email: Optional[str] = None
    clerk_user_id: Optional[str] = None


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key() -> tuple[str, str, str]:
    """Generate ``(raw_token, prefix, sha256_hash)``."""
    raw = f"lbk_{secrets.token_urlsafe(24)}"
    return raw, raw[:12], hash_api_key(raw)


class JwtVerifier:
    """Verify Clerk / Supabase Bearer JWTs via JWKS (RS256) or shared HS256 secret."""

    def __init__(self, settings: ApiSettings) -> None:
        self._settings = settings
        self._jwks_client: Optional[jwt.PyJWKClient] = (
            jwt.PyJWKClient(settings.auth_jwks_url)
            if settings.auth_jwks_url
            else None
        )

    def verify(self, token: str) -> dict[str, Any]:
        options = {"require": ["sub", "exp"]}
        kwargs: dict[str, Any] = {"options": options}
        if self._settings.auth_jwt_audience:
            kwargs["audience"] = self._settings.auth_jwt_audience
        if self._settings.auth_jwt_issuer:
            kwargs["issuer"] = self._settings.auth_jwt_issuer

        try:
            if self._jwks_client is not None:
                signing_key = self._jwks_client.get_signing_key_from_jwt(token)
                return dict(
                    jwt.decode(
                        token,
                        signing_key.key,
                        algorithms=["RS256", "ES256"],
                        **kwargs,
                    )
                )
            if self._settings.auth_jwt_secret:
                return dict(
                    jwt.decode(
                        token,
                        self._settings.auth_jwt_secret,
                        algorithms=["HS256"],
                        **kwargs,
                    )
                )
        except jwt.PyJWTError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Invalid or expired token: {exc}",
            ) from exc

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="JWT verification is not configured.",
        )


class WorkspaceRateLimiter:
    """Thread-safe sliding-window limiter with bounded LRU state & optional Redis store."""

    def __init__(
        self,
        *,
        max_requests: int,
        window_seconds: int,
        clock: Optional[Callable[[], float]] = None,
        max_tracked_keys: int = 10_000,
        redis_url: Optional[str] = None,
        redis_client: Any = None,
        key_prefix: str = "lb:rl",
    ) -> None:
        self._max_requests = max(1, int(max_requests))
        self._window_seconds = max(1, int(window_seconds))
        self._allow_redis = clock is None or redis_client is not None
        self._clock = clock or time.monotonic
        self._max_tracked_keys = max(16, int(max_tracked_keys))
        self._redis_url = (redis_url or "").strip() or None
        self._redis_client = redis_client
        self._key_prefix = (key_prefix or "lb:rl").strip(":")
        self._hits: dict[str, deque[float]] = {}
        self._lock = Lock()
        self._checks = 0

    def _get_redis_client(self) -> Any:
        if self._redis_client is not None:
            return self._redis_client
        if not self._redis_url:
            return None
        try:
            import redis

            self._redis_client = redis.Redis.from_url(
                self._redis_url,
                socket_connect_timeout=0.5,
                socket_timeout=0.5,
                decode_responses=True,
            )
            return self._redis_client
        except Exception:
            return None

    def _evict_stale_locked(self, cutoff: float, *, force_bound: bool) -> None:
        expired = [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]
        for k in expired:
            self._hits.pop(k, None)
        if force_bound:
            while len(self._hits) >= self._max_tracked_keys:
                oldest_key = next(iter(self._hits))
                self._hits.pop(oldest_key, None)

    def _check_redis(self, bucket_key: str, *, detail: str) -> bool:
        client = self._get_redis_client()
        if client is None:
            return False
        now_wall = time.time()
        window_slot = int(now_wall // float(self._window_seconds))
        redis_key = f"{self._key_prefix}:{bucket_key}:{window_slot}"
        count = int(client.incr(redis_key))
        if count == 1:
            client.expire(redis_key, self._window_seconds + 1)
        if count > self._max_requests:
            retry_after = max(
                1,
                int((window_slot + 1) * self._window_seconds - now_wall) + 1,
            )
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=detail,
                headers={"Retry-After": str(retry_after)},
            )
        return True

    def _check_local(self, bucket_key: str, *, detail: str) -> None:
        now = float(self._clock())
        cutoff = now - float(self._window_seconds)
        with self._lock:
            self._checks += 1
            bucket = self._hits.pop(bucket_key, None)
            if bucket is None:
                if len(self._hits) >= self._max_tracked_keys:
                    self._evict_stale_locked(cutoff, force_bound=True)
                bucket = deque()
            else:
                while bucket and bucket[0] <= cutoff:
                    bucket.popleft()
            if self._checks % 256 == 0 and self._hits:
                self._evict_stale_locked(cutoff, force_bound=False)
            if len(bucket) >= self._max_requests:
                retry_after = max(1, int(bucket[0] + self._window_seconds - now) + 1)
                self._hits[bucket_key] = bucket
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=detail,
                    headers={"Retry-After": str(retry_after)},
                )
            bucket.append(now)
            self._hits[bucket_key] = bucket

    def check(self, workspace_id: str, *, detail: str = "Rate limit exceeded for workspace.") -> None:
        bucket_key = (workspace_id or "").strip() or "anonymous"
        if self._allow_redis and (self._redis_client is not None or self._redis_url):
            try:
                if self._check_redis(bucket_key, detail=detail):
                    return
            except HTTPException:
                raise
            except Exception:
                # Fail open to local in-memory limiting when Redis is unavailable.
                pass
        if managed.enabled():
            raise HTTPException(503, "Shared rate limiter unavailable")
        self._check_local(bucket_key, detail=detail)


def _extract_bearer(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Malformed Authorization header.",
        )
    token = parts[1].strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Empty Bearer token.",
        )
    return token


def _resolve_api_key_auth(
    container: Any, raw_key: str, requested_workspace_id: Optional[str]
) -> AuthContext:
    ws_repo = container.repositories.workspaces
    if ws_repo is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Workspace repository unavailable.",
        )
    record = ws_repo.get_api_key_by_hash(hash_api_key(raw_key))
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked API key.",
        )
    key_ws_id = str(record["workspace_id"])
    if requested_workspace_id and str(requested_workspace_id).strip() != key_ws_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="API key is not authorized for the requested workspace.",
        )
    return AuthContext(
        workspace_id=key_ws_id,
        role="member" if managed.enabled() else "admin",
        auth_type="api_key",
        user_id=str(record["created_by_user_id"]) if record.get("created_by_user_id") else None,
    )


def _resolve_jwt_auth(
    container: Any, token: str, requested_workspace_id: Optional[str]
) -> AuthContext:
    claims = container.jwt_verifier.verify(token)
    sub = str(claims.get("sub") or "").strip()
    if not sub:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token missing subject claim.",
        )
    email = str(claims.get("email") or f"{sub}@users.local").strip().lower()
    if managed.enabled() and (claims.get("email_verified") is not True or not claims.get("email")
                              or "@" not in email or len(email) > 320):
        raise HTTPException(403, "A verified email is required")
    full_name = claims.get("name")
    ws_repo = container.repositories.workspaces
    if ws_repo is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Workspace repository unavailable.",
        )

    try:
        user = ws_repo.upsert_user(email=email, clerk_user_id=sub,
                                   full_name=str(full_name)[:160] if full_name else None)
    except ValueError:
        raise HTTPException(403, "Account identity mismatch") from None
    user_id = str(user["id"])

    if requested_workspace_id:
        target_ws = requested_workspace_id.strip()
        try:
            uuid.UUID(target_ws)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid workspace identifier.",
            ) from exc
        membership = ws_repo.get_membership(target_ws, user_id)
        if membership is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have access to this workspace.",
            )
        return AuthContext(
            workspace_id=target_ws,
            role=str(membership["role"]),
            auth_type="jwt",
            user_id=user_id,
            email=email,
            clerk_user_id=sub,
        )

    claim_ws = claims.get("workspace_id")
    if claim_ws:
        try:
            uuid.UUID(str(claim_ws))
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid workspace_id claim.",
            ) from exc
        membership = ws_repo.get_membership(str(claim_ws), user_id)
        if membership is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Token workspace_id claim is not accessible.",
            )
        return AuthContext(
            workspace_id=str(claim_ws),
            role=str(membership["role"]),
            auth_type="jwt",
            user_id=user_id,
            email=email,
            clerk_user_id=sub,
        )

    workspaces = ws_repo.list_user_workspaces(user_id)
    if workspaces:
        first = workspaces[0]
        return AuthContext(
            workspace_id=str(first["id"]),
            role=str(first["role"]),
            auth_type="jwt",
            user_id=user_id,
            email=email,
            clerk_user_id=sub,
        )

    personal = ws_repo.ensure_workspace(
        slug=f"account-{user_id}" if managed.enabled() else f"user-{uuid.uuid5(uuid.NAMESPACE_DNS, sub).hex[:12]}",
        name=f"{email.split('@')[0][:140]}'s Workspace",
    )
    ws_repo.add_member(personal["id"], user_id, role="owner")
    return AuthContext(
        workspace_id=str(personal["id"]),
        role="owner",
        auth_type="jwt",
        user_id=user_id,
        email=email,
        clerk_user_id=sub,
    )


def get_auth_context(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    x_workspace_id: Optional[str] = Header(default=None, alias="X-Workspace-Id"),
) -> AuthContext:
    container = request.app.state.container
    if x_api_key:
        ctx = _resolve_api_key_auth(container, x_api_key.strip(), x_workspace_id)
    else:
        bearer = _extract_bearer(authorization)
        if bearer is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required (Bearer JWT or X-API-Key).",
            )
        if bearer.startswith("lbk_"):
            ctx = _resolve_api_key_auth(container, bearer, x_workspace_id)
        else:
            ctx = _resolve_jwt_auth(container, bearer, x_workspace_id)

    container.rate_limiter.check(ctx.workspace_id)
    if managed.enabled():
        repo = container.repositories.workspaces
        if repo.get_workspace(ctx.workspace_id)["plan_tier"] == "free":
            from src.billing.plans import current_month_start, PLAN_MONTHLY_CREDITS
            repo.record_credit_delta(ctx.workspace_id, delta=PLAN_MONTHLY_CREDITS["free"],
                reason="monthly_free", idempotency_key=f"free:{current_month_start():%Y-%m}")
    request.state.workspace_id = ctx.workspace_id
    return ctx


def verify_hmac_signature(
    payload: bytes, signature_header: Optional[str], secret: Optional[str]
) -> None:
    """Constant-time HMAC-SHA256 webhook verification."""
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Billing webhook secret is not configured.",
        )
    if not signature_header:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing webhook signature header.",
        )
    expected = hmac.new(
        secret.encode("utf-8"), payload, hashlib.sha256
    ).hexdigest()
    provided = signature_header.strip()
    if provided.startswith("sha256="):
        provided = provided.split("=", 1)[1]
    if not hmac.compare_digest(expected, provided):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature.",
        )


def require_admin_role(ctx: AuthContext = Depends(get_auth_context)) -> AuthContext:
    if ctx.role not in ("owner", "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Owner or admin role is required for this action.",
        )
    return ctx


def extract_client_ip(request: Request, *, trust_proxy_headers: bool = False) -> str:
    """Resolve client IP from socket peer or trusted ``X-Forwarded-For``."""
    if trust_proxy_headers:
        forwarded = (request.headers.get("x-forwarded-for") or "").strip()
        if forwarded:
            first_hop = forwarded.split(",", 1)[0].strip()
            if first_hop:
                return first_hop
    if request.client and request.client.host:
        return str(request.client.host)
    return "unknown"


def _normalize_origin_header(raw_url: str) -> Optional[str]:
    parsed = urlparse((raw_url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def verify_request_origin(
    request: Request, allowed_origins: tuple[str, ...]
) -> None:
    """Enforce CSRF Origin/Referer check on browser state-changing requests."""
    if request.method.upper() in ("GET", "HEAD", "OPTIONS"):
        return
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    candidate = origin if origin is not None else referer
    if candidate is None:
        return
    normalized = _normalize_origin_header(candidate)
    if not normalized or normalized not in set(allowed_origins):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-origin state-changing request rejected.",
        )


def enforce_auth_ip_rate_limit(request: Request) -> None:
    """Throttle auth endpoint requests per client IP before credential checks."""
    container = request.app.state.container
    ip = extract_client_ip(
        request, trust_proxy_headers=bool(container.settings.trust_proxy_headers)
    )
    container.auth_rate_limiter.check(
        f"ip:{ip}",
        detail="Too many authentication requests from this client. Retry later.",
    )


def enforce_job_rate_limit(
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
) -> AuthContext:
    """Apply dedicated sliding-window throttling to job creation endpoints."""
    container = request.app.state.container
    container.job_rate_limiter.check(
        ctx.workspace_id,
        detail="Job submission rate limit exceeded for workspace.",
    )
    return ctx


def enforce_webhook_rate_limit(request: Request) -> None:
    """Throttle billing webhook calls by client IP before signature parsing."""
    container = request.app.state.container
    ip = extract_client_ip(
        request, trust_proxy_headers=bool(container.settings.trust_proxy_headers)
    )
    container.webhook_rate_limiter.check(
        f"webhook:{ip}",
        detail="Webhook rate limit exceeded.",
    )

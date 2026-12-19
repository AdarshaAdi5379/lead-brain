from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import logging
import sqlite3
import time
import uuid
from typing import Any, Optional

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from api.config import ApiSettings, validate_cors_origins
from api.deps import ApiContainer, build_container
from api.routes import artifacts, auth, billing, crm, jobs, leads, map as map_routes, search_chat, tasks, datasets, workflows
from api.schemas import error_response, ok_response
from api.security import verify_request_origin
from src.observability import (
    capture_exception,
    configure_structured_logging,
    init_sentry,
    log_structured,
)

_LOGGER = logging.getLogger("lead.api.request")


def _apply_security_headers(
    response: Response, *, enable_hsts: bool, path: str
) -> None:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    if path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    if enable_hsts:
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )


async def _check_readiness(container: ApiContainer) -> tuple[bool, dict[str, str]]:
    checks: dict[str, str] = {}
    healthy = True

    try:
        if container.repositories.backend == "postgres" and container.repositories.engine is not None:
            from sqlalchemy import text

            with container.repositories.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
                from src.billing.managed import enabled
                if enabled():
                    late = conn.scalar(text("""SELECT count(*) FROM managed_accounts
                        WHERE customer_id IS NOT NULL AND reconcile_after < now()-interval '10 minutes'"""))
                    checks["billing"] = "delayed" if late else "ok"
                    if late:
                        healthy = False
            checks["database"] = "ok"
        else:
            conn = sqlite3.connect(str(container.settings.db_path))
            try:
                conn.execute("SELECT 1").fetchone()
            finally:
                conn.close()
            checks["database"] = "ok"
    except Exception as exc:
        healthy = False
        checks["database"] = f"error: {type(exc).__name__}"

    if container.settings.redis_url:
        try:
            import redis.asyncio as aioredis

            client = aioredis.from_url(container.settings.redis_url, decode_responses=True)
            try:
                await client.ping()
            finally:
                await client.aclose()
            checks["redis"] = "ok"
        except Exception as exc:
            healthy = False
            checks["redis"] = f"error: {type(exc).__name__}"
    else:
        checks["redis"] = "skipped"

    return healthy, checks


def create_app(
    *,
    container: Optional[ApiContainer] = None,
    settings: Optional[ApiSettings] = None,
) -> FastAPI:
    """Create and configure the versioned FastAPI SaaS application."""
    resolved_settings = settings or (container.settings if container else ApiSettings.from_env())
    resolved_settings.ensure_valid_for_startup()
    allowed_origins = validate_cors_origins(
        resolved_settings.cors_origins, allow_credentials=True
    )

    configure_structured_logging(
        service="lead-api",
        environment=resolved_settings.environment,
        json_logs=resolved_settings.json_logs,
    )
    init_sentry(
        dsn=resolved_settings.sentry_dsn,
        service_name="lead-api",
        environment=resolved_settings.environment,
        traces_sample_rate=resolved_settings.sentry_traces_sample_rate,
    )

    resolved_container = container or build_container(resolved_settings)

    from src.billing import managed, stripe

    async def reconcile_payments():
        while True:
            try:
                await asyncio.to_thread(stripe.sweep, resolved_container.repositories)
            except Exception as exc:
                logging.error("Payment sweep failed: %s", type(exc).__name__)
            await asyncio.sleep(60)

    @asynccontextmanager
    async def lifespan(app):
        if not managed.enabled():
            yield
            return
        task = asyncio.create_task(reconcile_payments())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app = FastAPI(
        lifespan=lifespan,
        title="Lead-Brain SaaS API",
        version="1.0.0",
        docs_url=None if resolved_settings.environment == "production" else "/api/v1/docs",
        openapi_url=(
            None if resolved_settings.environment == "production" else "/api/v1/openapi.json"
        ),
    )
    app.state.container = resolved_container

    if managed.enabled():
        @app.exception_handler(managed.QuotaExceeded)
        async def quota_error(request, exc):
            return JSONResponse({"error": str(exc), "success": False}, status_code=429)

    @app.middleware("http")
    async def _observability_and_security_middleware(
        request: Request, call_next: Any
    ) -> Response:
        request_id = (request.headers.get("x-request-id") or "").strip() or uuid.uuid4().hex
        request.state.request_id = request_id
        started = time.monotonic()

        try:
            if (
                resolved_settings.strict_origin_check
                and not request.url.path.startswith("/api/v1/webhooks/")
            ):
                verify_request_origin(request, allowed_origins)
            response = await call_next(request)
            if managed.enabled():
                response.headers["Link"] = f'<{resolved_settings.source_url}>; rel="source"'
                response.headers["Cache-Control"] = "private, no-store"
        except HTTPException as exc:
            latency_ms = round((time.monotonic() - started) * 1000.0, 2)
            message = exc.detail if isinstance(exc.detail, str) else "Request failed"
            meta = {"details": exc.detail} if isinstance(exc.detail, dict) or isinstance(exc.detail, list) else None
            response = JSONResponse(
                status_code=exc.status_code,
                content=error_response(message, meta=meta),
                headers=exc.headers,
            )
            _apply_security_headers(
                response,
                enable_hsts=resolved_settings.enable_hsts,
                path=request.url.path,
            )
            response.headers["X-Request-Id"] = request_id
            log_structured(
                _LOGGER,
                logging.INFO,
                f"{request.method} {request.url.path} -> {exc.status_code}",
                event="api.request",
                request_id=request_id,
                workspace_id=getattr(request.state, "workspace_id", None),
                method=request.method,
                path=request.url.path,
                status_code=exc.status_code,
                latency_ms=latency_ms,
            )
            return response
        except Exception as exc:
            latency_ms = round((time.monotonic() - started) * 1000.0, 2)
            capture_exception(
                exc,
                tags={
                    "request_id": request_id,
                    "workspace_id": getattr(request.state, "workspace_id", None),
                    "method": request.method,
                    "path": request.url.path,
                },
            )
            log_structured(
                _LOGGER,
                logging.ERROR,
                f"Unhandled exception on {request.method} {request.url.path}: {type(exc).__name__}",
                event="api.unhandled_error",
                request_id=request_id,
                workspace_id=getattr(request.state, "workspace_id", None),
                method=request.method,
                path=request.url.path,
                status_code=500,
                latency_ms=latency_ms,
            )
            raise

        latency_ms = round((time.monotonic() - started) * 1000.0, 2)
        _apply_security_headers(
            response,
            enable_hsts=resolved_settings.enable_hsts,
            path=request.url.path,
        )
        response.headers["X-Request-Id"] = request_id
        log_structured(
            _LOGGER,
            logging.INFO,
            f"{request.method} {request.url.path} -> {response.status_code}",
            event="api.request",
            request_id=request_id,
            workspace_id=getattr(request.state, "workspace_id", None),
            method=request.method,
            path=request.url.path,
            status_code=response.status_code,
            latency_ms=latency_ms,
        )
        return response

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(allowed_origins),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-API-Key",
            "X-Workspace-Id",
            "X-Request-Id",
        ],
    )

    @app.exception_handler(HTTPException)
    async def _http_exception_handler(
        request: Request, exc: HTTPException
    ) -> JSONResponse:
        del request
        message = exc.detail if isinstance(exc.detail, str) else "Request failed"
        meta = {"details": exc.detail} if not isinstance(exc.detail, str) else None
        return JSONResponse(
            status_code=exc.status_code,
            content=error_response(message, meta=meta),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        if "tasks" in getattr(request.scope.get("route"), "tags", ()):
            # Validation errors can contain rejected secrets, raw bodies and exceptions.
            return JSONResponse(status_code=422, content=error_response(
                "Invalid task request. Check version, sources, field types and limits."))
        return JSONResponse(
            status_code=422,
            content=error_response(
                "Request validation failed.", meta={"errors": exc.errors()}
            ),
        )

    @app.get("/health")
    def health_check() -> dict[str, Any]:
        return ok_response(
            {
                "status": "ok",
                "backend": resolved_container.repositories.backend,
                "environment": resolved_settings.environment,
            }
        )

    @app.get("/ready")
    async def readiness_check() -> JSONResponse:
        healthy, checks = await _check_readiness(resolved_container)
        payload = {"status": "ready" if healthy else "degraded", "checks": checks}
        if not healthy:
            return JSONResponse(
                status_code=503,
                content=error_response("Service readiness check failed.", meta=payload),
            )
        return JSONResponse(status_code=200, content=ok_response(payload))

    v1 = APIRouter(prefix="/api/v1")
    v1.include_router(auth.router)
    v1.include_router(jobs.router)
    v1.include_router(tasks.router)
    v1.include_router(workflows.router)
    v1.include_router(datasets.router)
    v1.include_router(leads.router)
    v1.include_router(crm.router)
    v1.include_router(map_routes.router)
    v1.include_router(search_chat.router)
    v1.include_router(billing.router)
    v1.include_router(artifacts.router)
    app.include_router(v1)
    return app


def get_app() -> FastAPI:
    return create_app()

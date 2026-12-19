from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from src import settings as core_settings

_INSECURE_DEFAULT_SECRETS = frozenset(
    {
        "dev-local-auth-secret-change-in-production-32b",
        "changeme",
        "secret",
        "dev-secret",
    }
)


def validate_cors_origins(
    origins: tuple[str, ...], *, allow_credentials: bool = True
) -> tuple[str, ...]:
    """Validate and normalize strict CORS origin entries."""
    cleaned: list[str] = []
    for raw in origins:
        candidate = (raw or "").strip().rstrip("/")
        if not candidate:
            continue
        if "*" in candidate:
            if allow_credentials:
                raise ValueError(
                    f"Wildcard CORS origin {candidate!r} is forbidden when credentials are enabled."
                )
            cleaned.append(candidate)
            continue
        parsed = urlparse(candidate)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(
                f"Invalid CORS origin {candidate!r}: must include scheme and host."
            )
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError(
                f"CORS origin {candidate!r} must not contain a path, query, or fragment."
            )
        normalized = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
        if normalized not in cleaned:
            cleaned.append(normalized)
    if not cleaned:
        raise ValueError("At least one explicit CORS origin must be configured.")
    return tuple(cleaned)


@dataclass(frozen=True)
class ApiSettings:
    """Environment-backed settings for the FastAPI SaaS server."""

    environment: str = "development"
    database_url: Optional[str] = None
    db_path: Path = core_settings.DB_PATH
    pgvector_dimensions: int = core_settings.PGVECTOR_DIMENSIONS
    cors_origins: tuple[str, ...] = ("http://localhost:3000",)
    strict_origin_check: bool = True
    enable_hsts: bool = False
    trust_proxy_headers: bool = False
    auth_jwks_url: Optional[str] = None
    auth_jwt_secret: Optional[str] = None
    auth_jwt_audience: Optional[str] = None
    auth_jwt_issuer: Optional[str] = None
    rate_limit_requests: int = 120
    rate_limit_window_seconds: int = 60
    auth_rate_limit_requests: int = 60
    auth_rate_limit_window_seconds: int = 60
    job_rate_limit_requests: int = 20
    job_rate_limit_window_seconds: int = 60
    webhook_rate_limit_requests: int = 120
    webhook_rate_limit_window_seconds: int = 60
    max_csv_upload_bytes: int = 5 * 1024 * 1024
    billing_webhook_secret: Optional[str] = None
    billing_checkout_base_url: str = "https://billing.local/checkout"
    billing_portal_base_url: str = "https://billing.local/portal"
    enforce_credits: bool = True
    artifact_url_ttl_s: int = 900
    artifact_signing_secret: Optional[str] = None
    redis_url: Optional[str] = core_settings.REDIS_URL
    arq_queue_name: str = core_settings.ARQ_QUEUE_NAME
    sse_timeout_s: float = 300.0
    sentry_dsn: Optional[str] = None
    sentry_traces_sample_rate: float = 0.0
    json_logs: bool = False
    source_url: str = ""

    def validate_production(self) -> list[str]:
        """Return security/config violation messages for production deployments."""
        errors: list[str] = []
        try:
            normalized_origins = validate_cors_origins(self.cors_origins, allow_credentials=True)
        except ValueError as exc:
            errors.append(str(exc))
            normalized_origins = ()

        if not self.database_url or not self.database_url.startswith("postgresql"):
            errors.append("Production requires PostgreSQL DATABASE_URL.")

        if not self.auth_jwks_url:
            secret = (self.auth_jwt_secret or "").strip()
            if not secret or len(secret) < 32 or secret in _INSECURE_DEFAULT_SECRETS:
                errors.append(
                    "Production requires AUTH_JWKS_URL or a >=32-char non-default AUTH_JWT_SECRET."
                )

        if not (self.billing_webhook_secret or "").strip():
            errors.append("Production requires BILLING_WEBHOOK_SECRET.")

        signing_secret = (self.artifact_signing_secret or self.auth_jwt_secret or "").strip()
        if not signing_secret or signing_secret in _INSECURE_DEFAULT_SECRETS:
            errors.append(
                "Production requires ARTIFACT_SIGNING_SECRET or non-default AUTH_JWT_SECRET."
            )

        if not self.strict_origin_check:
            errors.append("Production requires API_STRICT_ORIGIN_CHECK to remain enabled.")

        for origin in normalized_origins:
            if not origin.startswith("https://"):
                errors.append(
                    f"Production CORS origin {origin!r} must use HTTPS."
                )
        return errors

    def ensure_valid_for_startup(self) -> None:
        """Fail fast at API startup when running in production with insecure config."""
        validate_cors_origins(self.cors_origins, allow_credentials=True)
        if os.getenv("LEADBRAIN_MANAGED") == "1":
            from src.billing.stripe import prices
            prices()
            from src.billing.managed import validate_inference
            validate_inference()
            source = urlparse(self.source_url)
            if (not source.hostname or source.username or source.password or source.fragment
                    or any(c in "<>" or ord(c) < 33 or ord(c) > 126 for c in self.source_url)):
                raise RuntimeError("Invalid source offer")
            if (self.environment != "production" or not self.enforce_credits or not self.redis_url
                    or not (self.auth_jwks_url or "").startswith("https://")
                    or not (self.auth_jwt_issuer or "").startswith("https://")
                    or not self.auth_jwt_audience or len(self.artifact_signing_secret or "") < 32
                    or not self.source_url.startswith("https://")
                    or not (self.billing_webhook_secret or "").startswith("whsec_")
                    or not os.getenv("STRIPE_SECRET_KEY", "").startswith("sk_test_")):
                raise RuntimeError("Incomplete managed configuration or non-test credentials")
        if self.environment.strip().lower() == "production":
            errors = self.validate_production()
            if errors:
                raise RuntimeError("Production security validation failed: " + "; ".join(errors))

    @classmethod
    def from_env(cls) -> "ApiSettings":
        env_name = os.environ.get("ENVIRONMENT", "development").strip().lower() or "development"
        raw_origins = os.environ.get("API_CORS_ORIGINS", "http://localhost:3000")
        parsed_origins = tuple(o.strip() for o in raw_origins.split(",") if o.strip()) or (
            "http://localhost:3000",
        )
        origins = validate_cors_origins(parsed_origins, allow_credentials=True)
        jwt_secret = os.environ.get("AUTH_JWT_SECRET", "").strip() or None
        signing_secret = os.environ.get("ARTIFACT_SIGNING_SECRET", "").strip() or jwt_secret
        raw_hsts = os.environ.get("API_ENABLE_HSTS", "1" if env_name == "production" else "0")
        raw_json_logs = os.environ.get(
            "LOG_FORMAT_JSON", "1" if env_name == "production" else "0"
        )
        return cls(
            source_url=os.getenv("MANAGED_SOURCE_URL", ""),
            environment=env_name,
            database_url=(
                os.environ.get("DATABASE_URL", "").strip()
                or core_settings.DATABASE_URL
                or None
            ),
            db_path=Path(os.environ.get("DB_PATH", str(core_settings.DB_PATH))),
            pgvector_dimensions=int(
                os.environ.get(
                    "PGVECTOR_DIMENSIONS", str(core_settings.PGVECTOR_DIMENSIONS)
                )
            ),
            cors_origins=origins,
            strict_origin_check=os.environ.get("API_STRICT_ORIGIN_CHECK", "1")
            .strip()
            .lower()
            not in {"0", "false", "no", "off"},
            enable_hsts=raw_hsts.strip().lower() in {"1", "true", "yes", "on"},
            trust_proxy_headers=os.environ.get("API_TRUST_PROXY_HEADERS", "0")
            .strip()
            .lower()
            in {"1", "true", "yes", "on"},
            auth_jwks_url=os.environ.get("AUTH_JWKS_URL", "").strip() or None,
            auth_jwt_secret=jwt_secret,
            auth_jwt_audience=os.environ.get("AUTH_JWT_AUDIENCE", "").strip() or None,
            auth_jwt_issuer=os.environ.get("AUTH_JWT_ISSUER", "").strip() or None,
            rate_limit_requests=int(os.environ.get("API_RATE_LIMIT_REQUESTS", "120")),
            rate_limit_window_seconds=int(
                os.environ.get("API_RATE_LIMIT_WINDOW_SECONDS", "60")
            ),
            auth_rate_limit_requests=int(
                os.environ.get("API_AUTH_RATE_LIMIT_REQUESTS", "60")
            ),
            auth_rate_limit_window_seconds=int(
                os.environ.get("API_AUTH_RATE_LIMIT_WINDOW_SECONDS", "60")
            ),
            job_rate_limit_requests=int(
                os.environ.get("API_JOB_RATE_LIMIT_REQUESTS", "20")
            ),
            job_rate_limit_window_seconds=int(
                os.environ.get("API_JOB_RATE_LIMIT_WINDOW_SECONDS", "60")
            ),
            webhook_rate_limit_requests=int(
                os.environ.get("API_WEBHOOK_RATE_LIMIT_REQUESTS", "120")
            ),
            webhook_rate_limit_window_seconds=int(
                os.environ.get("API_WEBHOOK_RATE_LIMIT_WINDOW_SECONDS", "60")
            ),
            max_csv_upload_bytes=int(
                os.environ.get("API_MAX_CSV_UPLOAD_BYTES", str(5 * 1024 * 1024))
            ),
            billing_webhook_secret=os.environ.get("BILLING_WEBHOOK_SECRET", "").strip()
            or None,
            billing_checkout_base_url=os.environ.get(
                "BILLING_CHECKOUT_BASE_URL", "https://billing.local/checkout"
            ).rstrip("/"),
            billing_portal_base_url=os.environ.get(
                "BILLING_PORTAL_BASE_URL", "https://billing.local/portal"
            ).rstrip("/"),
            enforce_credits=os.environ.get("API_ENFORCE_CREDITS", "1")
            .strip()
            .lower()
            not in {"0", "false", "no", "off"},
            artifact_url_ttl_s=max(
                60, min(86400, int(os.environ.get("API_ARTIFACT_URL_TTL_S", "900")))
            ),
            artifact_signing_secret=signing_secret,
            redis_url=(
                os.environ.get("REDIS_URL", "").strip()
                or core_settings.REDIS_URL
                or None
            ),
            arq_queue_name=(
                os.environ.get("ARQ_QUEUE_NAME", core_settings.ARQ_QUEUE_NAME).strip()
                or core_settings.ARQ_QUEUE_NAME
            ),
            sse_timeout_s=float(os.environ.get("API_SSE_TIMEOUT_S", "300.0")),
            sentry_dsn=os.environ.get("SENTRY_DSN", "").strip() or None,
            sentry_traces_sample_rate=float(
                os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0.0") or 0.0
            ),
            json_logs=raw_json_logs.strip().lower() in {"1", "true", "yes", "on"},
        )

from __future__ import annotations

import json
import logging
import os
import threading
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

_SAFE_COUNT_KEYS = frozenset(
    {
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "llm_input_tokens",
        "llm_output_tokens",
        "prompt_tokens",
        "completion_tokens",
    }
)
_SECRET_SUBSTRINGS = (
    "authorization",
    "cookie",
    "password",
    "passwd",
    "secret",
    "api_key",
    "apikey",
    "x-api-key",
    "bearer",
    "private_key",
)
_STRUCTURED_ATTRS = (
    "event",
    "service",
    "environment",
    "request_id",
    "workspace_id",
    "job_id",
    "job_type",
    "stage",
    "status",
    "method",
    "path",
    "status_code",
    "latency_ms",
    "token_cost_usd",
    "llm_cost_usd",
    "llm_input_tokens",
    "llm_output_tokens",
    "credits_reserved",
    "credits_consumed",
    "client_ip",
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.strip().lower().replace("_", "-")
    if lowered.replace("-", "_") in _SAFE_COUNT_KEYS:
        return False
    if lowered == "token" or lowered.endswith("-token"):
        return True
    return any(part in lowered or part.replace("_", "-") in lowered for part in _SECRET_SUBSTRINGS)


def redact_sensitive(value: Any, *, key_hint: str = "") -> Any:
    """Recursively mask credentials, secrets, and tokens while preserving metrics."""
    if key_hint and _is_sensitive_key(key_hint):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {
            str(k): redact_sensitive(v, key_hint=str(k))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_sensitive(item) for item in value]
    return value


class StructuredJsonFormatter(logging.Formatter):
    """Render Python LogRecords as single-line JSON for log aggregators."""

    def __init__(self, *, service: str = "lead-brain", environment: str = "development") -> None:
        super().__init__()
        self._service = service
        self._environment = environment

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "service": getattr(record, "service", self._service),
            "environment": getattr(record, "environment", self._environment),
            "message": record.getMessage(),
        }
        for attr in _STRUCTURED_ATTRS:
            if hasattr(record, attr):
                val = getattr(record, attr)
                if val is not None:
                    payload[attr] = redact_sensitive(val, key_hint=attr)

        extra_fields = getattr(record, "structured_fields", None)
        if isinstance(extra_fields, dict):
            for key, val in extra_fields.items():
                if val is not None:
                    payload[str(key)] = redact_sensitive(val, key_hint=str(key))

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_structured_logging(
    *,
    service: str = "lead-brain",
    level: Optional[str] = None,
    json_logs: Optional[bool] = None,
    environment: Optional[str] = None,
) -> None:
    """Configure root/app loggers with JSON output in SaaS/container mode."""
    resolved_env = (environment or os.environ.get("ENVIRONMENT", "development")).strip() or "development"
    resolved_level = (level or os.environ.get("LOG_LEVEL", "INFO")).strip().upper() or "INFO"
    if json_logs is None:
        raw_json = os.environ.get("LOG_FORMAT_JSON", "1" if resolved_env == "production" else "0")
        json_logs = raw_json.strip().lower() in {"1", "true", "yes", "on"}

    root = logging.getLogger("lead")
    root.setLevel(getattr(logging, resolved_level, logging.INFO))
    if not root.handlers:
        handler = logging.StreamHandler()
        root.addHandler(handler)
    else:
        handler = root.handlers[0]

    if json_logs:
        handler.setFormatter(StructuredJsonFormatter(service=service, environment=resolved_env))
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
        )
    root.propagate = False


def log_structured(
    logger: logging.Logger,
    level: int,
    message: str,
    *,
    event: Optional[str] = None,
    **fields: Any,
) -> None:
    """Emit a log message carrying clean, redacted structured metadata."""
    extra_dict: dict[str, Any] = {}
    if event:
        extra_dict["event"] = event
    extra_dict["structured_fields"] = redact_sensitive(fields)
    logger.log(level, message, extra=extra_dict)


@dataclass(frozen=True)
class SentryConfig:
    dsn: str
    service_name: str
    environment: str = "development"
    traces_sample_rate: float = 0.0
    release: Optional[str] = None
    sdk_active: bool = False
    extra_tags: dict[str, str] = field(default_factory=dict)


_SENTRY_LOCK = threading.Lock()
_SENTRY_CONFIG: Optional[SentryConfig] = None
_SENTRY_TEST_HOOK: Optional[Callable[[dict[str, Any]], None]] = None


def set_sentry_test_hook(hook: Optional[Callable[[dict[str, Any]], None]]) -> None:
    """Register an in-process capture hook for offline verification tests."""
    global _SENTRY_TEST_HOOK
    with _SENTRY_LOCK:
        _SENTRY_TEST_HOOK = hook


def get_sentry_config() -> Optional[SentryConfig]:
    with _SENTRY_LOCK:
        return _SENTRY_CONFIG


def init_sentry(
    *,
    dsn: Optional[str] = None,
    service_name: str = "lead-brain",
    environment: Optional[str] = None,
    traces_sample_rate: Optional[float] = None,
    release: Optional[str] = None,
) -> Optional[SentryConfig]:
    """Initialize Sentry SDK (if installed) for error & performance capture."""
    global _SENTRY_CONFIG
    resolved_dsn = (dsn if dsn is not None else os.environ.get("SENTRY_DSN", "")).strip()
    if not resolved_dsn:
        with _SENTRY_LOCK:
            _SENTRY_CONFIG = None
        return None

    resolved_env = (
        environment or os.environ.get("SENTRY_ENVIRONMENT") or os.environ.get("ENVIRONMENT", "development")
    ).strip() or "development"
    rate = (
        traces_sample_rate
        if traces_sample_rate is not None
        else float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0.0") or 0.0)
    )
    resolved_release = (release or os.environ.get("APP_RELEASE", "")).strip() or None

    sdk_active = False
    try:
        import sentry_sdk  # type: ignore

        def _before_send(event: dict[str, Any], hint: Any) -> dict[str, Any]:
            del hint
            return redact_sensitive(event)

        sentry_sdk.init(
            dsn=resolved_dsn,
            environment=resolved_env,
            traces_sample_rate=max(0.0, min(1.0, float(rate))),
            release=resolved_release,
            send_default_pii=False,
            before_send=_before_send,
        )
        sentry_sdk.set_tag("service", service_name)
        sdk_active = True
    except ImportError:
        sdk_active = False

    cfg = SentryConfig(
        dsn=resolved_dsn,
        service_name=service_name,
        environment=resolved_env,
        traces_sample_rate=max(0.0, min(1.0, float(rate))),
        release=resolved_release,
        sdk_active=sdk_active,
        extra_tags={"service": service_name},
    )
    with _SENTRY_LOCK:
        _SENTRY_CONFIG = cfg
    return cfg


def capture_exception(
    exc: BaseException,
    *,
    level: str = "error",
    tags: Optional[dict[str, Any]] = None,
    extra: Optional[dict[str, Any]] = None,
) -> Optional[str]:
    """Capture an exception into Sentry SDK or the registered test hook."""
    with _SENTRY_LOCK:
        cfg = _SENTRY_CONFIG
        hook = _SENTRY_TEST_HOOK

    if cfg is None and hook is None:
        return None

    event_id = uuid.uuid4().hex
    clean_tags = {
        **(cfg.extra_tags if cfg else {}),
        **{str(k): str(v) for k, v in (tags or {}).items() if v is not None},
    }
    clean_extra = redact_sensitive(extra or {})
    tb_frames = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
    event_payload: dict[str, Any] = {
        "event_id": event_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "platform": "python",
        "level": level,
        "environment": cfg.environment if cfg else "test",
        "release": cfg.release if cfg else None,
        "tags": clean_tags,
        "extra": clean_extra,
        "exception": {
            "values": [
                {
                    "type": type(exc).__name__,
                    "value": str(exc),
                    "stacktrace": {
                        "frames": [
                            {
                                "filename": frame.filename,
                                "function": frame.name,
                                "lineno": frame.lineno,
                            }
                            for frame in tb_frames
                        ]
                    },
                }
            ]
        },
    }

    if hook is not None:
        hook(event_payload)
        return event_id

    if cfg is not None and cfg.sdk_active:
        try:
            import sentry_sdk  # type: ignore

            with sentry_sdk.push_scope() as scope:
                for k, v in clean_tags.items():
                    scope.set_tag(k, v)
                for k, v in clean_extra.items():
                    scope.set_extra(k, v)
                scope.level = level
                return sentry_sdk.capture_exception(exc) or event_id
        except Exception:
            return event_id

    return event_id

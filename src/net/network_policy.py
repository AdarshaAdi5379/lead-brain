from __future__ import annotations

"""Operator-controlled network profiles and strict upstream proxy policy."""

import ipaddress
import os
from base64 import b64encode
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit


class NetworkMode(str, Enum):
    BUILT_IN_EGRESS = "built_in_egress"
    AUTHORIZED_UPSTREAM = "authorized_upstream"
    DISABLED_UPSTREAM = "disabled_upstream"


class UpstreamTrustPolicy(str, Enum):
    DISABLED = "disabled"
    PINNED_IP = "pinned_ip"


class NetworkConfigError(ValueError):
    """Raised when network or proxy configuration is invalid or insecure."""


def _parse_int(env: Mapping[str, str], key: str, default: int, *, minimum: int = 1, maximum: Optional[int] = None) -> int:
    raw = env.get(key)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise NetworkConfigError(f"Invalid integer for {key}") from exc
    if value < minimum or (maximum is not None and value > maximum):
        raise NetworkConfigError(f"Out-of-range value for {key}")
    return value


def _parse_float(env: Mapping[str, str], key: str, default: float, *, minimum: float = 0.01, maximum: Optional[float] = None) -> float:
    raw = env.get(key)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
    except ValueError as exc:
        raise NetworkConfigError(f"Invalid float for {key}") from exc
    if value < minimum or (maximum is not None and value > maximum):
        raise NetworkConfigError(f"Out-of-range value for {key}")
    return value


def _parse_bool(env: Mapping[str, str], key: str, default: bool = False) -> bool:
    raw = env.get(key)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class EgressLimits:
    """Hard bounds enforced by the built-in egress gateway."""

    max_connections: int = 64
    max_host_connections: int = 8
    header_timeout_s: float = 5.0
    connect_timeout_s: float = 5.0
    idle_timeout_s: float = 15.0
    connection_timeout_s: float = 60.0
    max_connection_bytes: int = 16_000_000
    max_aggregate_bytes: int = 536_870_912
    pool_max_idle: int = 16
    pool_max_per_host: int = 2
    pool_idle_ttl_s: float = 10.0
    shutdown_grace_s: float = 5.0

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "EgressLimits":
        source = os.environ if env is None else env
        return cls(
            max_connections=_parse_int(source, "CRAWLER_EGRESS_MAX_CONNECTIONS", 64, minimum=1, maximum=1024),
            max_host_connections=_parse_int(source, "CRAWLER_EGRESS_MAX_HOST_CONNECTIONS", 8, minimum=1, maximum=128),
            header_timeout_s=_parse_float(source, "CRAWLER_EGRESS_HEADER_TIMEOUT_S", 5.0, minimum=0.1, maximum=60.0),
            connect_timeout_s=_parse_float(source, "CRAWLER_EGRESS_CONNECT_TIMEOUT_S", 5.0, minimum=0.1, maximum=60.0),
            idle_timeout_s=_parse_float(source, "CRAWLER_EGRESS_IDLE_TIMEOUT_S", 15.0, minimum=0.1, maximum=300.0),
            connection_timeout_s=_parse_float(source, "CRAWLER_EGRESS_CONNECTION_TIMEOUT_S", 60.0, minimum=0.1, maximum=600.0),
            max_connection_bytes=_parse_int(source, "CRAWLER_EGRESS_MAX_CONNECTION_BYTES", 16_000_000, minimum=1024),
            max_aggregate_bytes=_parse_int(source, "CRAWLER_EGRESS_MAX_AGGREGATE_BYTES", 536_870_912, minimum=1024),
            pool_max_idle=_parse_int(source, "CRAWLER_EGRESS_POOL_MAX_IDLE", 16, minimum=0, maximum=256),
            pool_max_per_host=_parse_int(source, "CRAWLER_EGRESS_POOL_MAX_PER_HOST", 2, minimum=0, maximum=32),
            pool_idle_ttl_s=_parse_float(source, "CRAWLER_EGRESS_POOL_IDLE_TTL_S", 10.0, minimum=0.1, maximum=120.0),
            shutdown_grace_s=_parse_float(source, "CRAWLER_EGRESS_SHUTDOWN_GRACE_S", 5.0, minimum=0.1, maximum=60.0),
        )


@dataclass(frozen=True)
class UpstreamProxyConfig:
    """Operator-configured upstream proxy with isolated credentials."""

    scheme: str
    host: str
    port: int
    policy: UpstreamTrustPolicy = UpstreamTrustPolicy.PINNED_IP
    _username: Optional[str] = field(default=None, repr=False)
    _password: Optional[str] = field(default=None, repr=False)

    @property
    def has_credentials(self) -> bool:
        return self._username is not None or self._password is not None

    def basic_auth_header(self) -> Optional[str]:
        if not self.has_credentials:
            return None
        user = self._username or ""
        pwd = self._password or ""
        if "\r" in user or "\n" in user or "\r" in pwd or "\n" in pwd or ":" in user:
            raise NetworkConfigError("Invalid upstream proxy credential characters")
        token = b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
        return f"Basic {token}"

    def redacted_summary(self) -> dict[str, Any]:
        """Return safe status without exposing upstream hosts or credentials."""
        return {
            "configured": True,
            "scheme": self.scheme,
            "policy": self.policy.value,
            "has_credentials": self.has_credentials,
        }

    @classmethod
    def from_raw(
        cls,
        raw_url: str,
        *,
        username: Optional[str] = None,
        password: Optional[str] = None,
        policy: UpstreamTrustPolicy = UpstreamTrustPolicy.PINNED_IP,
    ) -> "UpstreamProxyConfig":
        cleaned = (raw_url or "").strip()
        if not cleaned:
            raise NetworkConfigError("Upstream proxy URL is required")
        try:
            parts = urlsplit(cleaned)
        except ValueError as exc:
            raise NetworkConfigError("Malformed upstream proxy URL") from exc
        scheme = (parts.scheme or "").lower()
        if scheme not in {"http", "https"}:
            raise NetworkConfigError("Upstream proxy must use http or https scheme")
        if parts.query or parts.fragment or (parts.path not in {"", "/"}):
            raise NetworkConfigError("Upstream proxy URL must not include path, query, or fragment")
        host = (parts.hostname or "").strip().rstrip(".")
        if not host:
            raise NetworkConfigError("Upstream proxy URL missing host")
        try:
            port = parts.port
        except ValueError as exc:
            raise NetworkConfigError("Upstream proxy URL has invalid port") from exc
        if port is None or port <= 0 or port > 65535:
            raise NetworkConfigError("Upstream proxy URL requires a valid explicit port")
        if ":" in host:
            try:
                ipaddress.ip_address(host)
            except ValueError as exc:
                raise NetworkConfigError("Malformed upstream proxy IPv6 host") from exc
        resolved_user = username if username is not None else parts.username
        resolved_pass = password if password is not None else parts.password
        return cls(
            scheme=scheme,
            host=host,
            port=port,
            policy=policy,
            _username=resolved_user,
            _password=resolved_pass,
        )


def _normalize_mode(raw: str) -> NetworkMode:
    cleaned = (raw or "").strip().lower()
    if cleaned in {"", "built_in_egress", "built_in", "builtin", "default"}:
        return NetworkMode.BUILT_IN_EGRESS
    if cleaned in {"authorized_upstream", "upstream"}:
        return NetworkMode.AUTHORIZED_UPSTREAM
    if cleaned in {"disabled_upstream", "no_upstream"}:
        return NetworkMode.DISABLED_UPSTREAM
    raise NetworkConfigError(f"Unsupported network mode: {raw}")


@dataclass(frozen=True)
class NetworkProfile:
    """Resolved, fail-closed egress network profile for Lead-Brain."""

    mode: NetworkMode
    limits: EgressLimits
    upstream: Optional[UpstreamProxyConfig] = None
    upstream_acknowledged: bool = False

    @property
    def upstream_enabled(self) -> bool:
        return (
            self.mode == NetworkMode.AUTHORIZED_UPSTREAM
            and self.upstream is not None
            and self.upstream_acknowledged
            and self.upstream.policy == UpstreamTrustPolicy.PINNED_IP
        )

    def public_health(self) -> dict[str, Any]:
        """Sanitized profile summary safe for logs and health RPC responses."""
        return {
            "network_mode": self.mode.value,
            "upstream_configured": self.upstream is not None,
            "upstream_enabled": self.upstream_enabled,
            "upstream_policy": self.upstream.policy.value if self.upstream else UpstreamTrustPolicy.DISABLED.value,
        }

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "NetworkProfile":
        source = os.environ if env is None else env
        mode = _normalize_mode(source.get("CRAWLER_NETWORK_MODE", "built_in_egress"))
        limits = EgressLimits.from_env(source)

        raw_upstream = (source.get("CRAWLER_UPSTREAM_PROXY_URL") or "").strip()
        raw_policy = (source.get("CRAWLER_UPSTREAM_PROXY_POLICY") or "disabled").strip().lower()
        acknowledged = _parse_bool(source, "CRAWLER_UPSTREAM_PROXY_ACKNOWLEDGED", False)
        username = source.get("CRAWLER_UPSTREAM_PROXY_USERNAME")
        password = source.get("CRAWLER_UPSTREAM_PROXY_PASSWORD")
        if username == "":
            username = None
        if password == "":
            password = None

        if mode == NetworkMode.DISABLED_UPSTREAM:
            if raw_upstream:
                raise NetworkConfigError(
                    "Upstream proxy URL is prohibited when CRAWLER_NETWORK_MODE=disabled_upstream"
                )
            return cls(mode=mode, limits=limits, upstream=None, upstream_acknowledged=False)

        if mode == NetworkMode.BUILT_IN_EGRESS:
            return cls(mode=mode, limits=limits, upstream=None, upstream_acknowledged=False)

        # AUTHORIZED_UPSTREAM: strict fail-closed validation.
        if not raw_upstream:
            raise NetworkConfigError(
                "CRAWLER_UPSTREAM_PROXY_URL is required when CRAWLER_NETWORK_MODE=authorized_upstream"
            )
        if raw_policy == "delegate_dns":
            raise NetworkConfigError(
                "Unpinned upstream DNS delegation (delegate_dns) is disabled because it cannot preserve "
                "destination IP verification or DNS-rebinding protection"
            )
        if raw_policy != UpstreamTrustPolicy.PINNED_IP.value:
            raise NetworkConfigError(
                "CRAWLER_UPSTREAM_PROXY_POLICY must be 'pinned_ip' for authorized_upstream"
            )
        if not acknowledged:
            raise NetworkConfigError(
                "CRAWLER_UPSTREAM_PROXY_ACKNOWLEDGED=1 is required to authorize external upstream egress"
            )
        upstream = UpstreamProxyConfig.from_raw(
            raw_upstream,
            username=username,
            password=password,
            policy=UpstreamTrustPolicy.PINNED_IP,
        )
        return cls(
            mode=mode,
            limits=limits,
            upstream=upstream,
            upstream_acknowledged=True,
        )


def validate_local_proxy_url(proxy_url: str) -> str:
    """Ensure crawler transports only connect to a local loopback proxy bridge."""
    cleaned = (proxy_url or "").strip()
    try:
        parts = urlsplit(cleaned)
    except ValueError as exc:
        raise NetworkConfigError("Malformed crawler proxy URL") from exc
    if parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "::1"} or not parts.port:
        raise NetworkConfigError("Crawler proxy must target local loopback http://127.0.0.1:<port>")
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise NetworkConfigError("Crawler loopback proxy URL must not carry credentials or query strings")
    return cleaned

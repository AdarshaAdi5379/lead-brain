from __future__ import annotations

"""Sanitized operational counters and latency telemetry for the egress gateway."""

from dataclasses import dataclass, field
from threading import Lock
from typing import Any


@dataclass
class ProxyMetrics:
    """In-memory gateway counters. Never stores URLs, headers, IPs, or secrets."""

    active_connections: int = 0
    total_connections: int = 0
    connection_successes: int = 0
    connection_failures: int = 0
    request_timeouts: int = 0
    policy_denials: int = 0
    resource_limit_violations: int = 0
    bytes_sent: int = 0
    bytes_received: int = 0
    pool_reused_connections: int = 0
    pool_idle_connections: int = 0
    connect_attempts: int = 0
    total_connect_duration_s: float = 0.0
    total_request_duration_s: float = 0.0
    _lock: Lock = field(default_factory=Lock, repr=False, compare=False)

    def connection_started(self) -> None:
        with self._lock:
            self.active_connections += 1
            self.total_connections += 1

    def connection_finished(self, *, duration_s: float, succeeded: bool) -> None:
        with self._lock:
            self.active_connections = max(0, self.active_connections - 1)
            self.total_request_duration_s += max(0.0, duration_s)
            if succeeded:
                self.connection_successes += 1
            else:
                self.connection_failures += 1

    def record_connect(self, duration_s: float) -> None:
        with self._lock:
            self.connect_attempts += 1
            self.total_connect_duration_s += max(0.0, duration_s)

    def record_timeout(self) -> None:
        with self._lock:
            self.request_timeouts += 1

    def record_policy_denial(self) -> None:
        with self._lock:
            self.policy_denials += 1

    def record_limit_violation(self) -> None:
        with self._lock:
            self.resource_limit_violations += 1

    def record_bytes(self, *, sent: int = 0, received: int = 0) -> None:
        with self._lock:
            if sent > 0:
                self.bytes_sent += sent
            if received > 0:
                self.bytes_received += received

    def record_pool_reuse(self) -> None:
        with self._lock:
            self.pool_reused_connections += 1

    def set_pool_idle(self, count: int) -> None:
        with self._lock:
            self.pool_idle_connections = max(0, count)

    def snapshot(
        self,
        *,
        network_mode: str,
        gateway_available: bool,
        draining: bool,
        max_connections: int,
        aggregate_byte_limit: int,
        upstream_enabled: bool,
    ) -> dict[str, Any]:
        with self._lock:
            completed = self.connection_successes + self.connection_failures
            avg_request_ms = (
                round((self.total_request_duration_s / completed) * 1000.0, 3)
                if completed > 0
                else 0.0
            )
            avg_connect_ms = (
                round((self.total_connect_duration_s / self.connect_attempts) * 1000.0, 3)
                if self.connect_attempts > 0
                else 0.0
            )
            return {
                "ok": gateway_available and not draining,
                "gateway_available": gateway_available,
                "draining": draining,
                "network_mode": network_mode,
                "upstream_enabled": upstream_enabled,
                "active_connections": self.active_connections,
                "max_connections": max_connections,
                "total_connections": self.total_connections,
                "connection_successes": self.connection_successes,
                "connection_failures": self.connection_failures,
                "request_timeouts": self.request_timeouts,
                "policy_denials": self.policy_denials,
                "resource_limit_violations": self.resource_limit_violations,
                "bytes_sent": self.bytes_sent,
                "bytes_received": self.bytes_received,
                "total_transfer_bytes": self.bytes_sent + self.bytes_received,
                "aggregate_byte_limit": aggregate_byte_limit,
                "pool_reused_connections": self.pool_reused_connections,
                "pool_idle_connections": self.pool_idle_connections,
                "avg_request_duration_ms": avg_request_ms,
                "avg_connect_duration_ms": avg_connect_ms,
            }

from __future__ import annotations

"""Bounded transient network recovery: backoff, Retry-After, throttling, circuit breaking."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import os
import time
from typing import Mapping, Optional
from urllib.parse import urlsplit

from src.scraping.engine_contract import FailureKind


def _host_key(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port or (443 if (parts.scheme or "").lower() == "https" else 80)
        return f"{host}:{port}" if host else ""
    except ValueError:
        return ""


def parse_retry_after(
    header_value: Optional[str],
    *,
    now: Optional[float] = None,
    max_seconds: float = 15.0,
) -> Optional[float]:
    """Parse HTTP Retry-After (seconds or HTTP-date), clamped to [0, max_seconds]."""
    raw = (header_value or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return min(max(0.0, float(int(raw))), max_seconds)
    try:
        numeric = float(raw)
        if numeric >= 0:
            return min(numeric, max_seconds)
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    reference = time.time() if now is None else now
    delta = max(0.0, target.timestamp() - reference)
    return min(delta, max_seconds)


async def wait_with_cancellation(
    seconds: float,
    cancellation: Optional[asyncio.Event] = None,
) -> None:
    """Sleep up to ``seconds`` while waking immediately on cancellation."""
    if cancellation is not None and cancellation.is_set():
        raise asyncio.CancelledError()
    if seconds <= 0:
        return
    if cancellation is None:
        await asyncio.sleep(seconds)
        return
    sleep_task = asyncio.create_task(asyncio.sleep(seconds))
    cancel_task = asyncio.create_task(cancellation.wait())
    try:
        done, _ = await asyncio.wait(
            {sleep_task, cancel_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancel_task in done:
            raise asyncio.CancelledError()
    finally:
        for task in (sleep_task, cancel_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(sleep_task, cancel_task, return_exceptions=True)


@dataclass(frozen=True)
class NetworkRecoveryConfig:
    """Configuration for bounded transient retry and per-host politeness."""

    max_retries: int = 2
    backoff_base_s: float = 0.25
    backoff_max_s: float = 4.0
    max_retry_after_s: float = 10.0
    host_min_interval_s: float = 0.0
    circuit_breaker_threshold: int = 5
    circuit_breaker_reset_s: float = 30.0

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "NetworkRecoveryConfig":
        source = os.environ if env is None else env
        retries = int(source.get("CRAWLER_TRANSIENT_MAX_RETRIES", "2") or "2")
        retries = max(0, min(retries, 3))
        threshold = int(source.get("CRAWLER_CIRCUIT_BREAKER_THRESHOLD", "5") or "5")
        return cls(
            max_retries=retries,
            backoff_base_s=max(0.01, float(source.get("CRAWLER_RETRY_BACKOFF_BASE_S", "0.25") or "0.25")),
            backoff_max_s=max(0.05, float(source.get("CRAWLER_RETRY_BACKOFF_MAX_S", "4.0") or "4.0")),
            max_retry_after_s=max(0.1, float(source.get("CRAWLER_MAX_RETRY_AFTER_S", "10.0") or "10.0")),
            host_min_interval_s=max(0.0, float(source.get("CRAWLER_HOST_MIN_INTERVAL_S", "0.0") or "0.0")),
            circuit_breaker_threshold=max(1, threshold),
            circuit_breaker_reset_s=max(1.0, float(source.get("CRAWLER_CIRCUIT_BREAKER_RESET_S", "30.0") or "30.0")),
        )


class HostThrottle:
    """Per-host minimum interval and Retry-After cooldown tracker."""

    def __init__(self, *, min_interval_s: float = 0.0, max_retry_after_s: float = 10.0) -> None:
        self.min_interval_s = max(0.0, float(min_interval_s))
        self.max_retry_after_s = max(0.0, float(max_retry_after_s))
        self._next_allowed: dict[str, float] = {}
        self._lock = asyncio.Lock()

    def record_retry_after(self, url: str, delay_s: float) -> None:
        host = _host_key(url)
        if not host or delay_s <= 0:
            return
        bounded = min(delay_s, self.max_retry_after_s)
        target = time.monotonic() + bounded
        current = self._next_allowed.get(host, 0.0)
        if target > current:
            self._next_allowed[host] = target

    async def acquire(
        self,
        url: str,
        *,
        deadline_s: Optional[float] = None,
        cancellation: Optional[asyncio.Event] = None,
    ) -> bool:
        host = _host_key(url)
        if not host:
            return True
        wait_s = 0.0
        async with self._lock:
            now = time.monotonic()
            allowed_at = self._next_allowed.get(host, 0.0)
            wait_s = max(0.0, allowed_at - now)
            if deadline_s is not None and wait_s >= deadline_s:
                return False
            self._next_allowed[host] = max(now, allowed_at) + self.min_interval_s
        if wait_s > 0:
            await wait_with_cancellation(wait_s, cancellation)
        return True


class HostCircuitBreaker:
    """Trips after consecutive transient failures on a host; never triggers on 401/403."""

    def __init__(self, *, threshold: int = 5, reset_s: float = 30.0) -> None:
        self.threshold = max(1, int(threshold))
        self.reset_s = max(0.1, float(reset_s))
        self._failures: dict[str, int] = {}
        self._opened_until: dict[str, float] = {}

    def allow(self, url: str) -> bool:
        host = _host_key(url)
        if not host:
            return True
        until = self._opened_until.get(host)
        if until is None:
            return True
        if time.monotonic() >= until:
            # Half-open probe allowed once.
            self._opened_until.pop(host, None)
            self._failures[host] = max(0, self.threshold - 1)
            return True
        return False

    def record_success(self, url: str) -> None:
        host = _host_key(url)
        if not host:
            return
        self._failures.pop(host, None)
        self._opened_until.pop(host, None)

    def record_transient_failure(self, url: str) -> bool:
        host = _host_key(url)
        if not host:
            return False
        count = self._failures.get(host, 0) + 1
        self._failures[host] = count
        if count >= self.threshold:
            self._opened_until[host] = time.monotonic() + self.reset_s
            return True
        return False


def is_retryable_failure(failure: Optional[FailureKind]) -> bool:
    """Only explicit transient network/gateway errors may be retried."""
    return failure == FailureKind.TRANSIENT


def compute_backoff_delay(
    attempt: int,
    *,
    config: NetworkRecoveryConfig,
    retry_after_header: Optional[str] = None,
) -> float:
    """Compute bounded exponential backoff respecting Retry-After when present."""
    exp_delay = min(config.backoff_max_s, config.backoff_base_s * (2 ** max(0, attempt)))
    retry_after = parse_retry_after(retry_after_header, max_seconds=config.max_retry_after_s)
    if retry_after is not None:
        return max(exp_delay, retry_after)
    return exp_delay

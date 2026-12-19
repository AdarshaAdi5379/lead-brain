from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Mapping, Optional, Protocol


class FailureKind(str, Enum):
    POLICY_DENIED = "policy_denied"
    UNAVAILABLE = "unavailable"
    UNSUPPORTED = "unsupported"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    ACCESS_DENIED = "access_denied"
    TRANSIENT = "transient"
    FETCH_FAILED = "fetch_failed"
    LIMIT_EXCEEDED = "limit_exceeded"
    MALFORMED = "malformed_response"


@dataclass(frozen=True)
class CrawlRequest:
    url: str
    timeout_s: float = 45.0
    max_response_bytes: int = 4_000_000
    max_decompressed_bytes: int = 4_000_000
    max_html_chars: int = 800_000
    connect_timeout_s: float = 5.0
    read_timeout_s: float = 10.0
    max_redirects: int = 8
    render_required: bool = False
    screenshot_required: bool = False
    screenshot_path: Optional[str] = None
    purpose: str = "homepage"
    cancellation: Optional[asyncio.Event] = field(default=None, compare=False)
    network_policy: str = "public_http"
    proxy: Optional[Mapping[str, str]] = None
    required_capabilities: frozenset[str] = frozenset()
    engine: Optional[str] = None
    if_none_match: Optional[str] = None
    if_modified_since: Optional[str] = None
    deterministic_interaction: bool = False


@dataclass(frozen=True)
class CrawlResponse:
    requested_url: str
    final_url: Optional[str]
    http_status: Optional[int]
    html: Optional[str]
    content: Optional[str]
    redirects: Optional[tuple[str, ...]]
    content_type: Optional[str]
    fetched_at: Optional[datetime]
    engine: str
    engine_version: Optional[str]
    response_bytes: Optional[int]
    duration_s: float
    screenshot_refs: tuple[str, ...] = ()
    failure: Optional[FailureKind] = None
    error: Optional[str] = None
    partial: bool = False
    provenance: Mapping[str, str] = field(default_factory=dict)
    headers: Optional[Mapping[str, str]] = None
    cookies: Optional[tuple[dict, ...]] = None
    downloaded_bytes: Optional[int] = None
    decompressed_bytes: Optional[int] = None
    markdown: Optional[str] = None

    @property
    def success(self) -> bool:
        return self.failure is None and self.html is not None


@dataclass(frozen=True)
class EngineHealth:
    engine: str
    available: bool
    capabilities: frozenset[str]
    reason: Optional[str] = None


class CrawlerEngine(Protocol):
    name: str
    capabilities: frozenset[str]

    def health(self) -> EngineHealth: ...

    async def execute(self, request: CrawlRequest) -> CrawlResponse: ...

    async def close(self) -> None: ...

from __future__ import annotations

import asyncio
import base64
import json
import os
from dataclasses import fields
from datetime import datetime
from pathlib import Path
from typing import Any

from src.scraping.browser_fetch import ScreenshotResult
from src.scraping.engine_contract import CrawlRequest, CrawlResponse, EngineHealth, FailureKind

RPC_SOCKET = "/run/crawler/crawler.sock"
MAX_RPC_RESPONSE = 8_000_000


async def _connect(path: str, timeout_s: float):
    """Wait out a socket replacement without replaying a submitted operation."""
    delay = 0.1
    async with asyncio.timeout(min(8.0, timeout_s)):
        while True:
            try:
                return await asyncio.open_unix_connection(path, limit=MAX_RPC_RESPONSE)
            except (FileNotFoundError, ConnectionRefusedError):
                await asyncio.sleep(delay)
                delay = min(0.5, 2 * delay)


async def crawler_rpc(payload: dict[str, Any], *, timeout_s: float = 50.0) -> dict[str, Any]:
    token = os.environ.get("CRAWLER_INTERNAL_TOKEN", "")
    if len(token) < 32:
        raise RuntimeError("CRAWLER_INTERNAL_TOKEN must contain at least 32 characters")
    path = os.environ.get("CRAWLER_RPC_SOCKET", RPC_SOCKET)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    reader, writer = await _connect(path, timeout_s)
    try:
        frame = json.dumps({"token": token, **payload}, separators=(",", ":")).encode() + b"\n"
        if len(frame) > 64_000:
            raise ValueError("Crawler request too large")
        async with asyncio.timeout_at(deadline):
            writer.write(frame)
            await writer.drain()
            line = await reader.readline()
        if not line or len(line) >= MAX_RPC_RESPONSE:
            raise RuntimeError("Crawler response missing or oversized")
        result = json.loads(line)
        if not isinstance(result, dict):
            raise RuntimeError("Malformed crawler response")
        return result
    finally:
        writer.close()
        await writer.wait_closed()


class IsolatedCrawlerEngine:
    name = "isolated"
    capabilities = frozenset({"html", "http", "browser", "javascript", "screenshot", "redirect_validation"})

    def health(self) -> EngineHealth:
        available = len(os.environ.get("CRAWLER_INTERNAL_TOKEN", "")) >= 32 and Path(
            os.environ.get("CRAWLER_RPC_SOCKET", RPC_SOCKET)).is_socket()
        return EngineHealth(self.name, available, self.capabilities,
                            None if available else "Authenticated crawler socket unavailable")

    async def check_health(self) -> None:
        response = await crawler_rpc({"op": "health"}, timeout_s=5)
        self.last_health = response
        if not response.get("ok"):
            raise RuntimeError("Isolated crawler failed preflight; inspect authenticated health engines "
                               "and run python -m src.scraping.sandbox_probe inside the container")
        self.capabilities = frozenset(capability for engine in response.get("engines", [])
                                      if engine.get("available") for capability in engine.get("capabilities", []))

    async def execute(self, request: CrawlRequest) -> CrawlResponse:
        values = {item.name: getattr(request, item.name) for item in fields(request)
                  if item.name not in {"cancellation", "proxy"}}
        values["required_capabilities"] = list(request.required_capabilities)
        values["network_policy"] = "public_http"  # gateway enforces isolated egress
        try:
            response = await crawler_rpc({"op": "fetch", "request": values}, timeout_s=request.timeout_s + 5)
            data = response["result"]
            if data.get("failure"):
                data["failure"] = FailureKind(data["failure"])
            if data.get("fetched_at"):
                data["fetched_at"] = datetime.fromisoformat(data["fetched_at"])
            data["redirects"] = tuple(data["redirects"]) if data.get("redirects") is not None else None
            data["screenshot_refs"] = tuple(data.get("screenshot_refs") or ())
            data["cookies"] = tuple(data["cookies"]) if data.get("cookies") else None
            return CrawlResponse(**data)
        except (OSError, ValueError, KeyError, RuntimeError, asyncio.TimeoutError) as exc:
            return CrawlResponse(request.url, None, None, None, None, None, None, None,
                                 self.name, None, None, 0.0, failure=FailureKind.UNAVAILABLE,
                                 error=f"Isolated crawler unavailable: {type(exc).__name__}")

    async def screenshot(self, url: str, output_path: str, **kwargs: Any) -> ScreenshotResult:
        result = await crawler_rpc({"op": "screenshot", "url": url, "options": kwargs}, timeout_s=30)
        shot = result.get("result") or {}
        encoded = result.get("image")
        if encoded:
            image = base64.b64decode(encoded, validate=True)
            if len(image) > int(os.environ.get("CRAWLER_MAX_SCREENSHOT_BYTES", "3000000")):
                raise RuntimeError("Screenshot byte limit exceeded")
            Path(output_path).write_bytes(image)
        return ScreenshotResult(url=shot.get("url", url), final_url=shot.get("final_url"),
                                width=int(shot.get("width") or 0), height=int(shot.get("height") or 0),
                                full_page=bool(shot.get("full_page")), probe=shot.get("probe") or {},
                                error=shot.get("error"))

    async def close(self) -> None:
        return None


class RemoteCrawl4AIEngine(IsolatedCrawlerEngine):
    name = "crawl4ai"
    capabilities = frozenset({"html", "browser", "javascript", "markdown", "redirect_validation"})

    async def check_health(self) -> None:
        await super().check_health()
        health = await crawler_rpc({"op": "health"}, timeout_s=5)
        if not any(engine["engine"] == self.name and engine["available"] for engine in health.get("engines", [])):
            raise RuntimeError("Crawl4AI engine unavailable; build and start docker-compose.crawl4ai.yml")
        self.capabilities = frozenset(next(engine["capabilities"] for engine in health["engines"] if engine["engine"] == self.name))

    async def execute(self, request: CrawlRequest) -> CrawlResponse:
        from dataclasses import replace
        return await super().execute(replace(request, engine="crawl4ai"))

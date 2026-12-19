"""Deterministic FastAPI + in-process M4 worker harness for Playwright E2E."""

from __future__ import annotations

import asyncio
import io
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, AsyncIterator

import uvicorn
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from api.app import create_app
from api.config import ApiSettings
from api.deps import build_container
from src.discovery.discovery import SeedRow
from src.scraping.browser_fetch import FetchResult, ScreenshotResult
from src.search.config import SearchConfig
from src.search.search_service import SearchService
from src.storage.artifacts import LocalArtifactStore
from src.storage.factory import create_repositories
from workers.config import WorkerSettings
from workers.events import JobEventPublisher
from workers.maintenance import execute_enrich_leads, execute_reindex_workspace
from workers.pipeline import WorkerRuntime, execute_crawl_urls, execute_discover_and_crawl


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (96, 64), (245, 248, 255))
    for x in range(10, 86):
        img.putpixel((x, 16), (15, 23, 42))
        img.putpixel((x, 34), (37, 99, 235))
    img.save(buf, format="PNG")
    return buf.getvalue()


_SAMPLE_PNG = _png_bytes()


class _DeterministicFetcher:
    async def __aenter__(self) -> "_DeterministicFetcher":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def fetch(self, url: str) -> FetchResult:
        html = (
            "<html><head>"
            "<title>Acme E2E Plumbing Austin</title>"
            "</head><body>"
            "<h1>Acme E2E Plumbing Austin</h1>"
            "<p>24/7 emergency plumbing in Austin TX. Call +1-512-555-0188 "
            "or email dispatch@acme-e2e-plumbing.example.com today.</p>"
            "<a href='/contact'>Contact Us</a>"
            "</body></html>"
        )
        return FetchResult(
            url=url,
            final_url=url,
            success=True,
            status=200,
            html=html,
            text="Acme E2E Plumbing Austin Call +1-512-555-0188 dispatch@acme-e2e-plumbing.example.com",
            error=None,
            headers={"X-Powered-By": "WordPress"},
            cookies=[],
        )

    async def screenshot(
        self,
        url: str,
        output_path: str,
        *,
        width: int = 1365,
        height: int = 900,
        max_full_height: int = 12_000,
        timeout_ms: int = 20_000,
    ) -> ScreenshotResult:
        del max_full_height, timeout_ms
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(_SAMPLE_PNG)
        is_mobile = width < 500
        return ScreenshotResult(
            url=url,
            final_url=url,
            width=width,
            height=height,
            full_page=True,
            probe={
                "inner_width": width,
                "inner_height": height,
                "scroll_width": width + (32 if is_mobile else 0),
                "scroll_height": height,
                "horizontal_overflow": is_mobile,
                "cta_count": 0 if is_mobile else 1,
                "tel_links": 1,
                "mailto_links": 1,
                "body_bg": "rgb(255, 255, 255)",
                "broken_images": 1,
                "body_font_px": 14.0,
                "low_contrast_text": 0,
            },
        )


class _InMemoryPubSub:
    def __init__(self) -> None:
        self._queues: dict[str, list[asyncio.Queue[dict[str, Any]]]] = {}

    async def publish(self, channel: str, raw_payload: str) -> None:
        import json

        job_id = channel.split("lead:job_events:", 1)[-1]
        data = json.loads(raw_payload)
        for q in list(self._queues.get(job_id) or []):
            await q.put(data)

    async def subscribe(self, job_id: str) -> AsyncIterator[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._queues.setdefault(job_id, []).append(q)
        try:
            while True:
                item = await asyncio.wait_for(q.get(), timeout=15.0)
                yield item
                if item.get("status") in ("completed", "failed", "canceled"):
                    break
        except asyncio.TimeoutError:
            return
        finally:
            listeners = self._queues.get(job_id) or []
            if q in listeners:
                listeners.remove(q)


def main() -> None:
    tmp = tempfile.TemporaryDirectory(prefix="lead_e2e_")
    root = Path(tmp.name)
    db_path = root / "e2e.sqlite"
    artifacts = LocalArtifactStore(root / "artifacts")
    repos = create_repositories(db_path=db_path)
    pubsub = _InMemoryPubSub()

    api_settings = ApiSettings(
        db_path=db_path,
        auth_jwt_secret=os.environ.get(
            "AUTH_JWT_SECRET", "dev-local-auth-secret-change-in-production-32b"
        ),
        rate_limit_requests=500,
    )
    mirror_events: dict[str, list[dict[str, Any]]] = {}
    worker_settings = WorkerSettings(db_path=db_path, enforce_credits=True)
    runtime = WorkerRuntime(
        settings=worker_settings,
        repositories=repos,
        artifact_store=artifacts,
        publisher=JobEventPublisher(repos.jobs, redis_client=pubsub, mirror_store=mirror_events),
        browser_semaphore=asyncio.Semaphore(2),
        fetcher_factory=lambda: _DeterministicFetcher(),
        url_resolver=lambda _host: ["93.184.216.34"],
        discovery_fn=lambda _q, provider="osm", limit=50: [
            SeedRow(
                url="https://acme-e2e-plumbing.example.com",
                business_name="Acme E2E Plumbing",
                category="plumber",
                city="Austin",
                state="TX",
                latitude=30.2672,
                longitude=-97.7431,
            )
        ][:limit],
        search_factory=lambda _ws_id: SearchService(
            db_path=db_path,
            config=SearchConfig(embedder="hash", vector_store="sqlite"),
        ),
    )

    async def _run_background(ws_id: str, job_id: str, job_type: str, params: dict[str, Any]) -> None:
        await asyncio.sleep(0.05)
        if job_type == "crawl_urls":
            # Ensure E2E discovered seed carries business/lat/lon if coming from direct URLs
            await execute_crawl_urls(runtime, workspace_id=ws_id, job_id=job_id, params=params)
        elif job_type == "discover_and_crawl":
            await execute_discover_and_crawl(runtime, workspace_id=ws_id, job_id=job_id, params=params)
        elif job_type == "enrich_leads":
            await execute_enrich_leads(runtime, workspace_id=ws_id, job_id=job_id, params=params)
        elif job_type == "reindex_workspace":
            await execute_reindex_workspace(runtime, workspace_id=ws_id, job_id=job_id, params=params)

    async def _dispatch(ws_id: str, job_id: str, job_type: str, params: dict[str, Any]) -> None:
        asyncio.create_task(_run_background(ws_id, job_id, job_type, params))

    container = build_container(
        api_settings,
        repositories=repos,
        artifact_store=artifacts,
        job_dispatcher=_dispatch,
        pubsub_subscriber=pubsub.subscribe,
    )
    container.job_events = mirror_events
    app = create_app(container=container, settings=api_settings)
    port = int(os.environ.get("E2E_BACKEND_PORT", "8100"))
    try:
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
    finally:
        tmp.cleanup()


if __name__ == "__main__":
    main()

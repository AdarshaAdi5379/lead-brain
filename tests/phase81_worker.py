"""Real ARQ worker with a test-only policy for one loopback HTTP fixture."""
from __future__ import annotations

import os
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from src.net import limited_http
from src.net.url_guard import resolve_public_target, validate_public_http_url
from src.scraping import browser_fetch, engine_router, focused_crawler
from src.scraping.engine_router import UniversalFetcher
from tests.phase11_worker import WorkerSettings as BaseSettings, startup as base_startup
from workers import pipeline
from src.llm import openai_responses
from src.chat import llm as chat_llm


async def startup(ctx):
    await base_startup(ctx)
    base = os.environ["PHASE81_FIXTURE_URL"].rstrip("/")
    port = urlsplit(base).port

    def policy(url, **kwargs):
        return url if url.startswith(base + "/") else validate_public_http_url(url, **kwargs)

    def target(url):
        return (url, "127.0.0.1", port) if url.startswith(base + "/") else resolve_public_target(url)

    for module in (pipeline, engine_router, focused_crawler, browser_fetch, limited_http):
        module.validate_public_http_url = policy
    limited_http.resolve_public_target = target
    def deny_inference(*args, **kwargs):
        Path(os.environ["PHASE81_INFERENCE_LOG"]).write_text("inference request attempted\n")
        raise AssertionError("AI inference is forbidden in this fixture worker")
    urllib.request.urlopen = deny_inference
    openai_responses.open_inference = deny_inference
    chat_llm.open_inference = deny_inference
    ctx["runtime"].fetcher_factory = lambda: UniversalFetcher(engine="http")


class WorkerSettings(BaseSettings):
    on_startup = startup
    on_shutdown = BaseSettings.on_shutdown
    functions = BaseSettings.functions
    queue_name = BaseSettings.queue_name
    max_tries = BaseSettings.max_tries
    job_timeout = BaseSettings.job_timeout
    poll_delay = BaseSettings.poll_delay
    redis_settings = BaseSettings.redis_settings

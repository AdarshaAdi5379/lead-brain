from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from src.scraping.engine_contract import EngineHealth
from src.scraping.engine_router import UniversalFetcher
from src.scraping.page_cache import PageCache
from src.scraping.remote_engine import IsolatedCrawlerEngine
from tests.test_agent_browser_integration import BASE, actual_rpc


async def _docker_unix_rpc(payload: dict, *, timeout_s: float = 50.0) -> dict:
    code = (
        "import asyncio,json,sys;from src.scraping.remote_engine import crawler_rpc;"
        "print(json.dumps(asyncio.run(crawler_rpc(json.load(sys.stdin), timeout_s=45))))"
    )
    proc = await asyncio.create_subprocess_exec(
        "docker", "exec", "-i", "lead-crawler-1", "python", "-c", code,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(json.dumps(payload).encode()), timeout_s + 5)
    if proc.returncode:
        raise RuntimeError(err.decode())
    return json.loads(out)


@unittest.skipUnless(
    os.environ.get("RUN_PHASE7_ADAPTIVE_TESTS") == "1",
    "Phase 7 real Docker container adaptive tests disabled",
)
class RealPhase7AdaptiveIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                health = asyncio.run(actual_rpc({"op": "health"}))
                if health.get("ok"):
                    return
            except (OSError, RuntimeError, ValueError):
                pass
            time.sleep(0.25)
        raise AssertionError("lead-crawler-1 did not become healthy in time")

    def test_health_exposes_adaptive_profiles_and_adaptive_routing_works_over_isolated_rpc(self) -> None:
        health = asyncio.run(actual_rpc({"op": "health"}))
        self.assertEqual(health.get("adaptive_profiles"), ["fast", "balanced", "deep"])
        self.assertTrue(health.get("egress", {}).get("ok"))

        class _DockerIsolated(IsolatedCrawlerEngine):
            def health(self) -> EngineHealth:
                return EngineHealth("isolated", True, self.capabilities)

        async def _scenario() -> None:
            with patch("src.scraping.remote_engine.crawler_rpc", _docker_unix_rpc), \
                 patch("src.scraping.adaptive_crawler.validate_public_http_url", side_effect=lambda u, **kw: u), \
                 patch("src.scraping.engine_router.validate_public_http_url", side_effect=lambda u, **kw: u), \
                 patch("src.scraping.focused_crawler.validate_public_http_url", side_effect=lambda u, **kw: u):
                fetcher = UniversalFetcher(engine="isolated", adaptive=True, crawl_profile="balanced")
                iso_eng = _DockerIsolated()
                iso_eng.last_health = await _docker_unix_rpc({"op": "health"})
                fetcher.registry._engines["isolated"] = iso_eng
                await fetcher.__aenter__()
                try:
                    with tempfile.TemporaryDirectory(prefix="p7-integ-cache-") as tmp_dir:
                        cache = PageCache(Path(tmp_dir))
                        # 1. Static fixture stays HTTP-only over RPC (no browser!)
                        st = await fetcher.crawl_adaptive(BASE + "/", cache=cache)
                        self.assertTrue(st.home_fetch.success)
                        self.assertEqual(st.trace.engines_used, ("http",))

                        # 2. Retained Phase 5 missed lazy fixture recovered deterministically via bounded scroll (0 LLM calls)
                        lazy = await fetcher.crawl_adaptive(BASE + "/agent/lazy", cache=cache)
                        self.assertTrue(lazy.home_fetch.success)
                        self.assertIn("hello@fixture.test", (lazy.home_fetch.html or "") + (lazy.home_fetch.text or ""))
                        self.assertGreater(lazy.trace.deterministic_interactions, 0)
                        self.assertEqual(lazy.trace.agent_model_calls, 0)

                        # 3. Denial stops immediately without browser escalation
                        denied = await fetcher.crawl_adaptive(BASE + "/agent/denied", cache=cache)
                        self.assertEqual(denied.trace.outcome_quality, "access_denied")
                        self.assertEqual(denied.trace.engines_used, ("http",))
                finally:
                    await fetcher.__aexit__(None, None, None)

        asyncio.run(_scenario())


if __name__ == "__main__":
    unittest.main()

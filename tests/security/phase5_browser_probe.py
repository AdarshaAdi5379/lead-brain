from __future__ import annotations

"""Real installed Browser Use + sandbox crash/cancellation/concurrency probe."""
import asyncio
import json
import sys
import time

sys.path.insert(0, "/app")
from src.scraping.agent_browser import RestrictedBrowserTask
from src.scraping.agent_contract import AgentTask
from src.scraping.engine_adapters import PlaywrightCrawlerEngine
from src.scraping.isolated_service import _proxy_bridge, TransferBudget
from src.scraping.sandbox_probe import verify_sandbox


async def main():
    proxy = await asyncio.start_server(lambda r, w: _proxy_bridge(r, w, TransferBudget(4_000_000)), "127.0.0.1", 8888)
    engine = PlaywrightCrawlerEngine(context_semaphore=asyncio.Semaphore(1))
    evidence = {}
    def task(workspace="probe"):
        return AgentTask("http://fixture.test:18080/agent/contact", "recover_contacts", workspace)
    async def finish(*args):
        return {"decision": {"action": "finish", "target": 0}, "tokens": 1, "model": "scripted_security_fixture"}
    try:
        started = time.monotonic()
        await engine.start()
        evidence["cold_owned_browser_startup_s"] = time.monotonic() - started
        evidence["sandbox"] = await verify_sandbox(engine._fetcher)
        assert evidence["sandbox"]["available"], evidence
        reached = asyncio.Event()
        async def crash(*args):
            await engine._fetcher._browser.close()
            reached.set()
            return await finish()
        broken = await RestrictedBrowserTask(task(), engine._fetcher, crash).run()
        assert reached.is_set() and broken["partial"] and not broken["evidence"], broken
        started = time.monotonic()
        await engine.start()  # Actual disconnected-browser restart, no fake browser.
        evidence["crashed_browser_restart_s"] = time.monotonic() - started
        recovered = await RestrictedBrowserTask(task(), engine._fetcher, finish).run()
        assert recovered["status"] == "completed" and recovered["resource"]["browser_contexts_after"] == 0, recovered
        evidence["crash_failure"] = broken["failure"]
        evidence["recovered"] = recovered["resource"]

        waiting = asyncio.Event()
        async def wait_model(*args):
            waiting.set()
            await asyncio.sleep(60)
        running = asyncio.create_task(RestrictedBrowserTask(task(), engine._fetcher, wait_model).run())
        await asyncio.wait_for(waiting.wait(), 10)
        running.cancel()
        try:
            await running
            raise AssertionError("Cancellation was swallowed")
        except asyncio.CancelledError:
            pass
        assert len(engine._fetcher._browser.contexts) == 0
        evidence["cancel_contexts_after"] = 0
        # A semaphore queues the second task; neither can borrow the other's page.
        concurrent = await asyncio.gather(*(RestrictedBrowserTask(task(w), engine._fetcher, finish).run()
                                          for w in ("workspace-a", "workspace-b")))
        assert [r["workspace_id"] for r in concurrent] == ["workspace-a", "workspace-b"]
        assert all(r["status"] == "completed" for r in concurrent), concurrent
        assert len(engine._fetcher._browser.contexts) == 0
        evidence["concurrent_workspace_results"] = [r["workspace_id"] for r in concurrent]
        async def mark_workspace(*args):
            await engine._fetcher._browser.contexts[0].pages[0].evaluate("localStorage.setItem('fixture_workspace','a')")
            return await finish()
        assert (await RestrictedBrowserTask(task("workspace-a"), engine._fetcher, mark_workspace).run())["status"] == "completed"
        async def check_workspace(*args):
            assert await engine._fetcher._browser.contexts[0].pages[0].evaluate("localStorage.getItem('fixture_workspace')") is None
            return await finish()
        assert (await RestrictedBrowserTask(task("workspace-b"), engine._fetcher, check_workspace).run())["status"] == "completed"
        evidence["workspace_storage_reuse"] = False
        evidence["contexts_final"] = 0
        print("PHASE5_BROWSER_PROBE=" + json.dumps(evidence))
    finally:
        await engine.close()
        proxy.close()
        await proxy.wait_closed()


asyncio.run(main())

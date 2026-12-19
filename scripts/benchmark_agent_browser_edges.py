from __future__ import annotations

"""Supplement the six-fixture benchmark with denied/slow/endless fixtures.

Requires the isolated fixture deployment and a real local model. Never accepts
public target URLs. Test helpers relay real RPC and measure actual cgroup usage.
"""
import asyncio
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.scraping.agent_client import LocalAgentModel, run_agent_task
from tests.test_agent_browser_integration import BASE, actual_rpc, task


async def main():
    rows = []
    for path, timeout in (("/agent/denied", 5), ("/slow", .5), ("/agent/loop", 30)):
        for engine in ("http", "browser", "crawl4ai"):
            started = time.monotonic()
            envelope = await actual_rpc({"op": "fetch", "request": {
                "url": BASE + path, "engine": engine, "timeout_s": timeout,
                "render_required": engine != "http"}})
            result = envelope["result"]
            rows.append({"fixture": path, "engine": engine, "failure": result["failure"],
                         "success": result["failure"] is None, "duration_s": time.monotonic() - started,
                         "encoded_bytes": result.get("downloaded_bytes"),
                         "decoded_bytes": result.get("decompressed_bytes"), **envelope["_measurement"]})
        result = await run_agent_task(task(path, seconds=timeout, actions=2, model_calls=3), docker_container="lead-crawler-1")
        assert not result["publication_eligible"]
        assert result["resource"]["browser_contexts_after"] == 0, result
        if path == "/agent/denied":
            assert result["failure"] == "access_denied", result
        if path == "/slow":
            assert result["failure"] == "timeout", result
        rows.append({"fixture": path, "engine": "browser_use", "status": result["status"],
                     "failure": result["failure"], "actions": result["actions"], **result["resource"]})
    # Exercise the real urllib -> Ollama call, not only a scripted model wait.
    invoked = asyncio.Event()
    model = LocalAgentModel()
    async def real_model(*args, **kwargs):
        invoked.set()
        return await model(*args, **kwargs)
    operation = asyncio.create_task(run_agent_task(task(), model=real_model, docker_container="lead-crawler-1"))
    await asyncio.wait_for(invoked.wait(), 15)
    await asyncio.sleep(.3)
    started = time.monotonic()
    operation.cancel()
    try:
        await operation
        raise AssertionError("Real model task cancellation was swallowed")
    except asyncio.CancelledError:
        pass
    cancellation_seconds = time.monotonic() - started
    assert cancellation_seconds < 3
    recovered = await run_agent_task(task(), docker_container="lead-crawler-1")
    assert recovered["status"] == "completed" and recovered["resource"]["browser_contexts_after"] == 0, recovered
    health = await actual_rpc({"op": "health"})
    assert health["browser_contexts"] == 0, health
    evidence = {"model_control": "real_local_model_no_scripted_decisions", "rows": rows,
                "actual_model_cancellation_s": cancellation_seconds, "actual_model_recovered": True,
                "contexts_after_recovery": health["browser_contexts"],
                "interrupted_provider_token_usage": None}
    Path("/tmp/lead-phase5-benchmark-edges.json").write_text(json.dumps(evidence, indent=2) + "\n")
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    asyncio.run(main())

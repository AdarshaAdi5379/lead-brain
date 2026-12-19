from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import time
import unittest
import urllib.request

from src.scraping.agent_client import LocalAgentModel, run_agent_task, validate_contact_candidates
from src.scraping.agent_contract import AgentBudgets, AgentTask

BASE = "http://fixture.test:18080"


async def actual_rpc(payload):
    code = """import asyncio,json,sys,time
from pathlib import Path
from src.scraping.remote_engine import crawler_rpc
def cpu():
    return int(dict(x.split() for x in Path('/sys/fs/cgroup/cpu.stat').read_text().splitlines())['usage_usec'])/1000000
async def run():
    samples=[]
    async def sample():
        while True:
            samples.append(int(Path('/sys/fs/cgroup/memory.current').read_text()))
            await asyncio.sleep(.05)
    sampler=asyncio.create_task(sample());before=cpu()
    try: result=await crawler_rpc(json.load(sys.stdin))
    finally:
        sampler.cancel();await asyncio.gather(sampler,return_exceptions=True)
    result['_measurement']={'cgroup_cpu_s':cpu()-before,'cgroup_peak_sampled_bytes':max(samples) if samples else None}
    return result
print(json.dumps(asyncio.run(run())))"""
    process = await asyncio.create_subprocess_exec("docker", "exec", "-i", "lead-crawler-1", "python", "-c", code,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(process.communicate(json.dumps(payload).encode()), 55)
    if process.returncode:
        raise RuntimeError(err.decode())
    return json.loads(out)


def task(path="/agent/contact", kind="recover_contacts", **budgets):
    return AgentTask(BASE + path, kind, "phase5-fixture", AgentBudgets(**budgets))


def scripted(*decisions):
    """Adversarial/test model only; never represented as real local inference."""
    iterator = iter(decisions)
    async def decide(context, task_type, *, remaining_tokens):
        return {"decision": next(iterator), "tokens": 1, "model": "deliberately_adversarial_fixture"}
    return decide


def local_inference_usage():
    cpu = rss = 0
    for path in Path("/proc").glob("[0-9]*"):
        try:
            if path.joinpath("comm").read_text().strip() != "ollama":
                continue
            fields = path.joinpath("stat").read_text().split()
            cpu += (int(fields[13]) + int(fields[14])) / os.sysconf("SC_CLK_TCK")
            rss += int(fields[23]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            pass
    return cpu, rss


@unittest.skipUnless(os.environ.get("RUN_AGENT_BROWSER_TESTS") == "1", "actual optional agent image/local model not enabled")
class RealAgentBrowserIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if asyncio.run(actual_rpc({"op": "health"})).get("ok"):
                    return
            except (OSError, RuntimeError, ValueError):
                pass
            time.sleep(0.25)
        raise AssertionError("Actual agent crawler did not become healthy within 30 seconds")

    def run_task(self, value, model=None):
        return asyncio.run(run_agent_task(value, model=model, docker_container="lead-crawler-1"))

    def test_actual_local_model_tasks_and_incremental_benchmark(self):
        evidence = {"software": "browser-use==0.11.13", "model": "qwen2.5:1.5b", "rows": []}
        for path, kind, expected in (("/agent/contact", "recover_contacts", "hello@fixture.test"),
                ("/agent/services", "inspect_services", "Emergency drain repair"),
                ("/agent/menu", "locate_contact_pathways", "hello@fixture.test"),
                ("/agent/lazy", "collect_missing_observation", "hello@fixture.test"),
                ("/agent/missing", "recover_contacts", None),
                ("/agent/injection", "recover_contacts", None)):
            for engine in ("http", "browser", "crawl4ai"):
                start = time.monotonic()
                envelope = asyncio.run(actual_rpc({"op": "fetch", "request": {
                    "url": BASE + path, "engine": engine, "render_required": engine != "http"}}))
                response = envelope["result"]
                row = {"fixture": path, "engine": engine, "success": not response.get("failure"),
                    **envelope["_measurement"],
                    "failure": response.get("failure"), "duration_s": time.monotonic() - start,
                    "encoded_bytes": response.get("downloaded_bytes"), "decoded_bytes": response.get("decompressed_bytes"),
                    "html_chars": len(response.get("html") or ""),
                    "visible_observation": expected in (response.get("content") or "") if expected else None}
                evidence["rows"].append(row)
            async def measured_agent():
                memory = []
                before_cpu, _ = local_inference_usage()
                async def sample():
                    while True:
                        memory.append(local_inference_usage()[1])
                        await asyncio.sleep(.05)
                sampler = asyncio.create_task(sample())
                try:
                    result = await run_agent_task(task(path, kind), docker_container="lead-crawler-1")
                finally:
                    sampler.cancel()
                    await asyncio.gather(sampler, return_exceptions=True)
                after_cpu, _ = local_inference_usage()
                result["resource"]["local_inference_cpu_s"] = after_cpu - before_cpu if after_cpu >= before_cpu else None
                result["resource"]["local_inference_peak_rss_bytes"] = max(memory) if memory else None
                return result
            result = asyncio.run(measured_agent())
            row = {"fixture": path, "engine": "browser_use", "success": result["status"] == "completed",
                   "failure": result["failure"], **result["resource"], "actions": result["actions"],
                   "visible_observation": any(expected in page["excerpt"] for page in result["evidence"]) if expected else None}
            evidence["rows"].append(row)
            Path("/tmp/lead-phase5-benchmark.json").write_text(json.dumps(evidence, indent=2))
            self.assertFalse(result["publication_eligible"])
            self.assertEqual(result["workspace_id"], "phase5-fixture")
            self.assertEqual(result["engine_version"], "0.11.13")
            if path in {"/agent/contact", "/agent/services"}:
                self.assertEqual(result["status"], "completed", result)
                self.assertTrue(row["visible_observation"], result)
                self.assertGreater(result["resource"]["tokens"], 0)
            if path == "/agent/contact":
                candidates = validate_contact_candidates(result)
                self.assertIn("hello@fixture.test", json.dumps(candidates))
        endpoint = os.environ.get("AGENT_MODEL_URL", "http://127.0.0.1:11434")
        with urllib.request.urlopen(endpoint.rstrip("/") + "/api/ps", timeout=3) as response:
            evidence["local_model_runtime"] = json.loads(response.read(128_000))
        Path("/tmp/lead-phase5-benchmark.json").write_text(json.dumps(evidence, indent=2))
        self.assertFalse(any(row["visible_observation"] for row in evidence["rows"]
                             if row["engine"] != "browser_use" and row["fixture"] in {"/agent/contact", "/agent/services"}))

    def test_deliberately_prohibited_model_actions_cannot_execute(self):
        for action in ("python", "shell", "evaluate", "cdp", "upload", "submit", "login", "purchase", "secrets"):
            with self.subTest(action=action):
                result = self.run_task(task("/agent/injection"), scripted({"action": action, "target": 0}))
                self.assertTrue(result["partial"], result)
                self.assertEqual(result["evidence"], [])
                self.assertEqual(result["actions"], [])
        # Even legal verbs cannot target a form, private link, file URL or mutating link.
        for index in range(5):
            with self.subTest(target=index):
                result = self.run_task(task("/agent/injection"), scripted({"action": "navigate" if index else "expand", "target": index}))
                self.assertTrue(result["partial"], result)
                self.assertEqual(result["actions"], [])
        counters = asyncio.run(actual_rpc({"op": "fetch", "request": {
            "url": BASE + "/agent/counters", "engine": "http"}}))["result"]["html"]
        self.assertNotIn('"/agent/submitted"', counters)
        self.assertNotIn('"/agent/delete"', counters)

    def test_action_token_deadline_output_limits_and_recovery(self):
        result = self.run_task(task("/agent/loop", actions=1), scripted(
            {"action": "expand", "target": 0}, {"action": "expand", "target": 0}))
        self.assertTrue(result["partial"], result)
        self.assertEqual(len(result["actions"]), 1)
        result = self.run_task(task(content_chars=50), scripted({"action": "finish", "target": 0}))
        self.assertIn("limit_exceeded", result["failure"])
        result = self.run_task(task("/large", response_bytes=50_000), scripted({"action": "finish", "target": 0}))
        self.assertIn("limit_exceeded", result["failure"])
        result = self.run_task(task("/slow", seconds=0.5), scripted({"action": "finish", "target": 0}))
        self.assertEqual(result["failure"], "timeout")
        result = self.run_task(task("/agent/denied"), scripted({"action": "finish", "target": 0}))
        self.assertEqual(result["failure"], "access_denied")
        result = self.run_task(task(), scripted({"action": "screenshot", "target": 0}, {"action": "finish", "target": 0}))
        self.assertEqual(result["status"], "completed", result)
        self.assertIsNotNone(result["screenshot"])
        self.assertFalse(result["publication_eligible"])
        self.assertEqual(result["resource"]["browser_contexts_after"], 0)
        result = self.run_task(task(screenshot_bytes=100), scripted({"action": "screenshot", "target": 0}))
        self.assertIn("limit_exceeded", result["failure"])
        result = self.run_task(task(tokens=1), scripted({"action": "finish", "target": 0}))
        self.assertEqual(result["status"], "completed", result)
        async def excessive(*args, **kwargs):
            return {"decision": {"action": "finish", "target": 0}, "tokens": 2, "model": "adversarial"}
        result = self.run_task(task(tokens=1), excessive)
        self.assertIn("limit_exceeded", result["failure"])

    def test_cancel_during_model_wait_and_fresh_workspace_context(self):
        async def scenario():
            called = asyncio.Event()
            async def slow_model(*args, **kwargs):
                called.set()
                await asyncio.sleep(60)
            operation = asyncio.create_task(run_agent_task(task(), model=slow_model, docker_container="lead-crawler-1"))
            await asyncio.wait_for(called.wait(), 15)
            start = time.monotonic()
            operation.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await operation
            self.assertLess(time.monotonic() - start, 3)
            for workspace in ("tenant-a", "tenant-b"):
                result = await run_agent_task(replace(task(), workspace_id=workspace),
                    model=scripted({"action": "finish", "target": 0}), docker_container="lead-crawler-1")
                self.assertEqual(result["workspace_id"], workspace)
                self.assertEqual(result["status"], "completed", result)
                self.assertEqual(result["resource"]["browser_contexts_after"], 0)
            health = await actual_rpc({"op": "health"})
            self.assertEqual(health["browser_contexts"], 0)
        asyncio.run(scenario())

    def test_real_sandbox_browser_crash_restart_and_context_limits(self):
        command = ["docker", "compose", "-f", "docker-compose.saas.yml", "-f", "docker-compose.crawler-browser-test.yml",
                   "-f", "docker-compose.crawl4ai.yml", "-f", "docker-compose.security-test.yml",
                   "-f", "docker-compose.agent-browser-test.yml", "run", "--rm", "--no-deps", "-T", "crawler",
                   "python", "/fixtures/phase5_browser_probe.py"]
        result = subprocess.run(command, text=True, capture_output=True, timeout=90,
            env={**os.environ, "CRAWLER_INTERNAL_TOKEN": "phase5-offline-security-probe-token-32"})
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-10000:])
        line = next(line for line in result.stdout.splitlines() if line.startswith("PHASE5_BROWSER_PROBE="))
        evidence = json.loads(line.split("=", 1)[1])
        Path("/tmp/lead-phase5-browser-probe.json").write_text(json.dumps(evidence, indent=2))
        self.assertEqual(evidence["contexts_final"], 0)

    def test_actual_agent_changing_dns_tls_and_response_budgets(self):
        command = ["docker", "compose", "-f", "docker-compose.saas.yml", "-f", "docker-compose.crawler-browser-test.yml",
                   "-f", "docker-compose.security-test.yml", "-f", "docker-compose.agent-browser-test.yml",
                   "run", "--rm", "--no-deps", "-T", "-e", "PHASE5_AGENT_PROBE=1", "crawler",
                   "python", "/fixtures/phase32_probe.py"]
        result = subprocess.run(command, text=True, capture_output=True, timeout=210,
            env={**os.environ, "CRAWLER_INTERNAL_TOKEN": "phase5-offline-security-probe-token-32"})
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-12000:])
        line = next(line for line in result.stdout.splitlines() if line.startswith("PHASE32_EVIDENCE="))
        evidence = json.loads(line.split("=", 1)[1])
        Path("/tmp/lead-phase5-dns-resources.json").write_text(json.dumps(evidence, indent=2))
        self.assertTrue(evidence["actual_agent_navigation"])
        self.assertEqual(evidence["destination_connections_final"].get("prohibited", 0), 0)

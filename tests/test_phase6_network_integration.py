from __future__ import annotations

"""Opt-in real Docker container integration tests for Phase 6 proxy/network controls."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import time
import unittest


def _docker(*args: str, timeout: int = 30) -> str:
    result = subprocess.run(["docker", *args], text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout.strip()


@unittest.skipUnless(
    os.environ.get("RUN_PHASE6_NETWORK_TESTS") == "1",
    "real Phase 6 Docker network integration tests not enabled",
)
class RealPhase6NetworkIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            egress_state = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Status}} {{.State.Health.Status}}", "lead-egress-1"],
                text=True,
                capture_output=True,
            ).stdout.strip()
            crawler_state = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Status}} {{.State.Health.Status}}", "lead-crawler-1"],
                text=True,
                capture_output=True,
            ).stdout.strip()
            if egress_state == "running healthy" and crawler_state == "running healthy":
                return
            time.sleep(0.5)
        raise AssertionError("lead-egress-1 and lead-crawler-1 must be running healthy")

    def test_egress_and_crawler_container_hardening_and_health(self):
        egress_info = _docker(
            "inspect",
            "-f",
            "{{.HostConfig.ReadonlyRootfs}} {{.HostConfig.Memory}} {{.HostConfig.PidsLimit}} "
            "{{json .HostConfig.CapDrop}} {{json .NetworkSettings.Ports}}",
            "lead-egress-1",
        )
        self.assertIn("true 134217728 64", egress_info)
        self.assertIn('"ALL"', egress_info)
        self.assertIn("{}", egress_info)  # Zero published proxy ports

        crawler_env = _docker("inspect", "-f", "{{json .Config.Env}}", "lead-crawler-1")
        self.assertNotIn("CRAWLER_UPSTREAM_PROXY_PASSWORD", crawler_env)
        self.assertNotIn("CRAWLER_UPSTREAM_PROXY_USERNAME", crawler_env)
        self.assertNotIn("CRAWLER_UPSTREAM_PROXY_URL", crawler_env)

        egress_health = json.loads(_docker("exec", "lead-egress-1", "python", "-m", "src.net.egress_gateway", "health"))
        self.assertTrue(egress_health["ok"])
        self.assertEqual(egress_health["network_mode"], "built_in_egress")
        self.assertFalse(egress_health["upstream_enabled"])

        crawler_health_raw = _docker(
            "exec",
            "lead-crawler-1",
            "python",
            "-c",
            "import asyncio,json;from src.scraping.remote_engine import crawler_rpc;"
            "print(json.dumps(asyncio.run(crawler_rpc({'op':'health'}))))",
        )
        crawler_health = json.loads(crawler_health_raw)
        self.assertTrue(crawler_health["ok"])
        self.assertEqual(crawler_health["egress"]["network_mode"], "built_in_egress")

    def test_four_engines_through_real_egress_gateway_and_restart_recovery(self):
        # 1. All 4 engines fetch allowed fixture through the real lead-crawler-1 -> lead-egress-1 path
        for engine in ("http", "browser", "crawl4ai"):
            with self.subTest(engine=engine):
                code = (
                    "import asyncio,json\n"
                    "from src.scraping.remote_engine import crawler_rpc\n"
                    f"r=asyncio.run(crawler_rpc({{'op':'fetch','request':{{'url':'http://fixture.test:18080/','engine':'{engine}','render_required':{engine != 'http'}}}}}))\n"
                    "print(json.dumps(r['result']))"
                )
                payload = json.loads(_docker("exec", "lead-crawler-1", "python", "-c", code))
                self.assertEqual(payload["http_status"], 200, payload)
                self.assertIsNone(payload["failure"], payload)

        # Agent task via authenticated container RPC
        from src.scraping.agent_client import run_agent_task
        from src.scraping.agent_contract import AgentBudgets, AgentTask

        async def finish_model(*args, **kwargs):
            return {"decision": {"action": "finish", "target": 0}, "tokens": 1, "model": "phase6-container-test"}

        agent_res = asyncio.run(
            run_agent_task(
                AgentTask("http://fixture.test:18080/agent/contact", "recover_contacts", "p6-ws", AgentBudgets(seconds=20)),
                model=finish_model,
                docker_container="lead-crawler-1",
            )
        )
        self.assertEqual(agent_res["status"], "completed", agent_res)
        self.assertFalse(agent_res["publication_eligible"])

        # 2. Gateway termination -> structured failure -> gateway restart -> immediate recovery
        _docker("stop", "lead-egress-1", timeout=20)
        try:
            fail_code = (
                "import asyncio,json\n"
                "from src.scraping.remote_engine import crawler_rpc\n"
                "r=asyncio.run(crawler_rpc({'op':'fetch','request':{'url':'http://fixture.test:18080/','engine':'http'}}))\n"
                "print(json.dumps(r['result']))"
            )
            failed_payload = json.loads(_docker("exec", "lead-crawler-1", "python", "-c", fail_code))
            self.assertIsNotNone(failed_payload["failure"], failed_payload)
        finally:
            _docker("start", "lead-egress-1", timeout=20)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                state = _docker("inspect", "-f", "{{.State.Health.Status}}", "lead-egress-1")
                if state == "healthy":
                    break
                time.sleep(0.5)
            self.assertEqual(_docker("inspect", "-f", "{{.State.Health.Status}}", "lead-egress-1"), "healthy")

        recovered_code = (
            "import asyncio,json\n"
            "from src.scraping.remote_engine import crawler_rpc\n"
            "r=asyncio.run(crawler_rpc({'op':'fetch','request':{'url':'http://fixture.test:18080/','engine':'http'}}))\n"
            "print(json.dumps(r['result']))"
        )
        recovered_payload = json.loads(_docker("exec", "lead-crawler-1", "python", "-c", recovered_code))
        self.assertEqual(recovered_payload["http_status"], 200, recovered_payload)
        self.assertIsNone(recovered_payload["failure"])

    def test_inside_container_dns_tls_upstream_and_all_four_engines_probe(self):
        command = [
            "docker",
            "compose",
            "-f",
            "docker-compose.saas.yml",
            "-f",
            "docker-compose.crawler-browser-test.yml",
            "-f",
            "docker-compose.crawl4ai.yml",
            "-f",
            "docker-compose.security-test.yml",
            "-f",
            "docker-compose.crawl4ai-test.yml",
            "-f",
            "docker-compose.agent-browser-test.yml",
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "crawler",
            "python",
            "/fixtures/phase6_network_probe.py",
        ]
        result = subprocess.run(
            command,
            text=True,
            capture_output=True,
            timeout=240,
            env={**os.environ, "CRAWLER_INTERNAL_TOKEN": "phase6-offline-security-probe-token-32"},
        )
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-14000:])
        line = next(l for l in result.stdout.splitlines() if l.startswith("PHASE6_NETWORK_EVIDENCE="))
        evidence = json.loads(line.split("=", 1)[1])
        Path("/tmp/lead-phase6-network-evidence.json").write_text(json.dumps(evidence, indent=2) + "\n")
        self.assertEqual(evidence["destination_connections"].get("prohibited", 0), 0)
        self.assertEqual(evidence["security_checks"]["upstream_prohibited_targets"], 0)
        self.assertTrue(evidence["security_checks"]["tls_hostname_mismatch_rejected"])
        self.assertTrue(evidence["security_checks"]["private_redirect_blocked"])


if __name__ == "__main__":
    unittest.main()

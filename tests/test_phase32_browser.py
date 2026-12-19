from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import unittest


@unittest.skipUnless(os.environ.get("RUN_PHASE32_BROWSER_TESTS") == "1", "real Phase 3.2 security fixture not enabled")
class Phase32BrowserTests(unittest.TestCase):
    def test_dns_rebinding_and_http_https_resource_limits(self):
        command = ["docker", "compose", "-f", "docker-compose.saas.yml", "-f",
                   "docker-compose.crawler-browser-test.yml", "-f", "docker-compose.security-test.yml",
                   "run", "--rm", "--no-deps", "-T", "crawler", "python", "/fixtures/phase32_probe.py"]
        result = subprocess.run(command, text=True, capture_output=True, timeout=210,
                                env={**os.environ, "CRAWLER_INTERNAL_TOKEN": "phase32-offline-fixture-token-32-characters"})
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-12000:])
        line = next(line for line in result.stdout.splitlines() if line.startswith("PHASE32_EVIDENCE="))
        evidence = json.loads(line.split("=", 1)[1])
        self.assertEqual(evidence["destination_connections_final"].get("prohibited", 0), 0)
        Path("/tmp/lead-phase32-evidence.json").write_text(json.dumps(evidence, indent=2))

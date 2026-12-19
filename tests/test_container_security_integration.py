from __future__ import annotations

"""Opt-in real Docker checks. Start the fixture override before enabling."""

import os
from pathlib import Path
import subprocess
import time
import unittest


def _docker(*args: str) -> str:
    result = subprocess.run(["docker", *args], text=True, capture_output=True, timeout=20)
    if result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return result.stdout.strip()


@unittest.skipUnless(os.environ.get("RUN_CRAWLER_CONTAINER_TESTS") == "1",
                     "real Docker crawler fixture not enabled")
class RealCrawlerContainerTests(unittest.TestCase):
    def test_networkless_hardened_crawler(self):
        details = _docker("inspect", "-f",
                          "{{.HostConfig.NetworkMode}} {{.HostConfig.ReadonlyRootfs}} "
                          "{{.HostConfig.Memory}} {{.HostConfig.PidsLimit}} {{json .HostConfig.CapDrop}}",
                          "lead-crawler-1")
        self.assertIn("none true 1610612736 256", details)
        self.assertIn('"ALL"', details)
        output = _docker("exec", "lead-crawler-1", "python", "-c",
                         "import socket; s=socket.socket(); s.settimeout(2); "
                         "\ntry: s.connect(('93.184.216.34',80)); print('UNEXPECTED')"
                         "\nexcept OSError as e: print(e.errno)")
        self.assertEqual(output, "101")  # ENETUNREACH, no public connection made.

    def test_gateway_denies_private_targets(self):
        code = ("import socket\n"
                "for url in ('http://127.0.0.1:5432/','http://2130706433/',"
                "'http://169.254.169.254/','http://postgres:5432/'):\n"
                " s=socket.socket(socket.AF_UNIX);s.connect('/run/egress/gateway.sock');"
                "s.sendall(f'GET {url} HTTP/1.1\\r\\nHost: test\\r\\n\\r\\n'.encode());"
                "print(s.recv(64).split(b'\\r\\n',1)[0].decode());s.close()")
        output = _docker("exec", "lead-egress-1", "python", "-c", code)
        self.assertEqual(output.splitlines(), ["HTTP/1.1 403 Forbidden"] * 4)

    def test_authenticated_fixture_and_bad_token(self):
        code = ("import asyncio,socket\nfrom src.scraping.remote_engine import crawler_rpc\n"
                "r=asyncio.run(crawler_rpc({'op':'fetch','request':"
                "{'url':'http://fixture.test:18080/','purpose':'homepage'}}));"
                "print(r['result']['http_status'],r['result']['failure'])\n"
                "s=socket.socket(socket.AF_UNIX);s.connect('/run/crawler/crawler.sock');"
                "s.sendall(b'{\"token\":\"wrong\",\"op\":\"health\"}\\n');"
                "print(s.recv(100).decode().strip());s.close()")
        output = _docker("exec", "lead-crawler-1", "python", "-c", code)
        self.assertEqual(output.splitlines(), ['200 None', '{"error":"unauthorized"}'])


@unittest.skipUnless(os.environ.get("RUN_CRAWLER_BROWSER_TESTS") == "1",
                     "real sandboxed Chromium fixture not enabled")
class RealSandboxedBrowserTests(unittest.TestCase):
    def test_real_browser_security_runtime(self):
        environment = {**os.environ, "CRAWLER_INTERNAL_TOKEN": "phase31-testing-only-token-not-production"}
        command = ["docker", "compose", "-f", "docker-compose.saas.yml", "-f",
                   "docker-compose.crawler-browser-test.yml", "run", "--rm", "--no-deps", "-T",
                   "crawler", "python", "-"]
        result = subprocess.run(command, input=Path("tests/browser_security_probe.py").read_text(),
                                text=True, capture_output=True, timeout=180, env=environment)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('"direct_network_denial"', result.stdout)

    def test_browser_fetches_fixture_under_production_security_options(self):
        state = ""
        for _ in range(20):
            state = _docker("inspect", "-f", "{{.State.Status}} {{.State.Health.Status}}", "lead-crawler-1")
            if state == "running healthy":
                break
            time.sleep(1)
        self.assertEqual(state, "running healthy", "sandboxed Chromium must start and pass health")
        code = ("import asyncio\nfrom src.scraping.remote_engine import crawler_rpc\n"
                "r=asyncio.run(crawler_rpc({'op':'fetch','request':"
                "{'url':'http://fixture.test:18080/','purpose':'homepage','render_required':True,'engine':'browser'}}));"
                "print(r['result']['engine'],r['result']['http_status'],r['result']['failure'])")
        output = _docker("exec", "lead-crawler-1", "python", "-c", code)
        self.assertEqual(output, "browser 200 None")

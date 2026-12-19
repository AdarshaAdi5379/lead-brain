from __future__ import annotations

import csv
import io
import http.cookiejar
import json
import os
from pathlib import Path
import subprocess
import time
import unittest
import urllib.error
import urllib.request


@unittest.skipUnless(os.getenv("RUN_SELFHOST_FIXTURE") == "1",
                     "requires a disposable installation with the crawler fixture override")
class SelfHostIntegration(unittest.TestCase):
    def setUp(self):
        config = Path(".selfhost/config")
        self.assertEqual(config.stat().st_mode & 0o077, 0)
        self.settings = dict(line.split("=", 1) for line in config.read_text().splitlines() if "=" in line)
        self.origin = f"http://127.0.0.1:{int(self.settings['WEB_PORT'])}"
        self.client = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )

    def request(self, path, body=None):
        request = urllib.request.Request(
            self.origin + path, None if body is None else json.dumps(body).encode(),
            {"Content-Type": "application/json", "Origin": self.origin},
        )
        with self.client.open(request, timeout=20) as response:
            return response.read()

    def api(self, path, body=None):
        response = json.loads(self.request("/api/backend" + path, body))
        self.assertTrue(response["success"], response.get("error"))
        return response["data"]

    def test_private_services(self):
        project = self.settings["COMPOSE_PROJECT_NAME"]
        for service in ("web", "api", "postgres", "redis", "worker", "crawler", "egress"):
            with self.subTest(service=service):
                result = subprocess.check_output([
                    "docker", "inspect", "--format", "{{json .HostConfig}}", f"{project}-{service}-1"
                ])
                host = json.loads(result)
                if service == "web":
                    self.assertEqual(host["PortBindings"], {"3000/tcp": [
                        {"HostIp": "127.0.0.1", "HostPort": self.settings["WEB_PORT"]}
                    ]})
                else:
                    self.assertFalse(host["PortBindings"])
                if service == "crawler":
                    self.assertEqual(host["NetworkMode"], "none")
                    self.assertTrue(host["ReadonlyRootfs"])

    def test_owner_crawl_search_and_export(self):
        credentials = {"email": "owner@leadbrain.local", "password": "wrong"}
        with self.assertRaises(urllib.error.HTTPError) as failure:
            self.request("/api/auth/session", credentials)
        failure.exception.close()
        self.assertEqual(failure.exception.code, 401)
        with self.assertRaises(urllib.error.HTTPError) as missing_origin:
            self.client.open(urllib.request.Request(self.origin + "/api/auth/session", data=b"{}"), timeout=10)
        missing_origin.exception.close()
        self.assertEqual(missing_origin.exception.code, 403)
        credentials["password"] = self.settings["SELF_HOST_PASSWORD"]
        self.request("/api/auth/session", credentials)
        self.assertTrue(self.request("/app").lower().startswith(b"<!doctype html>"))
        self.assertEqual(self.api("/me")["email"], credentials["email"])
        job = self.api("/jobs/crawl", {"urls": ["http://fixture.test:18080/"], "max_pages_per_site": 1})
        self.wait_for_job(job)
        self.wait_for_job(self.api("/jobs/reindex", {"rebuild": True, "refresh_scores": True}))
        self.assertIn("hello@fixture.test", [lead["email"] for lead in self.api("/leads")])
        hits = self.api("/search", {"query": "fixture", "mode": "hybrid", "top_k": 5})
        self.assertIn("fixture.test", json.dumps(hits))
        export = self.api("/leads/export", {})
        content = self.request("/api/backend" + export["api_download_path"]).decode()
        row = next(r for r in csv.DictReader(io.StringIO(content)) if r["email"] == "hello@fixture.test")
        self.assertEqual(row["score"], row["final_score"])
        self.assertTrue(row["contactability_score"])
        self.assertEqual(int(row["score"]), next(
            lead["score"] for lead in self.api("/leads") if lead["email"] == row["email"]
        ))

    def wait_for_job(self, job):
        for _ in range(60):
            result = self.api("/jobs/" + job["id"])
            if result["status"] in {"completed", "failed", "canceled"}:
                break
            time.sleep(1)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["failed_items"], 0)

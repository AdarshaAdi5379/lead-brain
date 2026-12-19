"""Offline API tests. TASK_TEST_DATABASE_URL opts into a migrated disposable database."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from api.app import create_app
from api.config import ApiSettings
from api.deps import build_container, _default_job_dispatcher
from src import settings
from tests.test_api_m3 import _JWT_SECRET, _make_jwt
from workers.dispatcher import JOB_TASK_MAP

BASE = "/api/v1/tasks"
SOURCE = dict(type="business", category="barber", location="Austin", country="US")
SPEC = dict(version=1, type="lead_finder", sources=[SOURCE], outputs=["leads"],
            completion={"target_records": 5})


def auth():
    name = str(uuid4())
    return {"Authorization": "Bearer " + _make_jwt(name, name + "@example.org")}


class TaskTests(unittest.TestCase):
    db = None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.calls = []
        config = ApiSettings(db_path=Path(tmp.name) / "test.db", database_url=self.db,
                             auth_jwt_secret=_JWT_SECRET, job_rate_limit_requests=100)
        self.enterContext(patch.object(settings, "DATABASE_URL", ""))
        self.container = build_container(config, job_dispatcher=lambda *args: self.calls.append(args))
        self.client = TestClient(create_app(container=self.container, settings=config))
        self.addCleanup(self.client.close)
        if self.db:
            self.addCleanup(self.container.repositories.engine.dispose)
        self.owner = auth()
        self.enterContext(patch.object(settings, "ENRICHMENT_SEARCH_ENABLED", True))

    def post(self, spec, suffix=""):
        return self.client.post(BASE + suffix, json=spec, headers=self.owner)

    def test_creation_and_isolation(self):
        self.assertEqual(self.client.get(BASE).status_code, 401)
        preview = self.post(SPEC, "/validate").json()["data"]
        self.assertEqual(preview["ai"], {"mode": "disabled"})
        self.assertEqual(self.calls, [])
        result = self.post(SPEC)
        if not self.db:
            self.assertEqual(result.status_code, 409)
            self.assertFalse(self.calls)
            return
        self.assertEqual(result.status_code, 202, result.text)
        task = result.json()["data"]
        self.assertEqual(task["spec"], preview)
        ws, job, kind, params = self.calls[0]
        self.assertEqual(job, task["id"])
        self.assertEqual(JOB_TASK_MAP[kind], "discover_and_crawl_job")
        self.assertEqual((params["mode"], params["limit"], params["crawl_profile"]), ("new_website", 5, "fast"))
        self.assertNotIn("task_spec", params)
        repo = self.container.repositories.jobs
        self.assertEqual(repo.get_job(ws, job)["task_spec"], preview)
        old = repo.create_job(ws, job_type="crawl_urls", params={"urls": []})
        other = auth()
        url = BASE + "/" + job
        self.assertEqual(self.client.get(url, headers=other).status_code, 404)
        self.assertEqual(self.client.get(BASE, headers=other).json()["data"], [])
        self.assertEqual(self.client.get(BASE + "/" + str(old["id"]), headers=self.owner).status_code, 404)
        self.assertEqual(self.client.get(BASE + "?limit=1", headers=self.owner).json()["data"], [task])
        repo.update_job_progress(ws, job, status="failed", error="private-diagnostic")
        for path in (url, BASE, "/api/v1/jobs/" + job):
            reply = self.client.get(path, headers=self.owner)
            self.assertIn("failed", reply.text)
            for key in ("private-diagnostic", "params_json", "max_llm_cost_usd", "plan_tier", "_screen"):
                self.assertNotIn(key, reply.text)
        self.assertTrue(repo.list_events(ws, job))

    def test_invalid_and_unavailable(self):
        caps = self.client.get(BASE + "/capabilities", headers=self.owner).json()["data"]
        self.assertEqual([k for k, v in caps["types"].items() if v], ["lead_finder", "crawl", "extract", "research"] if self.db else [])
        for change in [
            dict(sources=[dict(SOURCE, category="nul\x00")]), dict(version=True), dict(version=2), dict(type="unknown"), dict(ai={"mode": "optional"}),
            dict(sources=[]), dict(sources=[dict(SOURCE, provider_key="secret-value")]),
            dict(sources=[dict(SOURCE, new_percent=1)]), dict(sources=[dict(SOURCE, category=" ")]),
            dict(sources=[dict(type="url", url="http://127.0.0.1/secret-value")]),
            dict(outputs=["raw"]), dict(scope={"max_depth": 2}), dict(execution={"max_pages": 10}),
            dict(completion={"target_records": 0}), dict(completion={"target_records": "5"}),
            dict(extraction={"fields": [{"name": "id", "type": "text"}] * 2}),
            dict(workspace_id="secret-value"), dict(_screen={"token": "secret-value"}),
            *(dict(type=name) for name, enabled in caps["types"].items() if name != "lead_finder"),
        ]:
            with self.subTest(change=change):
                response = self.post({**SPEC, **change})
                self.assertEqual(response.status_code, 422, response.text)
                self.assertNotIn("secret-value", response.text)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.client.get(BASE, headers=self.owner).json()["data"], [])

    def test_capabilities(self):
        with patch.object(settings, "ENRICHMENT_SEARCH_ENABLED", False):
            self.assertEqual(self.post(SPEC).status_code, 422)
            general = dict(SPEC, sources=[dict(SOURCE, mode="general")],
                           completion=dict(target_records=2, on_shortfall="finish_partial"))
            self.assertEqual(self.post(general, "/validate").status_code, 200)
        self.container.job_dispatcher = _default_job_dispatcher
        self.assertEqual(self.post(SPEC).status_code, 503 if self.db else 409)
        self.assertEqual(self.calls, [])


@unittest.skipUnless(os.getenv("TASK_TEST_DATABASE_URL"), "requires disposable PostgreSQL")
class PostgresTaskTests(TaskTests):
    db = os.getenv("TASK_TEST_DATABASE_URL")

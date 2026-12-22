"""Run only against a migrated, disposable PostgreSQL database."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import unittest
from uuid import uuid4
from unittest.mock import patch

from sqlalchemy import text

from src.tasks.workflows import allocate, sweep
from tests import test_universal_tasks as tasks

ROOT = "/api/v1/workflows"
SETTINGS = "/api/v1/task-settings"
SPEC = dict(version=1, type="crawl", sources=[dict(type="url", url="https://example.org/")],
            completion=dict(target_records=2), outputs=["raw"])


@unittest.skipUnless(os.getenv("TASK_TEST_DATABASE_URL"), "disposable PostgreSQL required")
class WorkflowTests(unittest.TestCase):
    db = os.getenv("TASK_TEST_DATABASE_URL")

    def setUp(self):
        tasks.TaskTests.setUp(self)
        self.engine = self.container.repositories.engine
        self.client.headers.update(self.owner)

    def create(self):
        r = self.client.post(ROOT, json=dict(name="Monitor", spec=SPEC, minutes=60))
        self.assertEqual(200, r.status_code, r.text)
        return r.json()["data"]["id"]

    def test_duplicate_manual_and_workspace_boundary(self):
        fid = self.create()
        url = f"{ROOT}/{fid}/run"
        body = dict(request_id=str(uuid4()))
        first = self.client.post(url, json=body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["data"], self.client.post(url, json=body).json()["data"])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual([], self.client.get("/api/v1/jobs?lead_jobs_only=true").json()["data"])
        self.assertEqual(len(self.client.get("/api/v1/jobs").json()["data"]), 1)
        self.assertEqual(409, self.client.post(url, json=dict(request_id=str(uuid4()))).status_code)
        self.assertEqual(404, self.client.post(url, json=body, headers=tasks.auth()).status_code)
        self.assertEqual([], self.client.get(ROOT, headers=tasks.auth()).json()["data"])

    def test_missed_slots_concurrent_recovery_and_changes(self):
        fid = self.create()
        def due():
            with self.engine.begin() as db:
                return db.scalar(text("""UPDATE workflows SET due=now()-interval '3 hours'
                    WHERE id=:f RETURNING workspace_id"""), dict(f=fid))
        ws = due()
        def race(_):
            return allocate(self.engine, ws, fid)
        for expected in ("baseline", "unchanged", "changed"):
            with ThreadPoolExecutor(2) as pool:
                jobs = list(filter(None, pool.map(race, range(2))))
            self.assertEqual(len(jobs), 1)
            with self.engine.begin() as db:
                db.execute(text("UPDATE jobs SET status='completed' WHERE id=:j"),dict(j=jobs[0].job_id))
                db.execute(text("""
                    WITH item AS (
                        INSERT INTO crawl_frontier(workspace_id,job_id,url,depth,source,status)
                        VALUES (:w,:j,'https://example.org/',0,'{}','done') RETURNING *
                    )
                    INSERT INTO documents(item_id,workspace_id,job_id,final_url,status,
                                          content_hash,size_bytes,freshness,engine)
                    SELECT id,workspace_id,job_id,url,'retrieved',:hash,1,'{}','http' FROM item
                """), dict(w=ws, j=jobs[0].job_id, hash="b" if expected == "changed" else "a"))
            sweep(self.engine)
            flow = self.client.get(ROOT).json()["data"][0]
            self.assertEqual(flow["runs"][0]["change"], expected)
            if expected != "changed":
                due()
        self.assertEqual(len(flow["runs"]), 3)
        self.assertIsNone(allocate(self.engine, ws, fid))

    def test_settings_enforced_on_subsequent_execution(self):
        fid = self.create()
        prefs = dict(pages=1, allow_ai=False, history_days=30)
        self.assertEqual(200,self.client.patch(SETTINGS,json=prefs).status_code)
        self.assertFalse(self.client.get(SETTINGS).json()["data"]["config"]["allow_ai"])
        self.assertEqual(422,self.client.post(tasks.BASE+"/validate",json=dict(
            SPEC,execution=dict(max_pages=2))).status_code)
        response = self.client.post(f"{ROOT}/{fid}/run",json=dict(request_id=str(uuid4())))
        self.assertEqual(response.status_code,200,response.text)
        job = self.client.get(tasks.BASE+"/"+response.json()["data"]["id"]).json()["data"]
        self.assertEqual(1,job["total_items"])
        self.assertEqual(422,self.client.post(ROOT,json=dict(name="Geo",spec=tasks.SPEC,minutes=60)).status_code)

    def test_partial_update_keeps_workspace_restrictions(self):
        initial = dict(access="offline", ai_daily=0, allow_ai=False, pages=2)
        self.assertEqual(self.client.patch(SETTINGS, json=initial).status_code, 200)
        response = self.client.patch(SETTINGS, json=dict(history_days=7))
        self.assertEqual(response.status_code, 200)
        for key, value in initial.items():
            self.assertEqual(response.json()["data"][key], value)
        self.assertEqual(self.client.post(ROOT, json=dict(name="Blocked", spec=SPEC)).status_code, 422)

    def test_reservation_failure_rolls_back_job(self):
        fid = self.create()
        from workers.credits import InsufficientCreditsError
        ws = self.client.get(ROOT).json()["data"][0]["workspace_id"]
        with patch("src.tasks.workflows.managed.enabled", return_value=True), patch(
                "src.tasks.workflows.reserve_job_credits", side_effect=InsufficientCreditsError("test")):
            with self.assertRaises(InsufficientCreditsError):
                allocate(self.engine, ws, fid, request_id=uuid4())
        self.assertEqual([], self.client.get(tasks.BASE).json()["data"])
        self.assertEqual([], self.client.get(ROOT).json()["data"][0]["runs"])

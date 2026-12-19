"""Offline documents through the authenticated API, worker, artifacts and PostgreSQL."""
from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from fastapi.testclient import TestClient
from sqlalchemy import text

from api.app import create_app
from api.config import ApiSettings
from api.deps import build_container
from src.datasets.exports import cell, md
from src.extraction.parser import parse_document
from src.storage.artifacts import LocalArtifactStore
from src.tasks.contracts import ExtractionSchema
from tests.test_universal_tasks import auth, BASE, _JWT_SECRET
from workers.pipeline import WorkerRuntime
from workers.universal import execute_acquire_documents

DATA = "/api/v1/datasets"
URL = "https://example.org/"
NAME = dict(name="name", type="string", required=True)


def pdf():
    stream = b"BT /F1 12 Tf 40 700 Td (Reference: FT42) Tj ET"
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Contents 4 0 R "
               b"/Resources << /Font << /F1 5 0 R >> >> >>",
               b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    body = b"%PDF-1.4\n"
    xref = b"xref\n0 6\n0000000000 65535 f \n"
    for i, obj in enumerate(objects, 1):
        xref += b"%010d 00000 n \n" % len(body)
        body += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    return body + xref + b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % len(body)


class ParserTests(unittest.TestCase):
    def test_structured(self):
        for mime, body in [("text/csv", b"name,count\nPen,3\n"), ("application/json", b'[{"name":"Pen","count":3}]')]:
            schema = ExtractionSchema(fields=[NAME, dict(name="count", type="integer", minimum=4)])
            result = parse_document(schema, dict(media_type=mime, final_url=URL), body)[0]
            self.assertEqual(result["issues"], {"count": "invalid"})
            self.assertEqual(result["data"]["name"], "Pen")

    def test_markup_and_formula(self):
        for value in (" =1+1", "@SUM(A1)", "\ufeff+cmd", "-2+2", "＝1"):
            self.assertTrue(cell(value).startswith("'"))
        self.assertNotIn("<", md("<img src=x>"))
        self.assertNotIn("](", md("[link](javascript:alert(1))"))

    def test_xml_and_repeated_selectors(self):
        for mime, mode, path, rule in [
            ("application/xml", "xpath", "//row", dict(type="xpath", selector="./name/text()")),
            ("text/html", "css", "row", dict(type="css", selector="name"))]:
            schema = ExtractionSchema(rows=mode, row_path=path, fields=[dict(NAME, extractors=[rule])])
            result = parse_document(schema, dict(media_type=mime, final_url=URL),
                                    b"<root><row><name>A</name></row><row><name>B</name></row></root>")
            self.assertEqual([r["data"]["name"] for r in result], ["A", "B"])

    def test_mixed_metadata_and_jsonld(self):
        schema = ExtractionSchema(fields=[
            dict(NAME, extractors=[dict(type="jsonld", path="name")]),
            dict(name="site", type="string", extractors=[dict(type="metadata", path="title")])])
        body = b'<title>A</title><script type="application/ld+json">{"@type":"Product","name":"B"}</script>'
        records = parse_document(schema, dict(media_type="text/html", final_url=URL), body)
        self.assertEqual(records[0]["data"], dict(name="B", site="A"))
        with self.assertRaises(ValueError):
            parse_document(schema, dict(media_type="text/html", final_url=URL), b"x" * 4_000_001)

    def test_invalid_schema(self):
        for schema in [dict(rows="css", row_path="["), dict(identity=["unknown"]), dict(version=2),
                       dict(fields=[dict(NAME, minimum=4)])]:
            with self.assertRaises(ValueError):
                ExtractionSchema(**schema)


@unittest.skipUnless(os.getenv("TASK_TEST_DATABASE_URL"), "disposable PostgreSQL required")
class DatasetTests(unittest.TestCase):
    def setUp(self):
        cfg = ApiSettings(database_url=os.environ["TASK_TEST_DATABASE_URL"], auth_jwt_secret=_JWT_SECRET)
        self.calls = []
        self.container = build_container(cfg, artifact_store=LocalArtifactStore(Path(self.enterContext(
            tempfile.TemporaryDirectory()))), job_dispatcher=lambda *args: self.calls.append(args))
        self.addCleanup(self.container.repositories.engine.dispose)
        self.client = TestClient(create_app(container=self.container, settings=cfg))
        self.addCleanup(self.client.close)
        self.owner, self.other = auth(), auth()

    def get(self, path):
        response = self.client.get(path, headers=self.owner)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["data"]

    def run_task(self, schema, body=None, mime="text/html", stored=None, interrupt=False, rendered=None):
        source = dict(type="stored", job_id=stored) if stored else dict(type="url", url=URL)
        self.spec = dict(version=1, type="extract", sources=[source], outputs=["json"], extraction=schema,
                         completion=dict(target_records=10, on_shortfall="finish_partial"))
        result = self.client.post(BASE, headers=self.owner, json=self.spec)
        self.assertEqual(result.status_code, 202, result.text)
        ws, job, _, params = self.calls[-1]
        runtime = WorkerRuntime.from_settings(repositories=self.container.repositories,
                                              artifact_store=self.container.artifact_store)

        async def hop(payload, **kwargs):
            self.assertFalse(stored)
            data = b"User-agent: *\nAllow: /" if payload["url"].endswith("/robots.txt") else body
            return dict(status=200, rendered=base64.b64encode(rendered) if rendered else None,
                        headers={"content-type": mime}, agent="Lead-Brain",
                        data=base64.b64encode(data), bytes=len(data))

        with patch("src.scraping.document_acquisition.crawler_rpc", side_effect=hop) as rpc:
            def execute():
                return asyncio.run(execute_acquire_documents(runtime, workspace_id=ws, job_id=job, params=params))

            if interrupt:
                emit = runtime.publisher.emit

                async def stop_after_commit(*args, **kwargs):
                    if kwargs["stage"] == "extraction":
                        raise InterruptedError
                    return await emit(*args, **kwargs)

                with patch.object(runtime.publisher, "emit", side_effect=stop_after_commit):
                    with self.assertRaises(InterruptedError):
                        execute()
                with self.container.repositories.engine.begin() as db:
                    db.execute(text("UPDATE jobs SET discovery_lease_expires_at=now() WHERE id=:id"), dict(id=job))
                rpc.reset_mock()
                with patch("workers.universal.parse_document") as parse:
                    outcome = execute()
                    parse.assert_not_called()
                rpc.assert_not_called()
            else:
                outcome = execute()
            if stored:
                rpc.assert_not_called()
        result = self.get(BASE + "/" + job)
        self.assertEqual(outcome["status"], "completed", result)
        self.progress = result["progress"]
        return DATA + "/" + self.progress["dataset_id"]

    def test_rendered_snapshot_and_stored_replay(self):
        schema = dict(fields=[dict(NAME, extractors=[dict(type="metadata", path="title")])])
        original = b'<div id="root"></div>'
        rendered = b'<title>Rendered title</title><body>Rendered page</body>'
        path = self.run_task(schema, original, rendered=rendered)
        job = self.calls[-1][1]
        doc = self.get(BASE + "/" + job + "/documents")[0]
        self.assertEqual(doc["content_hash"], hashlib.sha256(original).hexdigest())
        self.assertEqual(doc["rendered"]["content_hash"], hashlib.sha256(rendered).hexdigest())
        for dataset in (path, self.run_task(schema, stored=job)):
            record = self.get(dataset + "/records")["records"][0]
            self.assertEqual(record["data"]["name"], "Rendered title")
            self.assertEqual(record["evidence"]["name"][0]["representation"], "rendered")

    def test_provider_cooldown_pause_and_fencing(self):
        from src.storage.acquisition import Acquisition, LostLease
        from unittest.mock import AsyncMock
        spec = dict(version=1, type="crawl", outputs=["raw"], sources=[
            dict(type="maps", category="books", location="Austin", country="US")])
        result = self.client.post(BASE, headers=self.owner, json=spec)
        self.assertEqual(result.status_code, 202, result.text)
        ws, job, _, params = self.calls[-1]
        path = BASE + "/" + job
        repos = self.container.repositories
        runtime = WorkerRuntime.from_settings(repositories=repos, artifact_store=self.container.artifact_store)
        enqueue = AsyncMock()
        with patch.object(runtime, "continuation_enqueuer", enqueue), patch("workers.universal.resolve",
                return_value=([], "osm", [dict(provider="osm", status="timeout")])):
            asyncio.run(execute_acquire_documents(runtime, workspace_id=ws, job_id=job, params=params))
        self.assertGreaterEqual(enqueue.await_args.kwargs["defer_s"], 60)
        self.assertEqual(self.get(path)["progress"]["reason"], "cooldown")
        self.assertEqual(self.client.post(path+"/pause", headers=self.other).status_code, 404)
        self.assertEqual(self.client.post(path+"/pause", headers=self.owner).status_code, 200)
        self.assertEqual(self.client.post(path+"/resume?round=0", headers=self.owner).status_code, 409)
        self.assertEqual(self.client.post(path+"/resume?round=1", headers=self.owner).status_code, 200)
        with self.assertRaises(LostLease), Acquisition(repos.engine, ws, job).transaction(claim=True):
            pass
        self.assertEqual(self.client.post(path+"/cancel", headers=self.owner).status_code, 200)

    def test_conflict_decision_and_export(self):
        body = b'<script type="application/ld+json">[{"@type":"Product","name":"A","price":1},' \
               b'{"@type":"Product","name":"A","price":2}]</script>'
        schema = dict(rows="jsonld", row_path="Product", identity=["name"],
                      fields=[NAME, dict(name="price", type="integer")])
        self.run_task(schema, body)
        first = self.calls[-1][1]
        spec = dict(self.spec, sources=[dict(type="stored", job_id=first)], completion=dict(target_records=3))
        result = self.client.post(BASE, headers=self.owner, json=spec)
        self.assertEqual(result.status_code, 202, result.text)
        ws, job, _, params = self.calls[-1]
        path = BASE + "/" + job
        runtime = WorkerRuntime.from_settings(repositories=self.container.repositories,
                                              artifact_store=self.container.artifact_store)
        def run():
            asyncio.run(execute_acquire_documents(runtime, workspace_id=ws, job_id=job, params=params))
        run()
        self.assertEqual(self.get(path)["progress"]["reason"], "conflicting_evidence")
        self.assertEqual(self.client.post(path+"/keep_conflicts?round=0", headers=self.owner).status_code, 200)
        run()
        self.assertEqual(self.get(path)["progress"]["reason"], "frontier_exhausted")
        self.assertEqual(self.client.post(path+"/accept?round=0", headers=self.owner).status_code, 409)
        accepted = self.client.post(path+"/accept?round=1", headers=self.owner).json()["data"]
        rows = self.client.get(accepted["progress"]["exports"]["json"], headers=self.owner).json()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["issues"]["price"], "conflicting")

    def test_document_reconciliation(self):
        from workers.tasks import _reconcile_once
        from workers.credits import reserve_job_credits
        from src.storage.acquisition import Acquisition, LostLease
        self.run_task(dict(fields=[dict(NAME, extractors=[dict(type="metadata", path="title")])]),
                      b"<title>One</title>")
        ws = self.calls[-1][0]
        repos = self.container.repositories
        repos.workspaces.record_credit_delta(ws, delta=5, reason="fixture")
        job = str(repos.jobs.create_job(ws, job_type="acquire_documents",
                                       params={"document_reservation": 2}, total_items=2)["id"])
        with self.assertRaises(LostLease), Acquisition(repos.engine, ws, job).transaction(claim=True):
            pass
        reserve_job_credits(repos.workspaces, ws, job, count=2)
        with Acquisition(repos.engine, ws, job).transaction(claim=True) as (_, row, state):
            row.processed_items = 1
            row.status = "completed"
        runtime = WorkerRuntime.from_settings(repositories=repos, artifact_store=self.container.artifact_store)
        _reconcile_once(runtime)
        _reconcile_once(runtime)
        with repos.engine.connect() as db:
            self.assertEqual(db.execute(text("SELECT count(*),sum(delta) FROM credit_ledger WHERE job_id=:j"),
                                        dict(j=job)).one(), (2, -1))

    def test_products_versions_and_exports(self):
        body = b'''<script type="application/ld+json">[
        {"@type":"Product","name":"=2+2","offers":{"price":"12"}},
        {"@type":"Product","name":"=2+2","offers":{"price":"12"}},
        {"@type":"Product","name":"Pen","offers":{"price":"3"}}]</script>'''
        schema = dict(rows="jsonld", row_path="Product", identity=["name"], fields=[
            NAME, dict(name="price", type="currency", extractors=[dict(type="jsonld", path="offers.price")])])
        path = self.run_task(schema, body, interrupt=True)
        self.assertEqual(self.progress["valid"], 2)
        ws, job, *_ = self.calls[-1]
        self.assertEqual(self.get(DATA)[0]["id"], job)
        page = self.get(path + "/records?sort=price&limit=1")
        row = page["records"][0]
        self.assertEqual(row["data"], {"name": "Pen", "price": 3})
        obs = row["evidence"]["price"][0]
        self.assertEqual(obs["document_id"], page["sources"][0]["item_id"])
        self.assertEqual(obs["locator"], "offers.price")
        self.assertEqual(page["sources"][0]["content_hash"], hashlib.sha256(body).hexdigest())
        self.assertEqual(self.get(path+"/records?field=name&value=Pen")["records"], [row])
        self.assertEqual(self.get(path+"/records?sort=price&offset=1")["records"][0]["data"]["price"], 12)
        for suffix in ("", "/records", "/export?format=raw"):
            self.assertEqual(self.client.get(path+suffix, headers=self.other).status_code, 404)

        def download(fmt):
            response = self.client.get(path+"/export?format="+fmt, headers=self.owner)
            self.assertEqual(response.headers["x-content-type-options"], "nosniff")
            return response.content

        self.assertEqual(list(csv.reader(io.StringIO(download("csv").decode())))[1][0], "'=2+2")
        self.assertEqual(json.loads(download("json")), [json.loads(line) for line in download("jsonl").splitlines()])
        self.assertIn(b"Pen", download("markdown"))
        self.assertIn(hashlib.sha256(body).hexdigest().encode(), download("report"))
        with zipfile.ZipFile(io.BytesIO(download("raw"))) as archive:
            self.assertEqual(archive.read(archive.namelist()[0]), body)
        self.assertEqual(self.run_task(dict(schema, dataset_id=job, fields=[NAME]), stored=job), path)
        self.assertEqual([v["version"] for v in self.get(path)], [2, 1])
        self.assertNotIn("price", self.get(path+"/records")["records"][0]["data"])
        self.assertIn("price", self.get(path+"/records?version=1")["records"][0]["data"])
        self.assertEqual(self.client.post(BASE, headers=self.other, json=self.spec).status_code, 404)
        denied = dict(self.spec, sources=[dict(type="url", url=URL)])
        self.assertEqual(self.client.post(BASE, headers=self.other, json=denied).status_code, 404)
        with self.container.repositories.engine.connect() as db:
            self.assertEqual(db.scalar(text("SELECT count(*) FROM leads WHERE workspace_id=:ws"), {"ws":ws}), 0)

    def test_article_table_pdf(self):
        path = self.run_task(dict(fields=[
            dict(name="title", type="string"), dict(name="author", type="string"),
            dict(name="heading", type="string", extractors=[dict(type="css", selector="h1")]),
            dict(name="body", type="text", extractors=[dict(type="xpath", selector="//p/text()")])]),
            b"<title>Article</title><meta name='author' content='Ada'><h1>Intro</h1><p>Hello</p>")
        self.assertEqual(self.get(path+"/records")["records"][0]["data"],
                         dict(title="Article", author="Ada", heading="Intro", body="Hello"))
        path = self.run_task(dict(rows="table", identity=["name"], fields=[NAME, dict(name="qty", type="integer")]),
            b"<table><tr><th>name</th><th>qty</th></tr><tr><td>A</td><td>1</td></tr>"
            b"<tr><td>A</td><td>2</td></tr><tr><td>B</td></tr></table>")
        rows = self.get(path+"/records")["records"]
        self.assertEqual([r["issues"]["qty"] for r in rows], ["conflicting", "missing"])
        self.assertEqual([r["status"] for r in rows], ["incomplete", "valid"])
        self.assertIsNone(rows[0]["data"]["qty"])
        path = self.run_task(dict(fields=[dict(NAME, extractors=[dict(type="text", path="Reference:")])]),
                             pdf(), "application/pdf")
        record = self.get(path+"/records")["records"][0]
        self.assertEqual(record["data"]["name"], "FT42")
        self.assertEqual(record["evidence"]["name"][0]["row"], "page:1")

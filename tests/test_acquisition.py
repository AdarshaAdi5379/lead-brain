from __future__ import annotations

import asyncio
import base64
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import text

from api.app import create_app
from api.config import ApiSettings
from api.deps import build_container
from src.enrichment.config import EnrichmentConfig
from src.enrichment.search import SearchUnavailable
from src.scraping.crawl_policy import canonical, robots_decision, scoped
from src.scraping.document_acquisition import inspect_document, DocumentSession
from src.scraping.document_completion import document_completion
from src.sources.acquisition import resolve
from src.storage.acquisition import Acquisition, LostLease
from src.storage.artifacts import LocalArtifactStore
from src.tasks.contracts import ManualTask, Scope, SearchSource
from src.tasks.compiler import compile_manual
from tests.test_universal_tasks import auth, BASE, _JWT_SECRET
from workers.pipeline import WorkerRuntime
from workers.universal import execute_acquire_documents

URL = "https://example.org/"
SPEC = dict(version=1, type="crawl", sources=[dict(type="url", url=URL)], outputs=["raw"],
            scope=dict(max_depth=1), completion=dict(target_records=3), execution=dict(max_pages=2))


class PolicyTests(unittest.TestCase):
    def test_contract_and_scope(self):
        self.assertEqual(compile_manual(ManualTask(**SPEC), search_enabled=False).job_type, "acquire_documents")
        for mutation in (dict(scope=dict(allowed_domains=["other.org"])), dict(execution=dict(max_pages=101)),
                         dict(scope=dict(follow_external_links=True)), dict(outputs=["csv"]),
                         dict(sources=[dict(type="search", query="topic")])):
            with self.assertRaises(ValueError):
                compile_manual(ManualTask(**{**SPEC, **mutation}), search_enabled=False)
        self.assertEqual(canonical("https://EXAMPLE.org:443/#foo"), URL)
        for target in ("//attacker.org", "file:///etc/passwd", "http://localhost", "http://127.0.0.1/",
                       "https://example.org:8080/", "https://name:password@example.org/"):
            self.assertIsNone(scoped(Scope(), target, URL))

    def test_robots(self):
        rules = "User-agent: *\nDisallow: /\nUser-agent: Lead-Brain\nDisallow: /private*\nAllow: /private/help$\nCrawl-delay: 2"
        for path, allowed in [("private", False), ("pr%69vate/file", False), ("private/help", True),
                              ("private/help?v=1", False), ("public", True)]:
            self.assertEqual(robots_decision(rules, URL + path, "lead-brain"), (allowed, 2.0))
        self.assertFalse(robots_decision(rules, URL, "Other")[0])

    def test_xml_pagination_and_challenge(self):
        scope = Scope()
        for raw in (b"<urlset><url><loc>/test</loc></url></urlset>",
                    b"<rss><channel><item><link>/test</link></item></channel></rss>",
                    b'<feed><entry><link href="/test"/></entry></feed>'):
            self.assertEqual(inspect_document(raw, "application/xml", URL, scope, True)[2], [URL+"test"])
        page = b'<a href="/other"></a><a href="?p=2" rel="next"></a><a href="//evil.org"></a>'
        self.assertEqual(inspect_document(page, "text/html", URL, scope, True)[2], [URL+"?p=2", URL+"other"])
        self.assertFalse(inspect_document(page, "text/html", URL, scope, False)[2])
        self.assertEqual(document_completion('<div id="root"></div>'), "render_required")
        self.assertEqual(document_completion('Just a moment...'), "challenge")

    def test_search_cooldown(self):
        config = EnrichmentConfig(searxng_url="http://search", exa_mcp=True)
        cooldowns = {}
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        with patch("src.settings.DISCOVERY_CACHE_DIR", temporary.name), patch("src.sources.acquisition.search_evidence", side_effect=SearchUnavailable("HTTP 429")) as search, patch(
                "src.sources.acquisition.search_exa", side_effect=[[(URL, "source")], []]):
            query = SearchSource(type="search", query="test")
            hits, _, log = resolve(query, Scope(), config, cooldowns, 3)
            self.assertEqual(hits, [URL])
            self.assertEqual(log[0]["status"], "rate_limited")
            self.assertEqual([s["status"] for s in resolve(query, Scope(), config, cooldowns, 3)[2]], ["cooldown","empty"])
            search.assert_called_once()

    def test_redirect_policy_and_zero_budget(self):
        client = DocumentSession(None, Scope())
        client.denial = AsyncMock(return_value=None)
        client.hop = AsyncMock(return_value={"status": 302, "headers": {"location": "//other.org/"}})
        doc, _, _ = asyncio.run(client.fetch(dict(url=URL, attempts=1)))
        self.assertEqual(doc["status"], "redirect_denied")
        client.hop.assert_awaited_once()
        client = DocumentSession(type("Empty", (), {"reserve": lambda self, amount: 0})(), Scope())
        with patch("src.scraping.document_acquisition.crawler_rpc") as rpc:
            self.assertEqual(asyncio.run(client.hop(URL, 1))["failure"], "limit_exceeded")
            rpc.assert_not_called()

    def test_incomplete_browser_response_and_clean_retry(self):
        from types import SimpleNamespace
        from src.scraping.isolated_service import _dispatch
        shell = b'<div id="root"></div>'
        response = SimpleNamespace(status=200, headers={"content-type": "text/html"},
                                   failure=None, downloaded_bytes=len(shell), body=shell)
        page = SimpleNamespace(success=True, partial=True, final_url=URL,
                               html="<title>Recovered</title><p>" + "content " * 100 + "</p>")
        browser = SimpleNamespace(mode="browser", request=AsyncMock(return_value=page))
        session = DocumentSession(None, Scope())
        session.denial = AsyncMock(return_value=None)
        async def hop(url, limit, **kwargs):
            result = await _dispatch(dict(op="document", url=url, limit=limit, render=True), browser)
            result["body"] = base64.b64decode(result["data"])
            return result
        session.hop = hop
        with patch("src.net.limited_http.bounded_get", AsyncMock(return_value=response)):
            doc, body, links = asyncio.run(session.fetch(dict(url=URL, attempts=1, depth=0)))
            self.assertEqual(doc["status"], "partial")
            self.assertNotIn("_rendered", doc)
            self.assertFalse(links)
            page.partial = False
            doc, _, _ = asyncio.run(session.fetch(dict(url=URL, attempts=2, depth=0)))
            self.assertEqual(doc["status"], "retrieved")
            self.assertEqual(doc["_rendered"], page.html.encode())

    def test_disallowed_path_never_fetched(self):
        client = DocumentSession(None, Scope())
        client.hop = AsyncMock(return_value=dict(status=200, agent="Lead-Brain",
                                               body=b"User-agent: *\nDisallow: /"))
        doc, _, _ = asyncio.run(client.fetch(dict(url=URL, attempts=1)))
        self.assertEqual(doc["status"], "robots_denied")
        client.hop.assert_awaited_once_with(URL + "robots.txt", 524288)

    def test_fail_closed(self):
        client = DocumentSession(None, Scope())
        client.hop = AsyncMock(return_value={"status": 403, "headers": {}})
        doc, body, links = asyncio.run(client.fetch(dict(url=URL, attempts=1)))
        self.assertNotEqual(doc["status"], "retrieved")
        self.assertFalse(body or links)
        client.hop.assert_awaited_once()


@unittest.skipUnless(os.getenv("TASK_TEST_DATABASE_URL"), "disposable PostgreSQL required")
class StorageTests(unittest.TestCase):
    def test_real_repository_worker_and_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ApiSettings(database_url=os.environ["TASK_TEST_DATABASE_URL"], auth_jwt_secret=_JWT_SECRET)
            calls = []
            container = build_container(cfg, artifact_store=LocalArtifactStore(Path(tmp)),
                                        job_dispatcher=lambda *args: calls.append(args))
            repos = container.repositories
            self.addCleanup(repos.engine.dispose)
            client = TestClient(create_app(container=container, settings=cfg))
            self.addCleanup(client.close)
            owner, other = auth(), auth()
            result = client.post(BASE, headers=owner, json=SPEC)
            self.assertEqual(result.status_code, 202, result.text)
            ws, job, kind, params = calls[0]
            self.assertEqual((kind, params), ("acquire_documents", {}))
            runtime = WorkerRuntime.from_settings(repositories=repos, artifact_store=container.artifact_store)
            store = Acquisition(repos.engine, ws, job)
            with store.transaction(claim=True):
                pass
            with self.assertRaises(LostLease), Acquisition(repos.engine, ws, job).transaction(claim=True):
                pass
            with repos.engine.begin() as db:
                db.execute(text("UPDATE jobs SET discovery_lease_expires_at=now() WHERE id=:job"), {"job": job})
            content = b'<title>One</title><a href="/next"></a><a href="/next#x"></a><a href="/last"></a>'
            async def hop(payload, **kwargs):
                robots = payload["url"].endswith("/robots.txt")
                data = b"User-agent: *\nAllow: /" if robots else content
                return dict(status=200, headers={"content-type":"text/html"}, agent="Lead-Brain",
                            data=base64.b64encode(data), bytes=len(data))
            with patch("src.scraping.document_acquisition.crawler_rpc", side_effect=hop):
                outcome = asyncio.run(execute_acquire_documents(runtime, workspace_id=ws, job_id=job, params={}))
            self.assertEqual(outcome["status"], "awaiting_user_decision")
            path = BASE + "/" + job
            docs = client.get(path + "/documents", headers=owner).json()["data"]
            self.assertEqual([d["url"] for d in docs], [URL, URL+"next"])
            self.assertEqual(docs[0]["content_hash"], hashlib.sha256(content).hexdigest())
            self.assertEqual(container.artifact_store.read_bytes(docs[0]["artifact_key"]), content)
            self.assertEqual(client.get(path + "/documents", headers=other).status_code, 404)
            self.assertEqual(client.post(path + "/accept", headers=owner).status_code, 200)
            self.assertEqual(client.post(path + "/accept", headers=owner).status_code, 409)
            with repos.engine.connect() as db:
                self.assertEqual(db.scalar(text("SELECT count(*) FROM leads WHERE workspace_id=:ws"), {"ws":ws}), 0)

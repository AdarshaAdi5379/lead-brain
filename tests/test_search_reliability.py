from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src import settings
from src.enrichment.config import EnrichmentConfig
from src.enrichment.search import SearchUnavailable, search_evidence
from src.sources import search_state
from src.sources.acquisition import provider_search, providers_for, resolve
from src.tasks.contracts import Scope, SearchSource


class SearchReliability(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(settings, "DISCOVERY_CACHE_DIR", Path(directory)))
        self.enterContext(patch.dict(os.environ, dict(BRAVE_API_KEY="", BRAVE_STORAGE_ALLOWED="0", TAVILY_API_KEY="",
            SEARCH_CACHE_HOURS="2", SEARCH_SEARXNG_DAILY_LIMIT="5", SEARCH_DUCKDUCKGO_DAILY_LIMIT="2")))
        self.cfg = EnrichmentConfig(searxng_url="http://searxng:8080")
        search_state.publish_config(providers_for(self.cfg))

    def query(self, query="Test Query", ws="one", **kwargs):
        return resolve(SearchSource(type="search", query=query), Scope(), self.cfg, {}, 5,
                       workspace=ws, **kwargs)

    @patch("src.sources.acquisition.search_evidence", return_value=[("https://example.org/", "text")])
    def test_concurrent_miss_is_reserved_once_and_scoped(self, search):
        with ThreadPoolExecutor(4) as pool:
            rows = list(pool.map(self.query, ["Test Query", "test  query"] * 2))
        self.assertEqual(sum(bool(r[2][0].get("requested")) for r in rows), 1)
        self.assertEqual(search.call_count, 1)
        self.query(ws="two")
        self.assertEqual(search.call_count, 2)
        os.environ["SEARCH_CACHE_HOURS"] = "0"
        self.query()
        self.assertEqual(search.call_count, 3)
        state = search_state.snapshot()
        self.assertEqual(state["providers"][0]["hits"], 3)
        self.assertNotIn("example.org", json.dumps(state))

    @patch("src.sources.acquisition.search_evidence", return_value=[("https://example.org/", "text")])
    def test_budget_and_cached_fallback_first(self, search):
        os.environ["SEARCH_SEARXNG_DAILY_LIMIT"] = "0"
        _, name, log = self.query()
        self.assertEqual(name, "duckduckgo")
        self.assertEqual(log[0]["status"], "budget_exhausted")
        os.environ["SEARCH_SEARXNG_DAILY_LIMIT"] = "1"
        self.assertTrue(self.query()[2][0]["cached"])
        self.assertEqual(search.call_count, 1)
        self.query("new")
        self.assertEqual(self.query("different")[1], "duckduckgo")
        self.assertEqual(search.call_count, 3)

    @patch("src.sources.acquisition.search_evidence")
    def test_retry_after_and_no_failure_cache(self, search):
        search.side_effect = [SearchUnavailable("HTTP 429", {"Retry-After": "3600"}),
                              [("https://example.org/", "ok")]]
        self.assertEqual(self.query()[2][0]["status"], "rate_limited")
        state = search_state.snapshot()["providers"][0]
        self.assertGreaterEqual(state["retry"]-state["updated"], 3600)
        self.assertEqual(self.query("other")[2][0]["status"], "cooldown")

    @patch("urllib.request.build_opener")
    def test_partial_engines_retain_evidence(self, opener):
        resp = opener.return_value.open.return_value.__enter__.return_value
        resp.status = 200
        resp.read.return_value = b'{"results":[{"url":"https://example.org/"}],"unresponsive_engines":[["bing","timeout"]]}'
        self.assertEqual(self.query()[0], ["https://example.org/"])
        row = search_state.snapshot()["providers"][0]
        self.assertEqual((row["status"], row["engines"]), ("degraded", ["bing"]))

    @patch("src.sources.optional_search.requests.Session")
    def test_optional_providers_need_keys_and_budgets(self, session):
        client = session.return_value.__enter__.return_value
        response = client.request.return_value.__enter__.return_value
        response.status_code = 200
        for name in ("brave", "tavily"):
            os.environ[name.upper()+"_API_KEY"] = "fixture"
            budget = "SEARCH_"+name.upper()+"_DAILY_LIMIT"
            os.environ[budget] = "0"
            self.assertNotIn(name, providers_for(self.cfg))
            os.environ[budget] = "1"
            if name == "brave":
                self.assertNotIn(name, providers_for(self.cfg))
                with self.assertRaises(SearchUnavailable):
                    provider_search(name, "test", self.cfg, search_evidence, workspace="one")
                client.request.assert_not_called()
                os.environ["BRAVE_STORAGE_ALLOWED"] = "1"
            data = {"results": [{"url":"https://example.org/", "title":"Title"}]}
            response.iter_content.return_value = [json.dumps({"web":data} if name=="brave" else data).encode()]
            results = provider_search(name, "test", self.cfg, search_evidence)
            self.assertEqual(results[0][0], "https://example.org/")
            self.assertFalse(client.request.call_args.kwargs["allow_redirects"])
            with self.assertRaisesRegex(SearchUnavailable, "budget"):
                provider_search(name, "test", self.cfg, search_evidence)
        self.assertFalse(client.request.call_args.kwargs["json"]["include_answer"])
        self.assertNotIn("fixture", json.dumps(search_state.snapshot()))

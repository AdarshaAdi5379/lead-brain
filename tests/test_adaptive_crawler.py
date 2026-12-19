from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.contact.schema import ContactCandidate, ContactSignals
from src.contact.sources import JSON_LD, VISIBLE_TEXT
from src.scraping.browser_fetch import FetchResult
from src.scraping.crawl_profile import CrawlProfile, CrawlProfileName, resolve_crawl_profile
from src.scraping.engine_contract import CrawlRequest, CrawlResponse, EngineHealth, FailureKind
from src.scraping.engine_router import CrawlerRegistry, CrawlerRouter, UniversalFetcher
from src.scraping.evidence_sufficiency import EvidenceState, assess_evidence_sufficiency
from src.scraping.execution_budget import SharedExecutionBudget
from src.scraping.focused_crawler import PageRecord
from src.scraping.page_cache import PageCache
from src.scraping.site_classifier import SiteClassification, classify_website


def _resolver(host: str) -> list[str]:
    return ["93.184.216.34"]


class _ScriptedEngine:
    def __init__(
        self,
        name: str,
        *,
        capabilities: frozenset[str],
        available: bool = True,
        responses: dict[str, CrawlResponse] | None = None,
        delay_s: float = 0.0,
    ) -> None:
        self.name = name
        self.capabilities = capabilities
        self._available = available
        self._responses = responses or {}
        self.delay_s = delay_s
        self.calls: list[CrawlRequest] = []
        self.started = False
        self.closed = False

    def health(self) -> EngineHealth:
        return EngineHealth(self.name, self._available, self.capabilities, None if self._available else "unavailable")

    async def start(self) -> None:
        self.started = True

    async def execute(self, request: CrawlRequest) -> CrawlResponse:
        self.calls.append(request)
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        if request.url in self._responses:
            return self._responses[request.url]
        return CrawlResponse(
            request.url, request.url, 404, "Not Found", "Not Found", (), "text/html",
            None, self.name, "test", 9, 0.01, failure=FailureKind.FETCH_FAILED,
            downloaded_bytes=120, decompressed_bytes=120,
        )

    async def close(self) -> None:
        self.closed = True


class CrawlProfileTests(unittest.TestCase):
    def test_profiles_respect_hard_security_ceilings(self) -> None:
        fast = resolve_crawl_profile("fast")
        balanced = resolve_crawl_profile("balanced")
        deep = resolve_crawl_profile("deep")
        self.assertFalse(fast.allow_browser)
        self.assertFalse(fast.allow_llm_extraction)
        self.assertFalse(fast.allow_visual_audit)
        self.assertTrue(balanced.allow_browser)
        self.assertFalse(balanced.allow_agent)
        self.assertTrue(deep.allow_agent)
        # Even Deep cannot exceed AgentBudgets or hard system ceilings
        over = CrawlProfile(**{**deep.__dict__, "max_response_bytes": 99_000_000, "max_agent_actions": 99}).clamped()
        self.assertLessEqual(over.max_response_bytes, 4_000_000)
        self.assertLessEqual(over.max_agent_actions, 12)
        with self.assertRaises(ValueError):
            resolve_crawl_profile("unbounded")
        custom_expired = CrawlProfile(**{**deep.__dict__, "cache_freshness_s": 0.0})
        self.assertEqual(resolve_crawl_profile(custom_expired).cache_freshness_s, 0.0)


class WebsiteClassifierTests(unittest.TestCase):
    def test_framework_with_ssr_content_stays_http(self) -> None:
        html = (
            "<html><head><title>SSR Bakery</title><script id='__NEXT_DATA__'>{}</script></head>"
            "<body><div id='__next'><h1>SSR Bakery</h1>"
            + ("<p>Fresh sourdough bread baked every morning in Austin TX.</p>" * 4)
            + "<a href='mailto:hi@bakery.test'>hi@bakery.test</a></div></body></html>"
        )
        diag = classify_website(http_status=200, html=html, internal_link_count=2)
        self.assertEqual(diag.classification, SiteClassification.STATIC_SERVER_RENDERED)
        self.assertTrue(diag.has_js_framework_hint)
        self.assertEqual(diag.recommended_action, "stay_http")

    def test_spa_shell_escalates_without_ssr_text(self) -> None:
        html = "<html><head><title>App</title></head><body><div id='root'></div><script>createRoot()</script></body></html>"
        diag = classify_website(http_status=200, html=html)
        self.assertEqual(diag.classification, SiteClassification.JS_DEPENDENT)
        self.assertEqual(diag.recommended_action, "escalate_browser")
        diag_md = classify_website(http_status=200, html=html, markdown_requested=True)
        self.assertEqual(diag_md.recommended_action, "escalate_crawl4ai")

    def test_access_restriction_and_temporary_unavailability(self) -> None:
        for status, headers in ((403, {}), (429, {}), (200, {"cf-mitigated": "challenge"})):
            d = classify_website(http_status=status, headers=headers, html="checking your browser")
            self.assertEqual(d.classification, SiteClassification.ACCESS_RESTRICTED)
            self.assertEqual(d.recommended_action, "stop_terminal")
        d503 = classify_website(http_status=503, failure=FailureKind.TRANSIENT)
        self.assertEqual(d503.classification, SiteClassification.TEMPORARILY_UNAVAILABLE)
        d404 = classify_website(http_status=404)
        self.assertEqual(d404.recommended_action, "stop_not_found")
        form_html = (
            "<html><body><h1>Biz</h1><p>Public description text about our services "
            "and operating hours across Austin Texas every weekday.</p>"
            "<form action='/submit'><button aria-expanded='false'>Send</button></form></body></html>"
        )
        d_form = classify_website(http_status=200, html=form_html, has_missing_target_evidence=True)
        self.assertFalse(d_form.has_interactive_controls)
        self.assertEqual(d_form.classification, SiteClassification.STATIC_SERVER_RENDERED)


class EvidenceSufficiencyTests(unittest.TestCase):
    def test_distinguishes_missing_stale_conflicting_and_observed(self) -> None:
        # Missing on clean page -> not_observed (never "business has no phone")
        clean = PageRecord("https://ex.test/", "HOME", "Ex", "Services info here " * 30, "<html><h1>Ex</h1></html>", ContactSignals())
        s1 = assess_evidence_sufficiency(website_url="https://ex.test/", fetch_ok=True, business_name="Ex", pages=(clean,))
        self.assertEqual(s1.email, EvidenceState.NOT_OBSERVED)
        self.assertEqual(s1.phone, EvidenceState.NOT_OBSERVED)
        self.assertFalse(s1.overall_sufficient)
        self.assertEqual(s1.agent_observation_target, "email")

        # Stale cache flag
        s_stale = assess_evidence_sufficiency(
            website_url="https://ex.test/", fetch_ok=True, business_name="Ex",
            pages=(clean,), contact=ContactSignals(email="a@ex.test", phone="+15125550100"),
            stale_cache_only=True,
        )
        self.assertEqual(s_stale.email, EvidenceState.STALE)
        self.assertFalse(s_stale.overall_sufficient)

        # Conflicting emails across unrelated domains
        conflict_sig = ContactSignals(
            email="a@alpha.test",
            email_candidates=[
                ContactCandidate("a@alpha.test", VISIBLE_TEXT, 0.7),
                ContactCandidate("b@beta.test", JSON_LD, 0.9),
                ContactCandidate("c@gamma.test", VISIBLE_TEXT, 0.7),
            ],
        )
        s_conf = assess_evidence_sufficiency(website_url="https://ex.test/", fetch_ok=True, pages=(clean,), contact=conflict_sig)
        self.assertEqual(s_conf.email, EvidenceState.CONFLICTING)
        self.assertIn("email", s_conf.conflicting_fields)


class AdaptiveRouterAndBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_static_site_never_launches_browser_and_tracks_telemetry(self) -> None:
        url = "https://static-biz.example/"
        static_html = (
            "<html><head><title>Static Biz</title></head><body><h1>Static Biz</h1>"
            + ("<p>Emergency electrical repair and wiring services in Austin.</p>" * 8)
            + "<p>Email <a href='mailto:hi@static-biz.example'>hi@static-biz.example</a> "
            "or call <a href='tel:+15125550199'>+1 512 555 0199</a></p>"
            "<a href='/about'>About</a></body></html>"
        )
        http = _ScriptedEngine(
            "http",
            capabilities=frozenset({"html", "http"}),
            responses={
                url: CrawlResponse(
                    url, url, 200, static_html, "Static Biz " * 20, (), "text/html",
                    None, "http", None, len(static_html), 0.01,
                    downloaded_bytes=1200, decompressed_bytes=1200,
                )
            },
        )
        browser = _ScriptedEngine("browser", capabilities=frozenset({"html", "browser", "javascript", "screenshot"}))
        reg = CrawlerRegistry()
        reg.register(http)
        reg.register(browser)
        router = CrawlerRouter(reg, resolver=_resolver)

        with tempfile.TemporaryDirectory() as tmp:
            res = await router.execute_adaptive(url, profile="balanced", cache=PageCache(Path(tmp)))
        self.assertTrue(res.home_fetch.success)
        self.assertEqual(res.trace.website_classification, "static_server_rendered")
        self.assertEqual(res.trace.engines_used, ("http",))
        self.assertEqual(len(browser.calls), 0)
        self.assertEqual(res.trace.outcome_quality, "complete")
        # Sufficient homepage stopped early without fetching /about
        self.assertEqual(len(http.calls), 1)
        self.assertFalse(any("secret" in k.lower() for k in res.trace.compact_summary()))

    async def test_spa_escalates_and_selects_crawl4ai_only_for_markdown(self) -> None:
        url = "https://spa-biz.example/"
        shell_html = "<html><head><title>SPA</title></head><body><div id='root'></div></body></html>"
        rendered_html = (
            "<html><head><title>SPA Biz</title></head><body><h1>SPA Biz</h1>"
            + ("<p>Full HVAC services and installation.</p>" * 6)
            + "<p>hi@spa-biz.example +1 512 555 0120</p></body></html>"
        )
        http = _ScriptedEngine(
            "http",
            capabilities=frozenset({"html", "http"}),
            responses={url: CrawlResponse(url, url, 200, shell_html, "", (), "text/html", None, "http", None, 90, 0.01, downloaded_bytes=200)},
        )
        browser = _ScriptedEngine(
            "browser",
            capabilities=frozenset({"html", "browser", "javascript", "screenshot"}),
            responses={url: CrawlResponse(url, url, 200, rendered_html, rendered_html, (), "text/html", None, "browser", "1", 400, 0.05, downloaded_bytes=600)},
        )
        crawl4ai = _ScriptedEngine(
            "crawl4ai",
            capabilities=frozenset({"html", "browser", "javascript", "markdown"}),
            responses={url: CrawlResponse(url, url, 200, rendered_html, rendered_html, (), "text/html", None, "crawl4ai", "0.9.6", 400, 0.06, markdown="# SPA Biz", downloaded_bytes=650)},
        )
        reg = CrawlerRegistry()
        for eng in (http, browser, crawl4ai):
            reg.register(eng)
        router = CrawlerRouter(reg, resolver=_resolver)

        with tempfile.TemporaryDirectory() as tmp:
            res_b = await router.execute_adaptive(url, profile="balanced", cache=PageCache(Path(tmp)))
        self.assertEqual(res_b.trace.engines_used, ("http", "browser"))
        self.assertEqual(len(crawl4ai.calls), 0)

        with tempfile.TemporaryDirectory() as tmp:
            res_c4 = await router.execute_adaptive(
                url, profile="balanced", required_capabilities=frozenset({"markdown"}), cache=PageCache(Path(tmp))
            )
        self.assertEqual(res_c4.trace.engines_used, ("http", "crawl4ai"))
        self.assertEqual(res_c4.markdown, "# SPA Biz")

    async def test_access_denied_never_escalates_and_shared_budget_clamps_escalation(self) -> None:
        url = "https://blocked.example/"
        http = _ScriptedEngine(
            "http",
            capabilities=frozenset({"html", "http"}),
            responses={url: CrawlResponse(url, url, 403, "Forbidden", "Forbidden", (), "text/html", None, "http", None, 9, 0.01, failure=FailureKind.ACCESS_DENIED, downloaded_bytes=100)},
        )
        browser = _ScriptedEngine("browser", capabilities=frozenset({"html", "browser", "javascript", "screenshot"}))
        agent_called = []

        async def _agent_runner(task):
            agent_called.append(task)
            return {}

        reg = CrawlerRegistry()
        reg.register(http)
        reg.register(browser)
        router = CrawlerRouter(reg, resolver=_resolver)

        with tempfile.TemporaryDirectory() as tmp:
            res = await router.execute_adaptive(url, profile="deep", cache=PageCache(Path(tmp)), agent_runner=_agent_runner)
        self.assertEqual(res.trace.outcome_quality, "access_denied")
        self.assertEqual(len(browser.calls), 0)
        self.assertEqual(len(agent_called), 0)

        # Verify shared byte budget prevents browser escalation when HTTP already consumed budget
        url2 = "https://heavy-spa.example/"
        shell = "<html><body><div id='root'></div></body></html>"
        http._responses[url2] = CrawlResponse(
            url2, url2, 200, shell, "", (), "text/html", None, "http", None, 40, 0.01, downloaded_bytes=5000
        )
        tight = CrawlProfile(**{**resolve_crawl_profile("balanced").__dict__, "max_total_bytes": 5000})
        with tempfile.TemporaryDirectory() as tmp:
            res_tight = await router.execute_adaptive(url2, profile=tight, cache=PageCache(Path(tmp)), agent_runner=_agent_runner)
        self.assertEqual(len(browser.calls), 0)
        self.assertEqual(res_tight.budget.exhausted_reason, "byte_budget_exhausted")

    async def test_targeted_agent_escalation_candidate_only_and_unavailable_degrades(self) -> None:
        url = "https://missing-contact.example/"
        body = "<html><head><title>Mystery Biz</title></head><body><h1>Mystery Biz</h1><button aria-expanded='false'>Show</button></body></html>"
        http = _ScriptedEngine(
            "http", capabilities=frozenset({"html", "http"}),
            responses={url: CrawlResponse(url, url, 200, body, "Mystery Biz", (), "text/html", None, "http", None, len(body), 0.01, downloaded_bytes=300)},
        )
        browser = _ScriptedEngine(
            "browser", capabilities=frozenset({"html", "browser", "javascript", "screenshot"}),
            responses={url: CrawlResponse(url, url, 200, body, "Mystery Biz", (), "text/html", None, "browser", "1", len(body), 0.01, downloaded_bytes=300)},
        )
        reg = CrawlerRegistry()
        reg.register(http)
        reg.register(browser)
        router = CrawlerRouter(reg, resolver=_resolver)

        async def _ok_agent(task):
            return {
                "status": "completed",
                "partial": False,
                "publication_eligible": False,
                "visited_pages": [task.url],
                "actions": [{"action": "expand", "target": 0}],
                "evidence": [{"url": task.url, "html": "<p>Email: cand@mystery.example</p>", "observed_at": "2026-12-10T00:00:00Z"}],
                "resource": {"model_calls": 2, "tokens": 410, "encoded_bytes": 400, "decoded_bytes": 350},
            }

        with tempfile.TemporaryDirectory() as tmp:
            res = await router.execute_adaptive(url, profile="deep", no_crawl=True, cache=PageCache(Path(tmp)), agent_runner=_ok_agent)
        self.assertTrue(res.trace.agent_escalated)
        self.assertTrue(res.trace.agent_candidate_only)
        self.assertEqual(res.trace.agent_model_calls, 2)
        self.assertEqual(res.trace.agent_tokens, 410)
        self.assertEqual(res.agent_candidates[0]["email"], "cand@mystery.example")
        self.assertFalse(res.agent_candidates[0]["publication_eligible"])

        # Unavailable local inference degrades without failing seed
        async def _down_agent(task):
            raise ConnectionError("Ollama stopped")

        with tempfile.TemporaryDirectory() as tmp:
            res_down = await router.execute_adaptive(url, profile="deep", no_crawl=True, cache=PageCache(Path(tmp)), agent_runner=_down_agent)
        self.assertTrue(res_down.home_fetch.success)
        self.assertIn("agent_unavailable:ConnectionError", res_down.trace.resource_limit_events)

    async def test_universal_fetcher_adaptive_lazy_browser_init(self) -> None:
        with patch("src.scraping.engine_adapters.PlaywrightFetcher", side_effect=AssertionError("browser launched")):
            async with UniversalFetcher(engine="adaptive", crawl_profile="fast", resolver=_resolver) as uf:
                health = uf.network_health()
                self.assertTrue(health["adaptive"]["enabled"])
                self.assertEqual(health["adaptive"]["profile"], "fast")

    async def test_explicit_http_engine_preserves_short_static_contact_html(self) -> None:
        from src.net.limited_http import LimitedResponse
        from src.scraping.engine_adapters import HttpCrawlerEngine

        short_contact = (
            "<html><body><h1>Contact</h1>"
            "<p>Call <a href='tel:+15125550103'>+1 512 555 0103</a> "
            "or <a href='mailto:desk@dental.test'>desk@dental.test</a>.</p></body></html>"
        )
        with patch(
            "src.net.limited_http.bounded_get",
            return_value=LimitedResponse(
                200,
                {"content-type": "text/html"},
                short_contact.encode(),
                len(short_contact.encode()),
                len(short_contact.encode()),
            ),
        ), patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=lambda u, **kw: u):
            resp = await HttpCrawlerEngine().execute(CrawlRequest("https://dental.test/contact", engine="http"))
        self.assertTrue(resp.success)
        self.assertIn("desk@dental.test", resp.html or "")
        self.assertIsNone(resp.failure)

    async def test_midflight_cancellation_aborts_slow_fetch_cleanly(self) -> None:
        url = "https://slow.example/"
        http = _ScriptedEngine("http", capabilities=frozenset({"html", "http"}), delay_s=5.0)
        reg = CrawlerRegistry()
        reg.register(http)
        router = CrawlerRouter(reg, resolver=_resolver)
        cancel_ev = asyncio.Event()
        task = asyncio.create_task(
            router.execute_adaptive(url, profile="balanced", cancellation=cancel_ev, no_crawl=True)
        )
        await asyncio.sleep(0.05)
        cancel_ev.set()
        res = await task
        self.assertEqual(res.trace.stop_reason, "cancelled")
        self.assertEqual(res.failure, FailureKind.CANCELLED)

    async def test_fresh_cache_hit_preserves_etag_for_later_304_revalidation(self) -> None:
        url = "https://etag-site.example/"
        html = (
            "<html><head><title>ETag Biz</title></head><body><h1>ETag Biz</h1>"
            + ("<p>Quality local services for your home and office.</p>" * 5)
            + "<p>hi@etag-site.example +1 512 555 0144</p></body></html>"
        )
        http = _ScriptedEngine("http", capabilities=frozenset({"html", "http"}))
        responses = iter([
            CrawlResponse(
                url, url, 200, html, "ETag Biz", (), "text/html", None, "http", None, len(html), 0.01,
                headers={"etag": '"v1"'}, downloaded_bytes=600,
            ),
            CrawlResponse(
                url, url, 304, None, None, (), "text/html", None, "http", None, 0, 0.01,
                headers={"etag": '"v1"'}, downloaded_bytes=90,
            ),
        ])

        async def _exec(req):
            http.calls.append(req)
            return next(responses)

        http.execute = _exec  # type: ignore[method-assign]
        reg = CrawlerRegistry()
        reg.register(http)
        router = CrawlerRouter(reg, resolver=_resolver)
        with tempfile.TemporaryDirectory() as tmp:
            cache = PageCache(Path(tmp))
            fresh_prof = resolve_crawl_profile("balanced")
            r1 = await router.execute_adaptive(url, profile=fresh_prof, cache=cache)
            r2 = await router.execute_adaptive(url, profile=fresh_prof, cache=cache)
            expired_prof = CrawlProfile(**{**fresh_prof.__dict__, "cache_freshness_s": 0.0})
            r3 = await router.execute_adaptive(url, profile=expired_prof, cache=cache)
        self.assertEqual(r1.trace.cache_misses, 1)
        self.assertEqual(r2.trace.cache_hits, 1)
        self.assertEqual(r3.trace.cache_stale_hits, 1)
        self.assertEqual(r3.trace.revalidated_304, 1)
        self.assertEqual(http.calls[-1].if_none_match, '"v1"')


if __name__ == "__main__":
    unittest.main()

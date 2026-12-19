"""Focused offline regression tests for discovery relevance, crawl recovery, contact coverage, and scoring."""

from __future__ import annotations

import asyncio
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.contact.extractor import extract_contact_signals
from src.contact.recovery import extract_email_candidates, extract_phone_candidates
from src.contact.sources import JSON_LD, MAILTO, OVERTURE, pick_across_sources
from src.discovery.base import BusinessCandidate
from src.discovery.discovery import DiscoveryQuery, discover_candidates
from src.discovery.overture import OvertureProvider, query_duckdb_overture
from src.discovery.relevance import is_category_relevant, website_matches_business
from src.net.url_guard import resolve_public_target, validate_public_http_url
from src.scoring import ScoringInputs, score_site_lead
from src.scraping.browser_fetch import FetchResult, http_fast_fetch
from src.scraping.engine_contract import CrawlRequest, CrawlResponse, EngineHealth, FailureKind
from src.scraping.engine_router import CrawlerRegistry, CrawlerRouter
from src.scraping.focused_crawler import compact_html_for_audit
from src.scraping.page_cache import PageCache
from src.scraping.site_classifier import (
    SiteClassification,
    classify_website,
    detect_parked_or_retired_site,
)
from src.seo.parser import extract_evidence
from src.url_loader import SeedRow
from workers.pipeline import _is_terminal_fetch_failure, _process_one_seed, _sanitized_audit_failure_reason


def _resolver(host: str) -> list[str]:
    return ["93.184.216.34"]


class _UARequiredFixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        ua = self.headers.get("User-Agent") or ""
        if self.path == "/needs-ua":
            if not ua.strip():
                body = b"<html><title>403</title></html>"
                self.send_response(403)
            else:
                body = b"<html><head><title>Excalibur Plumbing</title></head><body><h1>Excalibur Plumbing</h1><p>Call 512-555-0145 or email service@excaliburplumbing.example</p></body></html>"
                self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/blocked-465":
            body = b"<html><head><title>Access Denied</title></head><body>Access Denied</body></html>"
            self.send_response(465)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()


class _ScriptedEngine:
    def __init__(self, name: str, capabilities: frozenset[str], responses: dict[str, CrawlResponse]):
        self.name = name
        self.capabilities = capabilities
        self._responses = responses
        self.calls: list[CrawlRequest] = []

    def health(self) -> EngineHealth:
        return EngineHealth(self.name, True, self.capabilities)

    async def execute(self, request: CrawlRequest) -> CrawlResponse:
        self.calls.append(request)
        if request.url in self._responses:
            return self._responses[request.url]
        return CrawlResponse(
            request.url, request.url, 404, "<html>Not found</html>", "Not found", (), "text/html",
            None, self.name, "test", 22, 0.01, failure=FailureKind.FETCH_FAILED,
            error="HTTP 404", downloaded_bytes=64, decompressed_bytes=22,
        )

    async def close(self) -> None:
        return None


class HttpUserAgentAndRestrictionTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _UARequiredFixture)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    async def _fetch(self, path: str):
        base = f"http://127.0.0.1:{self.server.server_port}"
        original = validate_public_http_url

        def policy(url, **kwargs):
            return url if url.startswith(base + "/") else original(url)

        def target(url):
            return (url, "127.0.0.1", self.server.server_port) if url.startswith(base + "/") else resolve_public_target(url)

        with patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=policy), \
             patch("src.net.limited_http.validate_public_http_url", side_effect=policy), \
             patch("src.net.limited_http.resolve_public_target", side_effect=target):
            return await http_fast_fetch(base + path, return_on_render_needed=False)

    async def test_bounded_get_sends_user_agent_and_recovers_site(self):
        result = await self._fetch("/needs-ua")
        self.assertIsNotNone(result)
        self.assertTrue(result.success)
        self.assertEqual(result.status, 200)
        self.assertIn("Excalibur Plumbing", result.html or "")

    async def test_http_465_classified_as_access_denied(self):
        result = await self._fetch("/blocked-465")
        self.assertIsNotNone(result)
        self.assertFalse(result.success)
        self.assertEqual(result.status, 465)
        self.assertEqual(result.failure_kind, FailureKind.ACCESS_DENIED)


class AdaptiveRecoveryAndParkedTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_deep_link_404_recovers_to_root_without_browser(self):
        deep_url = "https://acmeplumb.example/OldServices.html"
        root_url = "https://acmeplumb.example/"
        root_html = (
            "<html><head><title>Acme Plumbing</title></head><body><h1>Acme Plumbing</h1>"
            + ("<p>Licensed Austin plumbers for drain cleaning and water heaters.</p>" * 6)
            + "<a href='mailto:hi@acmeplumb.example'>hi@acmeplumb.example</a>"
            "<a href='tel:+15125550100'>512-555-0100</a></body></html>"
        )
        http = _ScriptedEngine(
            "http",
            frozenset({"html", "http"}),
            {
                root_url: CrawlResponse(
                    root_url, root_url, 200, root_html, "Acme Plumbing " * 20, (), "text/html",
                    None, "http", None, len(root_html), 0.01,
                    downloaded_bytes=1200, decompressed_bytes=1200,
                )
            },
        )
        browser = _ScriptedEngine("browser", frozenset({"html", "browser", "javascript"}), {})
        reg = CrawlerRegistry()
        reg.register(http)
        reg.register(browser)
        router = CrawlerRouter(reg, resolver=_resolver)

        with tempfile.TemporaryDirectory() as tmp:
            res = await router.execute_adaptive(deep_url, profile="balanced", cache=PageCache(Path(tmp)))
        self.assertTrue(res.home_fetch.success)
        self.assertEqual(res.home_fetch.final_url, root_url)
        self.assertEqual(len(browser.calls), 0)
        self.assertTrue(any("stale_deep_link_404_root_fallback" in r for r in res.trace.engine_promotion_reasons))

    async def test_access_denied_never_escalates_or_recovers(self):
        url = "https://blocked.example/austin"
        http = _ScriptedEngine(
            "http",
            frozenset({"html", "http"}),
            {
                url: CrawlResponse(
                    url, url, 403, "<html>Forbidden</html>", "Forbidden", (), "text/html",
                    None, "http", None, 22, 0.01, failure=FailureKind.ACCESS_DENIED,
                    error="Access denied", downloaded_bytes=120, decompressed_bytes=22,
                )
            },
        )
        browser = _ScriptedEngine("browser", frozenset({"html", "browser", "javascript"}), {})
        reg = CrawlerRegistry()
        reg.register(http)
        reg.register(browser)
        router = CrawlerRouter(reg, resolver=_resolver)

        with tempfile.TemporaryDirectory() as tmp:
            res = await router.execute_adaptive(url, profile="balanced", cache=PageCache(Path(tmp)))
        self.assertFalse(res.home_fetch.success)
        self.assertEqual(res.trace.outcome_quality, "access_denied")
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(len(browser.calls), 0)

    async def test_godaddy_lander_detected_as_parked_without_browser(self):
        url = "http://backflowtestingaustin.example/"
        lander = '<!DOCTYPE html><html><head><script>window.onload=function(){window.location.href="/lander"}</script></head></html>'
        http = _ScriptedEngine(
            "http",
            frozenset({"html", "http"}),
            {
                url: CrawlResponse(
                    url, url, 200, lander, "", (), "text/html",
                    None, "http", None, len(lander), 0.01,
                    downloaded_bytes=235, decompressed_bytes=len(lander),
                )
            },
        )
        browser = _ScriptedEngine("browser", frozenset({"html", "browser", "javascript"}), {})
        reg = CrawlerRegistry()
        reg.register(http)
        reg.register(browser)
        router = CrawlerRouter(reg, resolver=_resolver)

        with tempfile.TemporaryDirectory() as tmp:
            res = await router.execute_adaptive(url, profile="balanced", cache=PageCache(Path(tmp)))
        self.assertFalse(res.home_fetch.success)
        self.assertIn("parked", (res.home_fetch.error or "").lower())
        self.assertEqual(len(browser.calls), 0)

    def test_parked_and_retired_detectors(self):
        self.assertIsNotNone(
            detect_parked_or_retired_site(
                url="http://backflowtestingaustin.com",
                final_url="https://forsale.godaddy.com/forsale/backflowtestingaustin.com",
                http_status=200,
                html="<html>forsale</html>",
            )
        )
        self.assertIsNotNone(
            detect_parked_or_retired_site(
                url="https://rooterman.business.site",
                http_status=404,
                html="<html>404</html>",
            )
        )
        self.assertIsNotNone(
            detect_parked_or_retired_site(
                url="https://nathansplumbing.com/",
                http_status=404,
                html="<html><title>ConnectYourDomain Error | Wix.com</title></html>",
            )
        )
        diag = classify_website(http_status=465, html="<html><title>Access Denied</title></html>")
        self.assertEqual(diag.classification, SiteClassification.ACCESS_RESTRICTED)
        self.assertEqual(diag.recommended_action, "stop_terminal")


class CategoryAndWebsiteRelevanceTests(unittest.TestCase):
    def test_rejects_packaging_manufacturer_and_keeps_plumbers(self):
        packaging = BusinessCandidate(
            business_name="EZ Custom Boxes | Packaging Boxes Manufacturer in USA",
            category="plumbing",
            url="https://www.ezcustomboxes.com/",
            source="overture",
            raw={"primary_category": "plumbing"},
        )
        ok, reason = is_category_relevant(packaging, "plumber")
        self.assertFalse(ok)
        self.assertIn("packaging", reason or "")

        for name, url in (
            ("Fox Service Company", "https://www.foxservice.com"),
            ("ARS / Rescue Rooter", "https://www.ars.com/"),
            ("1 Of A Kind Services", "http://www.1ofakindplumbingservices.com"),
            ("Fluid Meter Service Corporation", "https://fluidmeter.com/"),
            ("AAA Backflow Testing", "http://backflowtestingaustin.com"),
            ("Roger's Plumbing Inc.", None),
            ("Tomaknew Remodeling", None),
        ):
            cand = BusinessCandidate(business_name=name, category="plumbing", url=url, source="overture", raw={"primary_category": "plumbing"})
            ok_cand, _ = is_category_relevant(cand, "plumber")
            self.assertTrue(ok_cand, f"Should keep legitimate candidate {name}")

    def test_website_mismatch_rejects_childcare_site_for_plumber(self):
        childcare_html = (
            "<html><head><title>Creative Child Care | Preschool & Daycare in Columbus Ohio</title></head>"
            "<body><h1>Creative Child Care</h1>"
            "<p>Quality infant care, toddler programs, and preschool enrollment across Columbus Ohio. "
            "Call 614-555-0144 or email west@creativechildcareinc.example.org.</p></body></html>"
        )
        matched, reason = website_matches_business(
            business_name="Butler Plumbing",
            category="plumbing",
            city="Austin",
            phone="+15125550147",
            final_url="https://www.creativechildcareinc.com/",
            html=childcare_html,
        )
        self.assertFalse(matched)
        self.assertIn("childcare", reason or "")

        plumber_html = (
            "<html><head><title>Fluid Meter Service Corporation</title></head>"
            "<body><h1>Water Meter Testing & Backflow</h1><p>Call +15125550148 in Austin TX.</p></body></html>"
        )
        matched_ok, _ = website_matches_business(
            business_name="Fluid Meter Service Corporation",
            category="plumbing",
            city="Austin",
            phone="+15125550148",
            final_url="https://fluidmeter.com/",
            html=plumber_html,
        )
        self.assertTrue(matched_ok)

    def test_overture_backfills_and_ranks_primary_first(self):
        import duckdb

        with tempfile.TemporaryDirectory() as tmp:
            pq = str(Path(tmp) / "places.parquet")
            con = duckdb.connect(":memory:")
            con.execute(
                f"""
                COPY (
                    SELECT * FROM (VALUES
                        ('id-1', {{'primary': 'EZ Custom Boxes | Packaging Boxes Manufacturer'}},
                         {{'primary': 'plumbing', 'hierarchy': ['plumbing'], 'alternates': []}}, 'plumbing',
                         ['https://ezcustomboxes.example'], ['+18885551234'], NULL::VARCHAR[],
                         [{{'freeform': '100 Box Way', 'locality': 'Austin', 'region': 'TX', 'postcode': '78701', 'country': 'US'}}],
                         0.99, 'open', {{'xmin': -97.75, 'xmax': -97.74, 'ymin': 30.26, 'ymax': 30.27}}),
                        ('id-2', {{'primary': 'General Handyman Alt'}},
                         {{'primary': 'handyman', 'hierarchy': ['handyman'], 'alternates': ['plumbing']}}, 'handyman',
                         ['https://alt.example'], ['+15125550101'], NULL::VARCHAR[],
                         [{{'freeform': '200 Oak St', 'locality': 'Austin', 'region': 'TX', 'postcode': '78701', 'country': 'US'}}],
                         0.98, 'open', {{'xmin': -97.75, 'xmax': -97.74, 'ymin': 30.26, 'ymax': 30.27}}),
                        ('id-3', {{'primary': 'Austin Reliable Plumbing'}},
                         {{'primary': 'plumbing', 'hierarchy': ['plumbing'], 'alternates': []}}, 'plumbing',
                         ['https://retired.business.site', 'https://reliableplumb.example'], ['+15125550102'], NULL::VARCHAR[],
                         [{{'freeform': '300 Main St', 'locality': 'Austin', 'region': 'TX', 'postcode': '78701', 'country': 'US'}}],
                         0.92, 'open', {{'xmin': -97.75, 'xmax': -97.74, 'ymin': 30.26, 'ymax': 30.27}}),
                        ('id-4', {{'primary': 'No Website Plumber'}},
                         {{'primary': 'plumbing', 'hierarchy': ['plumbing'], 'alternates': []}}, 'plumbing',
                         []::VARCHAR[], ['+15125550103'], NULL::VARCHAR[],
                         [{{'freeform': '400 Brazos St', 'locality': 'Austin', 'region': 'TX', 'postcode': '78701', 'country': 'US'}}],
                         0.90, 'open', {{'xmin': -97.75, 'xmax': -97.74, 'ymin': 30.26, 'ymax': 30.27}})
                    ) AS t(id, names, taxonomy, basic_category, websites, phones, emails, addresses, confidence, operating_status, bbox)
                ) TO '{pq}' (FORMAT PARQUET)
                """
            )
            con.close()

            from src.discovery.cache import DiskCache
            from src.discovery.nominatim import GeocodeResult

            provider = OvertureProvider(parquet_path=pq, cache=DiskCache(Path(tmp), ttl_hours=1))
            place = GeocodeResult(30.26, -97.74, (30.2, -97.8, 30.35, -97.65), "Austin", "US", "1", {"address": {"country_code": "us"}})
            with patch("src.discovery.overture.geocode", return_value=place):
                found = provider.search(DiscoveryQuery("plumber", "Austin, TX"), limit=2)
            names = [c.business_name for c in found]
            self.assertNotIn("EZ Custom Boxes | Packaging Boxes Manufacturer", names)
            # Primary category plumbers ranked ahead of alternate-category match
            self.assertEqual(names, ["Austin Reliable Plumbing", "No Website Plumber"])
            # Non-retired domain preferred over .business.site
            self.assertEqual(found[0].url, "https://reliableplumb.example")
            # No-website plumber preserved
            self.assertIsNone(found[1].url)


class ContactExtractionAndSeoCompactionTests(unittest.TestCase):
    def test_decodes_cloudflare_email_and_plumbing_jsonld(self):
        # XOR-encode "sample@fixturemail.example.org" with key 0x2a
        email = "sample@fixturemail.example.org"
        key = 0x2A
        encoded = f"{key:02x}" + "".join(f"{ord(ch) ^ key:02x}" for ch in email)
        html = (
            '<html><head><script type="application/ld+json">'
            '{"@context":"https://schema.org","@type":"Plumber","name":"Lanier Plumbing","telephone":"+1-512-555-0149"}'
            "</script></head><body>"
            f'<a href="/cdn-cgi/l/email-protection#{encoded}"><span class="__cf_email__" data-cfemail="{encoded}">[email&#160;protected]</span></a>'
            '<a href="mailto:service%40excalibur.example">Email</a>'
            "</body></html>"
        )
        emails = extract_email_candidates(html)
        self.assertIn(email, [c.value for c in emails])
        self.assertIn("service@excalibur.example", [c.value for c in emails])
        self.assertEqual(emails[0].source, MAILTO)
        phones = extract_phone_candidates(html)
        self.assertEqual(phones[0].value, "+1-512-555-0149")
        self.assertEqual(phones[0].source, JSON_LD)

    def test_rejects_unix_timestamp_and_malformed_parentheses_phones(self):
        html = (
            "<html><body><p>Tracking id 1797250740 and build 1699999999.</p>"
            "<p>Call (512) 555-0148 for service.</p></body></html>"
        )
        phones = [c.value for c in extract_phone_candidates(html)]
        self.assertNotIn("1797250740", phones)
        self.assertNotIn("1699999999", phones)
        self.assertIn("(512) 555-0148", phones)
        self.assertNotIn("512) 555-0148", phones)

        # Bare timestamp cannot overwrite verified Overture phone
        winner, source, _ = pick_across_sources((None, None, None), ("+15125550150", OVERTURE, None))
        self.assertEqual((winner, source), ("+15125550150", OVERTURE))

    def test_compact_html_preserves_body_for_large_cms_pages(self):
        giant_style = "<style>" + ("body { color: #000; } " * 10_000) + "</style>"
        body = "<body><h1>Fluid Meter Service</h1><p>" + ("Austin water meter calibration and backflow testing. " * 40) + "</p></body>"
        raw = f"<html><head><title>Fluid Meter</title>{giant_style}</head>{body}</html>"
        self.assertGreater(len(raw), 150_000)
        compacted = compact_html_for_audit(raw, max_chars=150_000)
        evidence = extract_evidence(compacted, "https://fluidmeter.example/", is_homepage=True)
        self.assertEqual(evidence.title, "Fluid Meter")
        self.assertEqual(evidence.h1_count, 1)
        self.assertGreater(evidence.word_count, 200)


class EvidenceBackedScoringAndWorkerTests(unittest.IsolatedAsyncioTestCase):
    def test_only_supported_website_opportunities_outrank_blocked_sites(self):
        blocked = score_site_lead(
            ScoringInputs(
                business_name="ARS / Rescue Rooter",
                category="plumbing",
                city="Austin",
                state="TX",
                address="8619 Wall St",
                source="overture",
                website_url="https://www.ars.com/",
                fetch_ok=False,
                last_error="Website access restricted (HTTP 403)",
                extracted={"phone": "+12545550151", "email": "social@fixture.example.org"},
            )
        )
        from dataclasses import replace
        unlisted = ScoringInputs(
            business_name="Roger's Plumbing Inc.",
            category="plumbing",
            city="Austin",
            state="TX",
            address="815 Brazos St",
            source="overture",
            website_url=None,
            fetch_ok=False,
            last_error="No website URL provided",
            extracted={"phone": "+15125550152"},
        )
        no_website = score_site_lead(unlisted)
        supported = score_site_lead(replace(unlisted, extracted={
            **unlisted.extracted, "website_confidence": "strong_absence"
        }))
        audited = score_site_lead(
            ScoringInputs(
                business_name="Excalibur Plumbing",
                category="plumbing",
                city="Austin",
                state="TX",
                address="401 Congress Ave",
                source="overture",
                website_url="https://www.excaliburplumbing.com/",
                fetch_ok=True,
                extracted={"phone": "+15125550145", "email": "service@excaliburplumbing.example.org", "platform": "custom"},
                crawl={"ok": True, "merged_text": "plumbing repair " * 120, "contact_clues": ["service@excaliburplumbing.example.org"],
                       "pages": [{"label": "HOME", "text": "plumbing repair " * 200}, {"label": "CONTACT", "text": "contact"}]},
                seo_audit={"site_score": 65, "html_pages": 2, "pages_with_title": 2, "pages_with_json_ld": 1,
                           "pages": [{"page_type": "home", "word_count": 400}]},
            )
        )
        self.assertGreater(audited.final_score, no_website.final_score)
        self.assertGreater(supported.final_score, blocked.final_score)
        self.assertLess(no_website.final_score, blocked.final_score)
        self.assertIn("could not be audited", blocked.recommended_outreach_angle.lower())
        self.assertIn("unverified", " ".join(blocked.dimension_reasons["outreach_potential"]).lower())
        self.assertIn("presence inconclusive", " ".join(no_website.dimension_reasons["outreach_potential"]).lower())
        self.assertIn("no website listed", no_website.recommended_outreach_angle.lower())

    async def test_worker_treats_404_and_mismatched_site_as_terminal_with_truthful_reason(self):
        fetch_404 = FetchResult("https://dead.example/", "https://dead.example/", False, 404, None, None, "HTTP 404", failure_kind=FailureKind.FETCH_FAILED)
        self.assertTrue(_is_terminal_fetch_failure(fetch_404))
        self.assertEqual(_sanitized_audit_failure_reason(fetch_404), "Website not found (HTTP 404)")

        childcare_html = "<html><head><title>Creative Child Care Preschool</title></head><body><p>Infant daycare enrollment in Ohio. Call 614-555-0144.</p></body></html>"
        fetch_mismatch = FetchResult("https://creativechildcareinc.example/", "https://creativechildcareinc.example/", True, 200, childcare_html, "Infant daycare enrollment in Ohio", None)
        seed = SeedRow("Butler Plumbing", "plumbing", "https://creativechildcareinc.example/", "Austin", "TX", phone="+15125550147", source="overture")
        notes: list[str] = []

        async def _fake_fetch(url):
            return fetch_mismatch

        runtime = SimpleNamespace(url_resolver=_resolver)
        with patch("workers.pipeline.validate_worker_url", return_value=(True, None)):
            res = await _process_one_seed(
                runtime, workspace_id="ws", run_id=1, seed=seed,
                fetcher=SimpleNamespace(fetch_fast=_fake_fetch), crawler=object(),
                db_lock=asyncio.Lock(),
                publish=lambda *a, **kw: self.fail("Mismatched website should not publish audit"),
                failure_note=notes,
            )
        self.assertEqual(res[:2], (False, False))
        self.assertTrue(notes and "unrelated" in notes[-1].lower())


    async def test_early_business_mismatch_skips_browser_and_browser_timeout_keeps_http(self):
        # 1. Early mismatch on HTTP stops before launching Chromium
        url = "https://creativechildcareinc.example/"
        childcare_html = (
            "<html><head><title>Creative Child Care Preschool</title></head>"
            "<body><img loading='lazy' src='/a.jpg'><p>" + ("Infant daycare and preschool enrollment. " * 20) + "</p></body></html>"
        )
        http = _ScriptedEngine(
            "http",
            frozenset({"html", "http"}),
            {
                url: CrawlResponse(
                    url, url, 200, childcare_html, "Infant daycare and preschool enrollment " * 20, (), "text/html",
                    None, "http", None, len(childcare_html), 0.05,
                    downloaded_bytes=1200, decompressed_bytes=len(childcare_html),
                )
            },
        )
        browser = _ScriptedEngine("browser", frozenset({"html", "browser", "javascript"}), {})
        reg = CrawlerRegistry()
        reg.register(http)
        reg.register(browser)
        router = CrawlerRouter(reg, resolver=_resolver)

        with tempfile.TemporaryDirectory() as tmp:
            res = await router.execute_adaptive(
                url,
                profile="balanced",
                cache=PageCache(Path(tmp)),
                business_checker=lambda fu, h, t: website_matches_business(
                    business_name="Butler Plumbing", category="plumbing", city="Austin",
                    phone="+15125550147", final_url=fu, html=h, visible_text=t,
                ),
            )
        self.assertFalse(res.home_fetch.success)
        self.assertIn("unrelated", (res.home_fetch.error or "").lower())
        self.assertEqual(len(browser.calls), 0)

        # 2. If browser promotion times out on an INTERACTION_REQUIRED SSR page, keep valid HTTP HTML
        ok_url = "https://slowscriptplumb.example/"
        ok_html = (
            "<html><head><title>Slow Script Plumbing</title></head>"
            "<body><img loading='lazy' src='/a.jpg'><h1>Slow Script Plumbing</h1><p>"
            + ("Residential plumbing and drain repairs in Austin Texas. " * 15)
            + "</p></body></html>"
        )
        http2 = _ScriptedEngine(
            "http",
            frozenset({"html", "http"}),
            {
                ok_url: CrawlResponse(
                    ok_url, ok_url, 200, ok_html, "Residential plumbing " * 20, (), "text/html",
                    None, "http", None, len(ok_html), 0.05,
                    downloaded_bytes=1500, decompressed_bytes=len(ok_html),
                )
            },
        )
        browser2 = _ScriptedEngine(
            "browser",
            frozenset({"html", "browser", "javascript"}),
            {
                ok_url: CrawlResponse(
                    ok_url, None, None, None, None, None, None, None, "browser", None, None, 10.0,
                    failure=FailureKind.TIMEOUT, error="Crawl deadline exceeded",
                )
            },
        )
        reg2 = CrawlerRegistry()
        reg2.register(http2)
        reg2.register(browser2)
        router2 = CrawlerRouter(reg2, resolver=_resolver)

        with tempfile.TemporaryDirectory() as tmp:
            res2 = await router2.execute_adaptive(ok_url, profile="balanced", cache=PageCache(Path(tmp)))
        self.assertTrue(res2.home_fetch.success)
        self.assertIn("Slow Script Plumbing", res2.home_fetch.html or "")
        self.assertIn("browser_promotion_timeout_kept_http", res2.budget.resource_limit_events)

    def test_policy_denied_egress_403_reports_unreachable_not_access_restricted(self):
        fetch_dns = FetchResult(
            "http://dead.example/", None, False, 403, None, None,
            "Egress gateway denied destination", failure_kind=FailureKind.POLICY_DENIED,
        )
        self.assertEqual(
            _sanitized_audit_failure_reason(fetch_dns),
            "Website unreachable (DNS or destination unavailable)",
        )


class MultiCountryVolumeDefectTests(unittest.IsolatedAsyncioTestCase):
    def test_overture_category_terms_cover_2026_taxonomy_and_plurals(self):
        from src.discovery.overture import overture_category_terms

        self.assertIn("dental_clinic", overture_category_terms("dentist"))
        self.assertIn("dental_clinic", overture_category_terms("dentists"))
        self.assertIn("roofing", overture_category_terms("roofing contractor"))
        self.assertIn("roofing", overture_category_terms("roofing contractors"))
        self.assertIn("interior_design", overture_category_terms("interior designer"))
        self.assertIn("interior_design", overture_category_terms("interior designers"))
        self.assertEqual(overture_category_terms("beauty salon"), ("beauty_salon",))
        self.assertEqual(overture_category_terms("beauty salons"), ("beauty_salon",))

    def test_osm_canonical_url_preserves_www_and_rejects_booking_portals(self):
        from src.discovery.osm import _canonical_url

        self.assertEqual(_canonical_url("https://www.chiswickparkdental.co.uk/"), "https://www.chiswickparkdental.co.uk/")
        self.assertIsNone(_canonical_url("https://www.fresha.com/a/salon-123"))
        self.assertIsNone(_canonical_url("https://www.opentable.com.au/r/test"))
        self.assertIsNone(_canonical_url("https://www.menulog.com.au/restaurants-test/menu"))
        self.assertIsNone(_canonical_url("https://linktr.ee/apollobeautysalon"))
        self.assertIsNone(_canonical_url("https://www.nhs.uk/Services/dentists/Overview/DefaultView.aspx"))

    def test_international_phones_kept_while_uk_company_numbers_and_example_email_rejected(self):
        html = (
            "<html><body>"
            "<p>Company No. 13984070. Registered in England 13316455. Fragment 213- 2323.</p>"
            "<p>Sydney: 02 9241 1422 | Dubai: 050 123 4567 | London: 020 7946 0123</p>"
            "<p>Template placeholder info@example.com and real bookings@brightsmile.co.uk</p>"
            "</body></html>"
        )
        phones = [c.value for c in extract_phone_candidates(html)]
        self.assertNotIn("13984070.", phones)
        self.assertNotIn("13984070", phones)
        self.assertNotIn("13316455", phones)
        self.assertNotIn("213- 2323", phones)
        self.assertIn("02 9241 1422", phones)
        self.assertIn("050 123 4567", phones)
        self.assertIn("020 7946 0123", phones)

        emails = [c.value for c in extract_email_candidates(html)]
        self.assertNotIn("info@example.com", emails)
        self.assertIn("bookings@brightsmile.co.uk", emails)

    def test_oversized_cms_html_compacted_in_http_fast_fetch_while_huge_text_still_blocked(self):
        from src.net.limited_http import LimitedResponse
        from src.scraping.browser_fetch import http_fast_fetch

        giant_css = "<style>" + ("a{color:red;}" * 70_000) + "</style>"
        cms_html = f"<html><head><title>Toronto Salon</title>{giant_css}</head><body><h1>Toronto Salon</h1><p>Call 416-555-0199</p></body></html>"
        self.assertGreater(len(cms_html), 800_000)

        raw_bytes = cms_html.encode("utf-8")
        with patch(
            "src.net.limited_http.bounded_get",
            return_value=LimitedResponse(200, {"content-type": "text/html"}, raw_bytes, 120_000, len(raw_bytes)),
        ), patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=lambda u, **kw: u):
            res = asyncio.run(http_fast_fetch("https://salon.example/", max_html_chars=800_000, return_on_render_needed=False))
        self.assertIsNotNone(res)
        self.assertTrue(res.success)
        self.assertIn("Toronto Salon", res.html or "")

        # Pure non-script/style text bomb exceeding max_html_chars still fails LIMIT_EXCEEDED
        bomb_html = ("<html><body>" + ("x" * 900_000) + "</body></html>").encode("utf-8")
        with patch(
            "src.net.limited_http.bounded_get",
            return_value=LimitedResponse(200, {"content-type": "text/html"}, bomb_html, 120_000, len(bomb_html)),
        ), patch("src.scraping.browser_fetch.validate_public_http_url", side_effect=lambda u, **kw: u):
            res_bomb = asyncio.run(http_fast_fetch("https://bomb.example/", max_html_chars=800_000, return_on_render_needed=False))
        self.assertIsNotNone(res_bomb)
        self.assertFalse(res_bomb.success)
        self.assertEqual(res_bomb.failure_kind, FailureKind.LIMIT_EXCEEDED)

    def test_transfer_budget_signals_on_exhausted_and_worker_treats_it_as_transient(self):
        from src.scraping.isolated_service import TransferBudget

        fired: list[bool] = []
        budget = TransferBudget(100, on_exhausted=lambda: fired.append(True))
        self.assertTrue(budget.consume(60))
        self.assertEqual(fired, [])
        self.assertFalse(budget.consume(60))
        self.assertTrue(budget.exhausted)
        self.assertEqual(fired, [True])
        # Second consume does not re-fire callback
        self.assertFalse(budget.consume(10))
        self.assertEqual(fired, [True])

        exhausted_fetch = FetchResult(
            "https://site.example/", None, False, None, None, None,
            "Crawler lifetime transfer budget exhausted; restart crawler",
            failure_kind=FailureKind.LIMIT_EXCEEDED,
        )
        self.assertFalse(_is_terminal_fetch_failure(exhausted_fetch))

    async def test_adaptive_bare_apex_www_fallback_and_deferred_ssr_interaction(self):
        apex_url = "https://chiswickdental.example/"
        www_url = "https://www.chiswickdental.example/"
        contact_url = "https://www.chiswickdental.example/contact"
        home_html = (
            "<html><head><title>Chiswick Dental</title></head><body><h1>Chiswick Dental Practice</h1>"
            + ("<p>Private and NHS dental care in Chiswick London.</p>" * 8)
            + "<img loading='lazy' src='/hero.jpg'><a href='/contact'>Contact Us</a></body></html>"
        )
        contact_html = (
            "<html><head><title>Contact</title></head><body><h1>Contact Chiswick Dental</h1>"
            "<p>Email <a href='mailto:info@chiswickdental.example'>info@chiswickdental.example</a> "
            "or call 020 8994 1234.</p></body></html>"
        )
        http = _ScriptedEngine(
            "http",
            frozenset({"html", "http"}),
            {
                apex_url: CrawlResponse(
                    apex_url, None, None, None, None, None, None, None, "http", None, None, 0.2,
                    failure=FailureKind.TRANSIENT, error="TLS handshake failed",
                ),
                www_url: CrawlResponse(
                    www_url, www_url, 200, home_html, "Chiswick Dental Practice " * 15, (), "text/html",
                    None, "http", None, len(home_html), 0.05, downloaded_bytes=1200, decompressed_bytes=len(home_html),
                ),
                contact_url: CrawlResponse(
                    contact_url, contact_url, 200, contact_html, "Contact Chiswick Dental", (), "text/html",
                    None, "http", None, len(contact_html), 0.05, downloaded_bytes=800, decompressed_bytes=len(contact_html),
                ),
            },
        )
        browser = _ScriptedEngine("browser", frozenset({"html", "browser", "javascript"}), {})
        reg = CrawlerRegistry()
        reg.register(http)
        reg.register(browser)
        router = CrawlerRouter(reg, resolver=_resolver)

        with tempfile.TemporaryDirectory() as tmp:
            res = await router.execute_adaptive(apex_url, profile="balanced", cache=PageCache(Path(tmp)))
        self.assertTrue(res.home_fetch.success)
        self.assertEqual(res.home_fetch.final_url, www_url)
        # Deferred interactive hint to HTTP subpage crawl -> zero Chromium launches!
        self.assertEqual(len(browser.calls), 0)
        self.assertIsNotNone(res.crawl)
        self.assertEqual(res.crawl.contact_signals.email, "info@chiswickdental.example")
        self.assertEqual(res.crawl.contact_signals.phone, "020 8994 1234")

    def test_no_fabricated_opportunities_on_failed_unprobed_or_early_stopped_sites(self):
        from src.opportunities import detect_opportunities
        from src.seo.site_audit import audit_site
        from src.scraping.focused_crawler import PageRecord

        # 1. Failed fetch (404 / blocked / DNS) must yield ZERO opportunities.
        failed_signals = ScoringInputs(
            extracted={"business_name": "Dead Site", "platform": "unknown", "complexity": "unknown", "load_speed": "unknown"},
            business_name="Dead Site",
            category="plumbing",
            city="Austin",
            state="TX",
            website_url="https://deadsite.example/",
            fetch_ok=False,
            last_error="Website not found (HTTP 404)",
        )
        self.assertEqual(detect_opportunities(failed_signals).opportunity_count, 0)

        # 2. Clean 1-page early-stopped site with unprobed robots/sitemap & direct contact
        # must NOT fabricate local_seo (unprobed robots/sitemap), contact_funnel_improvement,
        # content_improvement, or technical_modernization (unknown platform, no legacy signals).
        clean_html = (
            "<html><head><title>Excalibur Plumbing Austin</title>"
            "<meta name='description' content='Licensed Austin plumbers providing water heater and drain repair.'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<script type='application/ld+json'>{\"@context\":\"https://schema.org\",\"@type\":\"Plumber\",\"name\":\"Excalibur Plumbing\"}</script>"
            "</head><body><h1>Excalibur Plumbing</h1>"
            + ("<p>Licensed Austin residential and commercial plumbing repair services.</p>" * 25)
            + "<p>Call (512) 555-0153 or email service@excalibur.example</p></body></html>"
        )
        seo = audit_site([PageRecord("https://excalibur.example/", "HOME", "Excalibur", "text " * 100, clean_html)], "https://excalibur.example/", probe=None)
        self.assertFalse(seo.well_known_probed)
        signals = ScoringInputs(
            extracted={
                "business_name": "Excalibur Plumbing",
                "phone": "(512) 555-0153",
                "email": "service@excalibur.example",
                "platform": "unknown",
                "complexity": "unknown",
                "load_speed": "unknown",
                "extraction_success": True,
            },
            business_name="Excalibur Plumbing",
            category="plumbing",
            city="Austin",
            state="TX",
            website_url="https://excalibur.example/",
            fetch_ok=True,
            crawl={
                "ok": True,
                "merged_text": "plumbing " * 250,
                "contact_clues": ["service@excalibur.example", "(512) 555-0153"],
                "pages": [{"url": "https://excalibur.example/", "label": "HOME", "text": "plumbing " * 250}],
            },
            seo_audit=seo.to_dict(),
        )
        lead_score = score_site_lead(signals)
        report = detect_opportunities(signals, lead_score=lead_score)
        cats = {o.category for o in report.opportunities}
        self.assertNotIn("local_seo", cats)
        self.assertNotIn("contact_funnel_improvement", cats)
        self.assertNotIn("content_improvement", cats)
        self.assertNotIn("technical_modernization", cats)

    def test_overture_dedupes_identical_name_and_address_while_preserving_branches(self):
        from src.discovery.overture import _exact_duplicate_key

        c1 = BusinessCandidate(
            business_name="Alpine Roofing Construction",
            category="roofing",
            url="https://alpineroofingconstruction.com/",
            phone="(214) 528-9897",
            address="13528 Floyd Cir, Dallas, TX, 75243, US",
            osm_id="uuid-1",
            osm_type="overture",
            source="overture",
        )
        c2 = BusinessCandidate(
            business_name="alpine roofing construction",
            category="roofing",
            url="https://alpineroofingconstruction.com/",
            phone="(214) 528-9897",
            address="13528 Floyd Cir, Dallas, TX, 75243, US",
            osm_id="uuid-2",
            osm_type="overture",
            source="overture",
        )
        branch = BusinessCandidate(
            business_name="Alpine Roofing Construction",
            category="roofing",
            url="https://alpineroofingconstruction.com/",
            phone="(214) 555-9999",
            address="2203 Obenchain St, Dallas, TX, 75212, US",
            osm_id="uuid-3",
            osm_type="overture",
            source="overture",
        )
        self.assertEqual(_exact_duplicate_key(c1), _exact_duplicate_key(c2))
        self.assertNotEqual(_exact_duplicate_key(c1), _exact_duplicate_key(branch))

    async def test_engine_unavailable_during_crawler_recycle_raises_transient_worker_error(self):
        from src.scraping.engine_router import EngineUnavailableError
        from src.url_loader import SeedRow
        from workers.credits import TransientWorkerError
        from workers.pipeline import _process_one_seed

        class _RecyclingFetcher:
            adaptive = True
            crawl_profile = "balanced"

            async def crawl_adaptive(self, *args, **kwargs):
                raise EngineUnavailableError("isolated: Authenticated crawler socket unavailable")

        class _DummyRuntime:
            url_resolver = staticmethod(lambda host: ["93.184.216.34"])

        seed = SeedRow(url="https://salon.example/", business_name="Salon", category="beauty_salon", city="Toronto", state="ON", source="overture")
        with self.assertRaises(TransientWorkerError):
            await _process_one_seed(
                _DummyRuntime(),
                workspace_id="ws-1",
                run_id=1,
                seed=seed,
                fetcher=_RecyclingFetcher(),
                crawler=None,
                db_lock=asyncio.Lock(),
            )


class GeoCoverageAndResumableBatchTests(unittest.IsolatedAsyncioTestCase):
    def test_geo_polygon_and_multilingual_locality_filtering(self):
        from src.discovery.geo import geojson_bbox, is_within_requested_area, point_in_geojson

        # Square polygon [0..10 lon, 0..10 lat] with an interior hole [4..6, 4..6]
        poly = {
            "type": "Polygon",
            "coordinates": [
                [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0], [0.0, 0.0]],
                [[4.0, 4.0], [6.0, 4.0], [6.0, 6.0], [4.0, 6.0], [4.0, 4.0]],
            ],
        }
        self.assertEqual(geojson_bbox(poly), (0.0, 0.0, 10.0, 10.0))
        self.assertTrue(point_in_geojson(2.0, 2.0, poly))
        self.assertFalse(point_in_geojson(5.0, 5.0, poly))  # inside hole
        self.assertFalse(point_in_geojson(12.0, 2.0, poly))  # outside

        # MultiPolygon approximating Dubai (excluding Sharjah to the northeast inside same bbox)
        dubai_poly = {
            "type": "MultiPolygon",
            "coordinates": [
                [[[55.0, 24.9], [55.38, 24.9], [55.38, 25.28], [55.0, 25.28], [55.0, 24.9]]],
            ],
        }
        # Arabic locality 'دبي', empty '', and subdistrict inside Dubai polygon -> accepted
        self.assertTrue(is_within_requested_area(
            lat=25.19, lon=55.27, locality="دبي", address="Business Bay", country="AE",
            target_city="Dubai", target_country="ae", alt_names=("دبي", "Dubai"),
            boundary_geojson=dubai_poly, bbox=(24.8, 54.9, 25.4, 55.6),
        )[0])
        self.assertTrue(is_within_requested_area(
            lat=25.18, lon=55.26, locality="", address="Al Quoz", country="AE",
            target_city="Dubai", target_country="ae", alt_names=("دبي",),
            boundary_geojson=dubai_poly, bbox=(24.8, 54.9, 25.4, 55.6),
        )[0])
        self.assertTrue(is_within_requested_area(
            lat=25.18, lon=55.29, locality="Dubai Design District", address="", country="AE",
            target_city="Dubai", target_country="ae", alt_names=("دبي",),
            boundary_geojson=dubai_poly, bbox=(24.8, 54.9, 25.4, 55.6),
        )[0])
        # Sharjah inside bbox but outside Dubai polygon -> rejected
        self.assertFalse(is_within_requested_area(
            lat=25.35, lon=55.42, locality="الشارقة", address="Sharjah", country="AE",
            target_city="Dubai", target_country="ae", alt_names=("دبي",),
            boundary_geojson=dubai_poly, bbox=(24.8, 54.9, 25.4, 55.6),
        )[0])
        # Explicit country mismatch -> rejected even inside coordinates
        self.assertFalse(is_within_requested_area(
            lat=25.19, lon=55.27, locality="Dubai", address="", country="US",
            target_city="Dubai", target_country="ae", alt_names=("دبي",),
            boundary_geojson=dubai_poly, bbox=(24.8, 54.9, 25.4, 55.6),
        )[0])
        # Without polygon fallback: multilingual alt_names & subdistrict match, foreign city rejected
        self.assertTrue(is_within_requested_area(
            lat=25.19, lon=55.27, locality="دبي", address="", country="AE",
            target_city="Dubai", target_country="ae", alt_names=("دبي",),
            boundary_geojson=None, bbox=(24.8, 54.9, 25.4, 55.6),
        )[0])
        self.assertFalse(is_within_requested_area(
            lat=33.02, lon=-96.70, locality="Plano", address="100 Main St", country="US",
            target_city="Dallas", target_country="us", alt_names=(),
            boundary_geojson=None, bbox=(32.6, -97.0, 33.1, -96.5),
        )[0])

    def test_overture_polygon_filtering_wider_scan_and_1000_limit(self):
        from src.discovery.cache import DiskCache
        from src.discovery.models import DiscoveryQuery
        from src.discovery.nominatim import GeocodeResult
        from src.discovery.overture import OvertureProvider

        dubai_poly = {
            "type": "Polygon",
            "coordinates": [[[55.0, 24.9], [55.38, 24.9], [55.38, 25.28], [55.0, 25.28], [55.0, 24.9]]],
        }
        place = GeocodeResult(
            lat=25.2, lon=55.27, display_name="Dubai, UAE",
            country="United Arab Emirates", place_id="dxb-1",
            bbox=(24.9, 55.0, 25.28, 55.38),
            raw={"address": {"country_code": "ae"}},
            boundary_geojson=dubai_poly,
            alt_names=("دبي", "Dubai"),
        )
        calls: list[int] = []

        def fake_query(*, limit, **kwargs):
            calls.append(limit)
            rows = []
            # First 150 rows are outside polygon (Sharjah), followed by valid in-polygon Arabic Dubai rows
            for i in range(150):
                rows.append({
                    "id": f"shj-{i}", "name": f"Sharjah Interiors {i}", "primary_category": "interior_design",
                    "category_rank": 0, "websites": [f"https://shj{i}.example/"], "phones": [], "emails": [],
                    "addresses": [{"freeform": f"{i} Corniche", "locality": "الشارقة", "country": "AE"}],
                    "confidence": 0.95, "lat": 25.35, "lon": 55.45,
                })
            # In-polygon Arabic Dubai rows + 1 exact duplicate
            rows.append({
                "id": "dxb-1", "name": "Al Wasl Interiors", "primary_category": "interior_design",
                "category_rank": 0, "websites": ["https://alwasl.example/"], "phones": ["+97141234567"], "emails": [],
                "addresses": [{"freeform": "Office 12, Business Bay", "locality": "دبي", "country": "AE"}],
                "confidence": 0.9, "lat": 25.19, "lon": 55.27,
            })
            rows.append({
                "id": "dxb-1-dup", "name": "Al Wasl Interiors", "primary_category": "interior_design",
                "category_rank": 0, "websites": ["https://alwasl.example/"], "phones": ["+97141234567"], "emails": [],
                "addresses": [{"freeform": "Office 12, Business Bay", "locality": "Dubai", "country": "AE"}],
                "confidence": 0.85, "lat": 25.19, "lon": 55.27,
            })
            for i in range(10):
                rows.append({
                    "id": f"dxb-extra-{i}", "name": f"Dubai Studio {i}", "primary_category": "interior_design",
                    "category_rank": 0, "websites": [f"https://dxb{i}.example/"], "phones": [], "emails": [],
                    "addresses": [{"freeform": f"Tower {i}", "locality": "", "country": "AE"}],
                    "confidence": 0.8 + i * 0.01, "lat": 25.18, "lon": 55.26,
                })
            return rows[:limit]

        with tempfile.TemporaryDirectory() as tmp:
            provider = OvertureProvider(parquet_path="local.parquet", cache=DiskCache(Path(tmp), ttl_hours=1), query_fn=fake_query)
            with patch("src.discovery.overture.geocode", return_value=place):
                # limit=5 -> fetch_cap=155 -> hits 5+ valid rows in Dubai, excludes Sharjah & exact duplicate
                results = provider.search(DiscoveryQuery(category="interior designers", location="Dubai"), limit=5)
                self.assertEqual(len(results), 5)
                self.assertTrue(all(not r.osm_id.startswith("shj-") for r in results))
                self.assertEqual(len({r.business_name for r in results}), 5)
                # Confirm cap=1000 is honored (not clamped to 500)
                calls.clear()
                provider.search(DiscoveryQuery(category="interior designers", location="Dubai"), limit=1000)
                self.assertGreaterEqual(calls[0], 1000)

    def test_branch_safe_dedupe_across_discovery_and_identity_matching(self):
        from src.discovery.base import DiscoveryProvider
        from src.discovery.discovery import discover_candidates
        from src.discovery.models import DiscoveryQuery
        from src.storage.identity import branch_identity, exact_business_dedupe_key, match_business
        from src.storage.leads import LeadUpsert

        # Same brand + corporate URL at different coordinates/addresses MUST stay separate
        k_branch1 = exact_business_dedupe_key(
            business_name="Bupa Dental Care", address="10 High St", url="https://bupa.co.uk/",
            phone="+442071111111", latitude=51.50, longitude=-0.10, country="GB",
        )
        k_branch2 = exact_business_dedupe_key(
            business_name="Bupa Dental Care", address="45 Oxford St", url="https://bupa.co.uk/",
            phone="+442071111111", latitude=51.52, longitude=-0.14, country="GB",
        )
        self.assertNotEqual(k_branch1, k_branch2)

        # No-address branches at distinct coordinates sharing corporate phone+URL stay separate
        k_noaddr1 = exact_business_dedupe_key(
            business_name="Chain Cafe", url="https://chain.example/", phone="+448001234567",
            latitude=51.5000, longitude=-0.1000, country="GB",
        )
        k_noaddr2 = exact_business_dedupe_key(
            business_name="Chain Cafe", url="https://chain.example/", phone="+448001234567",
            latitude=51.5500, longitude=-0.2000, country="GB",
        )
        self.assertNotEqual(k_noaddr1, k_noaddr2)

        # Same name + same street address in different states stay separate
        self.assertNotEqual(
            exact_business_dedupe_key(business_name="Acme", address="1 Main St", state="IL", country="US"),
            exact_business_dedupe_key(business_name="Acme", address="1 Main St", state="MA", country="US"),
        )

        # discover_candidates collapses exact duplicates across different UUIDs while preserving branches
        class _StubProvider(DiscoveryProvider):
            name = "stub"
            def search(self, query, *, radius=None, limit=None):
                return [
                    BusinessCandidate("Alpine Roofing", category="roofing", url="https://alpine.example/",
                                      address="13528 Floyd Cir", state="TX", country="US",
                                      osm_id="u1", osm_type="overture", source="overture"),
                    BusinessCandidate("Alpine Roofing", category="roofing", url="https://alpine.example/",
                                      address="13528 Floyd Cir", state="TX", country="US",
                                      osm_id="u2", osm_type="overture", source="overture"),
                    BusinessCandidate("Alpine Roofing", category="roofing", url="https://alpine.example/",
                                      address="2203 Obenchain St", state="TX", country="US",
                                      osm_id="u3", osm_type="overture", source="overture"),
                ]

        with patch("src.discovery.discovery.get_provider", return_value=_StubProvider()):
            found = discover_candidates([DiscoveryQuery("roofing contractors", "Dallas, TX")], provider="stub")
        self.assertEqual(len(found), 2)
        self.assertEqual([c.address for c in found], ["13528 Floyd Cir", "2203 Obenchain St"])

        # Storage match_business: collapses different provider IDs at identical name+address,
        # preserves distinct addresses and same-host different-page review candidates.
        prior_lead = LeadUpsert(
            website_url="https://alpine.example/", business_name="Alpine Roofing",
            category="roofing", city="Dallas", state="TX", country="US",
            address="13528 Floyd Cir", osm_id="u1", osm_type="overture",
        )
        rows = [{
            "business_id": "biz-1",
            "branch_identity": branch_identity(prior_lead),
            "website_url": "https://alpine.example/",
            "website_url_normalized": "https://alpine.example",
        }]
        dup_different_uuid = LeadUpsert(
            website_url="https://alpine.example/", business_name="Alpine Roofing",
            category="roofing", city="Dallas", state="TX", country="US",
            address="13528 Floyd Cir", osm_id="u2", osm_type="overture",
        )
        branch_different_addr = LeadUpsert(
            website_url="https://alpine.example/", business_name="Alpine Roofing",
            category="roofing", city="Dallas", state="TX", country="US",
            address="2203 Obenchain St", osm_id="u3", osm_type="overture",
        )
        self.assertEqual(match_business(dup_different_uuid, rows), "biz-1")
        self.assertIsNone(match_business(branch_different_addr, rows))

    def test_discover_job_request_allows_up_to_1000_and_batch_size(self):
        from pydantic import ValidationError
        from api.schemas import DiscoverJobRequest

        req = DiscoverJobRequest(category="restaurants", location="Toronto", limit=1000, batch_size=50)
        self.assertEqual(req.limit, 1000)
        self.assertEqual(req.batch_size, 50)
        with self.assertRaises(ValidationError):
            DiscoverJobRequest(category="restaurants", location="Toronto", limit=1001)
        with self.assertRaises(ValidationError):
            DiscoverJobRequest(category="restaurants", location="Toronto", limit=100, batch_size=5)

    async def test_durable_resumable_batching_continuation_retries_and_cancellation(self):
        from dataclasses import asdict
        from src.storage.job_seeds import seed_key
        from src.url_loader import SeedRow
        from workers.config import WorkerSettings
        from workers.credits import TransientWorkerError
        from workers.pipeline import WorkerRuntime, _execute_durable_crawl_seeds

        # In-memory stand-in for PostgresJobSeedRepository to verify batching orchestration offline.
        class _FakeJobSeeds:
            def __init__(self):
                self.rows: dict[str, dict[str, Any]] = {}
                self.terminated: list[tuple[str, str]] = []

            def ensure(self, ws, jid, seeds):
                for idx, seed in enumerate(seeds):
                    k = seed_key(idx, seed.url, seed.business_name)
                    self.rows.setdefault(k, {
                        "seed_key": k, "seed_index": idx, "seed_json": asdict(seed),
                        "status": "pending", "attempts": 0, "billable": False,
                        "extraction_ok": False, "cost_usd": 0.0, "input_tokens": 0,
                        "output_tokens": 0, "llm_skipped": False, "lead_id": None,
                        "indexed_at": None, "token": None,
                    })

            def claim(self, ws, jid, key, *, lease_s=1200):
                row = self.rows[key]
                if fake_jobs.status in ("canceled", "failed", "completed"):
                    return None
                if row["status"] in ("completed", "permanent_failure", "canceled"):
                    return None
                row["status"] = "running"
                row["attempts"] += 1
                row["token"] = f"tok-{key}-{row['attempts']}"
                return row["token"]

            def renew(self, ws, jid, key, token, *, lease_s=1200):
                return True

            def record_cost(self, ws, jid, key, token, *, cost_usd, input_tokens, output_tokens):
                return True

            def publish(self, ws, jid, key, token, lead_repo, writer, **vals):
                row = self.rows[key]
                lead_id = writer() if writer is not None else None
                row.update({
                    "status": "completed", "billable": bool(vals["billable"]),
                    "extraction_ok": bool(vals["extraction_ok"]),
                    "lead_id": lead_id if lead_id is not None else (row["seed_index"] + 100),
                    "token": None,
                })
                return True

            def fail(self, ws, jid, key, token, *, retryable, error):
                row = self.rows[key]
                row["status"] = "retryable_failure" if retryable else "permanent_failure"
                row["token"] = None
                return True

            def mark_indexed(self, ws, jid, key):
                self.rows[key]["indexed_at"] = "now"

            def terminate(self, ws, jid, status, *, error=None):
                fake_jobs.status = status
                self.terminated.append((jid, status))
                return status

            def summary(self, ws, jid):
                rows = list(self.rows.values())
                terminal = {"completed", "permanent_failure", "canceled"}
                return {
                    "total": len(rows),
                    "processed": sum(r["status"] in terminal for r in rows),
                    "failed": sum(r["status"] in ("permanent_failure", "canceled") or (r["status"] == "completed" and not r["extraction_ok"] and bool(r["seed_json"].get("url"))) for r in rows),
                    "ok": sum(r["status"] == "completed" and r["extraction_ok"] for r in rows),
                    "consumed": sum(r["status"] == "completed" and r["billable"] for r in rows),
                    "planned": sum(bool(r["seed_json"].get("url")) for r in rows),
                    "cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0, "llm_skipped": 0,
                    "unfinished": sum(r["status"] not in terminal for r in rows),
                    "claimable": sum(r["status"] not in terminal for r in rows),
                    "attempts_by_index": {r["seed_index"]: r["attempts"] for r in rows if r["status"] not in terminal},
                    "pending_index": [(r["seed_key"], r["lead_id"]) for r in rows if r["status"] == "completed" and r["lead_id"] and r["indexed_at"] is None],
                    "remaining": {r["seed_index"] for r in rows if r["status"] not in terminal},
                }

        class _FakeJobsRepo:
            def __init__(self):
                self.status = "running"
            def get_job(self, ws, jid):
                return {"id": jid, "workspace_id": ws, "job_type": "discover_and_crawl", "status": self.status, "params_json": {"limit": 5, "batch_size": 2}}
            def update_job_progress(self, *a, **kw):
                pass
            def append_event(self, *a, **kw):
                pass

        class _FakeLeadsRepo:
            def __init__(self):
                self.run_starts = 0
                self.completed_runs = 0
                self.updated_stats = []
            def start_run(self, ws, *, job_id=None):
                self.run_starts += 1
                return 77
            def update_run_stats(self, ws, run_id, stats):
                self.updated_stats.append((run_id, stats.total_urls_processed))
            def complete_run(self, ws, run_id):
                self.completed_runs += 1
            def find_business(self, ws, lead):
                return None

        class _FakePublisher:
            def __init__(self):
                self.events: list[dict[str, Any]] = []
            async def emit(self, ws, jid, **kwargs):
                self.events.append(kwargs)

        class _FakeFetcherCM:
            async def __aenter__(self):
                return object()
            async def __aexit__(self, *a):
                return False

        fake_exec = _FakeJobSeeds()
        fake_jobs = _FakeJobsRepo()
        fake_leads = _FakeLeadsRepo()
        indexed_ids: list[int] = []
        continuations: list[dict[str, Any]] = []

        class _FakeSearch:
            def index_lead(self, lead_id):
                indexed_ids.append(lead_id)

        async def _enqueue(ws, jid, job_type, params, *, continuation_id, defer_s=1):
            continuations.append({"job_id": jid, "continuation_id": continuation_id, "defer_s": defer_s})

        repos = SimpleNamespace(
            backend="postgres", engine=object(), jobs=fake_jobs, leads=fake_leads,
            workspaces=SimpleNamespace(get_workspace=lambda ws: {"plan_tier": "pro"}),
        )
        runtime = WorkerRuntime(
            settings=WorkerSettings(enforce_credits=False, crawl_batch_size=2, max_seed_attempts=2, retry_delay_s=7),
            repositories=repos,
            artifact_store=object(),
            publisher=_FakePublisher(),
            browser_semaphore=asyncio.Semaphore(1),
            fetcher_factory=lambda: _FakeFetcherCM(),
            crawler_factory=lambda n: object(),
            url_resolver=lambda h: ["93.184.216.34"],
            search_factory=lambda ws: _FakeSearch(),
            continuation_enqueuer=_enqueue,
        )
        seeds = [
            SeedRow(business_name=f"Biz {i}", category="restaurant", url=f"https://biz{i}.example/",
                    city="Toronto", state="ON", source="overture")
            for i in range(5)
        ]

        # Seed 0 fails transiently on attempt 1, then succeeds on retry attempt 2; seeds 1..4 succeed immediately.
        seed_calls: dict[str, int] = {}

        async def _fake_process_one(rt, *, seed, publish, **kw):
            seed_calls[seed.business_name] = seed_calls.get(seed.business_name, 0) + 1
            if seed.business_name == "Biz 0" and seed_calls[seed.business_name] == 1:
                raise TransientWorkerError("Timeout on Biz 0")
            publish(lambda: None, billable=True, extraction_ok=True, cost_usd=0.0,
                    input_tokens=0, output_tokens=0, llm_skipped=True)
            return True, True, 0.0, 0, 0, True

        with patch("workers.pipeline.PostgresJobSeedRepository", return_value=fake_exec), \
             patch("workers.pipeline._process_one_seed", side_effect=_fake_process_one):
            # Batch 1: processes Biz 0 (retryable_failure, attempts=1) and Biz 1 (completed) -> enqueues continuation
            r1 = await _execute_durable_crawl_seeds(
                runtime, workspace_id="ws-1", job_id="job-1", seeds=seeds,
                max_pages_per_site=3, max_llm_cost_usd=None, no_index=False,
                is_final_attempt=False, batch_size=2,
            )
            self.assertEqual(r1["status"], "running")
            self.assertTrue(r1["resumed_next_batch"])
            self.assertEqual(r1["processed"], 1)
            self.assertEqual(r1["remaining"], 4)
            self.assertEqual(len(indexed_ids), 1)  # incremental indexing after batch 1!
            self.assertEqual(fake_leads.completed_runs, 0)
            self.assertEqual(continuations[-1]["defer_s"], 1)  # fresh seeds still waiting

            # Batch 2: fresh Biz 2 & Biz 3 run BEFORE retrying Biz 0!
            r2 = await _execute_durable_crawl_seeds(
                runtime, workspace_id="ws-1", job_id="job-1", seeds=seeds,
                max_pages_per_site=3, max_llm_cost_usd=None, no_index=False,
                is_final_attempt=False, batch_size=2,
            )
            self.assertEqual(r2["status"], "running")
            self.assertEqual(r2["processed"], 3)
            self.assertEqual(len(indexed_ids), 3)
            self.assertEqual(seed_calls["Biz 0"], 1)  # still cooled down while fresh seeds ran

            # Batch 3: finishes Biz 4 (fresh) + retries Biz 0 (attempt 2 -> succeeds!) -> job completes!
            r3 = await _execute_durable_crawl_seeds(
                runtime, workspace_id="ws-1", job_id="job-1", seeds=seeds,
                max_pages_per_site=3, max_llm_cost_usd=None, no_index=False,
                is_final_attempt=False, batch_size=2,
            )
            self.assertEqual(r3["status"], "completed")
            self.assertEqual(r3["processed"], 5)
            self.assertEqual(len(indexed_ids), 5)
            self.assertEqual(fake_leads.completed_runs, 1)
            self.assertEqual(fake_exec.terminated, [("job-1", "completed")])

        # Verify persistent transient failure exhausts max_seed_attempts and saves listing cleanly
        # while honoring retry_delay_s when only retries remain.
        fake_exec2 = _FakeJobSeeds()
        fake_jobs2 = _FakeJobsRepo()
        continuations2: list[dict[str, Any]] = []

        async def _enqueue2(ws, jid, job_type, params, *, continuation_id, defer_s=1):
            continuations2.append({"job_id": jid, "continuation_id": continuation_id, "defer_s": defer_s})

        saved_listings: list[str] = []
        runtime2 = WorkerRuntime(
            settings=WorkerSettings(enforce_credits=False, crawl_batch_size=2, max_seed_attempts=2, retry_delay_s=9),
            repositories=SimpleNamespace(
                backend="postgres", engine=object(), jobs=fake_jobs2, leads=fake_leads,
                workspaces=SimpleNamespace(get_workspace=lambda ws: {"plan_tier": "pro"}),
            ),
            artifact_store=object(),
            publisher=_FakePublisher(),
            browser_semaphore=asyncio.Semaphore(1),
            fetcher_factory=lambda: _FakeFetcherCM(),
            crawler_factory=lambda n: object(),
            url_resolver=lambda h: ["93.184.216.34"],
            search_factory=lambda ws: _FakeSearch(),
            continuation_enqueuer=_enqueue2,
        )

        async def _always_timeout(rt, *, seed, failure_note=None, **kw):
            if failure_note is not None:
                failure_note.append("Website timed out during audit")
            raise TransientWorkerError("Timeout")

        def _record_saved_listing(rt, ws, run_id, seed, *, reason):
            saved_listings.append(f"{seed.business_name}:{reason}")
            return 999

        # Wire fake_exec2.claim to read fake_jobs2.status
        fake_jobs = fake_jobs2
        with patch("workers.pipeline.PostgresJobSeedRepository", return_value=fake_exec2), \
             patch("workers.pipeline._process_one_seed", side_effect=_always_timeout), \
             patch("workers.pipeline._persist_failed_seed_row", side_effect=_record_saved_listing):
            s1 = await _execute_durable_crawl_seeds(
                runtime2, workspace_id="ws-1", job_id="job-2", seeds=seeds[:1],
                max_pages_per_site=3, max_llm_cost_usd=None, no_index=True,
                is_final_attempt=False, batch_size=2,
            )
            self.assertEqual(s1["status"], "running")
            self.assertEqual(continuations2[-1]["defer_s"], 9)  # retry-only backoff
            s2 = await _execute_durable_crawl_seeds(
                runtime2, workspace_id="ws-1", job_id="job-2", seeds=seeds[:1],
                max_pages_per_site=3, max_llm_cost_usd=None, no_index=True,
                is_final_attempt=False, batch_size=2,
            )
            self.assertEqual(s2["status"], "completed")
            self.assertEqual(saved_listings, ["Biz 0:Website timed out during audit"])

    async def test_egress_gateway_signals_recycle_once_and_worker_dedupes_active_job(self):
        from src.net.egress_gateway import EgressGateway, _LimitState
        from src.net.network_policy import EgressLimits, NetworkMode, NetworkProfile
        from workers.tasks import _ACTIVE_JOBS, _run_task_with_retry

        fired: list[bool] = []
        profile = NetworkProfile(
            mode=NetworkMode.BUILT_IN_EGRESS,
            limits=EgressLimits(max_aggregate_bytes=100, max_connection_bytes=200),
        )
        gw = EgressGateway(profile, on_aggregate_exhausted=lambda: fired.append(True))
        st = _LimitState(max_connection_bytes=200)
        self.assertTrue(gw._consume_bytes(st, 60, direction="received"))
        self.assertEqual(fired, [])
        self.assertFalse(gw._consume_bytes(st, 60, direction="received"))
        self.assertEqual(fired, [True])
        self.assertFalse(gw.health_snapshot()["gateway_available"])
        # Subsequent checks do not re-fire callback
        self.assertFalse(gw._consume_bytes(st, 10, direction="received"))
        self.assertEqual(fired, [True])

        # Duplicate concurrent task for an already-active job returns running without executing handler
        called = 0

        async def _handler(*a, **kw):
            nonlocal called
            called += 1
            return {"status": "completed"}

        active_key = "ws-dup:job-dup"
        _ACTIVE_JOBS.add(active_key)
        try:
            res = await _run_task_with_retry(
                {"runtime": SimpleNamespace(settings=SimpleNamespace(job_max_tries=3, retry_delay_s=5))},
                workspace_id="ws-dup",
                job_id="job-dup",
                params={},
                handler=_handler,
            )
            self.assertEqual(res, {"status": "running", "deduped_in_worker": True})
            self.assertEqual(called, 0)
        finally:
            _ACTIVE_JOBS.discard(active_key)


if __name__ == "__main__":
    unittest.main()

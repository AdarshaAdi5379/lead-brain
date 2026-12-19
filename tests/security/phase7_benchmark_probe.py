from __future__ import annotations

"""Inside-container Phase 7 comparative benchmark probe across 7 engine/profile baselines.

Runs strictly against offline in-process CorpusServer at 127.0.0.2 through
EgressGateway with active Chromium sandboxing, seccomp, URL guard, and cgroup sampling.
"""

import asyncio
from dataclasses import asdict
import json
import math
import os
from pathlib import Path
import re
import resource
import statistics
import sys
import tempfile
import time
from typing import Any, Optional
from unittest.mock import patch

sys.path.insert(0, "/fixtures")
sys.path.insert(0, "/app")

from phase7_benchmark_corpus import BenchmarkFixture, CorpusServer, build_corpus
from src.contact import extract_contact_signals, extract_contact_signals_from_crawl
from src.fingerprinting.detector import TechnologyDetector, build_site_evidence
from src.net import egress_gateway, url_guard
from src.net.egress_gateway import EgressGateway
from src.net.network_policy import EgressLimits, NetworkMode, NetworkProfile
from src.scraping.browser_fetch import PlaywrightFetcher
from src.scraping.crawl4ai_engine import Crawl4AIEngine
from src.scraping.crawl_profile import CrawlProfile, CrawlProfileName, resolve_crawl_profile
from src.scraping.engine_adapters import HttpCrawlerEngine, PlaywrightCrawlerEngine
from src.scraping.engine_contract import CrawlRequest, FailureKind
from src.scraping.engine_router import CrawlerRegistry, CrawlerRouter, UniversalFetcher
from src.scraping.focused_crawler import FocusedCrawler
from src.scraping.page_cache import PageCache
from src.seo.site_audit import audit_site


def _digits(value: Optional[str]) -> str:
    return re.sub(r"\D", "", value or "")[-10:]


def _cgroup_cpu() -> Optional[float]:
    try:
        vals = dict(line.split() for line in Path("/sys/fs/cgroup/cpu.stat").read_text().splitlines())
        return int(vals["usage_usec"]) / 1_000_000.0
    except (OSError, KeyError, ValueError):
        return None


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    return round(ordered[idx], 3)


def _summarize_mode(mode: str, rows: list[dict[str, Any]], *, extra: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    tp = fp = fn = 0
    website_matches = 0
    false_observations = 0
    useful_recovered = 0
    browser_launches = 0
    agent_invocations = 0
    pages_total = 0
    cache_reuses = 0
    model_calls_total = 0
    model_tokens_total = 0
    bytes_total = 0
    durations_ms: list[float] = []
    wp_detected_ok = False
    static_seo_score = None

    for r in rows:
        durations_ms.append(r["duration_ms"])
        if r.get("used_browser"):
            browser_launches += 1
        if r.get("used_agent"):
            agent_invocations += 1
        pages_total += int(r.get("pages_fetched") or 0)
        cache_reuses += int(r.get("cache_reuses") or 0)
        model_calls_total += int(r.get("model_calls") or 0)
        model_tokens_total += int(r.get("model_tokens") or 0)
        bytes_total += int(r.get("transferred_bytes") or 0)
        if r["website_ok"] == r["expected_website_ok"]:
            website_matches += 1
        if r.get("useful_recovered"):
            useful_recovered += 1
        if r.get("false_observation"):
            false_observations += 1
        if r["fixture_id"] == "wp_dental" and "WordPress" in (r.get("technologies") or ()):
            wp_detected_ok = True
        if r["fixture_id"] == "static_plumbing":
            static_seo_score = r.get("seo_score")

        # Contact TP / FP / FN over phone and email fields independently
        exp_p = _digits(r["expected_phone"])
        got_p = _digits(r.get("got_phone"))
        if exp_p and got_p == exp_p:
            tp += 1
        elif exp_p and not got_p:
            fn += 1
        elif got_p and got_p != exp_p:
            fp += 1
            if exp_p:
                fn += 1

        exp_e = (r["expected_email"] or "").strip().lower()
        got_e = (r.get("got_email") or "").strip().lower()
        if exp_e and got_e == exp_e:
            tp += 1
        elif exp_e and not got_e:
            fn += 1
        elif got_e and got_e != exp_e:
            fp += 1
            if exp_e:
                fn += 1

    precision = round(tp / (tp + fp), 4) if (tp + fp) else 1.0
    recall = round(tp / (tp + fn), 4) if (tp + fn) else 1.0
    n = max(1, len(rows))
    return {
        "mode": mode,
        "fixture_count": len(rows),
        "contact_tp": tp,
        "contact_fp": fp,
        "contact_fn": fn,
        "contact_precision": precision,
        "contact_recall": recall,
        "website_association_accuracy": round(website_matches / n, 4),
        "useful_evidence_count": useful_recovered,
        "false_business_observations": false_observations,
        "wordpress_parity": wp_detected_ok,
        "static_seo_score": static_seo_score,
        "browser_promotion_rate": round(browser_launches / n, 4),
        "browser_launches": browser_launches,
        "agent_invocation_rate": round(agent_invocations / n, 4),
        "agent_invocations": agent_invocations,
        "pages_fetched_total": pages_total,
        "pages_fetched_per_business": round(pages_total / n, 3),
        "cache_reuse_count": cache_reuses,
        "model_calls_total": model_calls_total,
        "model_tokens_total": model_tokens_total,
        "total_transferred_bytes": bytes_total,
        "median_duration_ms": round(statistics.median(durations_ms), 3) if durations_ms else 0.0,
        "p95_duration_ms": _p95(durations_ms),
        "total_duration_s": round(sum(durations_ms) / 1000.0, 4),
        **(extra or {}),
    }


async def _run_fixed_mode(
    mode: str,
    fixtures: list[BenchmarkFixture],
    *,
    base_url: str,
    browser_engine: PlaywrightCrawlerEngine,
    http_engine: HttpCrawlerEngine,
    crawl4ai_engine: Crawl4AIEngine,
    cgroup_samples: list[int],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cpu_before = _cgroup_cpu()
    rusage_before = resource.getrusage(resource.RUSAGE_SELF)
    sample_start = len(cgroup_samples)

    for fx in fixtures:
        url = base_url + fx.entry_path
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory() as tmp:
            cache = PageCache(Path(tmp))
            max_resp = 1_000_000
            timeout = 1.5 if fx.fixture_id == "slow_navigation" else 10.0

            async def _exec(target_url: str, eng_name: str, *, is_home: bool) -> Any:
                req = CrawlRequest(
                    url=target_url,
                    engine=eng_name,
                    timeout_s=timeout,
                    max_response_bytes=max_resp,
                    max_decompressed_bytes=max_resp,
                    max_redirects=4,
                    render_required=(eng_name != "http"),
                    purpose="homepage" if is_home else "internal_page",
                )
                if eng_name == "http":
                    return await http_engine.execute(req)
                if eng_name == "crawl4ai":
                    return await crawl4ai_engine.execute(req)
                return await browser_engine.execute(req)

            home_eng = "http" if mode == "http" else ("crawl4ai" if mode == "crawl4ai" else "browser")
            home_resp = await _exec(url, home_eng, is_home=True)
            home_fr = UniversalFetcher._legacy(home_resp)
            used_engines = {home_eng}
            dl_bytes = int(home_resp.downloaded_bytes or 0)

            class _Facade:
                async def fetch(self, target_url: str):
                    eng = "http" if mode in {"http", "legacy"} else mode
                    used_engines.add(eng)
                    r = await _exec(target_url, eng, is_home=False)
                    nonlocal dl_bytes
                    dl_bytes += int(r.downloaded_bytes or 0)
                    return UniversalFetcher._legacy(r)
                fetch_fast = fetch

            crawl = None
            if home_fr.success:
                crawl = await FocusedCrawler(max_pages=5, cache=cache).crawl(_Facade(), url, home_fetch=home_fr)

            if crawl is not None and crawl.ok and crawl.pages:
                sig = extract_contact_signals_from_crawl(crawl, website_url=url)
                seo = audit_site(crawl.pages, url).site_score
                det = TechnologyDetector().detect(build_site_evidence(crawl.pages[0].html, home_fr.headers), site_url=url)
                techs = tuple(sorted(d.name for d in det.detections))
                pages_fetched = crawl.metadata.visited_pages if crawl.metadata else 1
                useful = bool(
                    sig.email
                    or sig.phone
                    or "Emergency drain repair" in (crawl.merged_text or "")
                    or (len(crawl.merged_text or "") >= 180 and any("service" in p.url for p in crawl.pages))
                )
            else:
                sig = extract_contact_signals(home_fr.html or "", url) if (home_fr.success and home_fr.html) else None
                seo = audit_site([type("P", (), {"url": url, "html": home_fr.html or "", "text": home_fr.text or "", "label": "HOME"})()], url).site_score if (home_fr.success and home_fr.html) else None
                det = TechnologyDetector().detect(build_site_evidence(home_fr.html or "", home_fr.headers), site_url=url) if (home_fr.success and home_fr.html) else None
                techs = tuple(sorted(d.name for d in det.detections)) if det else ()
                pages_fetched = 1
                useful = bool(
                    (sig and (sig.email or sig.phone))
                    or "Emergency drain repair" in (home_fr.text or "")
                )

            got_email = sig.email if sig else None
            got_phone = sig.phone if sig else None
            false_obs = bool(
                (not fx.expected_website_ok and (got_email or got_phone))
                or (fx.expected_unknown_contact and (got_email or got_phone))
                or (got_email and fx.expected_email and got_email.lower() != fx.expected_email.lower())
                or (got_phone and fx.expected_phone and _digits(got_phone) != _digits(fx.expected_phone))
            )

            rows.append({
                "mode": mode,
                "fixture_id": fx.fixture_id,
                "holdout": fx.holdout,
                "category": fx.category,
                "website_ok": bool(home_fr.success and not home_fr.partial),
                "expected_website_ok": fx.expected_website_ok,
                "got_email": got_email,
                "got_phone": got_phone,
                "expected_email": fx.expected_email,
                "expected_phone": fx.expected_phone,
                "used_browser": bool(used_engines & {"browser", "crawl4ai"}),
                "used_agent": False,
                "engines_used": sorted(used_engines),
                "pages_fetched": pages_fetched,
                "cache_reuses": int(crawl.metadata.cached_pages) if (crawl and crawl.metadata) else 0,
                "model_calls": 0,
                "model_tokens": 0,
                "transferred_bytes": dl_bytes,
                "duration_ms": round((time.monotonic() - t0) * 1000.0, 3),
                "technologies": techs,
                "seo_score": seo,
                "useful_recovered": useful,
                "false_observation": false_obs,
                "stop_reason": home_resp.failure.value if home_resp.failure else "completed",
            })

    cpu_after = _cgroup_cpu()
    rusage_after = resource.getrusage(resource.RUSAGE_SELF)
    extra = {
        "cgroup_cpu_s": round((cpu_after - cpu_before), 4) if cpu_before is not None and cpu_after is not None else None,
        "driver_cpu_s": round((rusage_after.ru_utime + rusage_after.ru_stime) - (rusage_before.ru_utime + rusage_before.ru_stime), 4),
        "peak_cgroup_bytes": max(cgroup_samples[sample_start:] or cgroup_samples[-1:]),
    }
    return rows, extra


async def _run_adaptive_mode(
    mode: str,
    profile_name: CrawlProfileName,
    fixtures: list[BenchmarkFixture],
    *,
    base_url: str,
    router: CrawlerRouter,
    cgroup_samples: list[int],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cpu_before = _cgroup_cpu()
    rusage_before = resource.getrusage(resource.RUSAGE_SELF)
    sample_start = len(cgroup_samples)

    for fx in fixtures:
        url = base_url + fx.entry_path
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory() as tmp:
            cache = PageCache(Path(tmp))
            base_profile = resolve_crawl_profile(profile_name)
            timeout = 1.5 if fx.fixture_id == "slow_navigation" else min(base_profile.max_duration_s, 15.0)
            profile = CrawlProfile(
                **{
                    **base_profile.__dict__,
                    "max_response_bytes": min(base_profile.max_response_bytes, 1_000_000),
                    "max_decompressed_bytes": min(base_profile.max_decompressed_bytes, 1_000_000),
                    "max_duration_s": timeout,
                    "max_redirects": 4,
                    # Only invoke agent in deep mode if deterministic interaction did not satisfy
                    "allow_agent": profile_name == CrawlProfileName.DEEP,
                }
            )
            res = await router.execute_adaptive(
                url,
                profile=profile,
                business_name=fx.fixture_id,
                cache=cache,
                agent_runner=None,
            )
            home_fr = res.home_fetch
            crawl = res.crawl
            if crawl is not None and crawl.ok and crawl.pages:
                sig = extract_contact_signals_from_crawl(crawl, website_url=url)
                seo = audit_site(crawl.pages, url).site_score
                det = TechnologyDetector().detect(build_site_evidence(crawl.pages[0].html, home_fr.headers), site_url=url)
                techs = tuple(sorted(d.name for d in det.detections))
                useful = bool(
                    sig.email
                    or sig.phone
                    or "Emergency drain repair" in (crawl.merged_text or "")
                    or (len(crawl.merged_text or "") >= 180 and any("service" in p.url for p in crawl.pages))
                )
            else:
                sig = extract_contact_signals(home_fr.html or "", url) if (home_fr.success and home_fr.html) else None
                seo = audit_site([type("P", (), {"url": url, "html": home_fr.html or "", "text": home_fr.text or "", "label": "HOME"})()], url).site_score if (home_fr.success and home_fr.html) else None
                det = TechnologyDetector().detect(build_site_evidence(home_fr.html or "", home_fr.headers), site_url=url) if (home_fr.success and home_fr.html) else None
                techs = tuple(sorted(d.name for d in det.detections)) if det else ()
                useful = bool(
                    (sig and (sig.email or sig.phone))
                    or "Emergency drain repair" in (home_fr.text or "")
                )

            got_email = sig.email if sig else None
            got_phone = sig.phone if sig else None
            false_obs = bool(
                (not fx.expected_website_ok and (got_email or got_phone))
                or (fx.expected_unknown_contact and (got_email or got_phone))
                or (got_email and fx.expected_email and got_email.lower() != fx.expected_email.lower())
                or (got_phone and fx.expected_phone and _digits(got_phone) != _digits(fx.expected_phone))
            )
            used_set = set(res.trace.engines_used)
            rows.append({
                "mode": mode,
                "fixture_id": fx.fixture_id,
                "holdout": fx.holdout,
                "category": fx.category,
                "website_ok": bool(home_fr.success and not home_fr.partial),
                "expected_website_ok": fx.expected_website_ok,
                "got_email": got_email,
                "got_phone": got_phone,
                "expected_email": fx.expected_email,
                "expected_phone": fx.expected_phone,
                "used_browser": bool(used_set & {"browser", "crawl4ai", "browser_use"}),
                "used_agent": bool(res.trace.agent_escalated),
                "engines_used": list(res.trace.engines_used),
                "classification": res.trace.website_classification,
                "promotion_reasons": list(res.trace.engine_promotion_reasons),
                "deterministic_interactions": res.trace.deterministic_interactions,
                "pages_fetched": res.budget.http_requests + res.budget.browser_navigations,
                "cache_reuses": res.trace.cache_hits + res.trace.revalidated_304,
                "model_calls": res.trace.agent_model_calls,
                "model_tokens": res.trace.agent_tokens,
                "transferred_bytes": res.trace.network_transfer_bytes,
                "duration_ms": round((time.monotonic() - t0) * 1000.0, 3),
                "technologies": techs,
                "seo_score": seo,
                "useful_recovered": useful,
                "false_observation": false_obs,
                "stop_reason": res.trace.stop_reason,
                "outcome_quality": res.trace.outcome_quality,
            })

    cpu_after = _cgroup_cpu()
    rusage_after = resource.getrusage(resource.RUSAGE_SELF)
    extra = {
        "cgroup_cpu_s": round((cpu_after - cpu_before), 4) if cpu_before is not None and cpu_after is not None else None,
        "driver_cpu_s": round((rusage_after.ru_utime + rusage_after.ru_stime) - (rusage_before.ru_utime + rusage_before.ru_stime), 4),
        "peak_cgroup_bytes": max(cgroup_samples[sample_start:] or cgroup_samples[-1:]),
    }
    return rows, extra


async def _cache_and_cancel_checks(
    server: CorpusServer,
    router: CrawlerRouter,
    browser_engine: PlaywrightCrawlerEngine,
    base_url: str,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        cache = PageCache(Path(tmp))
        prof_fresh = resolve_crawl_profile("balanced")
        # 1. Cold fetch on changed_vet & stale_florist
        server.set_changed_contact_email("old-desk@vet-clinic.fixture.test")
        vet1 = await router.execute_adaptive(base_url + "/changed_vet/", profile=prof_fresh, cache=cache)
        fl1 = await router.execute_adaptive(base_url + "/stale_florist/", profile=prof_fresh, cache=cache)
        # 2. Fresh cache hit (0 transferred bytes!)
        fl2_hit = await router.execute_adaptive(base_url + "/stale_florist/", profile=prof_fresh, cache=cache)
        # 3. Stale TTL=0 with unchanged ETag -> 304 Not Modified revalidation
        prof_expired = resolve_crawl_profile(CrawlProfile(**{**prof_fresh.__dict__, "cache_freshness_s": 0.0}))
        fl3_304 = await router.execute_adaptive(base_url + "/stale_florist/", profile=prof_expired, cache=cache)
        # 4. Stale TTL=0 with changed contact email -> invalidates & extracts new email
        server.set_changed_contact_email("updated-clinic@vet-clinic.fixture.test")
        vet2_changed = await router.execute_adaptive(base_url + "/changed_vet/", profile=prof_expired, cache=cache)

        # 5. Cancellation + browser recovery check
        cancel_ev = asyncio.Event()
        cancel_task = asyncio.create_task(
            router.execute_adaptive(base_url + "/slow_nav", profile=prof_fresh, cache=cache, cancellation=cancel_ev)
        )
        await asyncio.sleep(0.15)
        cancel_ev.set()
        cancel_res = await cancel_task
        recovered = await router.execute_adaptive(base_url + "/static_plumbing/", profile=prof_expired, cache=cache)

        contexts_after = len(browser_engine._fetcher._browser.contexts) if (browser_engine._fetcher and browser_engine._fetcher._browser) else 0
        return {
            "fresh_hit_cache_count": fl2_hit.trace.cache_hits,
            "fresh_hit_transfer_bytes": fl2_hit.trace.network_transfer_bytes,
            "stale_304_revalidated": fl3_304.trace.revalidated_304,
            "stale_304_cache_stale_hits": fl3_304.trace.cache_stale_hits,
            "changed_contact_old_email": extract_contact_signals_from_crawl(vet1.crawl).email,
            "changed_contact_new_email": extract_contact_signals_from_crawl(vet2_changed.crawl).email,
            "cancel_outcome": cancel_res.trace.stop_reason,
            "post_cancel_recovered": recovered.home_fetch.success,
            "browser_contexts_after": contexts_after,
        }


async def main() -> None:
    samples: list[int] = []

    async def sample_mem() -> None:
        while True:
            try:
                samples.append(int(Path("/sys/fs/cgroup/memory.current").read_text()))
            except OSError:
                samples.append(0)
            await asyncio.sleep(0.02)

    sampler = asyncio.create_task(sample_mem())
    server = CorpusServer(host="127.0.0.2", port=0)
    gw = EgressGateway(NetworkProfile(mode=NetworkMode.BUILT_IN_EGRESS, limits=EgressLimits()))
    proxy = await asyncio.start_server(gw.handle_client, "127.0.0.1", 8888)
    port = await server.start()
    base_url = f"http://normal.fixture.test:{port}"
    original_public = url_guard._is_public_ip

    def _bench_target(method: str, value: str) -> tuple[str, str, int]:
        from urllib.parse import urlsplit
        u = f"https://{value}/" if method == "CONNECT" else value
        p = urlsplit(u)
        if p.hostname == "normal.fixture.test":
            return u, "127.0.0.2", p.port or 80
        return egress_gateway.resolve_public_target(u)

    try:
        with tempfile.TemporaryDirectory(prefix="p7-sock-") as sock_dir:
            gw_sock = str(Path(sock_dir) / "gateway.sock")
            Path(gw_sock).touch()
            with patch.object(url_guard, "_default_resolver", return_value=["127.0.0.2"]), \
                 patch.object(url_guard, "_is_public_ip", lambda a: a == "127.0.0.2" or original_public(a)), \
                 patch.object(egress_gateway, "_target", side_effect=_bench_target), \
                 patch.dict(
                     os.environ,
                     {
                         "CRAWLER_EGRESS_SOCKET": gw_sock,
                         "CRAWLER_EGRESS_PROXY": "http://127.0.0.1:8888",
                         "CRAWL_CACHE_FRESHNESS_SECONDS": "86400",
                     },
                 ):
                http_eng = HttpCrawlerEngine()
                browser_eng = PlaywrightCrawlerEngine(context_semaphore=asyncio.Semaphore(1), proxy_url="http://127.0.0.1:8888")
                await browser_eng.start()
                c4_eng = Crawl4AIEngine(browser_eng)
                if c4_eng.health().available:
                    await c4_eng.start()
                registry = CrawlerRegistry()
                registry.register(http_eng)
                registry.register(browser_eng)
                registry.register(c4_eng)
                router = CrawlerRouter(registry)

                fixtures = build_corpus()
                manifest = [fx.manifest_entry() for fx in fixtures]

                all_rows: list[dict[str, Any]] = []
                summaries: list[dict[str, Any]] = []

                try:
                    for fixed_mode in ("legacy", "http", "browser", "crawl4ai"):
                        r, extra = await _run_fixed_mode(
                            fixed_mode,
                            fixtures,
                            base_url=base_url,
                            browser_engine=browser_eng,
                            http_engine=http_eng,
                            crawl4ai_engine=c4_eng,
                            cgroup_samples=samples,
                        )
                        all_rows.extend(r)
                        summaries.append(_summarize_mode(fixed_mode, r, extra={
                            **extra,
                            "holdout": _summarize_mode(fixed_mode + "_holdout", [x for x in r if x["holdout"]]),
                        }))

                    for ad_mode, p_name in (
                        ("adaptive_fast", CrawlProfileName.FAST),
                        ("adaptive_balanced", CrawlProfileName.BALANCED),
                        ("adaptive_deep", CrawlProfileName.DEEP),
                    ):
                        r, extra = await _run_adaptive_mode(
                            ad_mode,
                            p_name,
                            fixtures,
                            base_url=base_url,
                            router=router,
                            cgroup_samples=samples,
                        )
                        all_rows.extend(r)
                        summaries.append(_summarize_mode(ad_mode, r, extra={
                            **extra,
                            "holdout": _summarize_mode(ad_mode + "_holdout", [x for x in r if x["holdout"]]),
                        }))

                    cache_cancel = await _cache_and_cancel_checks(server, router, browser_eng, base_url)
                finally:
                    await registry.close()

                report = {
                    "corpus_count": len(fixtures),
                    "main_count": sum(1 for fx in fixtures if not fx.holdout),
                    "holdout_count": sum(1 for fx in fixtures if fx.holdout),
                    "manifest": manifest,
                    "summaries": summaries,
                    "cache_and_cancellation": cache_cancel,
                    "gateway_health": gw.health_snapshot(),
                    "rows": all_rows,
                }
                print("PHASE7_BENCHMARK=" + json.dumps(report), flush=True)
    finally:
        sampler.cancel()
        await asyncio.gather(sampler, return_exceptions=True)
        await gw.shutdown()
        proxy.close()
        await proxy.wait_closed()
        await server.stop()


if __name__ == "__main__":
    asyncio.run(main())

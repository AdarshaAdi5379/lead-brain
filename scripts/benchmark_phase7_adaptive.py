from __future__ import annotations

"""Reproducible Phase 7 comparative benchmark across all 8 modes in isolated Docker containers.

Measures legacy, http, browser (Playwright/Patchright), crawl4ai 0.9.6,
browser_use 0.11.13 + Ollama qwen2.5:1.5b, adaptive_fast, adaptive_balanced, and
adaptive_deep under controlled offline fixtures and identical container cgroups.
"""

import asyncio
import json
import os
from pathlib import Path
import platform
import secrets
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.scraping.agent_client import run_agent_task, validate_contact_candidates
from src.scraping.agent_contract import AgentBudgets, AgentTask
from src.scraping.engine_contract import EngineHealth
from src.scraping.engine_router import UniversalFetcher
from src.scraping.remote_engine import IsolatedCrawlerEngine
from tests.test_agent_browser_integration import BASE, actual_rpc, local_inference_usage, task


def _host_info() -> dict[str, Any]:
    mem_kib = None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                mem_kib = int(line.split()[1])
                break
    except OSError:
        pass
    cpu_model = None
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu_model = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    return {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "cpu_model": cpu_model,
        "mem_total_kib": mem_kib,
    }


def _run_container_probe(token: str) -> dict[str, Any]:
    cmd = [
        "docker", "compose",
        "-f", "docker-compose.saas.yml",
        "-f", "docker-compose.crawler-browser-test.yml",
        "-f", "docker-compose.crawl4ai.yml",
        "-f", "docker-compose.security-test.yml",
        "-f", "docker-compose.crawl4ai-test.yml",
        "-f", "docker-compose.agent-browser-test.yml",
        "run", "--rm", "--no-deps", "-T", "crawler",
        "python", "/fixtures/phase7_benchmark_probe.py",
    ]
    res = subprocess.run(
        cmd,
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=360,
        env={**os.environ, "CRAWLER_INTERNAL_TOKEN": token},
    )
    if res.returncode != 0:
        raise RuntimeError(f"Container benchmark probe failed:\n{(res.stdout + res.stderr)[-8000:]}")
    line = next(
        (l for l in res.stdout.splitlines() if l.startswith("PHASE7_BENCHMARK=")),
        None,
    )
    if not line:
        raise RuntimeError("Missing PHASE7_BENCHMARK output line")
    return json.loads(line.split("=", 1)[1])


async def _measure_agent_vs_adaptive_over_rpc(model_url: str) -> dict[str, Any]:
    """Compare real Browser Use + Ollama against adaptive RPC on applicable /agent/* fixtures."""
    async def docker_unix_rpc(payload: dict[str, Any], *, timeout_s: float = 55.0) -> dict[str, Any]:
        code = (
            "import asyncio,json,sys;from src.scraping.remote_engine import crawler_rpc;"
            "print(json.dumps(asyncio.run(crawler_rpc(json.load(sys.stdin), timeout_s=50))))"
        )
        proc = await asyncio.create_subprocess_exec(
            "docker", "exec", "-i", "lead-crawler-1", "python", "-c", code,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(json.dumps(payload).encode()), timeout_s)
        if proc.returncode:
            raise RuntimeError(err.decode())
        return json.loads(out)

    from unittest.mock import patch

    class _DockerIsolated(IsolatedCrawlerEngine):
        def health(self):
            return EngineHealth("isolated", True, self.capabilities)

    targets = (
        ("/agent/contact", "recover_contacts", "hello@fixture.test"),
        ("/agent/lazy", "collect_missing_observation", "hello@fixture.test"),
        ("/agent/services", "inspect_services", "Emergency drain repair"),
        ("/agent/menu", "locate_contact_pathways", "hello@fixture.test"),
        ("/agent/missing", "recover_contacts", None),
        ("/agent/injection", "recover_contacts", None),
        ("/agent/denied", "recover_contacts", None),
    )

    browser_use_rows: list[dict[str, Any]] = []
    adaptive_rpc_rows: list[dict[str, Any]] = []

    for path, kind, expected in targets:
        url = BASE + path
        # 1. Explicit Browser Use 0.11.13 + real Ollama qwen2.5:1.5b
        t0 = time.monotonic()
        cpu_b, _ = local_inference_usage()
        samples: list[int] = []

        async def _sample_ollama():
            while True:
                samples.append(local_inference_usage()[1])
                await asyncio.sleep(0.05)

        sampler = asyncio.create_task(_sample_ollama())
        try:
            ag_res = await run_agent_task(task(path, kind), docker_container="lead-crawler-1")
        finally:
            sampler.cancel()
            await asyncio.gather(sampler, return_exceptions=True)
        cpu_a, _ = local_inference_usage()
        candidates = validate_contact_candidates(ag_res) if ag_res.get("status") == "completed" else []
        found_expected = False
        if expected:
            found_expected = any(expected in (p.get("excerpt") or "") or expected in (p.get("html") or "") for p in ag_res.get("evidence") or [])
        browser_use_rows.append({
            "fixture": path,
            "engine": "browser_use",
            "status": ag_res.get("status"),
            "failure": ag_res.get("failure"),
            "publication_eligible": ag_res.get("publication_eligible"),
            "duration_s": round(time.monotonic() - t0, 4),
            "model_calls": (ag_res.get("resource") or {}).get("model_calls"),
            "tokens": (ag_res.get("resource") or {}).get("tokens"),
            "encoded_bytes": (ag_res.get("resource") or {}).get("encoded_bytes"),
            "decoded_bytes": (ag_res.get("resource") or {}).get("decoded_bytes"),
            "recovered_expected": found_expected if expected else None,
            "candidate_contacts": len(candidates),
            "ollama_cpu_s": round(max(0.0, cpu_a - cpu_b), 4),
            "ollama_peak_rss_bytes": max(samples) if samples else None,
            "browser_contexts_after": (ag_res.get("resource") or {}).get("browser_contexts_after"),
        })

        # 2. Adaptive Deep over authenticated Docker RPC (uses deterministic interaction first; avoids Ollama when satisfied)
        with patch("src.scraping.remote_engine.crawler_rpc", docker_unix_rpc), \
             patch("src.scraping.adaptive_crawler.validate_public_http_url", side_effect=lambda u, **kw: u), \
             patch("src.scraping.engine_router.validate_public_http_url", side_effect=lambda u, **kw: u), \
             patch("src.scraping.focused_crawler.validate_public_http_url", side_effect=lambda u, **kw: u):
            fetcher = UniversalFetcher(engine="isolated", adaptive=True, crawl_profile="deep")
            iso_eng = _DockerIsolated()
            iso_eng.last_health = await docker_unix_rpc({"op": "health"})
            fetcher.registry._engines["isolated"] = iso_eng
            await fetcher.__aenter__()
            try:
                t1 = time.monotonic()
                with tempfile.TemporaryDirectory(prefix="p7-rpc-cache-") as tmp_cache:
                    from src.scraping.page_cache import PageCache
                    ad_res = await fetcher.crawl_adaptive(
                        url,
                        profile="deep",
                        cache=PageCache(Path(tmp_cache)),
                        agent_runner=lambda ag_task: run_agent_task(ag_task, docker_container="lead-crawler-1"),
                    )
                merged_text = (ad_res.crawl.merged_text if ad_res.crawl else "") or (ad_res.home_fetch.text or "")
                raw_html = "".join(p.html for p in (ad_res.crawl.pages if ad_res.crawl else ())) or (ad_res.home_fetch.html or "")
                cand_html = " ".join(str(c.get("email") or "") + " " + str(c.get("phone") or "") for c in ad_res.agent_candidates)
                ad_found = bool(
                    expected
                    and (expected in merged_text or expected in raw_html or expected in cand_html)
                ) if expected else None
                adaptive_rpc_rows.append({
                    "fixture": path,
                    "engine": "adaptive_deep_rpc",
                    "outcome_quality": ad_res.trace.outcome_quality,
                    "engines_used": list(ad_res.trace.engines_used),
                    "agent_escalated": ad_res.trace.agent_escalated,
                    "deterministic_interactions": ad_res.trace.deterministic_interactions,
                    "model_calls": ad_res.trace.agent_model_calls,
                    "tokens": ad_res.trace.agent_tokens,
                    "duration_s": round(time.monotonic() - t1, 4),
                    "network_transfer_bytes": ad_res.trace.network_transfer_bytes,
                    "recovered_expected": ad_found,
                    "stop_reason": ad_res.trace.stop_reason,
                })
            finally:
                await fetcher.__aexit__(None, None, None)

    return {
        "model_url": model_url,
        "browser_use_rows": browser_use_rows,
        "adaptive_deep_rpc_rows": adaptive_rpc_rows,
    }


def _evaluate_acceptance(probe: dict[str, Any], rpc_comp: dict[str, Any]) -> dict[str, Any]:
    summaries = {s["mode"]: s for s in probe["summaries"]}
    rows_by_mode: dict[str, list[dict[str, Any]]] = {}
    for row in probe["rows"]:
        rows_by_mode.setdefault(row["mode"], []).append(row)

    bal_rows = rows_by_mode.get("adaptive_balanced", [])
    static_bal = [
        r for r in bal_rows
        if r["category"] in {"static", "server_rendered_js_framework", "wordpress", "json_ld", "multi_page", "duplicate_links", "missing_contact", "holdout_ssr", "holdout_multipage"}
    ]
    denied_bal = [r for r in bal_rows if r["category"] in {"access_denied", "challenge_page", "holdout_access_denied"}]
    static_no_browser = all(not r["used_browser"] for r in static_bal)
    denied_no_escalation = all(not r["used_browser"] and not r["used_agent"] for r in denied_bal)
    agent_zero_when_satisfied = summaries["adaptive_balanced"]["agent_invocations"] == 0
    zero_false_obs = summaries["adaptive_balanced"]["false_business_observations"] == 0 and summaries["adaptive_fast"]["false_business_observations"] == 0
    reduced_browser = summaries["adaptive_balanced"]["browser_promotion_rate"] < summaries["legacy"]["browser_promotion_rate"]
    higher_recall = summaries["adaptive_balanced"]["contact_recall"] >= summaries["legacy"]["contact_recall"]

    return {
        "static_zero_unnecessary_browser": static_no_browser,
        "denied_zero_escalation": denied_no_escalation,
        "agent_zero_when_satisfied": agent_zero_when_satisfied,
        "zero_false_business_observations": zero_false_obs,
        "reduced_browser_promotion_vs_legacy": reduced_browser,
        "recall_at_or_above_legacy": higher_recall,
        "balanced_browser_promotion_rate": summaries["adaptive_balanced"]["browser_promotion_rate"],
        "legacy_browser_promotion_rate": summaries["legacy"]["browser_promotion_rate"],
        "balanced_contact_recall": summaries["adaptive_balanced"]["contact_recall"],
        "legacy_contact_recall": summaries["legacy"]["contact_recall"],
        "all_criteria_met": all([
            static_no_browser,
            denied_no_escalation,
            agent_zero_when_satisfied,
            zero_false_obs,
            reduced_browser,
            higher_recall,
        ]),
    }


def main() -> int:
    model_url = os.environ.get("AGENT_MODEL_URL", "http://127.0.0.1:11434").rstrip("/")
    with urllib.request.urlopen(model_url + "/api/tags", timeout=3) as resp:
        tags = json.loads(resp.read(128_000))
    model_name = os.environ.get("AGENT_MODEL", "qwen2.5:1.5b")
    if model_name not in {m["name"] for m in tags.get("models", [])}:
        raise SystemExit(f"Required Ollama model {model_name} not loaded at {model_url}")

    token = secrets.token_urlsafe(32)
    run1 = _run_container_probe(token)
    run2 = _run_container_probe(token)

    compose_base = [
        "docker", "compose",
        "-f", "docker-compose.saas.yml",
        "-f", "docker-compose.crawler-browser-test.yml",
        "-f", "docker-compose.crawl4ai.yml",
        "-f", "docker-compose.agent-browser.yml",
        "-f", "docker-compose.security-test.yml",
        "-f", "docker-compose.crawl4ai-test.yml",
        "-f", "docker-compose.agent-browser-test.yml",
    ]
    env = {**os.environ, "CRAWLER_INTERNAL_TOKEN": token}
    try:
        subprocess.run(compose_base + ["up", "-d", "--wait", "--wait-timeout", "90", "--no-build", "egress", "crawler"], cwd=ROOT, check=True, env=env)
        rpc_comp = asyncio.run(_measure_agent_vs_adaptive_over_rpc(model_url))
    finally:
        subprocess.run(["docker", "rm", "-f", "lead-crawler-1", "lead-egress-1"], capture_output=True)

    # Aggregate median timing stability across two repeated container passes
    r1_map = {s["mode"]: s for s in run1["summaries"]}
    r2_map = {s["mode"]: s for s in run2["summaries"]}
    stability = [
        {
            "mode": mode,
            "run1_total_s": r1_map[mode]["total_duration_s"],
            "run2_total_s": r2_map[mode]["total_duration_s"],
            "median_total_s": round(statistics.median([r1_map[mode]["total_duration_s"], r2_map[mode]["total_duration_s"]]), 4),
            "run1_cgroup_cpu_s": r1_map[mode].get("cgroup_cpu_s"),
            "run2_cgroup_cpu_s": r2_map[mode].get("cgroup_cpu_s"),
        }
        for mode in r1_map
    ]

    docs = ROOT / "docs"
    docs.mkdir(exist_ok=True)
    manifest_out = {
        "corpus_count": run2["corpus_count"],
        "main_count": run2["main_count"],
        "holdout_count": run2["holdout_count"],
        "fixtures": run2["manifest"],
    }
    (docs / "phase7-corpus-manifest.json").write_text(json.dumps(manifest_out, indent=2) + "\n")

    acceptance = _evaluate_acceptance(run2, rpc_comp)
    final_report = {
        "environment": "offline_isolated_docker_fixtures",
        "host": _host_info(),
        "software": {
            "python": platform.python_version(),
            "playwright": "1.65.3",
            "patchright": "1.64.4",
            "chromium": "156.0.8078.4",
            "crawl4ai": "0.9.6",
            "browser_use": "0.11.13",
            "ollama_model": model_name,
        },
        "cache_conditions": {
            "per_fixture_run": "cold_temporary_cache",
            "cache_freshness_stage": run2["cache_and_cancellation"],
        },
        "repeated_stability": stability,
        "summaries": run2["summaries"],
        "agent_vs_adaptive_rpc": rpc_comp,
        "gateway_health": run2["gateway_health"],
        "acceptance_evaluation": acceptance,
        "rows": run2["rows"],
    }
    (docs / "phase7-benchmark-results.json").write_text(json.dumps(final_report, indent=2) + "\n")
    print("Benchmark saved to docs/phase7-benchmark-results.json")
    print(json.dumps(acceptance, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

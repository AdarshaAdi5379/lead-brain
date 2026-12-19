from __future__ import annotations

"""Combined Phase 7 release gate: builds, Compose checks, DB/ARQ/Docker/Chromium/Crawl4AI/Browser-Use/Ollama/Phase6/Phase7 tests."""

import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import urllib.request


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    os.chdir(root)
    logs = Path("/tmp/lead-phase7-release-gate")
    logs.mkdir(exist_ok=True)
    env = {
        **os.environ,
        "CRAWLER_INTERNAL_TOKEN": secrets.token_urlsafe(32),
        "TEST_DATABASE_URL": os.environ.get(
            "TEST_DATABASE_URL",
            "postgresql+psycopg://leadbrain:leadbrain_dev_change_me@127.0.0.1:5432/leadbrain_phase11_test",
        ),
        "TEST_REDIS_URL": "redis://127.0.0.1:16379/15",
        "RUN_PHASE11_PROCESS_TESTS": "1",
        "RUN_CRAWLER_CONTAINER_TESTS": "1",
        "RUN_CRAWLER_BROWSER_TESTS": "1",
        "RUN_PHASE32_BROWSER_TESTS": "1",
        "RUN_CRAWL4AI_TESTS": "1",
        "RUN_AGENT_BROWSER_TESTS": "1",
        "RUN_PHASE6_NETWORK_TESTS": "1",
        "RUN_PHASE7_ADAPTIVE_TESTS": "1",
    }
    if "phase11_test" not in env["TEST_DATABASE_URL"]:
        raise SystemExit("Use the isolated phase11_test PostgreSQL database")

    model_url = env.get("AGENT_MODEL_URL", "http://127.0.0.1:11434").rstrip("/")
    with urllib.request.urlopen(model_url + "/api/tags", timeout=3) as response:
        models = json.loads(response.read(128_000))
    if env.get("AGENT_MODEL", "qwen2.5:1.5b") not in {x["name"] for x in models["models"]}:
        raise SystemExit("Required local model is not installed; no mocked/paid fallback")

    if subprocess.run(["docker", "inspect", "lead-phase7-redis"], capture_output=True).returncode == 0:
        raise SystemExit("lead-phase7-redis already exists; inspect it first")

    base = ["docker", "compose", "-f", "docker-compose.saas.yml"]
    browser = base + ["-f", "docker-compose.crawler-browser-test.yml"]
    c4 = browser + ["-f", "docker-compose.crawl4ai.yml"]
    agent = c4 + ["-f", "docker-compose.agent-browser.yml"]
    native_fixture = browser + ["-f", "docker-compose.security-test.yml"]
    c4_fixture = native_fixture + ["-f", "docker-compose.crawl4ai-test.yml"]
    agent_fixture = c4 + [
        "-f",
        "docker-compose.security-test.yml",
        "-f",
        "docker-compose.crawl4ai-test.yml",
        "-f",
        "docker-compose.agent-browser-test.yml",
    ]
    http = base + ["-f", "docker-compose.crawler-test.yml"]

    stages: list[dict[str, object]] = []

    def run(name: str, command: list[str]) -> None:
        print(name, flush=True)
        with (logs / f"{name}.log").open("w") as output:
            process = subprocess.run(command, env=env, stdout=output, stderr=subprocess.STDOUT)
        stages.append({"stage": name, "exit_code": process.returncode})
        if process.returncode:
            raise RuntimeError(f"{name} failed; inspect {logs / f'{name}.log'}")

    redis_started = False
    try:
        run("base-build", browser + ["build", "crawler", "egress"])
        run("crawl4ai-build", c4 + ["build", "crawler"])
        run("agent-build", agent + ["build", "crawler"])
        run("native-fixture-build", native_fixture + ["build", "crawler"])
        run("crawl4ai-fixture-build", c4_fixture + ["build", "crawler"])
        run("agent-fixture-build", agent_fixture + ["build", "crawler"])
        for name, command in (("base", base), ("http", http), ("agent", agent), ("agent-fixture", agent_fixture)):
            run(name + "-compose", command + ["config", "-q"])

        run("startup", agent_fixture + ["up", "-d", "--wait", "--wait-timeout", "90", "--no-build", "egress", "crawler"])
        run("redis", ["docker", "run", "-d", "--rm", "--name", "lead-phase7-redis", "-p", "127.0.0.1:16379:6379", "valkey/valkey:8.1-alpine@sha256:bed06242130285d540e3ab29a3a4128b72a05aeef0753d89320d5c1bd9a3998f"])
        redis_started = True

        run("full-suite", [sys.executable, "-m", "unittest", "discover", "-s", "tests"])
        run("http-only-startup", http + ["up", "-d", "--wait", "--wait-timeout", "90", "--no-build", "egress", "crawler"])
        run("http-only-tests", [sys.executable, "-m", "unittest", "tests.test_container_security_integration.RealCrawlerContainerTests"])
        run(
            "compile",
            [
                sys.executable,
                "-m",
                "compileall",
                "-q",
                "main.py",
                "dashboard.py",
                "src",
                "api",
                "workers",
                "migrations",
                "tests",
                "scripts/benchmark_phase7_adaptive.py",
                "scripts/verify_phase7_adaptive.py",
            ],
        )
        run("whitespace", ["git", "diff", "--check"])
    finally:
        for service in ("crawler", "egress"):
            result = subprocess.run(["docker", "logs", f"lead-{service}-1"], capture_output=True, text=True)
            (logs / f"{service}-runtime.log").write_text(result.stdout + result.stderr)
        subprocess.run(["docker", "rm", "-f", "lead-crawler-1", "lead-egress-1"], capture_output=True)
        if redis_started:
            subprocess.run(["docker", "rm", "-f", "lead-phase7-redis"], capture_output=True)
        (logs / "results.json").write_text(json.dumps(stages, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

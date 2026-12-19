from __future__ import annotations

"""Optional engine gate, after scripts/verify_phase32.py. Offline fixtures only."""

import json
import os
from pathlib import Path
import secrets
import subprocess
import sys


def main():
    os.chdir(Path(__file__).resolve().parents[1])
    logs = Path("/tmp/lead-phase4-release-gate")
    logs.mkdir(exist_ok=True)
    env = {**os.environ, "CRAWLER_INTERNAL_TOKEN": secrets.token_urlsafe(32),
        "TEST_DATABASE_URL": os.environ.get("TEST_DATABASE_URL", "postgresql+psycopg://leadbrain:leadbrain_dev_change_me@127.0.0.1:5432/leadbrain_phase11_test"),
        "TEST_REDIS_URL": "redis://127.0.0.1:16379/15", "RUN_PHASE11_PROCESS_TESTS": "1",
        "RUN_CRAWLER_CONTAINER_TESTS": "1", "RUN_CRAWLER_BROWSER_TESTS": "1",
        "RUN_PHASE32_BROWSER_TESTS": "1", "RUN_CRAWL4AI_TESTS": "1"}
    if "phase11_test" not in env["TEST_DATABASE_URL"]:
        raise SystemExit("Use the isolated phase11_test PostgreSQL database")
    if subprocess.run(["docker", "inspect", "lead-phase4-redis"], capture_output=True).returncode == 0:
        raise SystemExit("lead-phase4-redis already exists; inspect it first")
    base = ["docker", "compose", "-f", "docker-compose.saas.yml"]
    browser = base + ["-f", "docker-compose.crawler-browser-test.yml"]
    optional = browser + ["-f", "docker-compose.crawl4ai.yml"]
    fixtures = browser + ["-f", "docker-compose.security-test.yml", "-f", "docker-compose.crawl4ai-test.yml"]
    stages = []
    def run(name, command):
        print(name, flush=True)
        with (logs / (name + ".log")).open("w") as stream:
            process = subprocess.run(command, env=env, stdout=stream, stderr=subprocess.STDOUT)
        stages.append({"stage": name, "exit_code": process.returncode})
        if process.returncode:
            raise RuntimeError(f"{name} failed; inspect {logs / (name + '.log')}")
    redis_started = False
    try:
        run("base-build", browser + ["build", "crawler", "egress"])
        run("optional-build", optional + ["build", "crawler"])
        run("fixture-build", fixtures + ["build", "crawler"])
        run("optional-compose", optional + ["config", "-q"])
        run("fixture-compose", fixtures + ["config", "-q"])
        run("startup", optional + ["up", "-d", "--wait", "--wait-timeout", "90", "--no-build", "egress", "crawler"])
        run("redis", ["docker", "run", "-d", "--rm", "--name", "lead-phase4-redis", "-p", "127.0.0.1:16379:6379", "valkey/valkey:8.1-alpine@sha256:bed06242130285d540e3ab29a3a4128b72a05aeef0753d89320d5c1bd9a3998f"])
        redis_started = True
        run("full-suite", [sys.executable, "-m", "unittest", "discover", "-s", "tests"])
        run("compile", [sys.executable, "-m", "compileall", "-q", "main.py", "dashboard.py", "src", "api", "workers", "tests", "scripts/verify_crawl4ai.py"])
        run("whitespace", ["git", "diff", "--check"])
    finally:
        subprocess.run(["docker", "rm", "-f", "lead-crawler-1", "lead-egress-1"], capture_output=True)
        if redis_started:
            subprocess.run(["docker", "rm", "-f", "lead-phase4-redis"], capture_output=True)
        (logs / "results.json").write_text(json.dumps(stages, indent=2))


if __name__ == "__main__":
    main()

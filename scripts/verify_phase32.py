from __future__ import annotations

"""Reproducible offline release gate. Requires the isolated phase11_test PostgreSQL DB."""

import json
import os
from pathlib import Path
import secrets
import subprocess
import sys


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    os.chdir(root)
    logs = Path("/tmp/lead-phase32-release-gate")
    logs.mkdir(exist_ok=True)
    environment = {**os.environ,
        "CRAWLER_INTERNAL_TOKEN": secrets.token_urlsafe(32),
        "TEST_DATABASE_URL": os.environ.get("TEST_DATABASE_URL", "postgresql+psycopg://leadbrain:leadbrain_dev_change_me@127.0.0.1:5432/leadbrain_phase11_test"),
        "TEST_REDIS_URL": "redis://127.0.0.1:16379/15",
        "RUN_PHASE11_PROCESS_TESTS": "1", "RUN_CRAWLER_CONTAINER_TESTS": "1",
        "RUN_CRAWLER_BROWSER_TESTS": "1", "RUN_PHASE32_BROWSER_TESTS": "1"}
    if "phase11_test" not in environment["TEST_DATABASE_URL"]:
        raise SystemExit("Gate requires an isolated database containing phase11_test")
    # Never remove an existing queue container owned by another run.
    if subprocess.run(["docker", "inspect", "lead-phase32-redis"], capture_output=True).returncode == 0:
        raise SystemExit("lead-phase32-redis already exists; inspect it before running this gate")
    base = ["docker", "compose", "-f", "docker-compose.saas.yml"]
    browser = base + ["-f", "docker-compose.crawler-browser-test.yml"]
    phase32 = browser + ["-f", "docker-compose.security-test.yml"]
    results = []
    def run(name, command):
        print(name, flush=True)
        with (logs / (name + ".log")).open("w") as output:
            process = subprocess.run(command, env=environment, stdout=output, stderr=subprocess.STDOUT)
        results.append({"check": name, "exit_code": process.returncode})
        if process.returncode:
            raise RuntimeError(f"{name} failed; see {logs / (name + '.log')}")
    redis_started = False
    try:
        run("build", browser + ["build", "crawler", "egress"])
        run("fixture-build", phase32 + ["build", "crawler"])
        for name, compose in (("production", base), ("browser", browser), ("security", phase32),
                              ("http", base + ["-f", "docker-compose.crawler-test.yml"])):
            run("compose-" + name, compose + ["config", "-q"])
        run("startup", browser + ["up", "-d", "--no-build", "egress", "crawler"])
        run("redis", ["docker", "run", "-d", "--rm", "--name", "lead-phase32-redis",
                      "-p", "127.0.0.1:16379:6379", "valkey/valkey:8.1-alpine@sha256:bed06242130285d540e3ab29a3a4128b72a05aeef0753d89320d5c1bd9a3998f"])
        redis_started = True
        run("full-suite", [sys.executable, "-m", "unittest", "discover", "-s", "tests"])
        run("http-startup", base + ["-f", "docker-compose.crawler-test.yml", "up", "-d", "--no-build", "--force-recreate", "crawler"])
        run("http-suite", [sys.executable, "-m", "unittest", "tests.test_container_security_integration.RealCrawlerContainerTests"])
        run("compile", [sys.executable, "-m", "compileall", "-q", "main.py", "dashboard.py", "src", "api", "workers", "migrations", "tests", "scripts/verify_phase32.py"])
        run("whitespace", ["git", "diff", "--check"])
    finally:
        subprocess.run(["docker", "rm", "-f", "lead-crawler-1", "lead-egress-1"], capture_output=True)
        if redis_started:
            subprocess.run(["docker", "rm", "-f", "lead-phase32-redis"], capture_output=True)
        (logs / "results.json").write_text(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

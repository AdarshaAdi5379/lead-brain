#!/usr/bin/env bash
# Run against already built self-hosted images in an independent Compose project.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
images=${1:?Pass the source image prefix, e.g. leadbrain}
duration=${2:-7200}
[[ $images =~ ^[a-z][a-z0-9_-]+$ && $duration =~ ^(20|1800|7200)$ ]] || exit 2
out=$(mktemp -d)
echo "Endurance artifacts in $out"
project="lbprobe$(openssl rand -hex 6)"
for key in DB_PASSWORD AUTH_JWT_SECRET ARTIFACT_SIGNING_SECRET BILLING_WEBHOOK_SECRET CRAWLER_INTERNAL_TOKEN SELF_HOST_PASSWORD; do
    echo "$key=$(openssl rand -hex 24)"
done >"$out/config"
cat >"$out/fixture.yaml" <<EOF
services:
  egress:
    image: ${images}-egress
    networks: !reset []
    network_mode: none
    environment: {EGRESS_TEST_FIXTURE_PORT: "80", PYTHONPATH: /app}
    volumes: ["./tests/endurance/fixture.py:/app/fixture.py:ro"]
    command: [python, /app/fixture.py]
  crawler:
    image: ${images}-crawler-browser
    environment:
      CRAWLER_BROWSER_CONCURRENCY: "2"
      CRAWLER_BROWSER_MAX_CONTEXTS: "60"
      CRAWLER_BROWSER_LIFETIME_S: "1200"
EOF
function probe_stack() {
    env -i HOME="$HOME" PATH="$PATH" SERVICE_ENGINE=legacy CRAWLER_MEMORY=1536m \
        docker compose -p "$project" --env-file "$out/config" -f compose.yaml -f "$out/fixture.yaml" --profile full "$@"
}
function finish_probe() {
    if [[ -n ${sampler:-} ]]; then kill "$sampler" 2>/dev/null || true; fi
    probe_stack down --timeout 20 --volumes >"$out/stop.log" 2>&1
}
trap finish_probe EXIT
probe_stack up -d --no-build --pull never --wait --wait-timeout 120 egress crawler
crawler=$(probe_stack ps -q crawler)
(
    while true; do
        timeout 10 docker exec -i "$crawler" python - <tests/endurance/sample.py >>"$out/probe.metrics" 2>>"$out/probe.err" || true
        sleep 15
    done
) &
sampler=$!
status=0
grep '^CRAWLER_INTERNAL_TOKEN=' "$out/config" >"$out/token"
timeout "$((duration+150))" docker run --rm -i --network none --pull never \
    --memory 768m --cpus 1 --pids-limit 128 --cap-drop ALL --security-opt no-new-privileges \
    --env-file "$out/token" --mount "type=volume,src=${project}_crawler_rpc,dst=/run/crawler,readonly" \
    "${images}-app" python -u - "$duration" <tests/endurance/probe.py \
    >"$out/probe.jsonl" 2>>"$out/probe.err" || status=$?
python3 tests/endurance/summary.py "$out/probe" | tee "$out/summary.json"
exit "$status"

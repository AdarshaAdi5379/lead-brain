"""Summarize the existing paced probe and cgroup sampler, including partial runs."""
from __future__ import annotations

from collections import Counter
import json
import math
from pathlib import Path
from statistics import mean, median
import sys


def summarize(prefix: Path) -> dict:
    def read(extension):
        return [json.loads(line) for line in prefix.with_suffix(extension).read_text().splitlines() if line]

    events = read(".jsonl")
    samples = read(".metrics")
    if not events or "start" not in events[0]:
        return dict(complete=False, error="Missing start event. Check the probe error log.")
    duration = events[0]["start"]
    elapsed = events[-1].get("elapsed", events[-1]["ts"] - events[0]["ts"])
    requests = [event for event in events if "path" in event]
    renders = [event for event in requests if event["path"].startswith("js")]
    controls = [event for event in requests if not event["path"].startswith("js")]
    health = [event for event in events if "health" in event]
    expected = duration // 20
    times = sorted(event["seconds"] for event in renders)
    cpu = [(b["cpu"] - a["cpu"]) / 10000 / (b["ts"] - a["ts"])
           for a, b in zip(samples, samples[1:]) if b["cpu"] >= a["cpu"] and b["ts"] > a["ts"]]
    memory = [round(sample["memory"] / 2**20, 2) for sample in samples]
    zombies = Counter(pid for sample in samples for pid in sample.get("zombie_ids", []))
    complete = ("elapsed" in events[-1] and elapsed >= duration
                and len(renders) == expected * 2 and len(controls) == math.ceil(expected / 10)
                and len(health) == expected and len(samples) >= duration // 20)
    return dict(
        complete=complete, requested_s=duration, elapsed_s=round(elapsed, 2),
        renders_ok=sum(event["ok"] for event in renders), renders=len(renders),
        controls_ok=sum(event["ok"] for event in controls), controls=len(controls),
        failures=dict(Counter(event.get("failure") or event.get("error") or "invalid"
                              for event in requests if not event["ok"])),
        health_ok=sum(bool(event["health"]) for event in health), probes=len(health),
        last_lifecycle=health[-1].get("lifecycle") if health else None,
        median_s=median(times) if times else None,
        p95_s=times[math.ceil(.95 * len(times)) - 1] if times else None,
        samples=len(samples), cpu_mean_pct=round(mean(cpu), 2) if cpu else None,
        cpu_peak_pct=round(max(cpu), 2) if cpu else None,
        cpu_resets=sum(b["cpu"] < a["cpu"] for a, b in zip(samples, samples[1:])),
        memory_mib=dict(start=memory[0], end=memory[-1], sampled_peak=max(memory),
                        first_20_median=median(memory[:20]), last_20_median=median(memory[-20:])) if memory else None,
        peaks={key: max(int(s[key]) for s in samples) for key in
               ("pids", "chrome", "orphan_chrome", "zombies", "oom")} if samples else None,
        zombie_samples=sum(bool(s["zombies"]) for s in samples),
        max_samples_per_zombie=max(zombies.values(), default=0),
    )


if __name__ == "__main__":
    result = summarize(Path(sys.argv[1]))
    print(json.dumps(result, indent=2))
    peaks = result["peaks"] or {}
    if (not result["complete"] or result["failures"] or result["cpu_resets"]
            or result["health_ok"] != result["probes"] or peaks.get("oom")
            or peaks.get("orphan_chrome") or result["max_samples_per_zombie"] > 1):
        sys.exit(1)

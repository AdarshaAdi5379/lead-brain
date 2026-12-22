"""Paced RPC smoke/soak driver. Run in a disposable worker container with fixture.test."""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import time

from src.scraping.remote_engine import crawler_rpc


def log(**kwargs):
    print(json.dumps(dict(ts=time.time(), **kwargs)), flush=True)


async def check(path):
    start = time.monotonic()
    try:
        response = await crawler_rpc(dict(op="document", url="http://fixture.test/"+path,
                                          render=True, limit=200_000), timeout_s=30)
        rendered = base64.b64decode(response.get("rendered") or "")
        failure = response.get("failure")
        if path == "truncated":
            ok = failure == "malformed_response" and not rendered
        elif path == "shell":
            ok = (not rendered and response.get("completion") == "incomplete"
                  and failure == "fetch_failed")
        elif path == "drop":
            ok = bool(failure) and not rendered
        else:
            ok = (response.get("engine") == "browser" and not failure and
                  response.get("completion") == "complete" and
                  f'Verified fixture {path[2:]} Public local'.encode() in rendered)
        log(path=path, ok=ok, failure=failure, completion=response.get("completion"),
            engine=response.get("engine"), seconds=round(time.monotonic()-start, 3))
    except (RuntimeError, OSError, ValueError) as exc:
        log(path=path, ok=False, error=type(exc).__name__, seconds=round(time.monotonic()-start, 3))


async def main(duration):
    if duration not in (20, 1800, 7200):
        raise ValueError("Use 20, 1800 or 7200 seconds")
    start = time.monotonic()
    log(start=duration)
    for i in range(duration // 20):
        if time.monotonic() >= start + duration:
            break
        paths = [f"js{2*i}", f"js{2*i+1}"]
        if i % 10 == 0:
            paths.append(("truncated", "drop", "shell")[(i//10) % 3])
        await asyncio.gather(*(check(path) for path in paths))
        try:
            state = await crawler_rpc(dict(op="health"), timeout_s=5)
            log(health=state.get("ok"), contexts=state.get("browser_contexts"),
                remaining=state.get("transfer_remaining"), lifecycle=state.get("browser_lifecycle"))
        except (RuntimeError, OSError, ValueError) as exc:
            log(health=False, error=type(exc).__name__)
        await asyncio.sleep(max(0, start + (i+1) * 20 - time.monotonic()))
    log(elapsed=time.monotonic()-start)


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1])))

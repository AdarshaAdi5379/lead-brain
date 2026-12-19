from __future__ import annotations

"""Offline probe of the actual browser, never an unsandboxed fallback."""

import asyncio
import json
import os
import re


def failure_reason(exc: Exception) -> str:
    message = str(exc)
    if "No usable sandbox" in message or "Operation not permitted" in message:
        return "namespace_policy_denied"
    if "pthread_create" in message or "Resource temporarily unavailable" in message:
        return "process_or_thread_limit"
    if "did not confirm" in message:
        return "sandbox_status_unverified"
    return "browser_runtime_failure"


def require_sandbox_status(text: str) -> None:
    if not (re.search(r"Namespace sandbox\s+Yes\b", text, re.I)
            or re.search(r"Layer 1 Sandbox\s+Namespace\b", text, re.I)):
        raise RuntimeError("Chromium did not confirm namespace sandbox")
    for label in ("PID namespaces", "Network namespaces", "Seccomp-BPF sandbox"):
        if not re.search(re.escape(label) + r"\s+Yes\b", text, re.I):
            raise RuntimeError(f"Chromium did not confirm {label}")


async def verify_sandbox(fetcher) -> dict:
    async with asyncio.timeout(15):
        context = await fetcher._browser.new_context(service_workers="block", accept_downloads=False)
        try:
            page = await context.new_page()
            await page.goto("chrome://sandbox")
            status = await page.inner_text("body")
            require_sandbox_status(status)
            await page.goto("about:blank")
            if await page.evaluate("6 * 7") != 42:
                raise RuntimeError("Chromium JavaScript probe failed")
            image = await page.screenshot()
            if not image.startswith(b"\x89PNG"):
                raise RuntimeError("Chromium screenshot probe failed")
            return {"available": True, "version": fetcher._browser.version,
                    "sandbox_status": status, "javascript": True, "screenshot": True}
        finally:
            await context.close()


async def main() -> int:
    from src.scraping.browser_fetch import PlaywrightFetcher
    try:
        if os.environ.get("CRAWLER_EGRESS_MODE") != "isolated":
            raise RuntimeError("Sandbox probe requires isolated container mode")
        async with PlaywrightFetcher() as fetcher:
            result = await verify_sandbox(fetcher)
    except Exception as exc:
        result = {"available": False, "reason": failure_reason(exc),
                  "action": "Inspect container seccomp and kernel audit logs; see docs/PHASE31_SANDBOX.md"}
    print(json.dumps(result))
    return 0 if result["available"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

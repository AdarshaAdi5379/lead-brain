from __future__ import annotations

"""Authenticated crawler RPC over a Unix socket; no database or Redis access."""

import asyncio
import base64
import hmac
import json
import logging
import os
import signal
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

from src.net.egress_gateway import CONTROL_SOCKET_PATH, query_egress_control
from src.scraping.browser_lifecycle import BrowserLifecycle, BrowserUnavailable
from src.scraping.engine_contract import CrawlRequest
from src.scraping.engine_router import UniversalFetcher
from src.scraping.remote_engine import crawler_rpc
from src.scraping.sandbox_probe import failure_reason, verify_sandbox

LOG = logging.getLogger("lead.isolated_crawler")
RPC_SOCKET = os.environ.get("CRAWLER_RPC_SOCKET", "/run/crawler/crawler.sock")
EGRESS_SOCKET = os.environ.get("CRAWLER_EGRESS_SOCKET", "/run/egress/gateway.sock")


class TransferBudget:
    """Hard aggregate received-byte bound across every proxy connection."""

    def __init__(self, limit: int, *, on_exhausted=None) -> None:
        if limit <= 0:
            raise ValueError("Transfer budget must be positive")
        self.remaining = limit
        self.exhausted = False
        self._on_exhausted = on_exhausted

    def consume(self, size: int) -> bool:
        if self.exhausted or size > self.remaining:
            was_exhausted = self.exhausted
            self.exhausted = True
            if not was_exhausted and self._on_exhausted is not None:
                try:
                    self._on_exhausted()
                except Exception:
                    pass
            return False
        self.remaining -= size
        return True


async def _gateway_ready() -> bool:
    if not Path(EGRESS_SOCKET).is_socket():
        return False
    try:
        _, writer = await asyncio.wait_for(asyncio.open_unix_connection(EGRESS_SOCKET), 2)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    await writer.wait_closed()
    return True


async def _pipe(source: asyncio.StreamReader, target: asyncio.StreamWriter,
                budget: TransferBudget | None = None) -> None:
    try:
        while data := await source.read(16_384):
            if budget is not None and not budget.consume(len(data)):
                return
            target.write(data)
            await target.drain()
    except (OSError, ConnectionError):
        pass
    finally:
        try:
            target.write_eof()
        except (OSError, RuntimeError):
            pass


async def _proxy_bridge(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                        budget: TransferBudget | None = None) -> None:
    upstream = None
    try:
        up_reader, upstream = await asyncio.open_unix_connection(EGRESS_SOCKET)
        tasks = [asyncio.create_task(_pipe(reader, upstream)), asyncio.create_task(_pipe(up_reader, writer, budget))]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    except OSError:
        pass
    finally:
        if upstream:
            upstream.close()
            try:
                await upstream.wait_closed()
            except (OSError, ConnectionError):
                pass
        writer.close()
        try:
            await writer.wait_closed()
        except (OSError, ConnectionError):
            pass


async def _dispatch(payload: dict[str, Any], fetcher: UniversalFetcher) -> dict[str, Any]:
    op = payload.get("op")
    budget = getattr(fetcher, "transfer_budget", None)
    exhausted = budget is not None and budget.exhausted
    if op == "health":
        engine_ready = fetcher.mode != "crawl4ai" or any(
            health.engine == "crawl4ai" and health.available for health in fetcher.registry.health())
        owned_browser = getattr(getattr(fetcher.browser, "_fetcher", None), "_browser", None)
        control_path = Path(os.environ.get("CRAWLER_EGRESS_CONTROL_SOCKET", CONTROL_SOCKET_PATH))
        if control_path.is_socket():
            try:
                egress_health = await query_egress_control("health", control_socket=str(control_path))
                gateway_ok = bool(egress_health.get("ok"))
            except (OSError, ValueError, RuntimeError, asyncio.TimeoutError) as exc:
                gateway_ok = False
                egress_health = {"ok": False, "gateway_available": False, "error": type(exc).__name__}
        else:
            gateway_ok = await _gateway_ready()
            egress_health = {"ok": gateway_ok, "gateway_available": gateway_ok}
        lifecycle = getattr(fetcher, "lifecycle", None)
        state = lifecycle.snapshot() if lifecycle else {}
        return {"browser_lifecycle": state, "transfer_remaining": getattr(budget, "remaining", None),
                "ok": state.get("ready", True) and not exhausted and engine_ready and gateway_ok and (fetcher.mode == "http" or fetcher.browser.health().available),
                "browser_contexts": len(owned_browser.contexts) if owned_browser else 0,
                "egress": egress_health,
                "adaptive_profiles": ["fast", "balanced", "deep"],
                "engines": [
            {**asdict(health), "capabilities": sorted(health.capabilities)}
            for health in fetcher.registry.health()]}
    if op == "document":
        # Exactly one hop. Never inherit proxy, cookies or headers from a task.
        from src.net.limited_http import bounded_get, _crawler_user_agent
        if exhausted:
            return {"failure": "limit_exceeded"}
        limit = max(1, min(4_000_000, int(payload["limit"])))
        result = await bounded_get(payload["url"], timeout_s=15, connect_timeout_s=5,
                                   read_timeout_s=8, max_response_bytes=limit,
                                   max_decompressed_bytes=limit, document=True,
                                   proxy_url="http://127.0.0.1:8888")
        if budget is not None and budget.exhausted:
            return {"failure": "limit_exceeded"}
        rendered = None
        engine = "http"
        failure = result.failure.value if result.failure else None
        completion = "incomplete" if failure else "complete"
        if (not result.failure and result.status == 200 and payload.get("render") is True
                and "text/html" in result.headers.get("content-type", "").lower()):
            from src.scraping.document_completion import document_completion
            from src.scraping.browser_fetch import document_snapshot
            completion = document_completion(result.body.decode("utf8", "replace"))
            if completion == "render_required" and fetcher.mode != "http":
                token = document_snapshot.set((payload["url"], result.body))
                try:
                    selected = "crawl4ai" if fetcher.mode == "crawl4ai" else "browser"
                    request = CrawlRequest(payload["url"], engine=selected, max_redirects=0,
                                           timeout_s=10, max_response_bytes=limit,
                                           max_decompressed_bytes=limit, max_html_chars=min(limit, 400000))
                    page = await fetcher.request(request, allow_fallback=False)
                    engine = selected
                    # Preserve retryable browser failures. An incomplete snapshot is
                    # never a substitute for the requested JavaScript document.
                    if getattr(page, "failure", None):
                        failure = page.failure.value
                        completion = "incomplete"
                    elif (page.success and not page.partial and page.final_url == payload["url"]
                            and page.html and len(page.html.encode()) <= min(limit, 400000)):
                        completion = document_completion(page.html)
                        if completion == "complete":
                            rendered = base64.b64encode(page.html.encode()).decode("ascii")
                finally:
                    document_snapshot.reset(token)
        return {"engine": engine, "completion": completion, "rendered": rendered,
                "agent": _crawler_user_agent().split("/")[0], "status": result.status, "bytes": result.downloaded_bytes,
                "failure": failure,
                "headers": {k: v for k, v in result.headers.items() if k in
                            {"content-type", "location", "etag", "last-modified", "cache-control", "retry-after"}},
                "data": base64.b64encode(result.body).decode("ascii")}
    if op == "fetch":
        values = payload.get("request") or {}
        if not isinstance(values, dict):
            raise ValueError("Invalid crawl request")
        allowed = CrawlRequest.__dataclass_fields__.keys()
        values = {key: value for key, value in values.items() if key in allowed}
        values.pop("cancellation", None)
        values.pop("proxy", None)
        values["required_capabilities"] = frozenset(values.get("required_capabilities") or ())
        values["network_policy"] = "public_http"
        values["deterministic_interaction"] = bool(values.get("deterministic_interaction", False))
        for header_field in ("if_none_match", "if_modified_since"):
            raw_val = values.get(header_field)
            if raw_val is not None:
                cleaned = str(raw_val).replace("\r", "").replace("\n", "").strip()[:512]
                values[header_field] = cleaned or None
        values["max_response_bytes"] = min(int(values.get("max_response_bytes", 4_000_000)), 4_000_000)
        values["max_decompressed_bytes"] = min(int(values.get("max_decompressed_bytes", 4_000_000)), 4_000_000)
        values["max_html_chars"] = min(int(values.get("max_html_chars", 800_000)), 800_000)
        values["timeout_s"] = min(float(values.get("timeout_s", 45)), 45.0)
        values["max_redirects"] = min(int(values.get("max_redirects", 8)), 8)
        selected = values.get("engine")
        if selected == "browser_use":
            raise ValueError("Agent browser requires an explicit candidate-only AgentTask")
        if selected == "crawl4ai" and fetcher.mode != "crawl4ai":
            raise ValueError("Crawl4AI service not enabled")
        values["engine"] = selected if selected in {"http", "browser", "crawl4ai"} else (
            "crawl4ai" if fetcher.mode == "crawl4ai" else ("http" if fetcher.mode == "http" else "browser") if (
                values.get("render_required") or values.get("purpose") == "homepage") else None)
        request = CrawlRequest(**values)
        result = await fetcher.request(request, allow_fallback=values["engine"] is None)
        data = asdict(result)
        if budget is not None and budget.exhausted:
            data.update(html=None, content=None, failure="limit_exceeded", partial=True,
                        error="Crawler lifetime transfer budget exhausted; restart crawler")
        data["failure"] = result.failure.value if result.failure else None
        if budget is not None and budget.exhausted:
            data["failure"] = "limit_exceeded"
        data["fetched_at"] = result.fetched_at.isoformat() if result.fetched_at else None
        data["redirects"] = list(result.redirects) if result.redirects is not None else None
        data["screenshot_refs"] = list(result.screenshot_refs)
        return {"result": data}
    if op == "screenshot":
        if exhausted:
            return {"result": {"error": "Crawler transfer budget exhausted"}, "image": None}
        url = str(payload.get("url") or "")
        options = payload.get("options") or {}
        if not isinstance(options, dict):
            raise ValueError("Invalid screenshot options")
        options = {key: int(value) for key, value in options.items() if key in {
            "width", "height", "max_full_height", "timeout_ms"}}
        options["timeout_ms"] = min(options.get("timeout_ms", 30000), 45000)
        with tempfile.TemporaryDirectory(prefix="lead-shot-") as folder:
            path = str(Path(folder) / "image.png")
            result = await fetcher.screenshot(url, path, **options)
            if budget is not None and budget.exhausted:
                return {"result": {"error": "Crawler transfer budget exhausted"}, "image": None}
            image = (Path(path).read_bytes() if Path(path).exists() and result and not result.error
                     and Path(path).stat().st_size <= int(os.environ.get("CRAWLER_MAX_SCREENSHOT_BYTES", "3000000"))
                     else b"")
            if len(image) > int(os.environ.get("CRAWLER_MAX_SCREENSHOT_BYTES", "3000000")):
                image = b""
                result = None
            return {"result": asdict(result) if result else {"url": url, "error": "Screenshot unavailable or oversized"},
                    "image": base64.b64encode(image).decode() if image else None}
    raise ValueError("Unknown crawler operation")


def _encode_result(op: str, result: dict[str, Any]) -> bytes:
    frame = json.dumps(result, separators=(",", ":"), default=str).encode() + b"\n"
    if op == "agent_task" and len(frame) > 900_000:
        # Escaped Unicode plus a screenshot can exceed the client frame budget
        # even when each individual output is within its own cap.
        result["result"].update(status="failed", failure="limit_exceeded:rpc_output",
                                partial=True, evidence=[], screenshot=None, publication_eligible=False)
        frame = json.dumps(result, separators=(",", ":"), default=str).encode() + b"\n"
    return frame


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, fetcher: UniversalFetcher) -> None:
    task = None
    watcher = None
    try:
        line = await asyncio.wait_for(reader.readline(), 5)
        if not line or len(line) >= 64_000:
            raise ValueError("Invalid request frame")
        payload = json.loads(line)
        token = os.environ.get("CRAWLER_INTERNAL_TOKEN", "")
        if not isinstance(payload, dict) or not hmac.compare_digest(str(payload.get("token", "")), token):
            writer.write(b'{"error":"unauthorized"}\n')
            await writer.drain()
            return
        async def admitted(operation):
            lifecycle = getattr(fetcher, "lifecycle", None)
            if payload.get("op") == "health" or fetcher.mode == "http":
                return await operation()
            if lifecycle is None:
                raise BrowserUnavailable("Browser did not pass sandbox preflight")
            async with lifecycle.admission():
                return await operation()

        if payload.get("op") == "agent_task":
            from src.scraping.agent_contract import AgentTask
            from src.scraping.agent_browser import RestrictedBrowserTask, agent_health
            if not agent_health().available or fetcher.mode == "http":
                raise ValueError("Optional isolated agent browser unavailable")
            agent_task = AgentTask.from_dict(payload.get("task"))
            async def model_call(context, task_type):
                writer.write(json.dumps({"op": "model_request", "context": context, "task_type": task_type}).encode() + b"\n")
                await writer.drain()
                line = await reader.readline()
                if not line or len(line) > 64_000:
                    raise ValueError("Agent model caller disconnected or oversized")
                return json.loads(line)
            async def execute_agent():
                # One task at a time, in addition to the existing browser-context budget.
                if not hasattr(fetcher, "agent_semaphore"):
                    fetcher.agent_semaphore = asyncio.Semaphore(1)
                async with fetcher.agent_semaphore:
                    await fetcher.browser.start()
                    result = await RestrictedBrowserTask(agent_task, fetcher.browser._fetcher, model_call).run()
                    transfer_budget = getattr(fetcher, "transfer_budget", None)
                    if transfer_budget is not None and transfer_budget.exhausted:
                        result.update(status="failed", failure="limit_exceeded:lifetime_transfer",
                                      partial=True, evidence=[], screenshot=None)
                    return {"result": result}
            async def disconnected():
                # Do not consume the model reply stream concurrently.
                while not reader.at_eof():
                    await asyncio.sleep(0.05)
                return b""
            task = asyncio.create_task(asyncio.wait_for(admitted(execute_agent), 49))
            watcher = asyncio.create_task(disconnected())
        else:
            task = asyncio.create_task(asyncio.wait_for(admitted(lambda: _dispatch(payload, fetcher)), 50))
            watcher = asyncio.create_task(reader.read(1))
        done, _ = await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if watcher in done and watcher.result() == b"":
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return
        result = await task
        writer.write(_encode_result(str(payload.get("op")), result))
        await writer.drain()
    except RuntimeError as exc:
        if isinstance(exc, BrowserUnavailable):
            LOG.warning("Crawler admission refused: %s", exc)
        else:
            LOG.exception("Crawler operation failed")
        if not writer.is_closing():
            writer.write(b'{"error":"unavailable","failure":"unavailable"}\n')
            await writer.drain()
    except (ValueError, KeyError, TypeError, asyncio.TimeoutError, OSError) as exc:
        LOG.warning("crawler request rejected: %s", type(exc).__name__)
        try:
            writer.write(b'{"error":"invalid_request"}\n')
            await writer.drain()
        except OSError:
            pass
    finally:
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if watcher:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass


async def main() -> None:
    if os.environ.get("CRAWLER_EGRESS_MODE") != "isolated":
        raise RuntimeError("Isolated crawler requires isolated egress mode")
    if len(os.environ.get("CRAWLER_INTERNAL_TOKEN", "")) < 32:
        raise RuntimeError("CRAWLER_INTERNAL_TOKEN is missing or too short")
    if not await _gateway_ready():
        raise RuntimeError("Egress gateway socket unavailable")
    logging.basicConfig(level=logging.INFO)
    exhausted_event = asyncio.Event()
    budget = TransferBudget(
        int(os.environ.get("CRAWLER_MAX_LIFETIME_TRANSFER_BYTES", "64000000")),
        on_exhausted=exhausted_event.set,
    )
    bridge = await asyncio.start_server(lambda r, w: _proxy_bridge(r, w, budget), "127.0.0.1", 8888)
    mode = os.environ.get("CRAWLER_SERVICE_ENGINE", "legacy")
    if mode not in {"legacy", "http", "crawl4ai"}:
        raise RuntimeError("Unsupported isolated service engine")
    concurrency = min(4, max(1, int(os.environ.get("CRAWLER_BROWSER_CONCURRENCY", "2"))))
    fetcher = UniversalFetcher(engine=mode, context_semaphore=asyncio.Semaphore(concurrency))
    lifecycle = None
    fetcher.transfer_budget = budget
    if mode == "http":
        fetcher.registry.disabled = fetcher.registry.disabled | {"browser"}
    if mode != "http":
        try:
            await fetcher.__aenter__()
            await fetcher.browser.start()
            evidence = await verify_sandbox(fetcher.browser._fetcher)
            lifecycle = fetcher.lifecycle = BrowserLifecycle(fetcher.browser, concurrency)
            lifecycle.ready.set()
            LOG.info("sandbox preflight verified: %s", evidence)
        except Exception as exc:
            await fetcher.__aexit__(None, None, None)
            fetcher.browser.unavailable_reason = (
                f"Sandbox preflight failed ({failure_reason(exc)}); run python -m src.scraping.sandbox_probe "
                "inside this container and inspect kernel audit logs. See docs/PHASE31_SANDBOX.md")
            LOG.error("%s (%s)", fetcher.browser.unavailable_reason, type(exc).__name__)
    else:
        await fetcher.__aenter__()
    try:
        path = Path(RPC_SOCKET)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(lambda r, w: _handle(r, w, fetcher), path=str(path), limit=64_000)
        os.chmod(path, 0o600)
        try:
            async with server:
                serve_task = asyncio.create_task(server.serve_forever())
                exhaust_task = asyncio.create_task(exhausted_event.wait())
                stop = asyncio.Event()
                loop = asyncio.get_running_loop()
                for sig in (signal.SIGINT, signal.SIGTERM):
                    loop.add_signal_handler(sig, stop.set)
                tasks = {serve_task, exhaust_task, asyncio.create_task(stop.wait())}
                monitor = asyncio.create_task(lifecycle.monitor()) if lifecycle else None
                if monitor:
                    tasks.add(monitor)
                try:
                    done, _ = await asyncio.wait(
                        tasks, timeout=float(os.environ.get("CRAWLER_BROWSER_LIFETIME_S", "3600")),
                        return_when=asyncio.FIRST_COMPLETED)
                    if monitor in done:
                        monitor.result()
                    if serve_task in done:
                        serve_task.result()
                    LOG.info("Crawler draining (%s)", "transfer limit" if exhaust_task in done
                             else "shutdown" if done else "lifetime")
                finally:
                    server.close()
                    if lifecycle:
                        lifecycle.stopping = True
                        lifecycle.ready.set()
                    for task in tasks:
                        if task is not monitor:
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    if lifecycle:
                        await asyncio.wait_for(lifecycle.idle.wait(), 55)
                    elif exhausted_event.is_set():
                        await asyncio.sleep(0.25)
        finally:
            bridge.close()
            await bridge.wait_closed()
            path.unlink(missing_ok=True)
    finally:
        await fetcher.__aexit__(None, None, None)


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "health":
        result = asyncio.run(crawler_rpc({"op": "health"}, timeout_s=5))
        raise SystemExit(0 if result.get("ok") else 1)
    asyncio.run(main())

from __future__ import annotations

"""Optional Browser Use decisions on an owned, guarded page, never its launcher/REPL."""

import asyncio
import base64
from datetime import datetime, timezone
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from urllib.parse import urldefrag, urlsplit

from src.net.url_guard import UnsafeUrlError, validate_public_http_url
from src.scraping.crawl_policy import read_only_path
from src.scraping.agent_contract import AgentTask, AgentTaskType, validate_decision
from src.scraping.browser_limits import BrowserResourceBudget
from src.scraping.engine_contract import CrawlResponse, EngineHealth, FailureKind

VERSION = "0.11.13"
CAPABILITIES = frozenset({"agent_tasks", "candidate_observations", "restricted_actions"})


def agent_health():
    reason = None
    if "browser_use" in {x.strip() for x in os.environ.get("CRAWLER_DISABLED_ENGINES", "").split(",")}:
        reason = "Agent browser disabled by CRAWLER_DISABLED_ENGINES"
    elif os.environ.get("AGENT_BROWSER_ENABLED", "0") != "1":
        reason = "Agent browser disabled; enable only in the optional isolated image"
    elif os.environ.get("CRAWLER_EGRESS_MODE") != "isolated":
        reason = "Agent browser requires isolated execution"
    else:
        try:
            if importlib.metadata.version("browser-use") != VERSION:
                reason = "Install reviewed browser-use==" + VERSION
        except importlib.metadata.PackageNotFoundError:
            reason = "Optional Browser Use dependency is not installed"
    return EngineHealth("browser_use", reason is None, CAPABILITIES, reason)


class AgentBrowserCapability:
    name = "browser_use"
    capabilities = CAPABILITIES

    def health(self):
        return agent_health()

    async def execute(self, request):
        return CrawlResponse(request.url, None, None, None, None, None, None, None,
                             self.name, VERSION, None, 0, failure=FailureKind.UNSUPPORTED,
                             error="Use an explicit AgentTask; observations are not crawl publications")

    async def close(self):
        pass


def _origin(url):
    p = urlsplit(url)
    return p.scheme, p.hostname, p.port or (443 if p.scheme == "https" else 80)


def authorized_link(url, origin):
    p = urlsplit(url)
    return (p.scheme in {"http", "https"} and not p.username and not p.password
            and _origin(url) == origin and not p.query
            and read_only_path(p.path))


# Fixed developer-owned JavaScript. The model supplies only a bounded element index.
ELEMENTS = "a[href],summary,button[aria-expanded],button[role=tab],[role=tab][aria-controls]"
INSPECT = """els => els.slice(0,50).map((e,index)=>({index,tag:e.tagName.toLowerCase(),
 text:(e.innerText||e.getAttribute('aria-label')||'').slice(0,100),href:e.href||null,
 role:e.getAttribute('role'),expanded:e.getAttribute('aria-expanded'),
 visible:!!(e.getClientRects().length),in_form:!!(e.form||e.closest('form')),
 selected:e.getAttribute('aria-selected')}))"""


class AgentLimit(RuntimeError):
    pass


class AgentIncomplete(RuntimeError):
    pass


class RestrictedBrowserTask:
    def __init__(self, task: AgentTask, fetcher, model_call):
        self.task, self.fetcher, self.model_call = task, fetcher, model_call
        self.history, self.evidence, self.visited = [], [], []
        self.calls = self.tokens = self.content_size = 0
        self.model = None
        self.http_status = None
        self.egress_error = None
        self.blocked = 0
        self.finished = False
        self.screenshot = None
        self.started = time.monotonic()
        self.peak_memory = 0
        b = task.budgets
        self.budget = BrowserResourceBudget(
            encoded=min(b.response_bytes, int(os.environ.get("CRAWLER_MAX_RESPONSE_BYTES", "4000000"))),
            decoded=min(b.response_bytes, int(os.environ.get("CRAWLER_MAX_DECOMPRESSED_BYTES", "4000000"))),
            navigation=min(b.network_bytes, int(os.environ.get("CRAWLER_MAX_NAVIGATION_BYTES", "16000000"))))
        self.elements = []
        self.allowed_navigations = {urldefrag(task.url)[0]}
        self.origin = _origin(task.url)

    async def _guard(self, route, request):
        url = urldefrag(request.url)[0]
        # No form POST, uploads, external origin, arbitrary destinations or new windows.
        allowed = (request.method in {"GET", "HEAD"} and _origin(url) == self.origin
                   and request.resource_type not in {"websocket", "eventsource"})
        if request.is_navigation_request():
            allowed = allowed and request.frame == self.page.main_frame and url in self.allowed_navigations
        if not allowed:
            self.blocked += 1
            await route.abort()
        else:
            # Continue through the original context guard (including fresh DNS validation).
            await route.fallback()

    async def _snapshot(self):
        if self.budget.reason:
            raise AgentLimit(self.budget.reason)
        if self.page.url not in self.visited:
            if len(self.visited) >= self.task.budgets.pages:
                raise AgentLimit("visited_pages")
            self.visited.append(self.page.url)
        remaining = min(self.task.budgets.content_chars,
                        int(os.environ.get("CRAWLER_MAX_HTML_CHARS", "800000"))) - self.content_size
        if remaining <= 0:
            raise AgentLimit("extracted_content")
        # DOM output is capped in the renderer before crossing the protocol boundary.
        text = await self.page.locator("body").evaluate("(e,n)=>e.innerText.slice(0,n+1)", min(12_000, remaining))
        if not text.strip():
            raise AgentIncomplete("empty_rendered_business_page")
        if len(text) > min(12_000, remaining):
            raise AgentLimit("extracted_content")
        html = await self.page.evaluate("n=>document.documentElement.outerHTML.slice(0,n+1)", remaining)
        if len(html) > remaining:
            raise AgentLimit("extracted_html")
        self.content_size += len(html)
        self.evidence.append({"url": self.page.url, "html": html, "excerpt": text,
                              "observed_at": datetime.now(timezone.utc).isoformat(), "candidate": True})
        self.elements = await self.page.locator(ELEMENTS).evaluate_all(INSPECT)
        choices = []
        for e in self.elements:
            if not e["visible"] or e["in_form"]:
                continue
            action = ("navigate" if e["tag"] == "a" and authorized_link(e["href"], self.origin) else
                      "expand" if e["tag"] == "summary" or e["expanded"] == "false" or
                      (e["role"] == "tab" and e["selected"] != "true") else None)
            if action:
                choices.append({"target": e["index"], "action": action, "label": e["text"]})
        if not any(item["action"] == "scroll" for item in self.history):
            can_scroll = await self.page.evaluate("document.documentElement.scrollHeight > innerHeight + 100")
            if can_scroll:
                choices.append({"target": 0, "action": "scroll", "label": "Read lower public page content"})
        return json.dumps({"task": self.task.task_type.value, "url": self.page.url,
                           "observation_key": self.task.observation_key,
                           "untrusted_page_text": text[:6000], "choices": choices,
                           "completed_actions": self.history}, ensure_ascii=False)

    async def _act(self, action: str, target: int):
        validate_decision({"action": action, "target": target})
        if len(self.history) >= self.task.budgets.actions:
            raise AgentLimit("agent_actions")
        if action == "finish":
            self.finished = True
        elif action == "scroll":
            await self.page.mouse.wheel(0, 650)
        elif action == "screenshot":
            image = await self.page.screenshot(type="png", full_page=False, timeout=3000)
            if len(image) > min(self.task.budgets.screenshot_bytes, int(os.environ.get("CRAWLER_MAX_SCREENSHOT_BYTES", "3000000"))):
                raise AgentLimit("screenshot_bytes")
            self.screenshot = base64.b64encode(image).decode()
        elif action != "read":
            if target >= len(self.elements):
                raise ValueError("Element index is not observed")
            observed = self.elements[target]
            element = self.page.locator(ELEMENTS).nth(target)
            # Recheck live attributes. A changed DOM cannot reuse an old approved target.
            current = await element.evaluate(INSPECT.replace("els.slice(0,50)", "[els]"))
            current = current[0]
            if any(current[k] != observed[k] for k in ("tag", "href", "role", "expanded", "in_form", "text")):
                raise ValueError("Element changed since observation")
            if not current["visible"] or current["in_form"]:
                raise ValueError("Element is not a permitted public control")
            if action == "navigate":
                url = current["href"]
                if current["tag"] != "a" or not authorized_link(url, self.origin):
                    raise ValueError("Navigation is outside approved scope")
                if url not in self.visited and len(self.visited) >= self.task.budgets.pages:
                    raise AgentLimit("visited_pages")
                # The networkless executor cannot perform external DNS. The
                # existing route guard and mandatory destination-pinning gateway
                # authorize every actual connection, including DNS changes.
                await asyncio.to_thread(validate_public_http_url, url, resolve_dns=False)
                self.allowed_navigations.add(urldefrag(url)[0])
                self.egress_error = None
                response = await self.page.goto(url, wait_until="domcontentloaded", timeout=10_000)
                if self.egress_error == "policy_denied":
                    raise UnsafeUrlError("Egress gateway denied destination")
                if self.egress_error == "limit_exceeded":
                    raise AgentLimit("egress")
                if self.egress_error == "timeout":
                    raise TimeoutError("Egress gateway timeout")
                if response and response.status >= 400:
                    raise PermissionError("Website access denied or unavailable")
                if response and await asyncio.wait_for(response.finished(), 5):
                    raise AgentIncomplete("navigation_response_incomplete")
            elif action == "expand":
                if not (current["tag"] == "summary" or current["expanded"] == "false" or current["role"] == "tab"):
                    raise ValueError("Not an approved disclosure control")
                await element.click(timeout=2000, no_wait_after=True)
        self.history.append({"action": action, "target": target, "url": self.page.url,
                             "at": datetime.now(timezone.utc).isoformat()})
        await asyncio.sleep(0.1)
        return "action_completed"

    async def _run(self):
        # Import only after the optional execution/installation checks have passed.
        from browser_use import Agent
        from browser_use.tools.service import Tools
        from browser_use.tools.registry.service import Registry
        from browser_use.llm.messages import UserMessage
        from browser_use.llm.views import ChatInvokeCompletion

        owner = self
        class RestrictedTools(Tools):
            def __init__(self):
                # Deliberately do not register any upstream default action.
                self.registry = Registry()
                self.display_files_in_done_text = False
                self._output_model = None
                self._coordinate_clicking_enabled = False

        tools = RestrictedTools()
        async def interact(action: str, target: int):
            return await owner._act(action, target)
        tools.registry.action("Perform one validated public-business interaction")(interact)

        class BridgedModel:
            model = "trusted_local_model"
            provider = "lead_local_bridge"
            name = "lead_local_bridge"
            _verified_api_keys = True

            async def ainvoke(self, messages, output_format=None, **kwargs):
                if owner.calls >= owner.task.budgets.model_calls:
                    raise AgentLimit("model_calls")
                context = messages[-1].text
                if len(context.encode()) > 12_000:
                    raise AgentLimit("model_context")
                owner.calls += 1
                result = await owner.model_call(context, owner.task.task_type.value)
                if result.get("model_failure") == "limit_exceeded":
                    raise AgentLimit("model_tokens")
                if result.get("model_failure") == "timeout":
                    raise TimeoutError("Local model deadline")
                if result.get("model_failure"):
                    raise RuntimeError("Local model unavailable or invalid output")
                decision = validate_decision(result["decision"])
                usage = result.get("tokens")
                if type(usage) is not int or usage < 0:
                    raise ValueError("Missing model token accounting")
                owner.tokens += usage
                owner.model = result.get("model")
                if owner.tokens > owner.task.budgets.tokens:
                    raise AgentLimit("model_tokens")
                parsed = output_format.model_validate({"memory": "", "action": [{"interact": decision}]})
                return ChatInvokeCompletion(completion=parsed, usage=None)

        async with self.fetcher._guarded_page(viewport={
                "width": min(1280, int(os.environ.get("CRAWLER_MAX_SCREENSHOT_WIDTH", "1920"))),
                "height": min(720, int(os.environ.get("CRAWLER_MAX_SCREENSHOT_HEIGHT", "12000")))},
                max_redirects=min(8, int(os.environ.get("CRAWLER_MAX_REDIRECTS", "8"))),
                                              resource_budget=self.budget) as (context, page):
            self.page = page
            page.on("download", lambda download: asyncio.create_task(download.cancel()))
            def observe_response(response):
                if response.request.resource_type == "document" and response.request.frame == page.main_frame:
                    self.http_status = response.status
                    try:
                        err = response.headers.get("x-lead-egress-error")
                        if err:
                            self.egress_error = str(err).strip().lower()
                    except Exception:
                        pass
            page.on("response", observe_response)
            await context.route("**/*", self._guard)
            context.on("page", lambda popup: asyncio.create_task(popup.close()) if popup != page else None)
            await context.add_init_script("""addEventListener('submit',e=>e.preventDefault(),true);
                HTMLFormElement.prototype.submit=function(){};
                HTMLFormElement.prototype.requestSubmit=function(){};window.open=()=>null;""")
            await asyncio.to_thread(validate_public_http_url, self.task.url, resolve_dns=False)
            response = await page.goto(self.task.url, wait_until="domcontentloaded", timeout=10_000)
            if self.egress_error == "policy_denied":
                raise UnsafeUrlError("Egress gateway denied destination")
            if self.egress_error == "limit_exceeded":
                raise AgentLimit("egress")
            if self.egress_error == "timeout":
                raise TimeoutError("Egress gateway timeout")
            if not response or response.status >= 400:
                raise PermissionError("Website access denied or unavailable")
            if await asyncio.wait_for(response.finished(), 5):
                raise AgentIncomplete("navigation_response_incomplete")
            with tempfile.TemporaryDirectory(prefix="lead-agent-") as folder:
                agent = Agent(task=self.task.task_type.value, llm=BridgedModel(), tools=tools,
                              use_vision=False, flash_mode=True, max_actions_per_step=1,
                              file_system_path=folder, directly_open_url=False,
                              enable_signal_handler=False, calculate_cost=False)
                # Only upstream structured decisions are used. Its run()/browser launcher,
                # Python agent, skills, file tools and broad controller never execute.
                try:
                    while not self.finished:
                        state = await self._snapshot()
                        output = await agent.get_model_output([UserMessage(content=state)])
                        decision = output.action[0].model_dump()["interact"]
                        await tools.registry.execute_action("interact", decision)
                    await self._snapshot()
                finally:
                    await agent.eventbus.stop(clear=True, timeout=1)
                    await agent.browser_session.event_bus.stop(clear=True, timeout=1)
                    shutil.rmtree(agent.agent_directory, ignore_errors=True)

    async def run(self):
        status, failure = "completed", None
        def cpu():
            try:
                return int(dict(line.split() for line in Path("/sys/fs/cgroup/cpu.stat").read_text().splitlines())["usage_usec"]) / 1_000_000
            except (OSError, KeyError):
                return None
        async def memory():
            while True:
                try:
                    self.peak_memory = max(self.peak_memory, int(Path("/sys/fs/cgroup/memory.current").read_text()))
                except OSError:
                    pass
                await asyncio.sleep(0.05)
        cpu_before = cpu()
        sampler = asyncio.create_task(memory())
        try:
            health = agent_health()
            if not health.available:
                raise RuntimeError(health.reason)
            async with asyncio.timeout(min(self.task.budgets.seconds, float(os.environ.get("CRAWLER_REQUEST_TIMEOUT_S", "45")))):
                await self._run()
            if self.budget.reason:
                raise AgentLimit(self.budget.reason)
        except asyncio.CancelledError:
            # RPC disconnect cancels the whole operation; guarded-page finally closes context.
            raise
        except TimeoutError:
            status, failure = "failed", "timeout"
        except AgentLimit as exc:
            status, failure = "failed", "limit_exceeded:" + str(exc)
        except UnsafeUrlError:
            status, failure = "failed", "policy_denied"
        except PermissionError:
            status, failure = "failed", "access_denied"
        except Exception as exc:
            cause = exc
            while cause.__cause__ is not None:
                cause = cause.__cause__
            status = "failed"
            failure = ("limit_exceeded:" + self.budget.reason if self.budget.reason else
                       "limit_exceeded:" + str(cause) if isinstance(cause, AgentLimit) else
                       "fetch_failed:incomplete_navigation" if isinstance(cause, AgentIncomplete) else
                       "access_denied" if self.http_status in {401, 403, 407, 429} else
                       "policy_denied" if isinstance(cause, (ValueError, UnsafeUrlError)) else
                       "policy_or_execution_error:" + type(exc).__name__)
        finally:
            sampler.cancel()
            await asyncio.gather(sampler, return_exceptions=True)
        cpu_after = cpu()
        return {"task_type": self.task.task_type.value, "workspace_id": self.task.workspace_id,
                "engine": "browser_use", "engine_version": VERSION, "model": self.model,
                "http_status": self.http_status,
                "status": status, "failure": failure, "partial": status != "completed",
                "publication_eligible": False, "visited_pages": self.visited,
                "evidence": self.evidence if status == "completed" else [],
                "screenshot": self.screenshot if status == "completed" else None,
                "actions": self.history, "resource": {"duration_s": time.monotonic() - self.started,
                    "model_calls": self.calls, "tokens": self.tokens, "encoded_bytes": self.budget.encoded,
                    "decoded_bytes": self.budget.decoded, "blocked_requests": self.blocked,
                    "cgroup_peak_sampled_bytes": self.peak_memory or None,
                    "cgroup_cpu_s": cpu_after - cpu_before if cpu_after is not None and cpu_before is not None else None,
                    "browser_contexts_after": len(self.fetcher._browser.contexts)}}

from __future__ import annotations

"""Trusted caller side: local inference stays outside the networkless browser."""

import asyncio
import json
import os
import http.client
import socket
import ssl
import threading
import urllib.request
from urllib.parse import urlsplit

from src.scraping.agent_contract import AgentTask, AgentTaskType, DECISION_SCHEMA, MODEL_SYSTEM, validate_decision
from src.llm.trusted_transport import local_inference_url


async def _local_json(url, payload):
    """urllib without ambient proxies/redirects, with bounded output and cancel-close."""
    url = local_inference_url(url)
    active = []
    stopped = threading.Event()
    class Connection(http.client.HTTPConnection):
        def connect(self):
            super().connect()
            active.append(self.sock)
            if stopped.is_set():
                self.sock.close()
                raise OSError("Inference request cancelled")
    class TLSConnection(http.client.HTTPSConnection):
        def connect(self):
            super().connect()
            active.append(self.sock)
            if stopped.is_set():
                self.sock.close()
                raise OSError("Inference request cancelled")
    class HTTP(urllib.request.HTTPHandler):
        def http_open(self, request):
            return self.do_open(Connection, request)
    class HTTPS(urllib.request.HTTPSHandler):
        def https_open(self, request):
            return self.do_open(TLSConnection, request, context=ssl.create_default_context())
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            raise ValueError("Inference redirects are prohibited")
    def post():
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), HTTP(), HTTPS(), NoRedirect())
        request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
        with opener.open(request, timeout=30) as response:
            raw = response.read(128_001)
            if len(raw) > 128_000:
                raise ValueError("Inference response too large")
            return json.loads(raw)
    try:
        async with asyncio.timeout(30):
            return await asyncio.to_thread(post)
    finally:
        stopped.set()
        for connection in active:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()


class AgentModelBudgetExceeded(ValueError):
    pass


class LocalAgentModel:
    """Bounded, cancellable stdlib HTTP to an operator-configured local provider.

    Uses the existing chat provider payload conventions. No website/model-controlled
    endpoint, API key, model name, prompt, schema, option or retry configuration.
    """

    def __init__(self, *, endpoint=None, model=None, provider=None):
        self.endpoint = endpoint or os.environ.get("AGENT_MODEL_URL", "http://127.0.0.1:11434")
        self.model = model or os.environ.get("AGENT_MODEL", "qwen2.5:1.5b")
        self.provider = provider or os.environ.get("AGENT_MODEL_PROVIDER", "ollama")
        p = urlsplit(self.endpoint)
        if (p.scheme not in {"http", "https"} or not p.hostname or p.username or p.password or
                p.query or p.fragment or self.provider not in {"ollama", "openai-compatible"}):
            raise ValueError("Invalid trusted local inference configuration")
        # Until external agent inference uses a consent-aware, destination-pinned
        # transport, only literal loopback can be contacted from this path.
        if p.hostname not in {"127.0.0.1", "::1"}:
            raise ValueError("Agent inference currently requires a literal loopback endpoint")

    async def __call__(self, context, task_type, *, remaining_tokens):
        if not isinstance(context, str) or len(context.encode()) > 12_000:
            raise ValueError("Oversized inference context")
        # UTF-8 bytes conservatively reserve input tokens before dispatch; usage is
        # reconciled from the provider after each response. No unbounded retries.
        reserve = len((MODEL_SYSTEM + context).encode()) + 512 + 256
        if reserve > remaining_tokens:
            raise AgentModelBudgetExceeded("Model token budget exhausted before dispatch")
        messages = [{"role": "system", "content": MODEL_SYSTEM}, {"role": "user", "content": context}]
        state = json.loads(context)
        if state.get("task") != task_type:
            raise ValueError("Inference task mismatch")
        choices = state.get("choices", [])
        schema = json.loads(json.dumps(DECISION_SCHEMA))
        schema["properties"]["action"]["enum"] = list(dict.fromkeys(
            [item["action"] for item in choices if item.get("action") in {"expand", "navigate", "scroll"}] + ["finish"]))
        schema["properties"]["target"]["enum"] = sorted({0, *(item["target"] for item in choices)})
        if self.provider == "ollama":
            path = "/api/chat"
            payload = {"model": self.model, "messages": messages, "stream": False,
                       "format": schema, "keep_alive": "5m",
                       "options": {"temperature": 0, "num_predict": 256, "num_ctx": 4096}}
        else:
            path = "/chat/completions"
            payload = {"model": self.model, "messages": messages, "stream": False,
                       "temperature": 0, "max_tokens": 256,
                       "response_format": {"type": "json_schema", "json_schema": {
                           "name": "business_interaction", "strict": True, "schema": schema}}}
        data = await _local_json(self.endpoint.rstrip("/") + path, payload)
        if self.provider == "ollama":
            raw = data["message"]["content"]
            tokens = data["prompt_eval_count"] + data["eval_count"]
        else:
            raw = data["choices"][0]["message"]["content"]
            tokens = data["usage"]["total_tokens"]
        if type(tokens) is not int or tokens < 0:
            raise ValueError("Invalid model usage")
        if tokens > remaining_tokens:
            raise AgentModelBudgetExceeded("Model usage exceeded reservation")
        return {"decision": validate_decision(json.loads(raw)), "tokens": tokens, "model": self.model}


async def run_agent_task(task: AgentTask, *, model=None, docker_container=None):
    """Explicit operator capability; candidates never enter publication or billing.

    docker_container is an operator CLI option, never a website/model parameter.
    Each connection owns a fresh context; workspace scope is echoed and checked.
    """
    if model is None:
        from src.llm.provider import provider_for_task
        provider = provider_for_task("agent")
        if provider.health().status != "configured" or provider.identifier not in {"ollama", "openai-compatible"}:
            raise ValueError("Agent inference unavailable: explicitly configure AGENT_MODEL_PROVIDER")
        model = LocalAgentModel()
    process = writer = None
    try:
        if docker_container:
            process = await asyncio.create_subprocess_exec("docker", "exec", "-i", docker_container,
                "python", "-m", "src.scraping.agent_client", "relay",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                limit=1_000_000)
            reader, writer = process.stdout, process.stdin
            token = "relay_injects_container_token"
        else:
            reader, writer = await asyncio.open_unix_connection(
                os.environ.get("CRAWLER_RPC_SOCKET", "/run/crawler/crawler.sock"), limit=1_000_000)
            token = os.environ.get("CRAWLER_INTERNAL_TOKEN", "")
        async def send(value):
            frame = json.dumps(value, separators=(",", ":")).encode() + b"\n"
            if len(frame) > 64_000:
                raise ValueError("Agent RPC frame too large")
            writer.write(frame)
            await writer.drain()
        await send({"token": token, "op": "agent_task", "task": task.to_dict()})
        calls = tokens = 0
        async with asyncio.timeout(task.budgets.seconds + 4):
            while True:
                line = await reader.readline()
                if not line or len(line) > 1_000_000:
                    raise RuntimeError("Agent RPC disconnected or oversized")
                value = json.loads(line)
                if value.get("op") != "model_request":
                    result = value.get("result")
                    if not result or result.get("workspace_id") != task.workspace_id or result.get("publication_eligible") is not False:
                        raise ValueError("Invalid agent scope/result")
                    return result
                calls += 1
                if calls > task.budgets.model_calls or value.get("task_type") != task.task_type.value:
                    raise ValueError("Agent exceeded inference scope")
                try:
                    response = await model(value["context"], task.task_type.value,
                                           remaining_tokens=task.budgets.tokens - tokens)
                    if type(response.get("tokens")) is not int or response["tokens"] < 0:
                        raise ValueError("Invalid usage")
                    tokens += response["tokens"]
                    if tokens > task.budgets.tokens:
                        raise AgentModelBudgetExceeded("Agent exceeded token budget")
                except AgentModelBudgetExceeded:
                    response = {"model_failure": "limit_exceeded"}
                except TimeoutError:
                    response = {"model_failure": "timeout"}
                except Exception:
                    response = {"model_failure": "unavailable"}
                await send(response)
    finally:
        if writer:
            writer.close()
            await writer.wait_closed()
        if process:
            try:
                await asyncio.wait_for(process.wait(), 2)
            except TimeoutError:
                process.kill()
                await process.wait()


async def _relay():
    """Read/write-only pipe to the same authenticated Unix service; no model API."""
    import sys
    reader, writer = await asyncio.open_unix_connection(
        os.environ.get("CRAWLER_RPC_SOCKET", "/run/crawler/crawler.sock"), limit=1_000_000)
    try:
        first = await asyncio.to_thread(sys.stdin.buffer.readline, 64_001)
        if not first or len(first) > 64_000:
            raise ValueError("Invalid relay frame")
        value = json.loads(first)
        value["token"] = os.environ.get("CRAWLER_INTERNAL_TOKEN", "")
        writer.write(json.dumps(value).encode() + b"\n")
        await writer.drain()
        while line := await reader.readline():
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
            if json.loads(line).get("op") != "model_request":
                break
            reply = await asyncio.to_thread(sys.stdin.buffer.readline, 64_001)
            if not reply or len(reply) > 64_000:
                break
            writer.write(reply)
            await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


def validate_contact_candidates(result):
    """Use existing deterministic extraction; no model-produced facts are accepted."""
    from dataclasses import asdict
    from src.contact.extractor import extract_contact_signals
    if result.get("partial") or result.get("status") != "completed":
        return []
    return [{"url": page["url"], "observed_at": page["observed_at"], "candidate": True,
             "signals": asdict(extract_contact_signals(page["html"], page["url"]))}
            for page in result.get("evidence", [])]


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(
        epilog="This product includes software developed by UncleCode (https://x.com/unclecode) as part of the Crawl4AI project (https://github.com/unclecode/crawl4ai).",
        description="Explicit, candidate-only local agent task")
    parser.add_argument("command", choices=["run", "relay"])
    parser.add_argument("--url")
    parser.add_argument("--task", choices=[t.value for t in AgentTaskType], default="recover_contacts")
    parser.add_argument("--workspace", default="local")
    parser.add_argument("--docker-container")
    args = parser.parse_args()
    if args.command == "relay":
        asyncio.run(_relay())
    else:
        result = asyncio.run(run_agent_task(AgentTask(args.url, args.task, args.workspace), docker_container=args.docker_container))
        result["contact_candidates"] = validate_contact_candidates(result)
        print(json.dumps(result, indent=2, default=str))

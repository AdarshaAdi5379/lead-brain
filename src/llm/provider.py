from __future__ import annotations

"""Small trusted-side provider contract; diagnostics never perform inference."""

import os
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit
from src.llm.trusted_transport import InferenceBoundaryError


@dataclass(frozen=True)
class ProviderHealth:
    provider: str
    model: str
    status: str
    capabilities: frozenset[str]


@dataclass(frozen=True)
class ProviderResult:
    text: Optional[str] = None
    failure: Optional[str] = None
    usage: Optional[Any] = None
    error: Optional[Exception] = None


class Provider:
    capabilities = frozenset({"text"})

    def __init__(self, identifier: str, model: str, endpoint: str = "", key: str = "", timeout: int = 60):
        self.identifier, self.model, self.endpoint, self._key, self.timeout = identifier, model, endpoint, key, timeout

    def health(self, *, probe: bool = False) -> ProviderHealth:
        status = "configured"
        if self.identifier == "none":
            status = "disabled"
        elif self.identifier not in {"ollama", "openai-compatible", "openrouter", "groq", "cerebras", "gemini"}:
            status = "invalid_configuration"
        elif not self.model or self.timeout <= 0:
            status = "invalid_configuration"
        elif self.identifier in {"openrouter", "groq", "cerebras", "gemini"} and not self._key:
            status = "missing_credentials"
        else:
            parsed = urlsplit(self.endpoint)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                status = "invalid_configuration"
            elif probe:
                from src.chat.llm import OllamaBackend, OpenAICompatibleBackend
                cls = OllamaBackend if self.identifier == "ollama" else OpenAICompatibleBackend
                backend = cls(base_url=self.endpoint, model=self.model, api_key=self._key, timeout_s=self.timeout)
                status = "available" if backend.available() else "unavailable"
        return ProviderHealth(self.identifier, self.model, status, self.capabilities if self.identifier != "none" else frozenset())

    def generate(self, system: str, prompt: str, *, transport=None, backend=None) -> ProviderResult:
        status = self.health().status
        if status != "configured":
            return ProviderResult(failure=status)
        if transport is not None:
            try:
                value, usage, _ = transport(model=self.model, system_prompt=system, user_prompt=prompt, timeout_s=self.timeout)
                return ProviderResult(text=value, usage=usage) if value else ProviderResult(failure="invalid_response")
            except Exception as exc:
                return ProviderResult(failure="policy_denied" if isinstance(exc, InferenceBoundaryError) else "unavailable", error=exc)
        from src.chat.llm import OllamaBackend, OpenAICompatibleBackend
        cls = OllamaBackend if self.identifier == "ollama" else OpenAICompatibleBackend
        backend = backend or cls(base_url=self.endpoint, model=self.model, api_key=self._key, timeout_s=self.timeout)
        value = backend.synthesize(system, prompt)
        return ProviderResult(text=value) if value else ProviderResult(failure="unavailable")


def provider_for_task(task: str) -> Provider:
    env = os.environ
    if task == "extraction":
        name = env.get("LLM_PROVIDER", "none").strip().lower() or "none"
        model = env.get("OPENROUTER_MODEL", "openrouter/free") if name in {"openrouter", "groq", "cerebras", "gemini"} else env.get("LLM_MODEL", env.get("OLLAMA_MODEL", "qwen2.5:1.5b"))
        if name == "openrouter":
            endpoint = env.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
        elif name in {"groq", "cerebras", "gemini"}:
            from src.llm.openai_responses import PROVIDER_BASE_URLS
            endpoint = PROVIDER_BASE_URLS[name]
        elif name == "openai-compatible":
            endpoint = env.get("LLM_BASE_URL", "")
        else:
            endpoint = env.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").removesuffix("/v1")
        key_name = {"openrouter": "OPENROUTER_API_KEY", "groq": "GROQ_API_KEY", "cerebras": "CEREBRAS_API_KEY", "gemini": "GEMINI_API_KEY"}.get(name, "")
        key = env.get("LLM_API_KEY", "") or env.get(key_name, "")
    elif task == "chat":
        name = env.get("CHAT_LLM_BACKEND", "none").strip().lower() or "none"
        name = "openai-compatible" if name == "openai" else name
        model = env.get("CHAT_OLLAMA_MODEL", "llama3.2") if name == "ollama" else env.get("CHAT_OPENAI_COMPATIBLE_MODEL", "local-model")
        endpoint = env.get("CHAT_OLLAMA_BASE_URL", "http://localhost:11434") if name == "ollama" else env.get("CHAT_OPENAI_COMPATIBLE_BASE_URL", "http://localhost:1234/v1")
        key = env.get("CHAT_OPENAI_COMPATIBLE_API_KEY", "")
    elif task == "agent":
        name = env.get("AGENT_MODEL_PROVIDER", "none").strip().lower() or "none"
        model = env.get("AGENT_MODEL", "qwen2.5:1.5b")
        endpoint = env.get("AGENT_MODEL_URL", "http://127.0.0.1:11434")
        key = ""
    else:
        return Provider("invalid", "")
    return Provider(name, model, endpoint, key)


def provider_for_chat_config(config) -> Provider:
    name = (config.llm_backend or "none").strip().lower()
    if name == "ollama":
        return Provider(name, config.ollama_model, config.ollama_base_url, timeout=config.llm_timeout_s)
    if name == "openai":
        return Provider("openai-compatible", config.openai_compatible_model, config.openai_compatible_base_url,
                        config.openai_compatible_api_key, config.llm_timeout_s)
    return Provider("none", "")


if __name__ == "__main__":
    import json
    from dataclasses import asdict

    for task in ("extraction", "chat", "agent"):
        health = asdict(provider_for_task(task).health())
        health["capabilities"] = sorted(health["capabilities"])
        print(json.dumps({"task": task, **health}))

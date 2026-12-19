from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Optional

from src.llm.trusted_transport import open_inference, read_inference_response


@dataclass(frozen=True)
class OpenAIUsage:
    input_tokens: int
    output_tokens: int
    total_tokens: int

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> Optional["OpenAIUsage"]:
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            return None

        def _as_int(value: Any) -> int:
            try:
                return int(value)
            except Exception:
                return 0

        # The API has evolved; accept a few common shapes.
        input_tokens = _as_int(usage.get("input_tokens") or usage.get("prompt_tokens"))
        output_tokens = _as_int(usage.get("output_tokens") or usage.get("completion_tokens"))
        total_tokens = _as_int(usage.get("total_tokens") or (input_tokens + output_tokens))

        if input_tokens == 0 and output_tokens == 0 and total_tokens == 0:
            return None
        return cls(input_tokens=input_tokens, output_tokens=output_tokens, total_tokens=total_tokens)


class OpenAIHTTPError(RuntimeError):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"Inference API error {status}")
        self.status = status
        self.body = body


# Error statuses that must never be retried: invalid key/auth, forbidden,
# rate limited, or a malformed request. Free OpenRouter tiers are strictly
# quota-limited, so a retry on 429 would just burn the daily allowance.
NO_RETRY_STATUSES = frozenset({400, 401, 403, 404, 429})

# Transient server-side statuses that may be retried once.
TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})

PROVIDER_BASE_URLS: dict[str, str] = {
    "openrouter": "https://openrouter.ai/api/v1",
    "groq": "https://api.groq.com/openai/v1",
    "cerebras": "https://api.cerebras.ai/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "ollama": "http://localhost:11434/v1",
}


def _provider() -> str:
    return (os.environ.get("LLM_PROVIDER") or "none").strip().lower() or "none"


def _base_url() -> str:
    provider = _provider()
    if provider not in PROVIDER_BASE_URLS and provider != "openai-compatible":
        raise RuntimeError("LLM provider is disabled or invalid; configure LLM_PROVIDER explicitly")
    explicit = os.environ.get("OPENROUTER_BASE_URL", "").strip() if provider == "openrouter" else ""
    if explicit:
        return explicit.rstrip("/")
    if provider == "openai-compatible":
        url = os.environ.get("LLM_BASE_URL", "").strip()
        if not url:
            raise RuntimeError("LLM_BASE_URL is required for openai-compatible inference")
        return url.rstrip("/")
    if provider == "ollama":
        return os.environ.get("OLLAMA_BASE_URL", PROVIDER_BASE_URLS["ollama"]).strip().rstrip("/")
    return PROVIDER_BASE_URLS[provider].rstrip("/")


def _api_key(*, provider: Optional[str] = None) -> str:
    active = (provider or _provider()).strip().lower()
    if active == "ollama":
        return os.environ.get("OLLAMA_API_KEY", "").strip() or "ollama"
    if active == "openai-compatible":
        return os.environ.get("LLM_API_KEY", "").strip() or "local"
    provider_env = {
        "groq": "GROQ_API_KEY",
        "cerebras": "CEREBRAS_API_KEY",
        "gemini": "GEMINI_API_KEY",
    }.get(active)
    if provider_env:
        val = os.environ.get(provider_env, "").strip()
        if val:
            return val
    llm_key = os.environ.get("LLM_API_KEY", "").strip()
    if llm_key:
        return llm_key
    if active != "openrouter":
        raise RuntimeError(f"No API key configured for {active}")
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key:
        raise RuntimeError("OPENROUTER_API_KEY is not set")
    return key


def _ollama_fallback_enabled() -> bool:
    return os.environ.get("LLM_OLLAMA_FALLBACK", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _ollama_base_url() -> str:
    return os.environ.get("OLLAMA_BASE_URL", PROVIDER_BASE_URLS["ollama"]).strip().rstrip("/")


def _ollama_model() -> str:
    return os.environ.get("OLLAMA_MODEL", "").strip() or "qwen2.5:7b-instruct"


def _extra_headers() -> dict[str, str]:
    """Optional OpenRouter attribution headers (never required)."""
    headers: dict[str, str] = {}
    referer = os.environ.get("OPENROUTER_HTTP_REFERER", "").strip()
    title = os.environ.get("OPENROUTER_X_TITLE", "").strip()
    if referer:
        headers["HTTP-Referer"] = referer
    if title:
        headers["X-Title"] = title
    return headers


def _post_json(
    url: str,
    payload: dict[str, Any],
    *,
    timeout_s: int,
    api_key: Optional[str] = None,
) -> dict[str, Any]:
    """POST a JSON payload with OpenAI-compatible Bearer auth headers."""
    data = json.dumps(payload).encode("utf-8")
    token = api_key if api_key is not None else _api_key()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    headers.update(_extra_headers())
    request = urllib.request.Request(url, data=data, method="POST", headers=headers)

    try:
        with open_inference(request, timeout=timeout_s, provider=_provider()) as response:
            raw = read_inference_response(response).decode("utf-8", errors="replace")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise OpenAIHTTPError(getattr(exc, "code", 0) or 0, "") from exc


def create_response(
    *,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout_s: int = 60,
) -> tuple[str, Optional[OpenAIUsage], dict[str, Any]]:
    """
    Minimal OpenAI-compatible Chat Completions call against OpenRouter or a
    configured free provider preset (stdlib urllib), with optional local Ollama
    fallback when rate-limited (429) or experiencing transient server errors.

    Returns:
      (output_text, usage, raw_payload)
    """

    url = f"{_base_url()}/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    if os.getenv("LEADBRAIN_MANAGED") == "1":
        payload["max_tokens"] = 1024
    parsed = _post_json(url, payload, timeout_s=timeout_s)

    output_text = _extract_output_text(parsed)
    usage = OpenAIUsage.from_payload(parsed)
    return output_text, usage, parsed


def _extract_output_text(payload: dict[str, Any]) -> str:
    """
    Best-effort extraction of the model's text output from a
    Chat Completions payload.
    """

    choices = payload.get("choices")
    if isinstance(choices, list):
        parts: list[str] = []
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            message = choice.get("message")
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                parts.append(content)
            elif isinstance(content, list):
                # Tool-style / multimodal replies with text parts.
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text = block.get("text")
                        if isinstance(text, str):
                            parts.append(text)
        if parts:
            return "\n".join(parts).strip()

    # Fallbacks seen in older clients / wrappers.
    for key in ("output_text", "text", "content"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()

    return ""


def create_vision_response(
    *,
    images: list[str],
    model: str,
    prompt: str,
    system_prompt: str = "",
    max_tokens: int = 400,
    timeout_s: int = 90,
) -> dict[str, Any]:
    """
    Minimal multimodal call against the OpenRouter Chat Completions endpoint
    (stdlib urllib).

    ``images`` are base64-encoded JPEG data URLs. The model's output is parsed
    as strict JSON and returned as a dict; unparseable output yields an empty
    dict so callers can degrade gracefully.
    """
    user_content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for encoded in images:
        user_content.append(
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}}
        )

    messages: list[dict[str, Any]] = [{"role": "user", "content": user_content}]
    if system_prompt.strip():
        messages.insert(
            0,
            {"role": "system", "content": system_prompt},
        )

    url = f"{_base_url()}/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": int(max_tokens),
        "temperature": 0.2,
    }
    parsed = _post_json(url, payload, timeout_s=timeout_s)

    output_text = _extract_output_text(parsed)
    if not output_text.strip():
        return {}
    try:
        value = json.loads(output_text)
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}

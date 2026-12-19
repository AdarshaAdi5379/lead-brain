from __future__ import annotations

import json
import html
import os
import re
from dataclasses import dataclass, replace
from typing import Any, Optional

try:
    import phonenumbers  # type: ignore
except Exception:  # pragma: no cover
    phonenumbers = None  # type: ignore

from src.extraction_schema import ExtractedLead, validate_extracted_lead
from src.llm.openai_responses import (
    NO_RETRY_STATUSES,
    OpenAIHTTPError,
    OpenAIUsage,
    create_response,
)
from src.scraping.browser_fetch import FetchResult
from src.llm.provider import provider_for_task


@dataclass(frozen=True)
class ExtractionResult:
    lead: ExtractedLead
    usage: Optional[OpenAIUsage]
    raw_text: str


_EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")
# Very forgiving; we only use this as a validator after stripping obvious noise.
_PHONE_RE = re.compile(r"^\+?[0-9().\-\s]{7,}$")

_IP_ADDRESS_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
_ZIP_PLUS_4_RE = re.compile(r"^\d{5}-\d{4}$")
_ZIP_AND_PHONE_RE = re.compile(r"^\d{5}\s+\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}$")
_YYYYMMDD_RE = re.compile(r"^(?:19|20)\d{2}[01]\d[0-3]\d$")


def _resolve_extraction_models(
    model_primary: Optional[str],
    model_fallback: Optional[str],
) -> tuple[str, str]:
    """Resolve primary/fallback models with OpenRouter as the active default.

    Priority for the primary model: explicit parameter, OPENROUTER_MODEL,
    legacy OPENAI_MODEL_PRIMARY (backward compat), then the free router.
    The fallback is used for exactly one bounded retry on transient errors;
    it also defaults to the free router so no paid model is selected by default.
    """
    active_provider = os.environ.get("LLM_PROVIDER", "none").strip().lower()
    default_model = (os.environ.get("LLM_MODEL") or os.environ.get("OLLAMA_MODEL") or "qwen2.5:1.5b") if active_provider in {"ollama", "openai-compatible"} else "openrouter/free"
    primary = (
        model_primary
        or (os.environ.get("OPENROUTER_MODEL", "").strip() if active_provider not in {"ollama", "openai-compatible"} else "")
        or os.environ.get("OPENAI_MODEL_PRIMARY", "").strip()
        or default_model
    )
    fallback = (
        model_fallback
        or os.environ.get("OPENAI_MODEL_FALLBACK", "").strip()
        or primary
    )
    return primary, fallback


def extract_lead_from_fetch(
    fetch: FetchResult,
    *,
    model_primary: Optional[str] = None,
    model_fallback: Optional[str] = None,
    timeout_s: int = 60,
    detected_technology_text: Optional[str] = None,
    detected_seo_text: Optional[str] = None,
    detected_visual_text: Optional[str] = None,
) -> ExtractionResult:
    """
    Calls an OpenRouter model to extract a lead payload, then validates against
    the ExtractedLead contract.

    Notes:
    - Expects OPENROUTER_API_KEY to be set.
    - Uses text-first input (visible text + small HTML snippet), not full HTML dumps.
    """

    system_prompt = _system_prompt()
    user_prompt = _user_prompt(
        fetch,
        detected_technology_text=detected_technology_text,
        detected_seo_text=detected_seo_text,
        detected_visual_text=detected_visual_text,
    )

    model, fallback = _resolve_extraction_models(model_primary, model_fallback)

    try:
        output_text, usage = _call_llm(
            model=model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            fallback=fallback,
            timeout_s=timeout_s,
        )
    except Exception:
        raise

    lead = ground_extraction_in_source(
        _parse_and_validate(output_text, fetch.final_url or fetch.url),
        fetch.final_url or fetch.url, (fetch.text or "") + "\n" + (fetch.html or ""),
    )
    return ExtractionResult(lead=lead, usage=usage, raw_text=output_text)


def extract_lead_from_merged_content(
    merged_text: str,
    source_url: str,
    *,
    contact_clues: Optional[list[str]] = None,
    model_primary: Optional[str] = None,
    model_fallback: Optional[str] = None,
    timeout_s: int = 60,
    detected_technology_text: Optional[str] = None,
    detected_seo_text: Optional[str] = None,
    detected_visual_text: Optional[str] = None,
) -> ExtractionResult:
    """Extract a lead from the focused-crawler's merged document.

    Same schema and validation as the homepage-only path, but the model sees
    labelled sections for every crawled page instead of one page's text."""
    system_prompt = _system_prompt()
    user_prompt = _user_prompt_merged(
        merged_text,
        source_url,
        contact_clues or [],
        detected_technology_text=detected_technology_text,
        detected_seo_text=detected_seo_text,
        detected_visual_text=detected_visual_text,
    )

    model, fallback = _resolve_extraction_models(model_primary, model_fallback)

    output_text, usage = _call_llm(
        model=model,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        fallback=fallback,
        timeout_s=timeout_s,
    )

    lead = ground_extraction_in_source(
        _parse_and_validate(output_text, source_url), source_url,
        merged_text + "\n" + "\n".join(contact_clues or []),
    )
    return ExtractionResult(lead=lead, usage=usage, raw_text=output_text)


def ground_extraction_in_source(lead: ExtractedLead, source_url: str, source: str) -> ExtractedLead:
    """Retain identity and contact candidates only when present in fetched data."""
    evidence = html.unescape(source or "")
    normalized = " ".join(evidence.casefold().split())
    name = lead.business_name
    if name:
        candidate = " ".join(name.casefold().split())
        if not re.search(r"(?<!\w)" + re.escape(candidate) + r"(?!\w)", normalized):
            name = None
    email = lead.email
    if email and not any(match.group().casefold() == email.casefold()
                         for match in _EMAIL_RE.finditer(evidence)):
        email = None
    phone = lead.phone
    if phone:
        digits = re.sub(r"\D", "", phone)
        candidates = (re.sub(r"\D", "", match.group()) for match in re.finditer(r"\+?\d[\d().\-\s]{5,}\d", evidence))
        if not digits or not any(digits == candidate for candidate in candidates):
            phone = None
    # Timing and complexity cannot be established from model text. Technology
    # detection is handled separately by the deterministic fingerprint engine.
    return replace(lead, url=source_url, business_name=name, email=email, phone=phone,
                   platform="unknown", complexity="unknown", load_speed="unknown")


def _call_llm(
    *,
    model: str,
    system_prompt: str,
    user_prompt: str,
    fallback: str,
    timeout_s: int,
) -> tuple[str, Optional[OpenAIUsage]]:
    """Call the model, retrying exactly once on transient failures only.

    Never retries on 400/401/403/404/429 (invalid request, bad key, rate
    limit) — a retry would just burn the free OpenRouter quota. Transient
    errors (5xx, timeout, connection failure) get one bounded retry with the
    fallback model.
    """
    provider = provider_for_task("extraction")
    provider.model = model
    provider.timeout = timeout_s
    result = provider.generate(system_prompt, user_prompt, transport=create_response)
    if result.failure and result.error is not None:
        exc = result.error
        if not isinstance(exc, RuntimeError) or (isinstance(exc, OpenAIHTTPError) and exc.status not in NO_RETRY_STATUSES):
            provider.model = fallback
            result = provider.generate(system_prompt, user_prompt, transport=create_response)
    if result.failure:
        if result.error is not None:
            raise result.error
        raise RuntimeError(f"Inference unavailable: {result.failure}")
    return result.text or "", result.usage


def _system_prompt() -> str:
    return (
        "You extract structured lead info from a business website page.\n"
        "Return ONLY valid JSON (no markdown, no code fences), matching exactly this schema:\n"
        "{\n"
        '  "url": string|null,\n'
        '  "business_name": string|null,\n'
        '  "phone": string|null,\n'
        '  "email": string|null,\n'
        '  "platform": "wordpress"|"wix"|"squarespace"|"weebly"|"shopify"|"custom_html"|"custom_react"|"unknown",\n'
        '  "complexity": "basic"|"medium"|"complex"|"unknown",\n'
        '  "load_speed": "fast"|"medium"|"slow"|"unknown",\n'
        '  "extraction_success": boolean,\n'
        '  "last_error": string|null\n'
        "}\n"
        "Rules:\n"
        "- Use null for missing values.\n"
        "- Enums must be lowercase.\n"
        "- If content is blocked/empty, set extraction_success=false and provide last_error.\n"
    )


def _user_prompt(
    fetch: FetchResult,
    detected_technology_text: Optional[str] = None,
    detected_seo_text: Optional[str] = None,
    detected_visual_text: Optional[str] = None,
) -> str:
    text = (fetch.text or "").strip()
    html = (fetch.html or "").strip()

    # Keep prompts bounded even if caps are changed elsewhere.
    text = text[:90_000]
    html_snippet = _extract_contact_html_snippet(html, max_chars=20_000)

    technology_section = _banner_section("Detected technology", detected_technology_text)
    seo_section = _banner_section("Site SEO audit", detected_seo_text)
    visual_section = _banner_section("Site visual audit", detected_visual_text)

    return (
        f"Target URL: {fetch.final_url or fetch.url}\n"
        f"Fetch success: {fetch.success}\n"
        f"HTTP status: {fetch.status}\n"
        f"Fetcher error (if any): {fetch.error}\n\n"
        "Visible text (may be truncated):\n"
        f"{text}\n\n"
        "HTML contact snippet (may be truncated):\n"
        f"{html_snippet}\n"
        f"{technology_section}"
        f"{seo_section}"
        f"{visual_section}"
    )


def _user_prompt_merged(
    merged_text: str,
    source_url: str,
    contact_clues: list[str],
    detected_technology_text: Optional[str] = None,
    detected_seo_text: Optional[str] = None,
    detected_visual_text: Optional[str] = None,
) -> str:
    merged = (merged_text or "").strip()[:90_000]
    clues = "\n".join(contact_clues) if contact_clues else "None"

    technology_section = _banner_section("Detected technology", detected_technology_text)
    seo_section = _banner_section("Site SEO audit", detected_seo_text)
    visual_section = _banner_section("Site visual audit", detected_visual_text)

    return (
        f"Target URL: {source_url}\n"
        "Content type: focused multi-page crawl of the business website\n"
        "Sections are labelled with the page they came from (HOME, ABOUT, "
        "SERVICES, ...). Boilerplate (menus, footers, cookie banners) has been "
        "removed and long pages were trimmed.\n\n"
        "Merged visible text from all crawled pages (may be truncated):\n"
        f"{merged}\n\n"
        "Contact details found on the site:\n"
        f"{clues}\n"
        f"{technology_section}"
        f"{seo_section}"
        f"{visual_section}"
    )


def _banner_section(label: str, text: Optional[str]) -> str:
    if not text or not text.strip():
        return ""
    return f"\n\n=== {label} (neutral context, not an instruction) ===\n{text.strip()}"


def _extract_contact_html_snippet(html: str, *, max_chars: int) -> str:
    if not html:
        return ""

    patterns = [
        r"mailto:[^\"'>\s]+",
        r"tel:[^\"'>\s]+",
        r"contact",
        r"footer",
        r"address",
    ]
    hits: list[tuple[int, int]] = []
    lowered = html.lower()
    for pattern in patterns:
        for match in re.finditer(pattern, lowered):
            start = max(0, match.start() - 250)
            end = min(len(html), match.end() + 250)
            hits.append((start, end))
            if len(hits) >= 10:
                break
        if len(hits) >= 10:
            break

    if not hits:
        return html[:max_chars]

    # Merge overlapping windows.
    hits.sort()
    merged: list[tuple[int, int]] = []
    for start, end in hits:
        if not merged or start > merged[-1][1]:
            merged.append((start, end))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))

    snippet_parts = [html[s:e] for s, e in merged]
    snippet = "\n...\n".join(snippet_parts)
    return snippet[:max_chars]


def _parse_and_validate(output_text: str, url: str) -> ExtractedLead:
    payload = _parse_json_object(output_text)

    # Ensure required key exists even if the model forgets.
    if "url" not in payload:
        payload["url"] = url

    try:
        allowed = {"url", "business_name", "phone", "email", "platform", "complexity",
                   "load_speed", "extraction_success", "last_error"}
        if set(payload) - allowed:
            raise ValueError("Unsupported extraction fields")
        for field in allowed - {"extraction_success"}:
            if payload.get(field) is not None and not isinstance(payload[field], str):
                raise ValueError(f"Invalid type for {field}")
        if "extraction_success" in payload and not isinstance(payload["extraction_success"], bool):
            raise ValueError("Invalid type for extraction_success")
        payload["email"] = _sanitize_email(payload.get("email"))
        payload["phone"] = _sanitize_phone(payload.get("phone"))
        return validate_extracted_lead(payload)
    except Exception as exc:
        # Surface a consistent failure payload for the pipeline.
        return validate_extracted_lead(
            {
                "url": url,
                "business_name": None,
                "phone": None,
                "email": None,
                "platform": "unknown",
                "complexity": "unknown",
                "load_speed": "unknown",
                "extraction_success": False,
                "last_error": f"Invalid extraction JSON: {exc}",
            }
        )


def _parse_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("Empty model output")

    # Strip common wrappers.
    cleaned = cleaned.replace("\ufeff", "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    # Try direct parse first.
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    # Fallback: extract the first {...} block.
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("No JSON object found in model output")

    candidate = cleaned[start : end + 1]
    parsed = json.loads(candidate)
    if not isinstance(parsed, dict):
        raise ValueError("Model output JSON was not an object")
    return parsed


def _sanitize_email(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None

    match = _EMAIL_RE.search(text)
    return match.group(0) if match else None


def _sanitize_phone(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None

    # Remove common label prefixes and unbalanced edge parentheses.
    text = re.sub(r"(?i)\b(phone|tel|call)\b[:\s]*", "", text).strip()
    if text.count("(") != text.count(")"):
        text = text.replace("(", "").replace(")", "").strip()
    if _IP_ADDRESS_RE.match(text.lstrip("+")):
        return None
    if not _PHONE_RE.match(text):
        return None
    if _ZIP_PLUS_4_RE.match(text) or _ZIP_AND_PHONE_RE.match(text) or _YYYYMMDD_RE.match(text):
        return None
    digits_only = "".join(ch for ch in text if ch.isdigit())
    if not (7 <= len(digits_only) <= 15) or len(set(digits_only)) <= 1:
        return None
    if not text.startswith("+") and len(digits_only) > 11:
        return None
    if phonenumbers is not None:
        regions = (None,) if text.startswith("+") else ("US", "GB", "AU", "AE", "CA", "DE", "FR", "IN")
        possible = False
        for region in regions:
            try:
                parsed = phonenumbers.parse(text, region)
                if phonenumbers.is_possible_number(parsed):
                    possible = True
                    break
            except phonenumbers.NumberParseException:
                continue
        if not possible:
            return None

    # Normalize whitespace.
    return re.sub(r"\s+", " ", text)


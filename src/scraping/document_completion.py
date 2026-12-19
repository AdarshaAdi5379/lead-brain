"""Deterministic document completion shared by isolated HTTP and renderers."""
from __future__ import annotations

from src.scraping.crawl_policy import READER_BLOCK_MARKERS
from src.scraping.browser_fetch import _CHALLENGE_MARKERS, _SPA_SHELL_MARKERS, _extract_visible_text


def document_completion(html: str) -> str:
    lower = html.lower()
    title = lower.partition("<title>")[2].partition("</title>")[0][:150]
    if any(marker in title for marker in READER_BLOCK_MARKERS):
        return "challenge"
    if any(marker in lower for marker in (*_CHALLENGE_MARKERS, "challenge-form", "cf-challenge",
                                          "<title>access denied", "anomaly-modal")):
        return "challenge"
    title = lower.partition("<title>")[2].partition("</title>")[0][:150]
    if any(marker in title for marker in READER_BLOCK_MARKERS):
        return "challenge"
    if any(marker in lower for marker in _SPA_SHELL_MARKERS) and len(_extract_visible_text(html).strip()) < 80:
        return "render_required"
    return "complete"

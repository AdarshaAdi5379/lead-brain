"""Import/convert technology signatures from enthec/webappanalyzer JSON rules."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping, Optional

from src.fingerprinting.base import CATEGORY_LABELS, FingerprintCatalog, Signal, Technology

# Map Wappalyzer numeric category IDs (categories.json) to lead-brain categories.
_WAPPALYZER_CATEGORY_MAP: dict[int, str] = {
    1: "cms",          # CMS
    6: "shopping",     # Ecommerce
    10: "analytics",   # Analytics
    11: "cms",         # Blogs
    12: "frontend",    # JavaScript frameworks
    18: "backend",     # Web frameworks
    22: "backend",     # Web servers
    27: "backend",     # Programming languages
    31: "hosting",     # CDN
    41: "payment",     # Payment processors
    59: "libraries",   # JavaScript libraries
    62: "hosting",     # PaaS
    66: "frontend",    # UI frameworks
    88: "hosting",     # Hosting
    97: "analytics",   # Tag managers
}


def _strip_wappalyzer_tags(pattern: str) -> str:
    """Drop Wappalyzer inline metadata tags like ``\\;version:\\1`` or ``\\;confidence:50``."""
    return re.split(r"\\;|;", str(pattern), maxsplit=1)[0].strip()


def _valid_regex(pattern: str) -> Optional[str]:
    cleaned = _strip_wappalyzer_tags(pattern)
    if not cleaned:
        return None
    try:
        re.compile(cleaned, re.IGNORECASE)
    except re.error:
        return None
    return cleaned


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in value if isinstance(v, str)]
    return []


def convert_webappanalyzer_dict(
    technologies: Mapping[str, Mapping[str, Any]],
    *,
    category_map: Optional[Mapping[int, str]] = None,
) -> list[Technology]:
    """Convert a Wappalyzer/webappanalyzer ``technologies`` dict into ``Technology`` objects."""
    cat_map = dict(_WAPPALYZER_CATEGORY_MAP)
    if category_map:
        cat_map.update(category_map)

    converted: list[Technology] = []
    for tech_name, spec in technologies.items():
        if not tech_name or not isinstance(spec, Mapping):
            continue
        category = None
        for cid in spec.get("cats") or []:
            try:
                mapped = cat_map.get(int(cid))
            except (TypeError, ValueError):
                mapped = None
            if mapped and mapped in CATEGORY_LABELS:
                category = mapped
                break
        if category is None:
            continue

        signals: list[Signal] = []

        for pat in _as_list(spec.get("html")):
            regex = _valid_regex(pat)
            if regex:
                signals.append(Signal(kind="html", weight=25, pattern=regex, hint=f"{tech_name} html"))

        for pat in _as_list(spec.get("scriptSrc")) + _as_list(spec.get("scripts")):
            regex = _valid_regex(pat)
            if regex:
                signals.append(Signal(kind="script", weight=25, pattern=regex, hint=f"{tech_name} script"))

        meta = spec.get("meta")
        if isinstance(meta, Mapping):
            for meta_name, meta_pat in meta.items():
                for pat in _as_list(meta_pat):
                    regex = _valid_regex(pat)
                    if regex:
                        if str(meta_name).lower() == "generator":
                            signals.append(Signal(kind="generator", weight=40, pattern=regex, hint=f"{tech_name} generator"))
                        else:
                            signals.append(Signal(kind="meta", weight=25, target=str(meta_name), pattern=regex, hint=f"{tech_name} meta"))

        headers = spec.get("headers")
        if isinstance(headers, Mapping):
            for header_name, header_pat in headers.items():
                regex = _valid_regex(str(header_pat or ".*")) or ".*"
                signals.append(Signal(kind="header", weight=25, target=str(header_name), pattern=regex, hint=f"{tech_name} header"))

        cookies = spec.get("cookies")
        if isinstance(cookies, Mapping):
            for cookie_name in cookies.keys():
                regex = _valid_regex(re.escape(str(cookie_name)))
                if regex:
                    signals.append(Signal(kind="cookie", weight=25, pattern=regex, hint=f"{tech_name} cookie"))

        if signals:
            converted.append(Technology(name=str(tech_name), category=category, signals=tuple(signals)))

    return converted


def load_webappanalyzer_catalog(source_path: Path) -> FingerprintCatalog:
    """Load a ``technologies.json`` file or directory of ``*.json`` files from webappanalyzer."""
    path = Path(source_path)
    merged: dict[str, Mapping[str, Any]] = {}
    files = sorted(path.glob("*.json")) if path.is_dir() else [path]
    for json_file in files:
        data = json.loads(json_file.read_text(encoding="utf-8"))
        if isinstance(data, Mapping):
            if isinstance(data.get("technologies"), Mapping):
                merged.update(data["technologies"])
            else:
                merged.update(data)
    catalog = FingerprintCatalog()
    for tech in convert_webappanalyzer_dict(merged):
        catalog.register(tech)
    return catalog

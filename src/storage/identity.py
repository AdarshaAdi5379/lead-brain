from __future__ import annotations

"""Conservative duplicate suggestions; shared attributes never merge rows."""

import json
import re
import unicodedata
from typing import Any
from urllib.parse import urlsplit


def _text(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return " ".join(re.findall(r"[^\W_]+", text, re.UNICODE))


_COUNTRY_TO_ISO2 = {
    "in": "in", "ind": "in", "india": "in",
    "us": "us", "usa": "us", "united states": "us", "united states of america": "us",
    "ca": "ca", "can": "ca", "canada": "ca",
    "gb": "gb", "uk": "gb", "united kingdom": "gb", "great britain": "gb",
    "au": "au", "aus": "au", "australia": "au",
    "ae": "ae", "uae": "ae", "united arab emirates": "ae",
    "de": "de", "germany": "de", "fr": "fr", "france": "fr",
    "nz": "nz", "new zealand": "nz", "sg": "sg", "singapore": "sg",
}
_CITY_ALIASES = {
    "bengaluru": ("bengaluru", "bangalore"),
    "bangalore": ("bengaluru", "bangalore"),
    "mumbai": ("mumbai", "bombay"),
    "bombay": ("mumbai", "bombay"),
    "chennai": ("chennai", "madras"),
    "madras": ("chennai", "madras"),
    "kolkata": ("kolkata", "calcutta"),
    "calcutta": ("kolkata", "calcutta"),
}


def canonical_country_code(value: Any) -> str:
    cleaned = _text(value)
    if not cleaned:
        return ""
    return _COUNTRY_TO_ISO2.get(cleaned, cleaned)


def country_filter_values(values: Any) -> list[str]:
    expanded: set[str] = set()
    for raw in values or ():
        normed = _text(raw)
        if not normed:
            continue
        expanded.add(normed)
        code = canonical_country_code(normed)
        if code:
            expanded.add(code)
            for alias, mapped in _COUNTRY_TO_ISO2.items():
                if mapped == code:
                    expanded.add(alias)
    return sorted(expanded)


def city_filter_values(values: Any) -> list[str]:
    expanded: set[str] = set()
    for raw in values or ():
        cleaned = str(raw or "").strip().lower()
        if not cleaned:
            continue
        expanded.add(cleaned)
        for alias in _CITY_ALIASES.get(cleaned, ()):
            expanded.add(alias)
    return sorted(expanded)


def _domain(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        host = (urlsplit(raw if "://" in raw else "https://" + raw).hostname or "").casefold()
    except ValueError:
        return ""
    return host.removeprefix("www.").rstrip(".")


def compare_identities(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    """Suggest review only when name and an independent identifier match.

    Explicit location conflicts are separated for branch review. This does not
    assert that an organization owns a domain or perform any automatic merge.
    """
    name_a, name_b = _text(left.get("business_name")), _text(right.get("business_name"))
    if not name_a or name_a != name_b:
        return {"decision": "distinct_or_unknown", "matching_signals": []}
    matches = ["name"]
    for field in ("city", "state", "country", "address", "postal_code"):
        a = canonical_country_code(left.get(field)) if field == "country" else _text(left.get(field))
        b = canonical_country_code(right.get(field)) if field == "country" else _text(right.get(field))
        if a and b and a != b:
            return {"decision": "location_conflict", "matching_signals": matches, "conflicting_field": field}
    domain_a, domain_b = _domain(left.get("website_url")), _domain(right.get("website_url"))
    if domain_a and domain_a == domain_b:
        matches.append("domain")
    email_a, email_b = str(left.get("email") or "").strip().casefold(), str(right.get("email") or "").strip().casefold()
    if email_a and email_a == email_b:
        matches.append("email")
    phone_a = re.sub(r"\D", "", str(left.get("phone") or ""))
    phone_b = re.sub(r"\D", "", str(right.get("phone") or ""))
    if len(phone_a) >= 7 and phone_a == phone_b:
        matches.append("phone")
    if len(matches) == 1:
        return {"decision": "distinct_or_unknown", "matching_signals": matches}
    return {"decision": "possible_duplicate", "matching_signals": matches}


def branch_identity(source: Any) -> str:
    """Keep seed identity independent of mutable page facts and redirects."""
    fields = ("business_name", "city", "state", "country", "address", "postal_code",
              "osm_type", "osm_id", "category")
    return json.dumps({key: _text(getattr(source, key, None)) for key in fields}, sort_keys=True)


def exact_business_dedupe_key(
    *,
    business_name: Any,
    address: Any = None,
    phone: Any = None,
    url: Any = None,
    latitude: float | None = None,
    longitude: float | None = None,
    state: Any = None,
    country: Any = None,
) -> str:
    """Branch-safe exact-duplicate key independent of provider IDs.

    Collapses duplicate directory entries for the same physical business
    (e.g. multiple Overture UUIDs for the same name and street address) while
    preserving distinct branches that share a brand name or corporate website.
    """
    from src.storage.normalization import normalize_url_for_dedupe

    norm_name = _text(business_name)
    if not norm_name:
        return ""
    norm_state = _text(state)
    norm_country = canonical_country_code(country)
    norm_addr = _text(address)
    if norm_addr:
        return f"na:{norm_name}|{norm_addr}|{norm_state}|{norm_country}"
    phone_digits = re.sub(r"\D", "", str(phone or ""))
    phone_tail = phone_digits[-10:] if len(phone_digits) >= 7 else ""
    norm_url = (normalize_url_for_dedupe(str(url or "")) or "").rstrip("/") if url else ""
    if latitude is not None and longitude is not None:
        try:
            coord = f"{round(float(latitude), 4):.4f},{round(float(longitude), 4):.4f}"
        except (TypeError, ValueError):
            coord = ""
        if coord:
            return f"nc:{norm_name}|{coord}|{phone_tail}|{norm_url}"
    if phone_tail and norm_url:
        return f"npu:{norm_name}|{phone_tail}|{norm_url}|{norm_state}|{norm_country}"
    return ""


def updated_identity(lead: Any, previous: str | None) -> str:
    """Fill missing seed attributes without replacing branch data with page content."""
    incoming = json.loads(lead.branch_identity or branch_identity(lead))
    if previous:
        prior = json.loads(previous)
        incoming.update({key: value for key, value in prior.items() if value})
    return json.dumps(incoming, sort_keys=True)


def candidate_keys(lead: Any) -> tuple[str, str]:
    target = json.loads(lead.branch_identity or branch_identity(lead))
    return target["business_name"], target["osm_id"]


def match_business(lead: Any, rows: Any) -> str | None:
    """Use explicit or provider IDs first, then exact seeds and unique branch matches."""
    from types import SimpleNamespace
    from src.storage.normalization import normalize_url_for_dedupe

    target = json.loads(lead.branch_identity or branch_identity(lead))
    url = (normalize_url_for_dedupe(lead.website_url) or lead.dedupe_key or "").rstrip("/")
    matches = []
    exact = []
    osm_matches = []
    for row in rows:
        if lead.business_id:
            if row["business_id"] == lead.business_id:
                return lead.business_id
            continue
        prior = json.loads(row["branch_identity"] or branch_identity(SimpleNamespace(**dict(row))))
        different_provider_id = False
        if target["osm_id"] and prior["osm_id"]:
            if (target["osm_type"], target["osm_id"]) == (prior["osm_type"], prior["osm_id"]):
                osm_matches.append(row["business_id"])
                continue
            # Distinct provider IDs (e.g. duplicate Overture UUIDs or Overture+OSM reruns)
            # only match when both normalized business_name and street address are non-empty
            # and identical; distinct branches with different or unknown addresses stay separate.
            if not (target["business_name"] and target["business_name"] == prior["business_name"]
                    and target["address"] and target["address"] == prior["address"]):
                continue
            different_provider_id = True
        if target["business_name"] != prior["business_name"]:
            continue
        location = ("address", "postal_code", "city", "state", "country")
        if any(
            (canonical_country_code(target[k]) if k == "country" else target[k])
            and (canonical_country_code(prior[k]) if k == "country" else prior[k])
            and (canonical_country_code(target[k]) if k == "country" else target[k])
            != (canonical_country_code(prior[k]) if k == "country" else prior[k])
            for k in location
        ):
            continue
        same_site = url and url == row["website_url_normalized"].rstrip("/")
        if target == prior and same_site:
            exact.append(row["business_id"])
        if not target["business_name"]:
            if same_site:
                matches.append(row["business_id"])
            continue
        # Different pages on the same host can represent duplicate candidates.
        if (url and row["website_url"] and not same_site and
                _domain(url) == _domain(row["website_url"])):
            continue
        if different_provider_id:
            if (url and row["website_url"]
                    and _domain(url) and _domain(row["website_url"])
                    and _domain(url) != _domain(row["website_url"])):
                continue
            matches.append(row["business_id"])
            continue
        branch = bool(target["address"] and target["address"] == prior["address"])
        locality = bool(target["city"] and target["city"] == prior["city"])
        if locality and (not url or not row["website_url"] or (target["state"] and target == prior)):
            branch = True
        if not branch and target["category"] and prior["category"] and target["category"] != prior["category"]:
            continue
        if branch or same_site or (not row["website_url"] and target == prior):
            matches.append(row["business_id"])
    if lead.business_id:
        raise ValueError("Unknown business identifier in this workspace")
    candidates = osm_matches or exact or matches
    return candidates[0] if len(candidates) == 1 else None

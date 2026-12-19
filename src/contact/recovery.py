from __future__ import annotations

import re
from typing import Iterable, Optional
from urllib.parse import unquote

from bs4 import BeautifulSoup

try:
    import phonenumbers  # type: ignore
except Exception:  # pragma: no cover
    phonenumbers = None  # type: ignore

try:
    from selectolax.lexbor import LexborHTMLParser  # type: ignore
except Exception:  # pragma: no cover
    LexborHTMLParser = None  # type: ignore

from src.contact.helpers import normalize_email, normalize_phone
from src.contact.jsonld import extract_jsonld
from src.contact.microdata import extract_microdata
from src.contact.sources import (
    JSON_LD,
    MAILTO,
    SCHEMA,
    TEL,
    VISIBLE_TEXT,
    ContactCandidate,
)

EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")

# Conservative phone-looking token: optional leading + or parenthesized area
# code, then a short run of digits and separators. _plausible_phone applies
# strict digit-count, separator, and date/timestamp guards before acceptance.
PHONE_TOKEN_RE = re.compile(r"(?<!\w)(?:\+?[0-9]|\([0-9]{2,4}\))[0-9 ().\-]{4,17}(?!\w)")

_YEAR_RANGE_RE = re.compile(r"^[12]\d{3}\s*-\s*[12]\d{3}$")
_DATE_RE = re.compile(r"^\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}$")
_ZIP_PLUS_4_RE = re.compile(r"^\d{5}-\d{4}$")
_ZIP_AND_PHONE_RE = re.compile(r"^\d{5}\s+(\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4})$")
_YYYYMMDD_RE = re.compile(r"^(?:19|20)\d{2}[01]\d[0-3]\d$")
_CF_EMAIL_HREF_RE = re.compile(r"/cdn-cgi/l/email-protection#([0-9a-fA-F]{4,})")
_PLACEHOLDER_EMAIL_DOMAINS = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "domain.com",
        "yourdomain.com",
        "email.com",
        "yoursite.com",
        "mysite.com",
        "company.com",
        "test.com",
        "sentry.io",
        "wixpress.com",
    }
)
_PLACEHOLDER_EMAIL_SUFFIXES = (".sentry.io", ".wixpress.com")


def _is_placeholder_email(email: Optional[str]) -> bool:
    if not email or "@" not in email:
        return True
    domain = email.rsplit("@", 1)[1].strip().lower()
    if domain in _PLACEHOLDER_EMAIL_DOMAINS:
        return True
    return any(domain.endswith(suffix) for suffix in _PLACEHOLDER_EMAIL_SUFFIXES)

# Tags whose contents (scripts, styles, templates) are not visible text.
_NOISE_TAGS = ("script", "style", "noscript", "svg", "template", "iframe")


def _decode_cfemail(hex_value: str) -> Optional[str]:
    """Decode Cloudflare's public XOR-obfuscated email hex string."""
    cleaned = (hex_value or "").strip()
    if len(cleaned) < 4 or len(cleaned) % 2 != 0:
        return None
    try:
        key = int(cleaned[:2], 16)
        decoded = "".join(
            chr(int(cleaned[i : i + 2], 16) ^ key)
            for i in range(2, len(cleaned), 2)
        )
    except ValueError:
        return None
    return normalize_email(decoded)


def _plausible_phone(token: str) -> bool:
    stripped = token.strip().strip(".,;:/-")
    if not stripped:
        return False
    if (
        _YEAR_RANGE_RE.match(stripped)
        or _DATE_RE.match(stripped)
        or _ZIP_PLUS_4_RE.match(stripped)
        or _YYYYMMDD_RE.match(stripped)
    ):
        return False
    digits_only = "".join(char for char in stripped if char.isdigit())
    digits = len(digits_only)
    if not (8 <= digits <= 15) or len(set(digits_only)) <= 1:
        return False
    has_plus = stripped.startswith("+")
    # Require an actual internal separator between digits (or leading "+"),
    # rejecting bare company/license/registration numbers like "13984070." or "13316455".
    inner = stripped[1:] if has_plus else stripped
    inner_core = inner.strip(" ()-.")
    has_internal_sep = any(ch in inner_core for ch in " -().")
    if not has_plus and not has_internal_sep:
        return False
    if not has_plus and digits > 11:
        return False
    # Reject 10-digit unprefixed timestamp/ID artifacts starting with "1"
    # (e.g. 179-725-0740), while preserving 0-leading international national
    # formats like Australia (02 9241 1422), UAE (050 123 4567), and UK.
    if not has_plus and digits == 10 and digits_only[0] == "1":
        return False
    return True


def _as_list(value: object) -> list[object]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _dedupe(candidates: list[ContactCandidate]) -> list[ContactCandidate]:
    seen: set[str] = set()
    unique: list[ContactCandidate] = []
    for candidate in candidates:
        key = candidate.value.lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(candidate)
    return unique


def _mailto_values(soup: BeautifulSoup, prefix: str) -> list[str]:
    values: list[str] = []
    for tag in soup.find_all("a", href=True):
        href = str(tag["href"]).strip()
        lowered = href.lower()
        if not lowered.startswith(prefix):
            continue
        raw = unquote(href[len(prefix):].partition("?")[0])
        for chunk in raw.split(","):
            chunk = chunk.strip()
            if chunk and chunk not in values:
                values.append(chunk)
    return values


def _cfemail_values(soup: BeautifulSoup) -> list[tuple[str, str]]:
    """Extract (email, source) pairs from Cloudflare email-protection tags."""
    results: list[tuple[str, str]] = []
    for tag in soup.find_all("a", href=True):
        match = _CF_EMAIL_HREF_RE.search(str(tag["href"]))
        if not match:
            continue
        decoded = _decode_cfemail(match.group(1))
        if decoded:
            results.append((decoded, MAILTO))
    for tag in soup.find_all(attrs={"data-cfemail": True}):
        decoded = _decode_cfemail(str(tag.get("data-cfemail") or ""))
        if decoded:
            results.append((decoded, VISIBLE_TEXT))
    return results


def _visible_text_from_html(html: str, soup: BeautifulSoup) -> str:
    if LexborHTMLParser is not None:
        tree = LexborHTMLParser(html)
        tree.strip_tags(list(_NOISE_TAGS))
        if tree.body is not None:
            return tree.body.text(separator="\n")
        return tree.text(separator="\n")
    return _visible_text(soup)


def extract_email_candidates(html: str) -> list[ContactCandidate]:
    """Deterministic email candidates from one page's raw HTML.

    Candidates are ordered by source rank (JSON-LD first) and deduplicated by
    value, so the strongest source is always the first candidate for a value.
    """
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[ContactCandidate] = []
    order = 0

    structured = extract_jsonld(html)
    for raw in _as_list(structured.get("email")):
        value = normalize_email(raw)
        if value and not _is_placeholder_email(value):
            candidates.append(ContactCandidate(value, JSON_LD, order=order))
            order += 1

    for raw in _mailto_values(soup, "mailto:"):
        value = normalize_email(raw)
        if value and not _is_placeholder_email(value):
            candidates.append(ContactCandidate(value, MAILTO, order=order))
            order += 1

    for decoded_email, cf_source in _cfemail_values(soup):
        if not _is_placeholder_email(decoded_email):
            candidates.append(ContactCandidate(decoded_email, cf_source, order=order))
            order += 1

    for tag in soup.find_all(attrs={"data-email": True}):
        value = normalize_email(tag.get("data-email"))
        if value and not _is_placeholder_email(value):
            candidates.append(ContactCandidate(value, SCHEMA, order=order))
            order += 1

    for raw in extract_microdata(soup).get("email", []):
        value = normalize_email(raw)
        if value and not _is_placeholder_email(value):
            candidates.append(ContactCandidate(value, SCHEMA, order=order))
            order += 1

    visible = _visible_text_from_html(html, soup)
    for match in EMAIL_RE.findall(visible):
        value = normalize_email(match)
        if value and not _is_placeholder_email(value):
            candidates.append(ContactCandidate(value, VISIBLE_TEXT, order=order))
            order += 1

    return _dedupe(candidates)


def extract_phone_candidates(html: str) -> list[ContactCandidate]:
    """Deterministic phone candidates from one page's raw HTML."""
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[ContactCandidate] = []
    order = 0

    structured = extract_jsonld(html)
    for raw in _as_list(structured.get("telephone")):
        value = normalize_phone(raw)
        if value:
            candidates.append(ContactCandidate(value, JSON_LD, order=order))
            order += 1

    for raw in _mailto_values(soup, "tel:"):
        value = normalize_phone(raw)
        if value:
            candidates.append(ContactCandidate(value, TEL, order=order))
            order += 1

    for tag in soup.find_all(attrs={"data-phone": True}):
        value = normalize_phone(tag.get("data-phone"))
        if value:
            candidates.append(ContactCandidate(value, SCHEMA, order=order))
            order += 1

    for raw in extract_microdata(soup).get("telephone", []):
        value = normalize_phone(raw)
        if value:
            candidates.append(ContactCandidate(value, SCHEMA, order=order))
            order += 1

    visible = _visible_text_from_html(html, soup)
    if phonenumbers is not None:
        for matcher in phonenumbers.PhoneNumberMatcher(
            visible, "US", leniency=phonenumbers.Leniency.POSSIBLE
        ):
            if not _plausible_phone(matcher.raw_string):
                continue
            value = normalize_phone(matcher.raw_string)
            if value:
                candidates.append(ContactCandidate(value, VISIBLE_TEXT, order=order))
                order += 1
    for match in PHONE_TOKEN_RE.findall(visible):
        zip_phone = _ZIP_AND_PHONE_RE.match(match.strip())
        candidate_raw = zip_phone.group(1) if zip_phone else match
        if not _plausible_phone(candidate_raw):
            continue
        value = normalize_phone(candidate_raw.strip().strip(".,;:/-"))
        if value:
            candidates.append(ContactCandidate(value, VISIBLE_TEXT, order=order))
            order += 1

    return _dedupe(candidates)


def iter_candidates(html: str) -> Iterable[ContactCandidate]:
    """All email and phone candidates, email candidates first."""
    return [*extract_email_candidates(html), *extract_phone_candidates(html)]
"""Active-business operating-status verification using discovery and search evidence.

Detects closed, replaced, relocated, and stale historical business listings.
Confirmed closures/relocations are rejected; uncertain or stale operating
status is kept pending verification rather than qualified.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Sequence

from src.contact.recovery import extract_phone_candidates
from src.url_loader import SeedRow

# Permanent closure phrases. Explicitly excludes schedule phrases like
# "Mon - Closed", "Sun Closed", "Closed now", or "Closed today".
_PERMANENT_CLOSED_RE = re.compile(
    r"\b(?:"
    r"permanently\s+closed"
    r"|closed\s+permanently"
    r"|out\s+of\s+business"
    r"|no\s+longer\s+in\s+business"
    r"|no\s+longer\s+operating"
    r"|ceased\s+operations?"
    r"|business\s+(?:is|has)\s+(?:permanently\s+)?closed"
    r"|this\s+location\s+(?:is|has)\s+(?:permanently\s+)?closed"
    r"|has\s+permanently\s+closed"
    r"|closed\s+its\s+doors"
    r"|permanently\s+shut\s+down"
    r"|we\s+have\s+(?:permanently\s+)?closed"
    r"|location\s+closed\s+permanently"
    r")\b",
    re.I,
)

# Temporary closure or uncertain status markers -> pending verification.
_TEMP_CLOSED_RE = re.compile(
    r"\b(?:"
    r"temporarily\s+closed"
    r"|closed\s+temporarily"
    r"|under\s+renovation"
    r"|opening\s+soon"
    r"|coming\s+soon"
    r")\b",
    re.I,
)

# Relocation / replacement / rename markers -> confirmed inactive at this listing.
_RELOCATED_OR_REPLACED_RE = re.compile(
    r"\b(?:"
    r"has\s+moved\s+to"
    r"|we\s+have\s+moved\s+to"
    r"|relocated\s+to"
    r"|moved\s+to\s+a\s+new\s+(?:location|address)"
    r"|no\s+longer\s+at\s+this\s+address"
    r"|formerly\s+known\s+as"
    r"|previously\s+known\s+as"
    r"|now\s+operating\s+as"
    r"|rebranded\s+as"
    r"|under\s+new\s+management"
    r"|formerly\s+operated\s+by"
    r")\b",
    re.I,
)

# Active booking / scheduling platforms that indicate current commercial operation
# when corroborated with an exact branch match.
ACTIVE_BOOKING_NETWORKS = frozenset({
    "booksy.com",
    "fresha.com",
    "vagaro.com",
    "styleseat.com",
    "getsquire.com",
    "square.site",
    "zipappointments.com",
    "getchairbot.com",
    "booking.appointy.com",
    "schedulicity.com",
    "glossgenius.com",
    "acuityscheduling.com",
    "mindbodyonline.com",
})

# Explicit date patterns for staleness checks (MM/DD/YYYY, Month DD, YYYY, YYYY-MM-DD).
_DATE_YEAR_RE = re.compile(
    r"(?:"
    r"\b(?:1[0-2]|0?[1-9])/(?:3[01]|[12]\d|0?[1-9])/(20\d{2})\b"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2},?\s+(20\d{2})\b"
    r"|\b(20\d{2})-(?:1[0-2]|0[1-9])-(?:3[01]|[12]\d|0[1-9])\b"
    r"|\bupdated\s+(?:[a-z]+\s+)?(20\d{2})\b"
    r")",
    re.I,
)

_GENERIC_NAME_TOKENS = frozenset({
    "the", "and", "for", "inc", "llc", "ltd", "corp", "company", "services", "service",
    "barber", "barbers", "barbershop", "salon", "salons", "hair", "cuts", "fades",
    "studio", "shop", "beauty", "plumbing", "plumber", "plumbers", "heating", "cooling",
    "roofing", "roofer", "electric", "electrical", "dental", "dentist", "clinic",
    "auto", "repair", "design", "interior", "construction", "remodeling", "austin",
    "texas", "north", "south", "east", "west", "classic", "american", "modern", "best",
    "pro", "local", "city", "town", "center", "express", "plus", "group",
})

_SUITE_RE = re.compile(r"\b(?:ste|suite|apt|unit|#)\s*([a-z0-9-]+)\b", re.I)


@dataclass(frozen=True)
class ActivityAssessment:
    """Result of active-business verification."""

    status: str  # "active", "inactive", "uncertain"
    reason: str = ""


def _norm(value: str | None) -> str:
    return " ".join(re.findall(r"[^\W_]+", (value or "").casefold()))


def _digits(phone: str | None) -> str:
    return re.sub(r"\D", "", phone or "")[-10:]


def distinctive_name_tokens(business_name: str | None) -> set[str]:
    """Return distinctive >=4-char tokens from a business name, stripping possessives/generics."""
    cleaned = re.sub(r"['’]s\b", "", business_name or "", flags=re.I)
    tokens = set()
    for tok in re.findall(r"[^\W_]+", cleaned.casefold()):
        if len(tok) >= 4 and tok not in _GENERIC_NAME_TOKENS:
            tokens.add(tok)
    return tokens


def same_branch_alternate_trade_match(
    seed: SeedRow,
    text: str,
    *,
    street_fn,
    contains_fn,
    domain: str = "",
) -> bool:
    """Detect when a non-directory website belongs to the same physical branch under an alternate trading name.

    Regression guard for cases like Fisher's Barbershop vs R. Todd Fisher
    (rtoddfisher.com/connect/) sharing the exact telephone (512-476-6633)
    and distinctive surname/street even when a short search snippet omits
    the city name.
    """
    if not text:
        return False
    norm_text = _norm(re.sub("['’]", "", text))
    phone = _digits(seed.phone)
    phones = {_digits(c.value) for c in extract_phone_candidates(text)}
    phone_match = len(phone) >= 8 and (
        phone in phones
        or bool(re.search(r"(?<!\d)(?:\d{1,3})?" + phone + r"(?!\d)", re.sub(r"\D", "", text)))
    )
    if not phone_match:
        return False

    street_tokens = street_fn((seed.address or "").split(",")[0]).split()
    if "ste" in street_tokens:
        street_tokens = street_tokens[: street_tokens.index("ste")]
    address_match = (
        len(street_tokens) >= 2
        and street_tokens[0].isdigit()
        and contains_fn(street_fn(text), " ".join(street_tokens))
    )
    if address_match:
        return True

    # Exact 8-10 digit phone + distinctive surname/brand token in text or domain
    # (e.g. "fisher" in "r todd fisher" / "rtoddfisher.com").
    distinctive = distinctive_name_tokens(seed.business_name)
    norm_domain = re.sub(r"[^a-z0-9]", "", (domain or "").casefold())
    return any(
        contains_fn(norm_text, tok) or (len(tok) >= 5 and tok in norm_domain)
        for tok in distinctive
    )


def extract_activity_years(texts: Iterable[str], *, current_year: int | None = None) -> list[int]:
    """Extract plausible review/update years (2015..current_year) from corroborated evidence."""
    max_year = current_year or datetime.now(timezone.utc).year
    years: list[int] = []
    for text in texts:
        if not text:
            continue
        for match in _DATE_YEAR_RE.finditer(text):
            year_str = next((g for g in match.groups() if g), "")
            if not year_str:
                continue
            year = int(year_str)
            if 2015 <= year <= max_year:
                years.append(year)
    return years


def _extract_suite(text: str | None) -> str:
    match = _SUITE_RE.search(text or "")
    return match.group(1).lower() if match else ""


def _other_occupant_at_same_address(
    seed: SeedRow,
    all_hits: Sequence[tuple[str, str]],
    *,
    street_fn,
    contains_fn,
    name_fn,
) -> bool:
    """Detect when search results show a different same-category occupant replacing this exact address."""
    street_tokens = street_fn((seed.address or "").split(",")[0]).split()
    if "ste" in street_tokens:
        street_tokens = street_tokens[: street_tokens.index("ste")]
    if len(street_tokens) < 2 or not street_tokens[0].isdigit():
        return False
    street_phrase = " ".join(street_tokens)
    seed_suite = _extract_suite(seed.address)
    seed_name = name_fn(seed)
    seed_distinctive = distinctive_name_tokens(seed.business_name)
    city = _norm(re.sub("['’]", "", seed.city or ""))

    for _url, text in all_hits:
        if not text:
            continue
        if not contains_fn(street_fn(text), street_phrase):
            continue
        norm_text = _norm(re.sub("['’]", "", text))
        if city and not contains_fn(norm_text, city):
            continue
        # If the seed has a suite and the hit explicitly names a different suite,
        # they are neighbors in a multi-tenant building/salon suite, not replacements.
        hit_suite = _extract_suite(text)
        if seed_suite and hit_suite and seed_suite != hit_suite:
            continue
        # Look for explicit replacement wording mentioning our business or address.
        if _RELOCATED_OR_REPLACED_RE.search(text) and (
            contains_fn(norm_text, seed_name)
            or any(contains_fn(norm_text, tok) for tok in seed_distinctive)
        ):
            return True
    return False


def assess_business_activity(
    seed: SeedRow,
    corroborated_hits: Sequence[tuple[str, str]],
    all_hits: Sequence[tuple[str, str]],
    *,
    profiles: set[str],
    street_fn,
    contains_fn,
    name_fn,
    current_year: int | None = None,
) -> ActivityAssessment:
    """Assess whether a corroborated business appears active, inactive, or uncertain.

    Returns:
      - ``ActivityAssessment("inactive", reason)`` -> confirmed rejection
      - ``ActivityAssessment("uncertain", reason)`` -> pending verification (not qualified)
      - ``ActivityAssessment("active")`` -> ok to qualify
    """
    now_year = current_year or datetime.now(timezone.utc).year
    texts = [text for _, text in corroborated_hits if text]

    # 1. Check explicit permanent closure across corroborated branch evidence.
    for text in texts:
        if _PERMANENT_CLOSED_RE.search(text):
            return ActivityAssessment("inactive", "Business appears closed")

    # 2. Check explicit relocation / replacement across corroborated or address-matched hits.
    for text in texts:
        if _RELOCATED_OR_REPLACED_RE.search(text):
            return ActivityAssessment("inactive", "Business replaced or relocated")
    if _other_occupant_at_same_address(
        seed, all_hits, street_fn=street_fn, contains_fn=contains_fn, name_fn=name_fn
    ):
        return ActivityAssessment("inactive", "Business replaced or relocated")

    # 3. Check temporary closure / coming-soon markers -> keep pending, never qualify.
    for text in texts:
        if _TEMP_CLOSED_RE.search(text):
            return ActivityAssessment("uncertain", "Operating status uncertain")

    # 4. Stale historical listing check:
    #    If corroborated evidence carries explicit dates and the newest date is
    #    >= 2 years old, AND there is no active booking/scheduling platform
    #    corroborating current operation, keep status pending verification.
    has_active_booking = bool(profiles & ACTIVE_BOOKING_NETWORKS)
    years = extract_activity_years(texts, current_year=now_year)
    if years and max(years) <= now_year - 2 and not has_active_booking:
        return ActivityAssessment("uncertain", "Operating status uncertain (stale listing)")

    return ActivityAssessment("active")

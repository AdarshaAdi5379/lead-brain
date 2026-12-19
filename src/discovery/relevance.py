"""Deterministic category relevance and website-to-business verification."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit

from src.enrichment.match import _as_digit_run, _tokens, email_domain_component, phone_component
from src.scraping.browser_fetch import _extract_visible_text

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


@dataclass(frozen=True)
class CategoryProfile:
    """Domain-general keyword profile for a local-business discovery category."""

    canonical: str
    positive_terms: frozenset[str]
    adjacent_terms: frozenset[str]
    industry_group: str


# High-signal industry groups used to spot obvious cross-industry misclassification
# (e.g. a packaging box manufacturer or childcare center tagged as "plumbing").
_INDUSTRY_SIGNALS: dict[str, frozenset[str]] = {
    "packaging_printing": frozenset(
        {
            "packaging",
            "boxes",
            "custom boxes",
            "box manufacturer",
            "corrugated",
            "carton",
            "mailer",
            "printing",
            "print shop",
            "labels",
            "stickers",
        }
    ),
    "childcare_education": frozenset(
        {
            "childcare",
            "child care",
            "daycare",
            "day care",
            "preschool",
            "pre-school",
            "kindergarten",
            "montessori",
            "toddler",
            "infant care",
            "after school",
            "tutoring",
            "academy",
        }
    ),
    "food_hospitality": frozenset(
        {
            "restaurant",
            "bistro",
            "pizzeria",
            "taqueria",
            "bakery",
            "cafe",
            "coffee shop",
            "barbecue",
            "sushi",
            "burger",
            "steakhouse",
            "catering",
            "brewery",
            "winery",
            "hotel",
            "motel",
            "resort",
        }
    ),
    "beauty_personal_care": frozenset(
        {
            "hair salon",
            "beauty salon",
            "nail salon",
            "barbershop",
            "barber shop",
            "manicure",
            "pedicure",
            "esthetics",
            "medspa",
            "massage therapy",
            "cosmetology",
            "lash",
            "brow",
        }
    ),
    "healthcare": frozenset(
        {
            "dentist",
            "dental",
            "orthodontics",
            "chiropractor",
            "pharmacy",
            "apothecary",
            "veterinary",
            "vet clinic",
            "pediatrics",
            "dermatology",
            "optometry",
            "urgent care",
            "hospital",
        }
    ),
    "automotive": frozenset(
        {
            "auto repair",
            "car wash",
            "tire shop",
            "body shop",
            "collision",
            "transmission",
            "oil change",
            "car dealership",
            "auto body",
            "towing",
        }
    ),
    "legal_finance_realestate": frozenset(
        {
            "law firm",
            "attorney",
            "lawyer",
            "legal services",
            "accounting",
            "cpa",
            "tax preparation",
            "insurance agency",
            "mortgage",
            "realty",
            "real estate",
            "realtor",
        }
    ),
    "retail_apparel_pets": frozenset(
        {
            "boutique",
            "clothing",
            "apparel",
            "jewelry",
            "jeweler",
            "furniture store",
            "pet grooming",
            "dog grooming",
            "kennel",
            "florist",
            "flower shop",
            "liquor store",
            "smoke shop",
            "vape",
            "dispensary",
        }
    ),
    "fitness": frozenset(
        {
            "fitness center",
            "crossfit",
            "pilates",
            "yoga studio",
            "martial arts",
            "gym",
        }
    ),
    "digital_media": frozenset(
        {
            "photography",
            "photographer",
            "videography",
            "marketing agency",
            "seo agency",
            "web design",
            "software development",
        }
    ),
}

_CATEGORY_PROFILES: dict[str, CategoryProfile] = {
    "plumber": CategoryProfile(
        canonical="plumber",
        positive_terms=frozenset(
            {
                "plumb",
                "plumber",
                "plumbers",
                "plumbing",
                "rooter",
                "drain",
                "drains",
                "sewer",
                "pipe",
                "pipes",
                "piping",
                "repiping",
                "repipe",
                "water heater",
                "tankless",
                "backflow",
                "septic",
                "hydro",
                "leak",
                "faucet",
                "toilet",
                "sump",
                "garbage disposal",
                "water line",
                "gas line",
                "fluid meter",
                "water meter",
            }
        ),
        adjacent_terms=frozenset(
            {
                "hvac",
                "heating",
                "cooling",
                "air conditioning",
                "mechanical",
                "water cleanup",
                "water damage",
                "restoration",
                "facility",
                "home service",
                "home services",
                "remodeling",
                "contractor",
                "maintenance",
                "repair",
            }
        ),
        industry_group="home_trades",
    ),
    "electrician": CategoryProfile(
        canonical="electrician",
        positive_terms=frozenset(
            {
                "electric",
                "electrical",
                "electrician",
                "wiring",
                "rewire",
                "breaker",
                "panel",
                "lighting",
                "generator",
                "ev charger",
                "volt",
            }
        ),
        adjacent_terms=frozenset(
            {"hvac", "mechanical", "solar", "facility", "contractor", "home services", "repair"}
        ),
        industry_group="home_trades",
    ),
    "hvac": CategoryProfile(
        canonical="hvac",
        positive_terms=frozenset(
            {
                "hvac",
                "heating",
                "cooling",
                "air conditioning",
                "furnace",
                "duct",
                "heat pump",
                "ac repair",
                "air quality",
                "thermostat",
                "refrigeration",
            }
        ),
        adjacent_terms=frozenset(
            {"plumbing", "plumber", "mechanical", "electric", "facility", "home services", "contractor"}
        ),
        industry_group="home_trades",
    ),
    "roofer": CategoryProfile(
        canonical="roofer",
        positive_terms=frozenset(
            {"roof", "roofer", "roofing", "shingle", "gutter", "gutters", "siding", "skylight"}
        ),
        adjacent_terms=frozenset(
            {"construction", "exterior", "contractor", "restoration", "remodeling", "storm"}
        ),
        industry_group="home_trades",
    ),
    "painter": CategoryProfile(
        canonical="painter",
        positive_terms=frozenset({"paint", "painter", "painting", "staining", "drywall", "coatings"}),
        adjacent_terms=frozenset({"remodeling", "contractor", "home improvement", "exterior", "interior"}),
        industry_group="home_trades",
    ),
    "landscaper": CategoryProfile(
        canonical="landscaper",
        positive_terms=frozenset(
            {"landscape", "landscaper", "landscaping", "lawn", "turf", "irrigation", "tree", "garden", "hardscape"}
        ),
        adjacent_terms=frozenset({"outdoor", "yard", "maintenance", "nursery", "fencing"}),
        industry_group="home_trades",
    ),
    "handyman": CategoryProfile(
        canonical="handyman",
        positive_terms=frozenset({"handyman", "home repair", "home improvement", "odd jobs", "fix"}),
        adjacent_terms=frozenset({"remodeling", "carpentry", "contractor", "maintenance", "plumbing", "painting"}),
        industry_group="home_trades",
    ),
    "locksmith": CategoryProfile(
        canonical="locksmith",
        positive_terms=frozenset({"locksmith", "lock", "locks", "key", "keys", "rekey", "safe", "access control"}),
        adjacent_terms=frozenset({"security", "door", "automotive"}),
        industry_group="home_trades",
    ),
    "flooring": CategoryProfile(
        canonical="flooring",
        positive_terms=frozenset({"floor", "floors", "flooring", "hardwood", "carpet", "tile", "laminate", "vinyl"}),
        adjacent_terms=frozenset({"remodeling", "home improvement", "contractor", "design"}),
        industry_group="home_trades",
    ),
    "contractor": CategoryProfile(
        canonical="contractor",
        positive_terms=frozenset(
            {"contractor", "construction", "remodeling", "builder", "building", "renovation", "general contractor"}
        ),
        adjacent_terms=frozenset({"home improvement", "carpentry", "plumbing", "roofing", "electrical", "design"}),
        industry_group="home_trades",
    ),
    "restaurant": CategoryProfile(
        canonical="restaurant",
        positive_terms=frozenset(
            {"restaurant", "grill", "kitchen", "bistro", "diner", "eatery", "bar", "pub", "taqueria", "sushi", "bbq"}
        ),
        adjacent_terms=frozenset({"cafe", "pizza", "bakery", "catering", "food", "dining"}),
        industry_group="food_hospitality",
    ),
    "cafe": CategoryProfile(
        canonical="cafe",
        positive_terms=frozenset({"cafe", "coffee", "espresso", "roaster", "tea", "bistro"}),
        adjacent_terms=frozenset({"bakery", "restaurant", "pastry", "breakfast"}),
        industry_group="food_hospitality",
    ),
    "coffee": CategoryProfile(
        canonical="coffee",
        positive_terms=frozenset({"coffee", "cafe", "espresso", "roaster", "roastery", "latte"}),
        adjacent_terms=frozenset({"bakery", "tea", "pastry"}),
        industry_group="food_hospitality",
    ),
    "bakery": CategoryProfile(
        canonical="bakery",
        positive_terms=frozenset({"bakery", "bakehouse", "bread", "pastry", "cake", "cakes", "donut", "patisserie"}),
        adjacent_terms=frozenset({"cafe", "coffee", "dessert", "sweet"}),
        industry_group="food_hospitality",
    ),
    "pizza": CategoryProfile(
        canonical="pizza",
        positive_terms=frozenset({"pizza", "pizzeria", "pie", "slice"}),
        adjacent_terms=frozenset({"italian", "restaurant", "pasta"}),
        industry_group="food_hospitality",
    ),
    "salon": CategoryProfile(
        canonical="salon",
        positive_terms=frozenset({"salon", "hair", "stylist", "colorist", "beauty", "nail", "blowout"}),
        adjacent_terms=frozenset({"spa", "barber", "grooming", "studio"}),
        industry_group="beauty_personal_care",
    ),
    "barber": CategoryProfile(
        canonical="barber",
        positive_terms=frozenset({"barber", "barbershop", "haircut", "shave", "fade", "grooming"}),
        adjacent_terms=frozenset({"salon", "hair"}),
        industry_group="beauty_personal_care",
    ),
    "beauty": CategoryProfile(
        canonical="beauty",
        positive_terms=frozenset({"beauty", "salon", "spa", "skincare", "esthetic", "facial", "nail", "lash"}),
        adjacent_terms=frozenset({"wellness", "hair", "massage"}),
        industry_group="beauty_personal_care",
    ),
    "gym": CategoryProfile(
        canonical="gym",
        positive_terms=frozenset({"gym", "fitness", "workout", "training", "crossfit", "athletic", "strength"}),
        adjacent_terms=frozenset({"yoga", "pilates", "wellness", "health club"}),
        industry_group="fitness",
    ),
    "auto repair": CategoryProfile(
        canonical="auto repair",
        positive_terms=frozenset(
            {"auto", "automotive", "mechanic", "brake", "transmission", "muffler", "tire", "engine", "collision", "garage"}
        ),
        adjacent_terms=frozenset({"car", "truck", "motor", "service", "repair", "body shop"}),
        industry_group="automotive",
    ),
    "car wash": CategoryProfile(
        canonical="car wash",
        positive_terms=frozenset({"car wash", "carwash", "detailing", "auto spa", "wash"}),
        adjacent_terms=frozenset({"auto", "automotive", "lube"}),
        industry_group="automotive",
    ),
    "dentist": CategoryProfile(
        canonical="dentist",
        positive_terms=frozenset(
            {"dentist", "dental", "dentistry", "orthodont", "smile", "implant", "endodont", "periodont"}
        ),
        adjacent_terms=frozenset({"clinic", "oral", "health"}),
        industry_group="healthcare",
    ),
    "pharmacy": CategoryProfile(
        canonical="pharmacy",
        positive_terms=frozenset({"pharmacy", "apothecary", "rx", "prescription", "compounding", "drugstore"}),
        adjacent_terms=frozenset({"health", "medical", "clinic"}),
        industry_group="healthcare",
    ),
    "interior designer": CategoryProfile(
        canonical="interior designer",
        positive_terms=frozenset(
            {
                "interior",
                "interiors",
                "interior design",
                "interior designer",
                "fitout",
                "fit out",
                "decor",
                "decoration",
                "decorator",
                "bespoke",
                "spatial",
                "architecture",
                "architects",
                "furnishing",
                "design studio",
            }
        ),
        adjacent_terms=frozenset(
            {"design", "studio", "furniture", "renovation", "remodeling", "home", "kitchen", "lighting", "luxury"}
        ),
        industry_group="home_trades",
    ),
}

_CATEGORY_ALIASES: dict[str, str] = {
    "plumbing": "plumber",
    "plumbing_service": "plumber",
    "plumbing service": "plumber",
    "electrical": "electrician",
    "electrical_service": "electrician",
    "roofing": "roofer",
    "roofing_contractor": "roofer",
    "roofing contractor": "roofer",
    "interior design": "interior designer",
    "interior_design": "interior designer",
    "interior decorator": "interior designer",
    "painting": "painter",
    "landscaping": "landscaper",
    "hair salon": "salon",
    "beauty salon": "salon",
    "fitness": "gym",
    "fitness center": "gym",
    "car repair": "auto repair",
    "dental": "dentist",
    "dental clinic": "dentist",
    "general dentistry": "dentist",
}


def resolve_category_profile(category: Optional[str]) -> Optional[CategoryProfile]:
    cleaned = re.sub(r"[\s_-]+", " ", (category or "").strip().lower()).strip()
    if not cleaned:
        return None
    if cleaned.endswith("s") and (cleaned[:-1] in _CATEGORY_PROFILES or cleaned[:-1] in _CATEGORY_ALIASES):
        cleaned = cleaned[:-1]
    cleaned = _CATEGORY_ALIASES.get(cleaned, cleaned)
    return _CATEGORY_PROFILES.get(cleaned)


def _normalize_haystack(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _contains_term(haystack: str, term: str) -> bool:
    norm_term = _normalize_haystack(term)
    if not norm_term:
        return False
    if " " in norm_term:
        return f" {norm_term} " in f" {haystack} "
    # Allow prefix match for roots like "plumb" -> "plumbing", "orthodont" -> "orthodontics"
    if len(norm_term) >= 5:
        return bool(re.search(rf"\b{re.escape(norm_term)}[a-z]*\b", haystack))
    return f" {norm_term} " in f" {haystack} "


def _matched_conflicting_industries(haystack: str, target_group: Optional[str]) -> list[str]:
    matches: list[str] = []
    for group, terms in _INDUSTRY_SIGNALS.items():
        if target_group and group == target_group:
            continue
        if any(_contains_term(haystack, term) for term in terms):
            matches.append(group)
    return matches


def _host_words(url: Optional[str]) -> str:
    if not url:
        return ""
    host = (urlsplit(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    # Strip TLD so ".com" / ".net" does not pollute tokens
    parts = host.split(".")
    core = " ".join(parts[:-1]) if len(parts) > 1 else host
    return core


def is_category_relevant(
    candidate: Any,
    query_category: Optional[str],
) -> tuple[bool, Optional[str]]:
    """Return ``(True, None)`` when a discovered candidate fits ``query_category``.

    Conservative by design: neutral trade/company names (e.g. "Fox Service Company",
    "1 Of A Kind Services") pass when the provider classified them under the target
    category. Clearly unrelated cross-industry listings (e.g. a packaging box
    manufacturer or childcare center mis-tagged as "plumbing") are rejected.
    """
    profile = resolve_category_profile(query_category)
    if profile is None:
        return True, None

    name = str(getattr(candidate, "business_name", "") or "").strip()
    url = getattr(candidate, "url", None)
    raw = getattr(candidate, "raw", None) or {}
    primary_cat = str(raw.get("primary_category") or getattr(candidate, "category", "") or "").strip().lower()

    name_and_host = _normalize_haystack(f"{name} {_host_words(url)}")
    has_positive = any(_contains_term(name_and_host, term) for term in profile.positive_terms)
    if has_positive:
        return True, None

    has_adjacent = any(_contains_term(name_and_host, term) for term in profile.adjacent_terms)

    conflicts = _matched_conflicting_industries(name_and_host, profile.industry_group)
    if conflicts and not has_adjacent:
        return False, f"Rejected unrelated business ({conflicts[0]}) for category '{profile.canonical}'"

    # If Overture/OSM matched only via an alternate category (primary category differs)
    # and the business name/domain shows neither positive nor adjacent relevance,
    # check whether the provider's own primary category conflicts.
    if primary_cat:
        primary_norm = _normalize_haystack(primary_cat)
        primary_matches = any(_contains_term(primary_norm, term) for term in profile.positive_terms) or (
            primary_norm == _normalize_haystack(profile.canonical)
        )
        if not primary_matches and not has_adjacent:
            primary_conflicts = _matched_conflicting_industries(primary_norm, profile.industry_group)
            if primary_conflicts:
                return (
                    False,
                    f"Rejected unrelated primary category '{primary_cat}' for '{profile.canonical}'",
                )

    return True, None


def _extract_title(html: str) -> str:
    match = _TITLE_RE.search(html or "")
    if not match:
        return ""
    return re.sub(r"\s+", " ", match.group(1)).strip()


def _brand_tokens(business_name: str, category: Optional[str], city: Optional[str]) -> list[str]:
    generic = set(_tokens(category)) | set(_tokens(city)) | {
        "service", "services", "company", "group", "solutions", "pros", "pro",
        "tx", "texas", "usa", "us", "austin", "near", "me", "local", "best",
        "plumbing", "plumber", "plumbers", "heating", "cooling", "air", "conditioning",
        "drain", "cleaning", "water", "cleanup", "repair", "repairs", "mechanical",
    }
    return [tok for tok in _tokens(business_name) if tok not in generic and len(tok) >= 3]


def website_matches_business(
    *,
    business_name: Optional[str],
    category: Optional[str],
    city: Optional[str] = None,
    phone: Optional[str] = None,
    email: Optional[str] = None,
    final_url: Optional[str] = None,
    html: Optional[str] = None,
    visible_text: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    """Verify a fetched website does not obviously belong to an unrelated business.

    Prevents directory mis-links (e.g. a plumber listing pointing at a childcare
    website) from polluting contacts, SEO audits, and lead scores. Conservative:
    any brand token, phone match, email-domain match, or requested-category
    evidence accepts the site.
    """
    name = (business_name or "").strip()
    if not name:
        return True, None

    raw_html = html or ""
    text = (visible_text if visible_text is not None else _extract_visible_text(raw_html)).strip()
    title = _extract_title(raw_html)
    host_str = _host_words(final_url)
    combined = f"{host_str} {title} {text[:8000]}"
    combined_norm = _normalize_haystack(combined)
    title_host_norm = _normalize_haystack(f"{host_str} {title}")

    # 1. Strong positive identity corroboration always accepts.
    if phone and phone_component(phone, f"{text}\n{raw_html[:20000]}") > 0.0:
        return True, None
    if email and final_url and email_domain_component(final_url, email) > 0.0:
        return True, None

    # Check distinctive brand tokens in host, title, or body.
    distinct_brand = _brand_tokens(name, category, city)
    combined_tokens = set(_tokens(combined))
    if distinct_brand and any(tok in combined_tokens or tok in host_str for tok in distinct_brand):
        return True, None

    # 2. Check category relevance on the page itself.
    profile = resolve_category_profile(category)
    if profile is not None:
        has_cat_positive = any(_contains_term(combined_norm, term) for term in profile.positive_terms)
        if has_cat_positive:
            return True, None

        # Zero brand match, zero phone match, zero category match:
        # Check for conflicting industry in title/host or text.
        title_conflicts = _matched_conflicting_industries(title_host_norm, profile.industry_group)
        if title_conflicts:
            return (
                False,
                f"Listed website appears unrelated to this business ({title_conflicts[0]})",
            )

        body_conflicts = _matched_conflicting_industries(combined_norm, profile.industry_group)
        if body_conflicts and len(text.split()) >= 40:
            return (
                False,
                f"Listed website appears unrelated to this business ({body_conflicts[0]})",
            )

        # Substantial live site with zero brand, zero phone, zero category, zero adjacent terms,
        # and zero city mention is very likely a mis-linked external domain.
        has_adjacent = any(_contains_term(combined_norm, term) for term in profile.adjacent_terms)
        city_tokens = _tokens(city)
        has_city = bool(city_tokens) and all(tok in combined_tokens for tok in city_tokens)
        if len(text.split()) >= 80 and not has_adjacent and not has_city and distinct_brand:
            return (
                False,
                "Listed website does not match business name or category",
            )

    return True, None

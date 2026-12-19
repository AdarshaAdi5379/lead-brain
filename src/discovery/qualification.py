"""Conservative prospect decisions. Search coverage is never proof of nonexistence."""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import asdict, replace
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from src.contact.recovery import extract_email_candidates, extract_phone_candidates
from src.discovery.activity import assess_business_activity, same_branch_alternate_trade_match
from src.discovery.geo import point_in_geojson
from src.discovery.site_opportunities import _check_static_serious_issues, evaluate_serious_opportunities
from src.enrichment.normalizer import listing_platform
from src.net.url_guard import UnsafeUrlError, validate_public_http_url
from src.scraping.site_classifier import detect_parked_or_retired_site
from src.storage.identity import branch_identity, exact_business_dedupe_key
from src.url_loader import SeedRow

SOCIAL = {"facebook.com", "instagram.com"}
DIRECTORIES = {"yelp.com", "yellowpages.com", "bbb.org", "tripadvisor.com", "mapquest.com",
               "bestprosintown.com", "oneallratings.com", "yellowpagesdirectory.com",
               "bestplumbers.com", "theplumbingdirectory.com", "findalocalplumber.org", "findplumbers.us",
               "plumbersworldwide.com", "businessdatabase.us", "directory.coldlytics.com", "all-contractors.com",
               "allpages.com", "yoys.com", "sitecity.org", "localitybiz.com", "usbiz.org", "cylex.us.com",
               "booksy.com", "styleseat.com", "salondiscover.com", "salon-finder.org", "mapcarta.com",
               "barbershops.net", "mylocalbarber.com", "salons10.com", "hairsalonsaustin.com", "salontonight.com",
               "citysquares.com", "findglocal.com", "find-open.com", "twupro.com", "businessyab.com",
               "beautysalons.net", "freelistingusa.com", "dandb.com", "lacartes.com", "addresspage.com",
               "atly.com", "nearspotusa.com", "waze.com", "golocal247.com", "siclists.com", "unilocal.net",
               "exa.ai", "maps.apple.com", "yellowbot.com", "allbiz.com", "buildzoom.com",
               "reviews.birdeye.com", "birdeye.com", "buzzfile.com", "local.yahoo.com", "loc8nearme.com",
               "smallbusinessdb.com", "wellness.com", "yellowpages.ca", "yelp.ca", "foursquare.com", "manta.com",
               "chamberofcommerce.com", "2findlocal.com", "enbizopedia.com", "bizarchive.com", "wanderboat.ai",
               "getsquire.com", "contractors1000.com", "licensed.contractors", "mykukun.com", "homeadvisor.com",
               "thetexasplumbingdirectory.com", "heyhairsalons.com", "directionus.com", "whodoyou.com",
               "thebluebook.com", "austinchamber.com", "prohousekeepers.com", "citytocitymarket.com",
               "homeremodelersranked.com", "zipappointments.com", "dnb.com", "alignable.com",
               "showmelocal.com", "ezlocal.com", "fyple.com", "tuugo.us", "cybo.com",
               "usdirectory.com", "infobel.com", "kompass.com", "hub.biz", "wheree.com",
               "nicelocal.com", "top-rated.online", "localstack.com", "bizapedia.com",
               "yext.com", "superpages.com", "yellowbook.com", "merchantcircle.com",
               "hotfrog.com", "brownbook.net", "nextdoor.com", "experthairstylist.com",
               "heb.com", "mapquest.com",
               # Indian & international directories / booking portals
               "practo.com", "justdial.com", "sulekha.com", "eka.care", "lybrate.com",
               "indiamart.com", "clinicspots.com", "hexahealth.com", "medibuddy.in",
               "1mg.com", "mouthshut.com", "asklaila.com", "threebestrated.in",
               "magicpin.in", "tradeindia.com", "exportersindia.com", "dial4trade.com",
               "cylex.in", "yelu.in", "locale.online", "vyaparify.com", "apollo247.com",
               "bajajfinservhealth.in", "whatclinic.com", "dentaldepartures.com",
               "myupchar.com", "credihealth.com", "kivihealth.com", "healthfrog.in",
               "sehat.com", "medifee.com", "docindia.org", "urbancompany.com",
               "cybo.com", "infobel.com", "infobel.in", "bharatibiz.com", "bharatbz.com",
               "alwaysdial.com", "drlogy.com", "nearhope.com", "getdoctors.in",
               "yellowpages.net.in", "oroglee.com", "findglocal.com", "worldorgs.com",
               "mappls.com", "click4appointment.com", "dentists10.com", "medindia.net",
               "indiabiz.info", "indiaonline.in", "localsaathi.in", "clinic4all.com",
               "doctorsandhospitals.in", "healthfinder.in", "imdent.com", "elite-dentist.com",
               "findadentistonline.com", "timesmed.com", "findhealthclinics.org",
               "findnearby.in", "getvisitapp.com", "ilajindia.com", "indiadentalclinic.com",
               "indiadentalworld.com", "dentistinsider.in", "doczone.in", "locz.in",
               "joonsquare.com", "enbizopedia.com", "worldplaces.me", "buktor.com",
               "vedlist.com", "idbf.in", "bengaluru.directory", "dentagama.com",
               "doctorsfinder.in", "clinicbooking.com", "eclinicpro.com", "inmap24.com",
               "allpeople.biz", "webindia123.com", "gleauty.com", "promanage.biz",
               "bio.site"}
# Third-party editorial, government, map-pin, or aggregator hosts that are neither a
# business website nor an independent local-profile corroboration source.
NON_PROFILE_THIRD_PARTY = {"exa.ai", "comptroller.texas.gov", "dir.texas.gov", "zillow.com",
                           "airbnb.com", "forbes.com", "wikipedia.org", "salon.com",
                           "ebetterbooks.com", "serden.com", "prorankus.com", "barrys.com",
                           "opencorporates.com", "zoominfo.com", "rocketreach.co",
                           "signalhire.com", "apollo.io", "heb.com",
                           "maps.app.goo.gl", "goo.gl", "g.page", "maps.google.com"}
_INFRA_DOMAINS = frozenset({
    "w3.org", "schema.org", "googleapis.com", "gstatic.com", "googleusercontent.com",
    "google.com", "googletagmanager.com", "google-analytics.com", "cloudfront.net",
    "amazonaws.com", "cloudflare.com", "jsdelivr.net", "unpkg.com", "jquery.com",
    "bootstrapcdn.com", "fontawesome.com", "gravatar.com", "wordpress.org", "wp.com",
    "sentry.io", "stripe.com", "vercel.app", "netlify.app", "twimg.com", "fbcdn.net",
    "cdninstagram.com", "apple.com", "bing.com", "yahoo.com", "openstreetmap.org",
    "mapbox.com", "recaptcha.net", "hcaptcha.com", "cookiebot.com", "onetrust.com",
    "trustpilot.com", "doubleclick.net", "googlesyndication.com", "adservice.google.com",
    "r.jina.ai", "jina.ai", "github.com", "youtube.com", "youtu.be",
})
MAIL = {"gmail.com", "outlook.com", "hotmail.com", "yahoo.com", "icloud.com", "aol.com",
        "live.com", "proton.me", "protonmail.com", "ymail.com", "msn.com"}

PENDING_VERIFICATION_REASONS = frozenset({
    "No independent evidence",
    "Identity or location unverified",
    "Possible website ownership unverified",
    "Domain not independently corroborated",
    "Site verification unavailable",
    "Website unavailable or identity uncertain",
    "Insufficient independent profile evidence",
    "Unresolved business email domain",
    "Unresolved website domain",
    "Parked domain ownership unverified",
    "Website ownership unverified",
    "Operating status uncertain",
    "Operating status uncertain (stale listing)",
})


def key(seed: SeedRow) -> str:
    fields = ("business_name", "address", "phone", "url", "latitude", "longitude", "state", "country")
    identity = exact_business_dedupe_key(**{k: getattr(seed, k) for k in fields}) or branch_identity(seed)
    return hashlib.sha256(identity.encode()).hexdigest()[:32]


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
_ISO2_DISPLAY_NAME = {
    "in": "India", "us": "United States", "ca": "Canada", "gb": "United Kingdom",
    "au": "Australia", "ae": "United Arab Emirates", "de": "Germany", "fr": "France",
    "nz": "New Zealand", "sg": "Singapore",
}
_COUNTRY_DIAL_PREFIX = {
    "in": "91", "us": "1", "ca": "1", "gb": "44", "au": "61", "ae": "971", "de": "49", "fr": "33", "sg": "65",
}
_COUNTRY_CONFLICT_MARKERS = {
    "in": ("canada", "ontario", "toronto", "vancouver", "montreal", "alberta", "calgary", "united states", "texas", "california", "new york", "united kingdom", "australia"),
    "ca": ("india", "bengaluru", "bangalore", "karnataka", "mumbai", "delhi", "united kingdom", "australia"),
    "us": ("india", "bengaluru", "bangalore", "karnataka", "canada", "ontario", "toronto", "united kingdom", "australia"),
    "gb": ("india", "bengaluru", "bangalore", "canada", "ontario", "toronto", "united states", "australia"),
    "au": ("india", "bengaluru", "bangalore", "canada", "ontario", "toronto", "united states", "united kingdom"),
}


def canonical_country(value: str | None) -> str:
    """Normalize a country name or ISO code to lowercase ISO2 when recognized."""
    cleaned = norm(value)
    if not cleaned:
        return ""
    return _COUNTRY_TO_ISO2.get(cleaned, cleaned if len(cleaned) == 2 else cleaned)


def phone_matches_country(phone: str | None, expected_country: str | None) -> bool:
    """Reject explicitly foreign international dialing prefixes (e.g. +1 on an IN lead)."""
    raw = (phone or "").strip()
    cc = canonical_country(expected_country)
    expected_dial = _COUNTRY_DIAL_PREFIX.get(cc)
    if not raw or not expected_dial or not raw.startswith("+"):
        return True
    digits_only = re.sub(r"\D", "", raw)
    if len(digits_only) < 8:
        return False
    return digits_only.startswith(expected_dial)


def _foreign_country_conflict(text: str, expected_country: str | None) -> bool:
    cc = canonical_country(expected_country)
    markers = _COUNTRY_CONFLICT_MARKERS.get(cc)
    if not markers or not text:
        return False
    norm_text = _normal(text)
    return any(_contains(norm_text, marker) for marker in markers)


def inside(seed, place, location):
    if not place or not place.boundary_geojson or seed.latitude is None or seed.longitude is None:
        return False
    try:
        lat, lon = float(seed.latitude), float(seed.longitude)
    except (TypeError, ValueError):
        return False
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0) or (lat == 0.0 and lon == 0.0):
        return False
    place_cc = canonical_country(
        getattr(place, "country_code", "")
        or (getattr(place, "raw", {}).get("address") or {}).get("country_code", "")
    )
    seed_cc = canonical_country(seed.country)
    if place_cc and seed_cc and seed_cc != place_cc:
        return False
    allowed = {norm(n) for n in place.alt_names}
    city = norm(location.split(",")[0])
    if city not in allowed:
        return False
    if seed.city and norm(seed.city) not in allowed:
        return False
    return point_in_geojson(lat, lon, place.boundary_geojson, edge_tol=0)


def norm(value):
    return " ".join(re.findall(r"[^\W_]+", (value or "").casefold()))


def host(url):
    try:
        validate_public_http_url(url, resolve_dns=False)
        return (urlsplit(url).hostname or "").lower().rstrip(".").removeprefix("www.")
    except (UnsafeUrlError, ValueError):
        return ""


def platform(domain):
    return listing_platform(domain) or next(
        (d for d in DIRECTORIES if domain == d or domain.endswith("." + d)), ""
    )


def _non_profile_host(domain):
    return next(
        (d for d in NON_PROFILE_THIRD_PARTY if domain == d or domain.endswith("." + d)), ""
    )


def has_dedicated_website(seed: SeedRow) -> bool:
    """True when the seed carries a valid non-directory, non-social website URL."""
    if not seed.url:
        return False
    domain = host(seed.url)
    return bool(domain and not platform(domain) and not _non_profile_host(domain))


def is_pending_verification(reason: str) -> bool:
    """Distinguish inconclusive / pending-verification outcomes from confirmed rejections."""
    return reason in PENDING_VERIFICATION_REASONS


def partition_outcomes(rejected: dict[str, int]) -> tuple[dict[str, int], dict[str, int]]:
    """Split screening outcomes into (pending_verification, confirmed_rejected)."""
    pending: dict[str, int] = {}
    confirmed: dict[str, int] = {}
    for reason, count in (rejected or {}).items():
        if is_pending_verification(reason):
            pending[reason] = count
        else:
            confirmed[reason] = count
    return pending, confirmed


def _concise_street(address: str | None) -> str:
    street = _street((address or "").split(",")[0]).split()
    if "ste" in street:
        street = street[:street.index("ste")]
    if len(street) >= 2 and street[0].isdigit():
        return " ".join(street[:3])
    return ""


def build_identity_query(seed: SeedRow) -> str:
    """Compose a concise, country- and category-anchored query without hiding official homepages."""
    name = " ".join((seed.business_name or "").split()).strip()
    city = " ".join((seed.city or "").split()).strip()
    raw_state = " ".join((seed.state or "").split()).strip()
    state = re.sub(r"^[A-Z]{2}-", "", raw_state)
    cc = canonical_country(seed.country)
    parts = [name]
    cat_norm = _normal(seed.category)
    name_norm = _normal(name)
    # Skip category if the business name already contains the category stem (e.g. "barber" in "Barbershop").
    cat_stem = cat_norm[:5] if len(cat_norm) >= 5 else cat_norm
    has_category = bool(cat_norm and (_contains(name_norm, cat_norm) or (cat_stem and cat_stem in name_norm)))
    if seed.category and not has_category:
        if len(_name(seed).split()) <= 2 or len(_name(seed)) <= 14:
            parts.append(seed.category.strip())
    if city:
        parts.append(city)
    if cc and cc not in ("us", "ca"):
        country_label = _ISO2_DISPLAY_NAME.get(cc, (seed.country or "").strip())
        if country_label:
            parts.append(country_label)
    elif state:
        parts.append(state)
    return " ".join(part for part in parts if part)


def build_followup_query(seed: SeedRow, primary_query: str) -> str:
    """Build one selective follow-up query using an unused branch anchor (street or phone)."""
    name = " ".join((seed.business_name or "").split()).strip()
    city = " ".join((seed.city or "").split()).strip()
    cc = canonical_country(seed.country)
    country_tail = _ISO2_DISPLAY_NAME.get(cc, "") if cc and cc not in ("us", "ca") else ""
    street = _concise_street(seed.address)
    if street and street.casefold() not in primary_query.casefold():
        return " ".join(part for part in (name, street, city, country_tail) if part)
    phone = digits(seed.phone)
    if len(phone) >= 8 and phone not in digits(primary_query):
        formatted = f"{phone[:3]}-{phone[3:6]}-{phone[6:]}" if len(phone) == 10 and cc in ("", "us", "ca") else phone
        return " ".join(part for part in (name, formatted, city, country_tail) if part)
    return ""


def query_branch_scope(seed: SeedRow) -> str:
    """Stable country- and branch-scoped cache key preventing cross-country or cross-branch collisions."""
    cc = canonical_country(seed.country)
    city = norm(seed.city)
    anchor = _concise_street(seed.address) or digits(seed.phone) or city
    return f"{cc}|{city}|{anchor}"


def normalize_search_query(query: str) -> str:
    """Canonical key for deduplicating equivalent search queries."""
    return norm(re.sub("['’]", "", query or ""))


def _is_infra_domain(domain: str) -> bool:
    return any(domain == d or domain.endswith("." + d) for d in _INFRA_DOMAINS)


def _external_website_host(url: str, page_domain: str) -> str:
    candidate = host(url)
    if (
        not candidate
        or candidate == page_domain
        or platform(candidate)
        or _non_profile_host(candidate)
        or _is_infra_domain(candidate)
    ):
        return ""
    return candidate


def _jsonld_business_summary(soup: BeautifulSoup, page_domain: str) -> tuple[list[str], set[str]]:
    parts: list[str] = []
    linked_sites: set[str] = set()

    def visit(obj):
        if isinstance(obj, list):
            for item in obj:
                visit(item)
            return
        if not isinstance(obj, dict):
            return
        if "@graph" in obj:
            visit(obj["@graph"])
        raw_type = obj.get("@type")
        types = [raw_type] if isinstance(raw_type, str) else (raw_type if isinstance(raw_type, list) else [])
        type_str = " ".join(str(t) for t in types).lower()
        if any(k in type_str for k in ("business", "organization", "place", "salon", "barber", "plumber", "store", "restaurant", "dentist", "clinic", "contractor", "service")):
            for key_name in ("name", "telephone", "email"):
                val = obj.get(key_name)
                if isinstance(val, str) and val.strip():
                    parts.append(val.strip())
            addr = obj.get("address")
            if isinstance(addr, dict):
                for akey in ("streetAddress", "addressLocality", "addressRegion", "postalCode"):
                    aval = addr.get(akey)
                    if isinstance(aval, str) and aval.strip():
                        parts.append(aval.strip())
            elif isinstance(addr, str) and addr.strip():
                parts.append(addr.strip())
            for ukey in ("url", "sameAs"):
                uval = obj.get(ukey)
                urls = [uval] if isinstance(uval, str) else (uval if isinstance(uval, list) else [])
                for u in urls:
                    if isinstance(u, str):
                        ext = _external_website_host(u, page_domain)
                        if ext:
                            linked_sites.add(ext)

    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw = script.string or script.get_text() or ""
        if not raw.strip() or len(raw) > 200_000:
            continue
        try:
            visit(json.loads(raw))
        except (ValueError, TypeError):
            continue
    return parts, linked_sites


_WEBSITE_LABEL_RE = re.compile(r"\b(?:visit\s+website|official\s+(?:web)?site|website|homepage|web\s*site)\b", re.I)
_MD_LINK_RE = re.compile(r"\[([^\]]{1,80})\]\((https?://[^\s)]+)\)")
_MD_IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")


_NEARBY_STOP_RE = re.compile(
    r"\b(?:nearby|similar\s+(?:businesses|places|salons|barbers|plumbers)|people\s+also\s+(?:viewed|searched)|related\s+businesses|more\s+(?:barbers|salons|plumbers)\s+in)\b",
    re.I,
)
_ACTIVITY_LINE_RE = re.compile(
    r"\b(?:permanently\s+closed|temporarily\s+closed|out\s+of\s+business|no\s+longer\s+in\s+business|has\s+moved|relocated\s+to|formerly\s+known|rebranded\s+as|updated\s+\w*\s*20\d{2})\b",
    re.I,
)


def extract_profile_evidence(seed: SeedRow, url: str, *, html: str = "", text: str = "") -> str:
    """Extract focused, branch-relevant evidence from a fetched directory/social page.

    Keeps the business name, city, street address, telephone, email, and any
    explicitly linked external business website while stripping unrelated
    CDN/asset domains and below-the-fold nearby-business widgets.
    """
    page_domain = host(url)
    parts: list[str] = []
    linked_sites: set[str] = set()
    visible_lines: list[str] = []

    if html:
        soup = BeautifulSoup(html[:300_000], "html.parser")
        if soup.title and soup.title.string:
            parts.append(" ".join(soup.title.string.split())[:160])
        ld_parts, ld_sites = _jsonld_business_summary(soup, page_domain)
        parts.extend(ld_parts)
        linked_sites.update(ld_sites)
        for anchor in soup.find_all("a", href=True):
            href = str(anchor.get("href") or "").strip()
            label = " ".join(anchor.get_text(" ", strip=True).split())
            aria = str(anchor.get("aria-label") or anchor.get("title") or "")
            if href.lower().startswith("tel:"):
                parts.append(href[4:].strip())
            elif href.lower().startswith("mailto:"):
                parts.append(href[7:].split("?")[0].strip())
            elif href.startswith(("http://", "https://")) and _WEBSITE_LABEL_RE.search(f"{label} {aria}"):
                ext = _external_website_host(href, page_domain)
                if ext:
                    linked_sites.add(ext)
        for tag in soup(["script", "style", "noscript", "svg", "footer", "nav"]):
            tag.decompose()
        visible_text = soup.get_text("\n", strip=True)
        visible_lines = [line.strip() for line in visible_text.splitlines() if line.strip()]
    elif text:
        scrubbed = _MD_IMG_RE.sub(" ", text)
        for label, href in _MD_LINK_RE.findall(scrubbed):
            if _WEBSITE_LABEL_RE.search(label):
                ext = _external_website_host(href, page_domain)
                if ext:
                    linked_sites.add(ext)
        scrubbed = _URL_RE.sub(" ", scrubbed)
        visible_lines = [line.strip() for line in scrubbed.splitlines() if line.strip()]

    name_norm = _name(seed)
    city_norm = _normal(seed.city)
    phone_digits = digits(seed.phone)
    street_short = _concise_street(seed.address)
    selected_lines: list[str] = []
    for idx, line in enumerate(visible_lines[:250]):
        if idx > 8 and _NEARBY_STOP_RE.search(line):
            break
        lnorm = _normal(line)
        ltext = line[:240]
        phone_hit = len(phone_digits) >= 8 and phone_digits in digits(line)
        allow_any_phone = len(phone_digits) < 8 and idx < 40 and bool(extract_phone_candidates(ltext))
        is_relevant = (
            idx < 4
            or (name_norm and _contains(lnorm, name_norm))
            or (city_norm and _contains(lnorm, city_norm))
            or (street_short and street_short in _street(line))
            or phone_hit
            or allow_any_phone
            or (idx < 60 and bool(extract_email_candidates(ltext)))
            or bool(_ACTIVITY_LINE_RE.search(ltext))
        )
        if is_relevant:
            selected_lines.append(ltext)
            if len(selected_lines) >= 24:
                break

    # Scrub infrastructure domains from free text while keeping explicit website links.
    body_text = " ".join(parts + selected_lines)
    def _filter_domain(match: re.Match[str]) -> str:
        dom = match.group(0).removeprefix("www.")
        if _is_infra_domain(dom) or dom == page_domain:
            return " "
        return match.group(0)

    body_text = _DOMAINS.sub(_filter_domain, body_text)
    if linked_sites:
        body_text += " Website: " + " ".join(sorted(linked_sites)[:3])
    return " ".join(body_text.split())[:2400]


def verification_candidates(
    seed: SeedRow,
    hits: list[tuple[str, str]],
    *,
    city_aliases: set[str] | None = None,
    expected_country: str = "",
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Identify top (directory/social profiles, plausible business domains) worth page-level verification."""
    name = _name(seed)
    cities = {c for c in ({_normal(seed.city)} | (city_aliases or set())) if c}
    company = _company_domain(seed.email)
    profiles_to_check: list[tuple[str, str]] = []
    domains_to_check: list[tuple[str, str]] = []
    seen_profile_hosts: set[str] = set()
    seen_domain_hosts: set[str] = set()

    for url, text in hits:
        if expected_country and _foreign_country_conflict(text, expected_country):
            continue
        domain = host(url)
        if not domain:
            continue
        source = platform(domain)
        if domain in _PROFILE_PATHS and urlsplit(url).path.startswith(_PROFILE_PATHS[domain]):
            source = domain
        non_profile = _non_profile_host(domain)
        if non_profile and not source:
            continue
        norm_text = _normal(text)
        name_hit = bool(name and _contains(norm_text, name))
        city_hit = any(_contains(norm_text, c) for c in cities)
        if source:
            if non_profile or not _profile_url(url):
                continue
            if matched(seed, text, city_aliases=city_aliases, expected_country=expected_country):
                continue  # already corroborated by snippet
            net = source.removeprefix("m.")
            if net in seen_profile_hosts:
                continue
            if name_hit and (city_hit or _contains(_normal(url), name)):
                seen_profile_hosts.add(net)
                profiles_to_check.append((url, text))
        else:
            if domain in seen_domain_hosts:
                continue
            branded = _branded(seed, domain)
            root = urlsplit(url).path in ("", "/")
            if branded or domain == company or (root and name_hit and city_hit):
                seen_domain_hosts.add(domain)
                domains_to_check.append((url, text))

    return profiles_to_check[:4], domains_to_check[:2]


def digits(phone):
    return re.sub(r"\D", "", phone or "")[-10:]


_SUFFIX = re.compile(r"\s+(?:llc|inc|incorporated|ltd|limited|pllc|corp|corporation)$")
_STREET = {"street": "st", "avenue": "ave", "road": "rd", "drive": "dr", "lane": "ln",
           "boulevard": "blvd", "highway": "hwy", "suite": "ste", "north": "n", "south": "s",
           "east": "e", "west": "w", "parkway": "pkwy", "court": "ct", "place": "pl"}
_DOMAINS = re.compile(r"(?<![@\w.-])(?:[a-z0-9-]+\.)+(?:com|net|org|co|biz|pro|io|us|ca|uk|in|ae|au|shop|salon|plumbing|services|site|online|clinic|dental|care|health|studio|store|info|me|ai|tech|app|xyz)\b")
_LISTING_PATH = re.compile(r"/(?:biz|business(?:es)?|compan(?:y|ies)|profiles?|places?|directory|listings?|reviews|locations?)/", re.I)


def _normal(text):
    return norm(re.sub("['’]", "", text or ""))


def _name(seed):
    return _SUFFIX.sub("", _normal(seed.business_name))


def _contains(text, phrase):
    return bool(phrase and f" {phrase} " in f" {text} ")


def _street(text):
    return " ".join(_STREET.get(word, word) for word in _normal(text).split())


def matched(seed, text, *, city_aliases: set[str] | None = None, expected_country: str = ""):
    """Match one result at a time. Never combine anchors from separate branches or countries."""
    if expected_country and _foreign_country_conflict(text, expected_country):
        return False
    normalized = _normal(text)
    name = _name(seed)
    cities = {c for c in ({_normal(seed.city)} | (city_aliases or set())) if c}
    if len(name) < 3 or not _contains(normalized, name) or not any(_contains(normalized, c) for c in cities):
        return False
    phone = digits(seed.phone)
    phones = {digits(c.value) for c in extract_phone_candidates(text)}
    phone_match = len(phone) >= 8 and (phone in phones or re.search(
        r"(?<!\d)(?:\d{1,3})?" + phone + r"(?!\d)", text))
    if phone and phones and not phone_match:
        return False
    street = _street((seed.address or "").split(",")[0]).split()
    if "ste" in street:
        street = street[:street.index("ste")]
    address_match = len(street) >= 2 and street[0].isdigit() and _contains(_street(text), " ".join(street))
    email_match = seed.email and re.search(r"(?<![\w.-])" + re.escape(seed.email) + r"(?![\w.-])", text, re.I)
    return bool(phone_match or address_match or email_match)


def _branded(seed, domain):
    name = _name(seed).replace(" ", "")
    primary = domain.split(".")[0].replace("-", "")
    return len(name) >= 5 and (name in primary or (len(primary) >= 6 and name.startswith(primary)))


# A directory's own homepage can be a business website. Only the listing
# section on a mixed-use host represents a third-party profile.
_PROFILE_PATHS = {
    "fieldd.co": "/score/", "readysetglow.io": "/providers/", "bippermedia.com": "/stores/",
    "getchairbot.com": "/book/", "booking.appointy.com": "/", "getoccupi.com": "/",
}


def _profile_url(url):
    path = urlsplit(url).path.strip("/")
    return bool(path and not re.match(
        r"^(?:search|find|categories|groups|explore|login|posts|reels|watch|share)(?:/|$)", path, re.I))


def _company_domain(email):
    domain = (email or "").casefold().partition("@")[2]
    return domain if domain and domain not in MAIL else ""


def _classify_hits(seed, hits, *, city_aliases: set[str] | None = None, expected_country: str = ""):
    """Separate ownership evidence from mentions, directory pages and namesakes."""
    strong, profiles, sites, unresolved = [], set(), {}, set()
    possible_roots = {}
    social = None
    listed = host(seed.url) if seed.url else ""
    if listed and not platform(listed) and not _non_profile_host(listed):
        sites[listed] = seed.url
    company = _company_domain(seed.email)
    name = _name(seed)
    cities = {c for c in ({_normal(seed.city)} | (city_aliases or set())) if c}
    for url, text in hits:
        if expected_country and _foreign_country_conflict(text, expected_country):
            continue
        domain = host(url)
        same = matched(seed, text, city_aliases=city_aliases, expected_country=expected_country)
        if not domain:
            if same:
                unresolved.add("invalid result")
            continue
        source = platform(domain)
        if domain in _PROFILE_PATHS and urlsplit(url).path.startswith(_PROFILE_PATHS[domain]):
            source = domain
        non_profile = _non_profile_host(domain)
        clean = urlsplit(url)._replace(query="", fragment="").geturl()
        if non_profile and not source:
            continue
        if source:
            if not same or not _profile_url(url) or len(clean) > 500:
                continue
            # Results for city-wide lists can mix contacts from several shops.
            if not _contains(_normal(text[:140]), name):
                continue
            if seed.phone and len({digits(c.value) for c in extract_phone_candidates(text)}) > 1:
                continue
            for linked in _DOMAINS.findall(text.lower()):
                linked = linked.removeprefix("www.")
                if not platform(linked) and not _non_profile_host(linked):
                    unresolved.add(linked)
            if non_profile:
                continue  # map aggregation or non-profile hosts cannot corroborate presence
            profiles.add(source.removeprefix("m."))
            path = urlsplit(url).path.strip("/")
            if (domain in SOCIAL and re.fullmatch(r"[\w.\-]{3,80}", path)
                    and path.lower() not in {"profile.php", "stories", "accounts", "pages"}):
                social = f"https://{domain}/{path}"
            strong.append((clean, text))
            continue

        branded = _branded(seed, domain)
        email_owned = domain == company or any(
            _company_domain(c.value) == domain for c in extract_email_candidates(text)
        )
        if not same:
            # Namesakes and unrelated third-party mentions carry no ownership weight.
            # A plausible brand homepage, company domain, or alternate trading-name
            # website sharing this exact branch's address/phone still prevents an
            # absence decision even when this snippet uses a different trading name.
            phones = {digits(c.value) for c in extract_phone_candidates(text)}
            other_phone = seed.phone and phones and digits(seed.phone) not in phones
            alt_branch_site = same_branch_alternate_trade_match(
                seed, text, street_fn=_street, contains_fn=_contains, domain=domain
            )
            if branded or domain == company or alt_branch_site or (
                not other_phone and _contains(_normal(text[:120]), name)
                and any(_contains(_normal(text), c) for c in cities)
                and urlsplit(url).path in ("", "/")
            ):
                unresolved.add(domain)
            continue
        if len(clean) > 500:
            unresolved.add(domain)
            continue
        root = urlsplit(clean).path in ("", "/")
        if domain == listed or branded or email_owned:
            sites.setdefault(domain, clean)
            strong.append((clean, text))
        elif root and _contains(_normal(text[:120]), name):
            possible_roots[domain] = (clean, text)
        elif not _LISTING_PATH.search(urlsplit(url).path):
            # Strong branch match on an unknown host could be an official
            # trading name. It cannot prove ownership or website absence.
            unresolved.add(domain)

    # A bare homepage with a branch mention warrants inspection only when
    # there is no better attribution. It never establishes ownership alone.
    if not sites and len(possible_roots) == 1:
        domain, (url, text) = next(iter(possible_roots.items()))
        sites[domain] = url
        strong.append((url, text))
    else:
        unresolved.update(possible_roots)
    return strong, profiles, sites, unresolved.difference(sites), social


def serious(html, url):
    return _check_static_serious_issues(html, url)


def target_slots(params) -> tuple[int, int]:
    """Return (new_website_slots, serious_issue_slots) for the requested mode and limit.

    Default discovery (``new_website``) targets 100% independently verified
    no-website businesses with zero mandatory existing-website quota.
    ``mixed`` remains optional and honors ``new_percent`` without forcing
    existing websites when ``new_percent`` is 100.
    """
    target = params["limit"]
    mode = params["mode"]
    if mode == "new_website":
        return target, 0
    if mode in ("redesign", "technical_fix"):
        return 0, target
    raw_percent = params.get("new_percent")
    percent = 90 if raw_percent is None else int(raw_percent)
    new = (target * percent + 50) // 100
    if mode == "mixed" and target >= 5 and 0 < percent < 100:
        new = min(target - 1, max(1, new))
    return new, target - new


def select(state, params):
    mode = params["mode"]
    new, issues = target_slots(params)
    groups = [[], []]
    for item in state["matches"]:
        if mode == "mixed" or item["kind"] == mode:
            groups[int(item["kind"] != "new_website")].append(item)
    for group in groups:
        group.sort(key=lambda item: (-bool(item["seed"]["phone"]) - bool(item["seed"]["email"])))
    return groups[0][:new] + groups[1][:issues]


async def qualify(seed, hits, fetch, *, city_aliases: set[str] | None = None, expected_country: str = ""):
    """Return a staged match or a rejection. Never publish from a snippet alone."""
    if seed.url_error or (seed.url and not host(seed.url)):
        return None, "Unsafe listing URL"
    if expected_country and seed.country and canonical_country(seed.country) != canonical_country(expected_country):
        return None, "Country mismatch"
    if not hits:
        return None, "No independent evidence"
    strong, profiles, sites, unresolved, social = _classify_hits(
        seed, hits, city_aliases=city_aliases, expected_country=expected_country
    )
    if not strong:
        return None, "Identity or location unverified"
    if len(sites) > 1:
        return None, "Multiple corroborated or listed sites"
    if not sites and unresolved:
        return None, "Possible website ownership unverified"
    # Active-business verification: detect closed, replaced, relocated, or stale
    # historical listings before qualifying. Uncertain status stays pending.
    activity = assess_business_activity(
        seed,
        strong,
        hits,
        profiles=profiles,
        street_fn=_street,
        contains_fn=_contains,
        name_fn=_name,
    )
    if activity.status != "active":
        return None, activity.reason
    email = seed.email if seed.email and extract_email_candidates(seed.email) else None
    effective_cc = expected_country or seed.country or ""
    phone = (
        seed.phone
        if len(set(digits(seed.phone))) > 1
        and 8 <= len(re.sub(r"\D", "", seed.phone or "")) <= 15
        and phone_matches_country(seed.phone, effective_cc)
        else None
    )
    texts = [text for link, text in strong if host(link) != "exa.ai"]
    emails = {c.value for text in texts for c in extract_email_candidates(text)
              if not platform(_company_domain(c.value))}
    phones = {
        digits(c.value): c.value
        for text in texts
        for c in extract_phone_candidates(text)
        if phone_matches_country(c.value, effective_cc)
    }
    # A third-party contact in a snippet must not become the business's
    # email domain. Require owner-domain agreement or repeated corroboration.
    corroborated = {candidate for candidate in emails
                    if _company_domain(candidate) in sites or
                    len({(platform(host(link)) or host(link)).removeprefix("m.") for link, text in strong
                         if candidate.lower() in text.lower()}) >= 2}
    if not email and len(corroborated) == 1:
        email = next(iter(corroborated))
    if not phone and len(phones) == 1:
        phone = next(iter(phones.values()))
    mail_domain = _company_domain(email)
    business_domains = {_company_domain(candidate) for candidate in emails
                        if candidate in corroborated or _branded(seed, _company_domain(candidate))}
    business_domains.add(mail_domain)
    business_domains.discard("")
    if business_domains and not sites:
        return None, "Unresolved business email domain"
    url = None
    if sites:
        domain, url = next(iter(sites.items()))
        domain_pattern = r"(?<![\w-])" + re.escape(domain) + r"(?![\w.-])"
        if not any(host(link) == domain or re.search(domain_pattern, text.lower()) for link, text in strong):
            return None, "Domain not independently corroborated"
        t_fetch = time.monotonic()
        page = await fetch(url)
        fetch_duration_s = time.monotonic() - t_fetch
        if (not page or page.partial or page.status not in {200, 404, 410}
                or (page.failure_kind and page.status == 200)):
            return None, "Site verification unavailable"
        reason = detect_parked_or_retired_site(url=url, final_url=page.final_url, http_status=page.status,
                                              html=page.html, visible_text=page.text)
        if reason and "suspended" not in reason.lower() and (page.success or page.status in (404, 410)):
            if domain != host(seed.url) and not _branded(seed, domain) and domain != mail_domain:
                return None, "Parked domain ownership unverified"
            if business_domains.difference({domain}):
                return None, "Unresolved business email domain"
            if unresolved:
                return None, "Unresolved website domain"
            kind, url = "new_website", None
        elif page.success and host(page.final_url or url) == domain and matched(
            seed, page.text or "", city_aliases=city_aliases, expected_country=expected_country
        ):
            if domain != host(seed.url) and not _branded(seed, domain) and domain != mail_domain:
                return None, "Website ownership unverified"
            kind, reason = await evaluate_serious_opportunities(
                page.html or "",
                page.final_url or url,
                page=page,
                fetch=fetch,
                fetch_duration_s=fetch_duration_s,
            )
            if not kind:
                return None, reason
            phone = phone or next(
                (c.value for c in extract_phone_candidates(page.html or "") if phone_matches_country(c.value, effective_cc)),
                None,
            )
            email = email or next((c.value for c in extract_email_candidates(page.html or "")), None)
        else:
            return None, "Website unavailable or identity uncertain"
    elif len(profiles) >= 2 or (social and seed.url and host(seed.url) == host(social)
                                and urlsplit(seed.url).path.strip("/") == urlsplit(social).path.strip("/")):
        kind = "new_website"
        reason = "Only social or directory presence corroborated"
    else:
        return None, "Insufficient independent profile evidence"
    if not (phone or email or social):
        return None, "No reliable contact"
    source = strong[0][0]
    checked = datetime.now(timezone.utc).isoformat()
    observations = [
        dict(field="website_assessment", value=reason, method="independent_search",
             verification_status="observed", source_url=link, observed_at=checked,
             content_hash=hashlib.sha256(text.encode()).hexdigest()) for link, text in strong
    ]
    for field, value, extractor in (("phone", phone, extract_phone_candidates), ("email", email, extract_email_candidates)):
        if value and value != getattr(seed, field):
            for entry, (_, text) in zip(observations, strong):
                if any(c.value == value for c in extractor(text)):
                    observations.append(dict(entry, field=field, value=value))
                    break
    if sites:
        observations.append(dict(field="website_assessment", value=reason, method="homepage_check",
                                 verification_status="observed", source_url=next(iter(sites.values())),
                                 observed_at=checked, content_hash=hashlib.sha256((page.html or "").encode()).hexdigest()))
    if social:
        entry = next(row for row in observations if host(row["source_url"]) == host(social)
                     and urlsplit(row["source_url"]).path.strip("/") == urlsplit(social).path.strip("/"))
        observations.append(dict(entry, field="facebook_url" if "facebook.com/" in social else "instagram_url",
                                 value=social, source_url=social))
    staged = replace(
        seed,
        url=url,
        phone=phone,
        email=email,
        country=seed.country or (canonical_country(expected_country).upper() if expected_country else seed.country),
        enrichment_status=kind,
        enrichment_source="independent_search",
        enrichment_last_checked_at=checked,
        verified_social=social,
        qualification_evidence=observations,
    )
    from src.website_status import website_status
    confidence = website_status({"website_url": url, "enrichment_status": kind}, observations)
    if confidence == "inconclusive":
        return None, "Website verification inconclusive"
    return dict(seed=asdict(staged), kind=kind, name=seed.business_name, reason=reason, source=source,
                website_confidence=confidence), ""


async def revalidate_prospect(
    seed: SeedRow,
    hits: list[tuple[str, str]],
    fetch,
    *,
    city_aliases: set[str] | None = None,
    expected_country: str = "",
) -> tuple[str, str, dict | None]:
    """Revalidate an existing persisted prospect using current qualification rules.

    Returns ``(status, reason, match_or_none)`` where status is one of
    ``"qualified"``, ``"pending_verification"``, or ``"confirmed_rejected"``.
    """
    match, reason = await qualify(
        seed, hits, fetch, city_aliases=city_aliases, expected_country=expected_country
    )
    if match is not None:
        return "qualified", match["reason"], match
    outcome = "pending_verification" if is_pending_verification(reason) else "confirmed_rejected"
    return outcome, reason, None

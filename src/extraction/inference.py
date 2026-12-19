"""Bounded HTML inference inside the existing parser subprocess."""
from __future__ import annotations

import re

PRICE = re.compile(r"(?:₹|INR\b|Rs\.?)\s*([0-9][0-9,]*(?:\.\d{1,2})?)", re.I)
SPEC = re.compile(r"\b(?:\d+\s*(?:GB|TB|inch)|Ryzen|Core\s+(?:Ultra|i?\d)|SSD|RAM|DDR[345]|Snapdragon|Celeron|M[1-5])\b", re.I)
EXCLUDE = re.compile(r"\b(?:sponsors?|sponsored|advertisement|contributors|navigation|related projects|projects using|support us|social media|our partners)\b", re.I)


def main_text(soup):
    """Preserve paragraph boundaries for evidence ranking and exact offsets."""
    for node in soup.select("script, style, noscript, nav, footer, aside, form, svg, button, [hidden], "
                            "[aria-hidden=true], [role=navigation], .advertisement, .sponsors, .sidebar"):
        node.decompose()
    root = soup.select_one("article.markdown-body, [itemprop=articleBody]") or soup.select_one("main, [role=main]") or soup
    lines = []
    if root.select_one("article.markdown-body") or "markdown-body" in root.get("class", []):
        about = soup.select_one('meta[property="og:description"]')
        if about:
            lines.append(about.get("content", "").split(" - ")[0])
        license_name = soup.find("span", string=re.compile(r"^\s*[\w.+-]+ license\s*$"))
        if license_name:
            lines.append(license_name.get_text(strip=True))
    skip_level = 0
    for node in root.find_all(["h1","h2","h3","h4","p","li","td","blockquote"], limit=2500):
        line = " ".join(node.stripped_strings)
        if node.name.startswith("h"):
            level = int(node.name[1])
            if skip_level and level > skip_level:
                continue
            skip_level = level if EXCLUDE.search(line) else 0
            continue
        if skip_level or node.find(["p","li","td"]) or node.find_parent(["pre","code"]):
            continue
        if len(line) >= 12 and not EXCLUDE.search(line):
            lines.append(line)
    if not lines and not root.find(["p", "li", "td", "h2", "h3"]):
        return root.get_text(" ", strip=True)
    return "\n".join(dict.fromkeys(" ".join(s.split()) for s in lines))


def first(node, selectors):
    for selector in selectors:
        found = node.select_one(selector)
        if found:
            return found.get_text(" ", strip=True)
    return ""


def projects(soup):
    for i, card in enumerate(soup.select(
            '[id*="project" i] article, #repositories article, .project-card, .portfolio-item, '
            '[class*="project-card" i], article:has(h3 a[href*="github.com/"])', limit=100)):
        name = first(card, ["h3", "h2", "h4", ".title"])
        link = card.select_one("h3 a[href], h2 a[href], a[href]")
        if not name or not link:
            continue
        tech = card.select(".tech, .technology, .badge, .stack li, [class*=tag]", limit=25)
        stack = " · ".join(dict.fromkeys(t.get_text(" ", strip=True) for t in tech))
        if not stack:
            stack = first(card, [".stack", ".technologies", ".tech-stack", ":scope > div:last-child:not(:has(h3))"])
        yield "column", f"project card[{i}]", dict(project=name, link=link["href"],
            technologies=stack, description=first(card, ["p", ".description"]))


def laptops(soup, url, ceiling):
    from src.contact.jsonld import _iter_objects, _loads
    for i, tag in enumerate(soup.find_all("script", type="application/ld+json", limit=50)):
        for j, obj in enumerate(_iter_objects(_loads(tag.string))):
            if obj.get("@type") != "Product":
                continue
            name = str(obj.get("name") or "")
            specs = str(obj.get("description") or name)
            if not SPEC.search(specs) or not re.search(r"laptop|notebook|macbook|chromebook", name+" "+specs, re.I):
                continue
            offers = obj.get("offers", [])
            for offer in (offers if isinstance(offers, list) else [offers])[:10]:
                if not isinstance(offer, dict) or offer.get("priceCurrency") != "INR":
                    continue
                try:
                    price = float(str(offer["price"]).replace(",", ""))
                except (KeyError, ValueError, TypeError):
                    continue
                if 0 < price <= ceiling and name:
                    yield "column", f"product JSON-LD[{i}/{j}]", dict(model=name, price_inr=price,
                        specifications=specs[:4096], source=offer.get("url") or obj.get("url") or url)
    # Some grids use one link around the entire card and generated class names.
    # Require a single current price and a specification list in that same link.
    variants = set()
    for i, link in enumerate(soup.select("a[href]:has(img[alt]):has(ul)", limit=100)):
        name = link.select_one("img[alt]")["alt"].strip()
        specs = " · ".join(li.get_text(" ", strip=True) for li in link.select("ul li", limit=12))
        if not SPEC.search(specs) or not re.search(r"\b(?:laptop|chromebook|macbook|notebook|operating system)\b", name+" "+specs, re.I):
            continue
        prices = []
        for text in link.find_all(string=PRICE, limit=10):
            if not PRICE.fullmatch(text.strip()) or text.find_parent(["s", "del", "strike"]):
                continue
            parent = text.parent
            if re.search("mrp|exchange|discount|emi|original|strike", " ".join(parent.get("class", [])), re.I):
                continue
            # Exchange rebates are adjacent to their own qualifying text.
            if re.search(r"\b(exchange|cashback|emi)\b", parent.parent.get_text(" ", strip=True), re.I):
                continue
            prices.append(float(PRICE.fullmatch(text.strip())[1].replace(",", "")))
        if name and len(set(prices)) == 1 and 0 < prices[0] <= ceiling:
            # Retailers sometimes list identical configurations under multiple seller URLs.
            model_id = re.search(r"\)\s+(?:renewed\s+)?([\w-]*\d[\w-]{2,})\b", name, re.I)
            identity = name[:model_id.end()] if model_id else name
            hardware = tuple(t.casefold() for t in specs.split(" · ") if SPEC.search(t))
            key = (identity.casefold(), hardware, prices[0])
            if key in variants:
                continue
            variants.add(key)
            yield "column", f"linked card[{i}]", dict(model=name, price_inr=prices[0],
                specifications=specs, source=link["href"])
    for i, node in enumerate(soup.select(
            ".product-card, .sm-product, .pd-lst-wrp, .product-item, [itemtype$='/Product'], "
            "article, li.product, a:has(.product-card-title), tr:has(td)", limit=300)):
        name = first(node, [".product-card-title", "[itemprop=name]", ".name", "h2", "h3", "td:first-child"])
        if not name or not re.search(r"laptop|notebook|macbook|chromebook|thinkpad|ideapad|vivobook|pavilion", name, re.I):
            continue
        link = node if node.name == "a" else node.select_one("h2 a[href], h3 a[href], a.name[href], a[href]")
        if not link or not link.get("href"):
            continue
        specs = first(node, ["table", ".features", ".specifications", "ul", "[itemprop=description]", "p"])
        if not SPEC.search(specs):
            specs = name if SPEC.search(name) else ""
        price_text = first(node, [".special-price", ".selling-price", ".price", "a:has(.rupee)"])
        prices = set(PRICE.findall(price_text or node.get_text(" ", strip=True)))
        if len(prices) != 1 or not specs:
            continue
        price = float(prices.pop().replace(",", ""))
        if 0 < price <= ceiling:
            yield "column", f"product card[{i}]", dict(model=name, price_inr=price,
                specifications=specs, source=link["href"])

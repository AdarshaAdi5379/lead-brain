"""Offline instruction compiler. All execution still passes compile_manual."""
from __future__ import annotations

import re
from typing import Literal

from pydantic import Field

from .contracts import AIOptions, Budget, Contract, ManualTask, Scope

Template = Literal["website", "products", "maps", "document", "research", "lead_finder"]
EXAMPLES = {
    "website": "Crawl https://example.org/ up to 5 pages",
    "products": "Extract products from https://example.org/catalog",
    "maps": "Discover cafes in Austin, US on maps",
    "document": "Extract text from https://example.org/report.pdf",
    "research": "Research solar panel efficiency",
    "lead_finder": "Find 10 dentists in Bengaluru, India without websites",
}


class Instruction(Contract):
    instruction: str = Field(min_length=1, max_length=1500, pattern=r"^[^\x00-\x1f]+$")
    template: Template | None = None
    scope: Scope = Field(default_factory=Scope)
    execution: Budget = Field(default_factory=Budget)
    ai: AIOptions = Field(default_factory=AIOptions)
    target_records: int | None = Field(default=None, ge=1, le=1000)


class Clarify(ValueError):
    pass


def field(name, kind, method, **options):
    return dict(name=name, type=kind, extractors=[dict(type=method, **options)])


def plan(body: Instruction) -> ManualTask:
    text = body.instruction.strip().rstrip(".?!")
    urls = list(dict.fromkeys(u.rstrip(".,;)") for u in re.findall(r"https?://[^\s<>]+", text, re.I)))
    words = re.sub(r"https?://[^\s<>]+", "", text, flags=re.I).strip()
    budget = body.execution.model_dump(exclude_none=True)
    pages = re.search(r"\b(?:up to |limit )?(\d+) pages?\b", words, re.I)
    if pages:
        budget["max_pages"] = min(int(pages[1]), budget.get("max_pages", 10000))
        words = words.replace(pages[0], "").strip()
    requested = re.search(r"\b(?:using|from|with|find) (\d+) (?:distinct |different )?sources?\b", words, re.I)
    if requested:
        words = words.replace(requested[0], "").strip()
    intent = body.template
    laptop = re.search(r"\blaptops?\b", words, re.I)
    price = re.search(r"(?:under|below|less than)\s*(?:₹|INR|Rs\.?)\s*([\d,]+)", words, re.I)
    quantity = re.search(r"\b(\d+|five|ten)\s+(?:active\s+)?(?:open[- ]source|laptops?|products?)\b", words, re.I)
    count_hint = 0
    if quantity:
        value = quantity[1].lower()
        count_hint = int(value) if value.isdigit() else {"five": 5, "ten": 10}[value]
    projects = bool(urls and re.search(r"\bprojects?\b", words, re.I) and re.search(r"extract|technolog", words, re.I))
    if not intent and projects:
        intent = "document"
    if not intent and laptop:
        intent = "products"
    if not intent:
        if re.match(r"(research|investigate|compare|study)\b", words, re.I):
            intent = "research"
        elif re.match(r"(crawl|spider|mirror)\b", words, re.I):
            intent = "website"
        elif re.search(r"\b(?:lead finder|leads?|prospects?)\b", words, re.I) and not urls:
            intent = "lead_finder"
        elif re.search(r"\bmaps?\b", words, re.I):
            intent = "maps"
        elif re.search(r"\b(products?|catalog|prices?)\b", words, re.I):
            intent = "products"
        elif re.search(r"\b(pdf|documents?|extract text|articles?)\b", words, re.I):
            intent = "document"
        elif re.search(r"\b(crawl|spider|mirror)\b", words, re.I):
            intent = "website"
        elif re.search(r"\b(leads?|businesses|without (?:standalone |independent )?(?:a )?websites?|prospects?)\b", words, re.I) or (
                re.match(r"find .+ in .+", words, re.I) and not urls):
            intent = "lead_finder"
        else:
            raise Clarify("Choose a template and specify a topic, public URL or business and city.")
    sources = [dict(type="url", url=url) for url in urls]
    options = dict(version=1, scope=body.scope, execution=budget, ai=body.ai, sources=sources)
    target = body.target_records
    if intent in ("maps", "lead_finder"):
        if urls:
            raise Clarify("Specify a business category and city without URLs.")
        words = re.sub(r"^(?:find|discover|search for|get|list|map|lead finder)\s+", "", words, flags=re.I)
        words = re.sub(r"^(?:leads? for|on maps)\s+", "", words, flags=re.I)
        words = re.sub(r"\s+(?:without (?:a )?websites?|on (?:the )?maps?)$", "", words, flags=re.I)
        words = re.sub(r"\s+without (?:standalone |independent )?websites?\b.*$", "", words, flags=re.I)
        words = re.sub(r"\b(?:independently verified|verified|active)\s+(?=.*(?:dental clinics?|dentists?))", "", words, flags=re.I)
        city_first = re.fullmatch(r"(\d+)\s+(?:active )?([\w-]+)\s+dental clinics?", words, re.I)
        if city_first:
            country_hint = ", India" if city_first[2].lower() in {"bengaluru","bangalore"} else ""
            words = f"{city_first[1]} dentists in {city_first[2]}{country_hint}"
        match = re.fullmatch(r"(?:(\d+) )?(.+?)(?: leads?)? in ([^,]+)(?:,\s*(.+))?", words, re.I)
        if not match or match[3].lower() in {"my city", "my area", "town"} or (intent == "maps" and not match[4]):
            raise Clarify("Specify category, city and country, for example cafes in Austin, US.")
        count, category, city, country = match.groups()
        lead = intent == "lead_finder"
        if re.fullmatch(r"(active )?dental clinics?", category, re.I):
            category = "dentists"
        source = dict(type="business" if lead else "maps", category=category, location=city, country=country)
        options.update(type=intent if lead else "crawl", sources=[source], outputs=["leads" if lead else "raw"])
        target = target or (int(count) if count else 10)
    elif intent == "research":
        topic = re.sub(r"^(research|investigate|compare|study)\s*", "", words, flags=re.I)
        topic = re.sub(r"\s+(using|from|at|on)$", "", topic, flags=re.I).strip()
        if not topic or topic.lower() in {"it", "this", "that", "something", "everything"}:
            raise Clarify("What topic or question should the sources address?")
        query = topic
        if re.search(r"open[- ]source", topic, re.I) and re.search(r"crawl|scrap", topic, re.I):
            query = "open source web crawler scraping framework github repositories"
            if not sources and "max_depth" not in body.scope.model_fields_set:
                options["scope"] = body.scope.model_copy(update={"max_depth": 1})
        options.update(type="research", objective=topic, outputs=["report", "json"],
                       sources=sources or [dict(type="search", query=query)])
        target = target or count_hint or (int(requested[1]) if requested else len(urls) if urls else 3)
    elif projects and intent == "document":
        options.update(type="extract", outputs=["json", "csv"], extraction=dict(
            name="Projects", rows="auto", identity=["link"], fields=[
                dict(name=k, type="url" if k == "link" else "text", required=k in ("project","link"))
                for k in ("project","technologies","description","link")]))
        target = target or 100
        budget.setdefault("max_pages", len(urls))
    elif intent == "products" and laptop and price:
        ceiling = int(price[1].replace(",", ""))
        if ceiling <= 0:
            raise ValueError("Invalid price ceiling")
        target = target or count_hint or 10
        options.update(type="extract", outputs=["csv","json"],
            sources=sources or [dict(type="search", query=f"laptops under Rs {ceiling} India prices specifications")],
            extraction=dict(name="Laptops (INR)", identity=["model"], fields=[
                dict(name="model",type="text",required=True),
                dict(name="price_inr",type="currency",minimum=1,maximum=ceiling-0.01,required=True),
                dict(name="specifications",type="text",required=True),
                dict(name="source",type="url",required=True)]))
        budget.setdefault("max_pages", len(urls) or min(target*2, 20))
    else:
        if not urls:
            raise Clarify("Which public HTTP or HTTPS URL should be used?")
        if intent == "website":
            options.update(type="crawl", outputs=["raw"])
            if budget.get("max_pages", 1) > len(urls) and "max_depth" not in body.scope.model_fields_set:
                options["scope"] = body.scope.model_copy(update={"max_depth": 1})
            target = target or budget.get("max_pages", len(urls))
        else:
            source = field("source", "url", "source_url")
            if intent == "products":
                schema = dict(name="Products", rows="jsonld", row_path="Product", fields=[
                    dict(name="name", type="string", required=True), dict(name="sku", type="string"),
                    field("price", "currency", "jsonld", path="offers.price"), source])
            else:
                schema = dict(name="Documents", fields=[
                    dict(field("text", "text", "text"), required=True, max_length=16000), source])
            options.update(type="extract", extraction=schema, outputs=["json", "csv"])
            target = target or (100 if intent == "products" else 20)
            budget.setdefault("max_pages", len(urls))
    options["completion"] = dict(target_records=target, on_shortfall=(
        "finish_partial" if not laptop and intent in ("products", "document") and body.target_records is None else "ask_user"))
    return ManualTask.model_validate(options)

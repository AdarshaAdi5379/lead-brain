"""Deterministic extraction in a short-lived process with no application secrets."""
from __future__ import annotations

import csv
import datetime as dt
import io
import itertools
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urljoin


def parse_document(schema, document, body, remaining=12):
    if len(body) > 4_000_000:
        raise ValueError("Document size limit")
    header = [schema.model_dump(), document["media_type"], document["final_url"]]
    result = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve())],
                            input=json.dumps(header).encode() + b"\n" + body,
                            env={"PATH": os.defpath}, timeout=min(remaining, 12), stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, check=True)
    records = json.loads(result.stdout)
    payload = json.dumps(records, ensure_ascii=False).encode()
    if b"\\u0000" in payload:
        raise ValueError("Invalid NUL in document")
    return records


def typed(field, value, url):
    from src.net.url_guard import validate_public_http_url
    kind = field["type"]
    if kind in ("array", "object"):
        if not isinstance(value, list if kind == "array" else dict):
            raise ValueError
        if len(json.dumps(value, allow_nan=False)) > field["max_length"]:
            raise ValueError
        return value
    if isinstance(value, (list, dict)) or value is None:
        raise ValueError
    raw = str(value).strip()
    if not raw or len(raw) > field["max_length"]:
        raise ValueError
    if kind in ("integer", "number", "currency"):
        if kind == "currency":
            raw = raw.lstrip("$£€₹ ").strip()
        if "_" in raw:
            raise ValueError
        if re.fullmatch(r"[-+]?\d{1,3}(,\d{3})+(\.\d+)?", raw):
            raw = raw.replace(",", "")
        number = int(raw) if kind == "integer" else float(raw)
        if not math.isfinite(number) or (field["minimum"] is not None and number < field["minimum"]) or (
                field["maximum"] is not None and number > field["maximum"]):
            raise ValueError
        return number
    if kind == "boolean":
        return {"true": True, "false": False, "1": True, "0": False, "yes": True, "no": False}[raw.lower()]
    if kind == "date":
        return dt.date.fromisoformat(raw).isoformat()
    if kind == "datetime":
        if not re.search(r"[Tt ]\d{2}", raw):
            raise ValueError
        return dt.datetime.fromisoformat(raw).isoformat()
    if kind == "url":
        return validate_public_http_url(urljoin(url, raw), resolve_dns=False)
    if kind == "email" and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", raw):
        raise ValueError
    if kind == "phone" and not (re.fullmatch(r"\+?[\d ().-]+", raw) and 7 <= sum(c.isdigit() for c in raw) <= 15):
        raise ValueError
    if kind == "enum" and raw not in field["choices"]:
        raise ValueError
    return raw


def path_value(obj, path):
    if path in ("", "$"):
        return obj
    for key in path.removeprefix("$.").split("."):
        if isinstance(obj, dict):
            obj = obj.get(key)
        elif isinstance(obj, list) and key.isdigit() and int(key) < len(obj):
            obj = obj[int(key)]
        else:
            return None
    return obj


def pdf_pages(body):
    try:
        from pypdf import PdfReader
    except ImportError:
        result = subprocess.run(["pdftotext", "-f", "1", "-l", "20", "-enc", "UTF-8", "-", "-"],
                                input=body, stdout=subprocess.PIPE, timeout=6, check=True)
        return result.stdout.decode("utf8", "replace").split("\f")[:20]
    reader = PdfReader(io.BytesIO(body))
    if reader.is_encrypted:
        raise ValueError("Encrypted PDF")
    return [(page.extract_text() or "")[:64000] for page in itertools.islice(reader.pages, 20)]


def rows(schema, mime, body, url=''):
    from bs4 import BeautifulSoup
    from lxml import etree, html
    from src.contact.jsonld import _iter_objects, _loads
    mode, path = schema["rows"], schema["row_path"]
    if mime == "application/pdf":
        for page, value in enumerate(pdf_pages(body), 1):
            if value.strip():
                yield "text", f"page:{page}", value[:64000]
        return
    if mime == "application/ld+json" or (mime == "application/json" and mode == "jsonld"):
        for i, obj in enumerate(_iter_objects(json.loads(body))):
            types = obj.get("@type", [])
            if types and (not path or path in (types if isinstance(types, list) else [types])):
                yield "jsonld", f"object:{i}", (obj, None)
        return
    if mime == "application/json":
        data = path_value(json.loads(body), path or "$")
        for i, obj in enumerate(data if isinstance(data, list) else [data]):
            if obj is not None:
                yield "json", f"{path or '$'}[{i}]", obj
        return
    if mime == "text/csv":
        reader = csv.DictReader(io.StringIO(body.decode("utf-8-sig")))
        if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError("Ambiguous CSV headers")
        for i, obj in enumerate(reader, 2):
            if None in obj:
                raise ValueError("Extra CSV column")
            yield "column", f"line:{i}", obj
        return
    if mime.startswith("text/") and mime not in {"text/html", "text/xml"}:
        yield "text", "document", body.decode("utf-8-sig", "replace")[:64000]
        return
    if mime.endswith("xml") and mime != "application/xhtml+xml":
        root = etree.fromstring(body, parser=etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True))
        if root.getroottree().docinfo.doctype:
            raise ValueError("XML DTD unsupported")
        for i, node in enumerate(root.xpath(path or ".", regexp=False)):
            yield "xpath", f"{path or '.'}[{i}]", node
        return
    soup = BeautifulSoup(body, "lxml")
    if mode == "auto":
        from src.extraction.inference import main_text, projects, laptops
        fields = {field["name"]: field for field in schema["fields"]}
        if set(fields) == {"passage", "source"} and schema["name"] == "Research evidence":
            yield "text", "main content", main_text(soup)
            return
        if not any(f["extractors"] for f in fields.values()):
            if set(fields) == {"model", "price_inr", "specifications", "source"}:
                yield from laptops(soup, url, fields["price_inr"]["maximum"] or float("inf"))
                return
            if set(fields) == {"project", "technologies", "description", "link"}:
                yield from projects(soup)
                return
    if mode == "json":
        return
    if mode == "auto" and any(r["type"] == "jsonld" for f in schema["fields"] for r in f["extractors"]):
        mode = "jsonld"
    if mode == "jsonld":
        for i, tag in enumerate(soup.find_all("script", type="application/ld+json", limit=50)):
            for j, obj in enumerate(_iter_objects(_loads(tag.string))):
                types = obj.get("@type", [])
                if (path and path in (types if isinstance(types, list) else [types])) or (not path and types):
                    yield "jsonld", f"script:{i}/object:{j}", (obj, soup)
    elif mode == "table":
        for i, table in enumerate(soup.select(path or "table", limit=20)):
            tr = table.find_all("tr", limit=501)
            if not tr:
                continue
            keys = [c.get_text(" ", strip=True) for c in tr[0].find_all(["td", "th"])]
            if len(set(keys)) != len(keys):
                raise ValueError("Ambiguous headers")
            for j, line in enumerate(tr[1:], 1):
                cells = [c.get_text(" ", strip=True) for c in line.find_all(["td", "th"])]
                yield "column", f"table:{i}/row:{j}", dict(zip(keys, cells))
    elif mode == "css":
        for i, node in enumerate(soup.select(path, limit=500)):
            yield "css", f"{path}[{i}]", node
    elif mode == "xpath":
        for i, node in enumerate(html.fromstring(str(soup)).xpath(path, regexp=False)):
            yield "xpath", f"{path}[{i}]", node
    else:
        yield "metadata", "document", soup


def candidates(node, kind, field, rule):
    from lxml import etree, html
    from bs4 import BeautifulSoup
    method = rule["type"]
    path = rule.get("path") or field["name"]
    selector = rule.get("selector")
    if kind == "jsonld":
        node = node[0] if method in ("jsonld", "json") else node[1]
        if node is None:
            return
    if method == "jsonld" and kind != "jsonld":
        return
    if method == "column":
        if isinstance(node, dict):
            yield node.get(path)
    elif method in ("json", "jsonld"):
        if kind in {"json", "jsonld"}:
            yield path_value(node, path)
    elif isinstance(node, (list, dict, float, int)) or (isinstance(node, str) and method != "text"):
        return
    elif method == "text":
        text = node if isinstance(node, str) else (
            " ".join(node.itertext()) if isinstance(node, etree._Element) else node.get_text(" ", strip=True))
        text = text[:64000]
        if rule.get("path"):
            _, found, text = text.partition(path)
            if not found or not text.strip():
                return
            text = text.strip().splitlines()[0]
        yield text.strip()[:field["max_length"]]
    elif method == "xpath":
        root = node if isinstance(node, etree._Element) else html.fromstring(str(node))
        values = root.xpath(selector or path, regexp=False)
        for v in (values if isinstance(values, list) else [values]):
            yield " ".join(v.itertext()) if isinstance(v, etree._Element) else v
    else:
        if isinstance(node, etree._Element):
            node = BeautifulSoup(etree.tostring(node), "lxml")
        if method == "metadata":
            if path == "title" and node.title:
                yield node.title.get_text(strip=True)
            for tag in node.find_all("meta", limit=200):
                if path in (tag.get("name"), tag.get("property"), tag.get("itemprop")):
                    yield tag.get("content")
        elif method == "css":
            for tag in node.select(selector or path, limit=8):
                yield tag.get(rule["attribute"]) if rule.get("attribute") else tag.get_text(" ", strip=True)


def extract(schema, mime, url, body):
    results, size = [], 0
    for kind, position, node in itertools.islice(rows(schema, mime, body, url), 500):
        data, evidence, issues = {}, {}, {}
        for field in schema["fields"]:
            name = field["name"]
            observations, invalid = [], []
            for rule in field["extractors"] or [{"type": kind}]:
                values = [url] if rule["type"] == "source_url" else candidates(node, kind, field, rule)
                for value in itertools.islice(values, 8):
                    if value is None or value == "":
                        continue
                    location = dict(method=rule["type"], locator=rule.get("selector") or rule.get("path") or name,
                                    attribute=rule.get("attribute"), row=position)
                    try:
                        normalized = typed(field, value, url)
                    except (KeyError, ValueError, TypeError, OverflowError):
                        invalid.append(dict(location, value=None, issue="invalid", excerpt=str(value)[:160]))
                        continue
                    observations.append(dict(location, value=normalized))
            if observations:
                evidence[name] = observations
                data[name] = observations[0]["value"]
                if any(o["value"] != data[name] for o in observations):
                    data[name], issues[name] = None, "conflicting"
            else:
                data[name] = None
                issues[name] = "invalid" if invalid else "missing"
                evidence[name] = invalid[:2] or [dict(method=kind, row=position, locator=name,
                                                     attribute=None, value=None, issue="missing")]
        record = dict(data=data, evidence=evidence, issues=issues)
        size += len(json.dumps(record, allow_nan=False))
        if size > 2_000_000 or len(json.dumps(record)) > 100_000:
            raise ValueError("Parser output limit")
        results.append(record)
    return results


if __name__ == "__main__":
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (7, 8))
    resource.setrlimit(resource.RLIMIT_AS, (384 << 20, 384 << 20))
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    schema, mime, url = json.loads(sys.stdin.buffer.readline())
    print(json.dumps(extract(schema, mime, url, sys.stdin.buffer.read(4_000_001)), allow_nan=False))

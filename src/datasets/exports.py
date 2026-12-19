"""Stream attachment formats without writing a second copy of a dataset."""
from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
import zipfile

from src.datasets.repository import original
from src.services.export_service import sanitize_csv_cell


def cell(value):
    if isinstance(value, (list, dict)):
        return json.dumps(value, sort_keys=True)
    if isinstance(value, str):
        prefix = unicodedata.normalize("NFKC", re.sub(r"[\s\x00-\x1f\u200b\ufeff]", "", value))
        if prefix.startswith(("=", "@", "+", "-")):
            return "'" + value
    return sanitize_csv_cell(value)


def line(values):
    buffer = io.StringIO(newline="")
    csv.writer(buffer, quoting=csv.QUOTE_ALL).writerow(map(cell, values))
    return buffer.getvalue()


def md(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)
    # Entity-encode markup delimiters, including links and table boundaries.
    return "".join(c if c.isalnum() or c == " " else f"&#{ord(c)};" for c in " ".join(raw.splitlines()))


def render(fmt, fields, rows, sources, version):
    if fmt == "csv":
        yield line(fields)
    elif fmt == "json":
        yield "["
    elif fmt == "markdown":
        yield "| " + " | ".join(map(md, fields)) + " |\n|" + " --- |" * len(fields) + "\n"
    elif fmt == "report":
        yield f"# Dataset version {version}\n\n"
        for src in sources:
            yield (f"* Document {src['item_id']} ({src['status']}) {md(src['final_url'])} "
                   f"Original SHA256 {src['content_hash']}\n")
    count = valid = 0
    for row in rows:
        data = row["data"]
        if fmt == "csv":
            yield line(data[f] for f in fields)
        elif fmt in ("json", "jsonl"):
            yield ("," if count and fmt == "json" else "") + json.dumps(row, sort_keys=True) + "\n"
        elif fmt == "markdown":
            yield "| " + " | ".join(md(data[f]) if data[f] is not None else "" for f in fields) + " |\n"
        else:
            yield f"\n## Record {row['id']} ({row['status']})\n\n"
            for f in fields:
                value = row["issues"].get(f, data[f])
                yield f"* {md(f)} — {md(value)}\n"
                for obs in row["evidence"].get(f, []):
                    yield (f"  * Document {obs['document_id']} {obs.get('representation', 'original')} "
                           f"{obs.get('sha256', '')} {md(obs['row'])} "
                           f"{obs['method']} {md(obs['locator'])} {md(obs['attribute'] or '')} "
                           f"— {md(obs.get('excerpt', obs['value']))}\n")
        count += 1
        valid += row["status"] == "valid"
    if fmt == "json":
        yield "]"
    elif fmt == "report":
        yield f"\n{count} records, {valid} valid, {count-valid} incomplete.\n"


class ZipSink:
    def __init__(self):
        self.buffer = bytearray()

    def write(self, data):
        self.buffer.extend(data)
        return len(data)

    def flush(self):
        pass

    def drain(self):
        chunk = bytes(self.buffer)
        self.buffer.clear()
        return chunk


def archive(store, ws, docs):
    sink = ZipSink()
    with zipfile.ZipFile(sink, "w") as output:
        for doc in docs:
            output.writestr(zipfile.ZipInfo(f"document_{doc['item_id']}.bin"), original(store, ws, doc))
            yield sink.drain()
        manifest = [{k: v for k, v in doc.items() if k != "artifact_key"} for doc in docs]
        output.writestr(zipfile.ZipInfo("manifest.json"), json.dumps(manifest, default=str, sort_keys=True))
    yield sink.drain()


def research_report(info, rows, docs):
    from urllib.parse import quote
    sources = {doc["item_id"]: doc for doc in docs}
    yield f"# Research evidence for {md(info['objective'])}\n\n"
    if info.get("conflicts"):
        yield "Sources disagree on numeric values. The passages below remain unresolved.\n\n"
    if info.get("gap"):
        yield f"Additional sources needed to meet the target: {int(info['gap'])}.\n\n"
    yield "| Source | Relevant evidence | License shown |\n| --- | --- | --- |\n"
    for row in rows:
        if row["status"] != "valid":
            continue
        verified = []
        for obs in row["evidence"].get("passage", []):
            doc = sources.get(obs["document_id"])
            if not doc or not obs.get("value") or doc["final_url"] != row["data"]["source"]:
                continue
            digest = (doc["rendered"] or doc)["content_hash"]
            if obs["sha256"] != digest:
                continue
            url = quote(doc["final_url"], safe=":/?&=%#;,+@")
            verified.append(obs)
        if not verified:
            continue
        doc = sources[verified[0]["document_id"]]
        label = doc["final_url"].split("://", 1)[-1].rstrip("/")
        license_label = next((o["value"] for o in verified if o["value"].endswith(" license")), "Unspecified")
        quotes = [o for o in verified if o["value"] != license_label][:2]
        if quotes:
            evidence = "<br>".join(md(o["value"]) for o in quotes)
            yield (f"| [{md(label)}]({url}) | {evidence} | {md(license_label)} "
                   f"<!-- Source {doc['item_id']} SHA256 {digest} --> |\n")

"""Writes run inside the acquisition lease and checkpoint transaction."""
from __future__ import annotations

import hashlib
import json

from sqlalchemy import text


def initialize(db, ids, state, schema):
    if "dataset_id" in state:
        return
    params = dict(ids, dataset=schema.dataset_id or ids["job"], schema=schema.model_dump_json())
    if not schema.dataset_id:
        db.execute(text("INSERT INTO datasets(workspace_id,id) VALUES (:ws,:dataset)"), params)
    version = db.execute(text("""
        UPDATE datasets SET latest=latest+1 WHERE workspace_id=:ws AND id=:dataset RETURNING latest
    """), params).scalar_one()
    db.execute(text("""
        INSERT INTO dataset_versions(workspace_id,dataset_id,version,job_id,schema_json)
        VALUES (:ws,:dataset,:version,:job,CAST(:schema AS jsonb))
    """), dict(params, version=version))
    state.update(dataset_id=str(params["dataset"]), version=version, records=0, valid=0, parse_failures=0)


def pending(db, ids, origin):
    return db.execute(text("""
        SELECT d.* FROM documents d WHERE d.workspace_id=:ws AND d.job_id=:origin
        AND d.status='retrieved' AND NOT EXISTS (
            SELECT FROM dataset_documents p WHERE p.workspace_id=:ws AND p.job_id=:job AND p.item_id=d.item_id)
        ORDER BY d.item_id LIMIT 1
    """), dict(ids, origin=origin)).mappings().first()


def original(store, ws, doc):
    digest = doc["content_hash"]
    expected = f"workspaces/{ws}/documents/{doc['job_id']}/{digest}.bin"
    if doc["artifact_key"] != expected or not 0 < doc["size_bytes"] <= 4_000_000:
        raise ValueError("Invalid document reference")
    body = store.read_bytes(expected)
    if len(body) != doc["size_bytes"] or hashlib.sha256(body).hexdigest() != digest:
        raise ValueError("Document integrity failure")
    return body


def extraction_input(doc):
    rendered = doc["freshness"].get("rendered")
    return dict(doc, **rendered) if rendered else doc


def record_key(schema, record):
    data = record["data"]
    if schema.identity and all(data[k] is not None for k in schema.identity):
        data = {k: data[k] for k in schema.identity}
    elif not any(v is not None for v in data.values()):
        data = record["evidence"]
    elif any(issue != "missing" for issue in record["issues"].values()):
        data = [data, record["issues"]]
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def merge(old, new):
    for name, value in new["data"].items():
        evidence = old["evidence"].setdefault(name, [])
        issue = new["issues"].get(name)
        if old["issues"].get(name) == "conflicting":
            continue
        if issue == "conflicting" or (value is not None and old["data"][name] not in (None, value)):
            old["issues"][name] = "conflicting"
            old["data"][name] = None
            candidates = evidence + new["evidence"][name]
            # Keep a witness for each side even if many duplicates arrived first.
            first = next(o for o in candidates if o["value"] is not None)
            second = next(o for o in candidates if o["value"] is not None and o["value"] != first["value"])
            evidence[:] = [first, second]
        elif value is not None:
            if old["data"][name] is None:
                evidence.clear()
            old["data"][name] = value
            old["issues"].pop(name, None)
            evidence.extend(new["evidence"][name][:max(0, 8-len(evidence))])
        elif issue == "invalid" and old["data"][name] is None:
            old["issues"][name] = issue
            evidence[:] = new["evidence"][name]


def save(db, ids, state, spec, doc, records):
    db.execute(text("""
        INSERT INTO dataset_documents(workspace_id,job_id,item_id,status)
        VALUES (:ws,:job,:item,:status)
    """), dict(ids, item=doc["item_id"], status="failed" if records is None else "parsed" if records else "empty"))
    if records is None:
        state["parse_failures"] += 1
        return
    schema = spec.extraction
    required = {f.name for f in schema.fields if f.required} | set(schema.identity)
    for record in records:
        for observations in record["evidence"].values():
            for obs in observations:
                obs["document_id"] = doc["item_id"]
                obs["representation"] = "rendered" if doc["freshness"].get("rendered") else "original"
                obs["sha256"] = extraction_input(doc)["content_hash"]
        params = dict(ids, key=record_key(schema, record))
        old = db.execute(text("""
            SELECT data,issues,evidence,status FROM dataset_records
            WHERE workspace_id=:ws AND job_id=:job AND record_key=:key
        """), params).mappings().first()
        if old:
            merge(old, record)
            record = old
            state["valid"] -= int(old["status"] == "valid")
        elif state["valid"] >= spec.completion.target_records or state["records"] >= 1000:
            continue
        else:
            state["records"] += 1
        if "conflicting" in record["issues"].values():
            state["conflicts"] = True
        valid = any(v is not None for v in record["data"].values()) and all(
            issue == "missing" and name not in required for name, issue in record["issues"].items())
        state["valid"] += int(valid)
        params.update({k: json.dumps(record[k]) for k in ("data", "issues", "evidence")})
        db.execute(text("""
            INSERT INTO dataset_records(workspace_id,job_id,record_key,data,issues,evidence,status)
            VALUES (:ws,:job,:key,CAST(:data AS jsonb),CAST(:issues AS jsonb),CAST(:evidence AS jsonb),:status)
            ON CONFLICT (workspace_id,job_id,record_key) DO UPDATE SET
            data=excluded.data, issues=excluded.issues, evidence=excluded.evidence, status=excluded.status
        """), dict(params, status="valid" if valid else "incomplete"))

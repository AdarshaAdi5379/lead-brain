"""Read-only evidence checks for completed fixture.test extraction jobs in the test worker."""
from __future__ import annotations

from hashlib import sha256
import os
from pathlib import Path

from sqlalchemy import create_engine, text


def audit(db):
    rows = db.execute(text("""
        SELECT id, workspace_id, task_spec, params_json, total_items, processed_items, failed_items
        FROM jobs WHERE job_type='acquire_documents' AND status='completed'
          AND task_spec->>'type'='extract' AND task_spec#>>'{sources,0,url}' LIKE 'http://fixture.test/%'
        ORDER BY created_at
    """)).mappings().all()
    assert rows
    for row in rows:
        keys = {"ws": row.workspace_id, "job": row.id}

        def records(table):
            return db.execute(text(f"SELECT * FROM {table} WHERE workspace_id=:ws AND job_id=:job"),
                              keys).mappings().all()

        spec = row.task_spec
        state = row.params_json["_acquisition"]
        docs = records("documents")
        frontier = records("crawl_frontier")
        items = records("dataset_records")
        assert len(records("dataset_versions")) == 1
        assert spec["ai"]["mode"] == "disabled"
        assert len(frontier) == len({f.url for f in frontier})
        assert all(0 < f.attempts <= 3 and f.status != "pending" for f in frontier)
        assert len(docs) == len({d.item_id for d in docs}) == row.processed_items <= row.total_items
        assert len(items) == len({i.data["source"] for i in items}) == state["valid"] == state["records"]
        assert len(items) == row.processed_items - row.failed_items == len(records("dataset_documents"))
        byte_cap = spec["execution"]["max_download_bytes"]
        spent = byte_cap - state["remaining"]
        assert sum(d.size_bytes for d in docs) <= spent <= byte_cap
        sources = {d.final_url: d for d in docs if d.status == "retrieved"}
        assert len(sources) == len(items)
        for item in items:
            doc = sources[item.data["source"]]
            assert item.status == "valid" and doc.engine == "browser"
            assert f'Verified fixture {doc.final_url.split("slow")[-1]} Public local' in item.data["text"]
            rendered = doc.freshness["rendered"]
            for rep in (doc, rendered):
                key = rep["artifact_key"]
                assert key.startswith(f"workspaces/{row.workspace_id}/documents/{row.id}/")
                body = (Path(os.environ["ARTIFACT_LOCAL_DIR"]) / key).read_bytes()
                assert len(body) == rep["size_bytes"] and sha256(body).hexdigest() == rep["content_hash"]
            assert item.evidence["text"]
            for observations in item.evidence.values():
                for e in observations:
                    assert e["document_id"] == doc.item_id and e["representation"] == "rendered"
                    assert e["sha256"] == rendered["content_hash"]
        print(str(row.id)[:8], "documents", len(docs), "valid", len(items), "charged", spent,
              "attempts", [f.attempts for f in frontier])


if __name__ == "__main__":
    engine = create_engine(os.environ["DATABASE_URL"])
    with engine.connect() as connection:
        connection.execute(text("SET TRANSACTION READ ONLY"))
        audit(connection)

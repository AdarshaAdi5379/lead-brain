"use client";
import { useState } from "react";
import Link from "next/link";
import {
  Page,
  Row,
  useData,
  useParam,
  endpoint,
  datasetUrl,
  taskUrl,
  date,
} from "../platform";

export default function Datasets() {
  const id = useParam("id"),
    v = Number(useParam("version"));
  const [q, set] = useState(""),
    [term, search] = useState("");
  const list = useData<Row[]>(id ? "" : "/datasets?limit=100");
  const matches = useData<Row[]>(
    term ? "/search/content?q=" + encodeURIComponent(term) : "",
  );
  if (id && v) return <Table key={id + ":" + v} id={id} v={v} />;
  return (
    <Page title="Datasets" error={list.error || matches.error}>
      <form
        className="line"
        onSubmit={(e) => {
          e.preventDefault();
          search(q.trim());
        }}
      >
        <input
          aria-label="Search content"
          style={{ flex: 1 }}
          placeholder="Search documents and records"
          value={q}
          onChange={(e) => set(e.target.value)}
        />
        <button>Search</button>
        {term && (
          <button
            type="button"
            onClick={() => {
              set("");
              search("");
            }}
          >
            Clear
          </button>
        )}
      </form>
      {term ? (
        <div className="panel list">
          {matches.data?.map((r) => (
            <Link
              className="line"
              key={r.kind + r.id}
              href={
                r.dataset_id
                  ? datasetUrl(r.dataset_id, r.version)
                  : taskUrl(r.job_id)
              }
            >
              <div>
                {r.title || r.url}
                <small>
                  {r.kind} #{r.id}
                </small>
              </div>
            </Link>
          ))}
          {matches.data?.length === 0 && <p className="p-4">No matches</p>}
        </div>
      ) : list.data?.length === 0 ? (
        <p>Extract records from a document or website to create a dataset.</p>
      ) : (
        <div className="panel list">
          {list.data?.map((d) => (
            <Link className="line" key={d.id} href={datasetUrl(d.id, d.latest)}>
              <div className="flex-1">
                {d.name}
                <small>
                  {date(d.created_at)} · {d.id.slice(0, 8)}
                </small>
              </div>
              Version {d.latest}
            </Link>
          ))}
        </div>
      )}
    </Page>
  );
}
function Table({ id, v }: { id: string; v: number }) {
  const [status, filter] = useState(""),
    [field, select] = useState(""),
    [value, set] = useState(""),
    [query, apply] = useState(""),
    [offset, page] = useState(0);
  const base = "/datasets/" + encodeURIComponent(id);
  const versions = useData<Row[]>(base + "?limit=100");
  const info = versions.data?.find((x) => x.version === v);
  const fields: string[] = info?.schema.fields.map((f: Row) => f.name) || [];
  const records = useData<Row>(
    base +
      "/records?version=" +
      v +
      "&limit=20&offset=" +
      offset +
      query +
      (status ? "&status=" + status : ""),
  );
  const rows: Row[] = records.data?.records || [];
  const stable =
    info &&
    (["completed", "failed"].includes(info.status) ||
      (info.status === "awaiting_user_decision" &&
        !["provider_unavailable", "conflicting_evidence"].includes(
          info.reason,
        )));
  return (
    <Page
      title={info?.objective || info?.schema.name || "Dataset"}
      error={versions.error || records.error}
    >
      <div className="line">
        <Link href="/app/datasets">← Datasets</Link>
        <select
          aria-label="Version"
          style={{ width: "auto" }}
          value={v}
          onChange={(e) =>
            location.assign(datasetUrl(id, Number(e.target.value)))
          }
        >
          {versions.data?.map((x) => (
            <option key={x.version} value={x.version}>
              Version {x.version} · {date(x.created_at)}
            </option>
          ))}
        </select>
        {info && <Link href={taskUrl(info.job_id)}>Source task</Link>}
        <button
          onClick={() => {
            void versions.reload();
            void records.reload();
          }}
        >
          Refresh
        </button>
      </div>
      <form
        className="gridform"
        onSubmit={(e) => {
          e.preventDefault();
          page(0);
          apply(
            field
              ? "&field=" +
                  encodeURIComponent(field) +
                  "&value=" +
                  encodeURIComponent(value)
              : "",
          );
        }}
      >
        <select
          aria-label="Record status"
          value={status}
          onChange={(e) => {
            filter(e.target.value);
            page(0);
          }}
        >
          <option value="">All records</option>
          <option value="valid">Valid</option>
          <option value="incomplete">Incomplete</option>
        </select>
        <select
          aria-label="Field"
          value={field}
          onChange={(e) => select(e.target.value)}
        >
          <option value="">All fields</option>
          {fields.map((f) => (
            <option key={f}>{f}</option>
          ))}
        </select>
        <input
          aria-label="Exact value"
          placeholder="Exact value"
          disabled={!field}
          value={value}
          onChange={(e) => set(e.target.value)}
        />
        <button>Apply filter</button>
      </form>
      <div className="panel list overflow-x-auto" style={{ overflowX: "auto" }}>
        <table>
          <thead>
            <tr>
              <th>Record</th>
              {fields.map((f) => (
                <th key={f}>{f}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.id}>
                <td>
                  #{r.id} <small>{r.status}</small>
                  <details>
                    <summary>Evidence</summary>
                    {Object.entries(r.evidence as Record<string, Row[]>).map(
                      ([k, obs]) => (
                        <div key={k}>
                          <strong>{k}</strong>
                          {obs.map((o, i) => (
                            <p key={i}>
                              {String(o.value ?? o.issue)} · {o.row} ·{" "}
                              {o.locator}
                              <small>
                                {
                                  records.data?.sources.find(
                                    (d: Row) => d.item_id === o.document_id,
                                  )?.final_url
                                }{" "}
                                · {o.representation}
                              </small>
                            </p>
                          ))}
                        </div>
                      ),
                    )}
                    <pre>{JSON.stringify(r.issues)}</pre>
                  </details>
                </td>
                {fields.map((f) => (
                  <td key={f}>
                    {typeof r.data[f] === "object"
                      ? JSON.stringify(r.data[f] ?? "—")
                      : String(r.data[f])}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
        {!rows.length && <p className="p-4">No records to display</p>}
      </div>
      <div className="line">
        {offset > 0 && (
          <button onClick={() => page(offset - 20)}>Previous</button>
        )}
        {rows.length === 20 && (
          <button onClick={() => page(offset + 20)}>Next</button>
        )}
      </div>
      {stable && (
        <div className="line">
          <strong>Export</strong>
          {["csv", "json", "jsonl", "markdown", "report", "raw"].map((f) => (
            <a
              key={f}
              className="btn"
              href={endpoint(base + "/export?version=" + v + "&format=" + f)}
            >
              {f.toUpperCase()}
            </a>
          ))}
        </div>
      )}
    </Page>
  );
}

"use client";
import { useState } from "react";
import Link from "next/link";
import { Page, useAction, useData, Row, call } from "../platform";
function SearchStatus() {
  const health = useData<Row>("/tasks/search-health", 30000);
  const rows = health.data?.providers;
  return (
    <section className="panel stack">
      <h2>Search providers</h2>
      <p>
        Direct links, public datasets, feeds, sitemaps and cached evidence come first.
        Search can share your query, including business names and locations, with
        enabled services and their upstream engines. Private SearXNG forwards
        searches to Yahoo and Bing by default. Fallback can send the same query
        to another enabled service. Keep sensitive information out of queries.
      </p>
      {rows?.length ? (
        <>
          <div style={{ overflowX: "auto" }}>
            <table style={{ width: "100%", textAlign: "left" }}>
              <thead><tr><th>Provider</th><th>Last observed health</th>
                <th>Queries used</th><th>Remaining</th><th>Cache hits</th></tr></thead>
              <tbody>{rows.map((r: Row) => (
                <tr key={r.provider}>
                  <td>{{searxng:"SearXNG",duckduckgo:"DuckDuckGo",exa:"Exa MCP",
                    brave:"Brave Search",tavily:"Tavily"}[String(r.provider)]}</td>
                  <td>{String(r.status).replaceAll("_", " ")}
                    {r.retry && <small> ({r.last}, retry after {new Date(r.retry*1000).toLocaleString()})</small>}
                    {r.engines?.length > 0 && <small> · unavailable engines {r.engines.join(", ")}</small>}
                    {r.updated && <div><small>{new Date(r.updated*1000).toLocaleString()}</small></div>}
                  </td>
                  <td>{r.used}</td><td>{r.status === "disabled" ? "—" : r.remaining + " / " + r.limit}</td>
                  <td>{r.hits}</td>
                </tr>
              ))}</tbody>
            </table>
          </div>
          <small>Shared local limits reset at midnight UTC. Upstream balances are unknown.
            A SearXNG request may contact multiple engines. Search cache lifetime is up to {health.data?.hours} hours.
            Health reflects recent activity. This page sends no search probes.</small>
        </>
      ) : <p>{health.error || (rows ? "Worker status unavailable" : "Loading search health…")}</p>}
    </section>
  );
}

export default function Settings() {
  const prefs = useData<Row>("/task-settings"),
    a = useAction();
  const [saved, set] = useState(false);
  const c = prefs.data?.config;
  return (
    <Page title="Settings" error={a.error || prefs.error}>
      <SearchStatus />
      {c && (
        <form
          className="stack"
          onChange={() => set(false)}
          onSubmit={(e) => {
            e.preventDefault();
            const data = new FormData(e.currentTarget);
            void a.run(async () => {
              await call(
                "/task-settings",
                {
                  provider: data.get("provider"),
                  allow_ai: data.get("ai_mode") !== "disabled",
                  ai_mode: data.get("ai_mode"),
                  ai_daily: Number(data.get("ai_daily")),
                  access: data.get("access"),
                  pages: Number(data.get("pages")),
                  seconds: Number(data.get("seconds")),
                  megabytes: Number(data.get("megabytes")),
                  history_days: Number(data.get("history_days")),
                },
                "PATCH",
              );
              set(true);
            });
          }}
        >
          <fieldset className="stack min-w-0" disabled={!prefs.data?.admin}>
            <div className="panel stack">
              <h2>Providers</h2>
              <label>
                Default map source
                <select name="provider" defaultValue={c.provider}>
                  <option value="auto">Automatic</option>
                  <option value="overture">Overture Maps</option>
                  <option value="osm">OpenStreetMap</option>
                </select>
              </label>
            </div>
            <div className="panel stack">
              <h2>Task privacy and AI</h2>
              <label>Source access
                <select name="access" defaultValue={c.access}>
                  <option value="offline">Offline · stored documents only</option>
                  <option value="direct">Direct crawling · URLs, feeds, sitemaps and stored documents</option>
                  <option value="providers">Configured providers · also allow search and maps</option>
                </select>
              </label>
              <small>Direct crawling contacts public sites and may load linked resources.
                Search and maps can share queries and locations with configured providers.
                Changes apply to new tasks and subsequent batches. In-flight requests may finish.</small>
              <label>Optional task assistance
                <select name="ai_mode" defaultValue={c.allow_ai ? c.ai_mode : "disabled"}>
                  <option value="disabled">AI off · deterministic</option>
                  <option value="local" disabled={!prefs.data?.local_model}>
                    Local AI · {prefs.data?.local_model || "unconfigured"}
                  </option>
                  <option value="cloud" disabled={!prefs.data?.cloud}>
                    Cloud AI · {prefs.data?.cloud || "no approved provider"}
                  </option>
                </select>
              </label>
              <small>Off by default. Opt in under Configure manually for each research or extraction task.
                The model may receive a topic, CSV field and header names, or up to six short evidence excerpts.
                Local AI uses this host. Cloud AI requires provider access and separate workspace consent.
                Redaction can miss sensitive information. Keep secrets out of tasks and sources.</small>
              <label>Daily inference limit per workspace
                <input name="ai_daily" type="number" required min={0} max={100} defaultValue={c.ai_daily} />
              </label>
              <small>{prefs.data?.used} reserved today, including failures. Resets at midnight UTC.
                Up to two requests per task, 12 seconds each. If unavailable, tasks continue deterministically.</small>
            </div>
            <div className="panel stack">
              <h2>Document task limits</h2>
              <div className="gridform">
                {(
                  [
                    ["pages", "Pages", 100],
                    ["seconds", "Duration (seconds)", 3600],
                    ["megabytes", "Downloads (MB)", 100],
                  ] as const
                ).map(([key, label, max]) => (
                  <label key={key}>
                    {label}
                    <input
                      type="number"
                      name={key}
                      min={1}
                      max={max}
                      required
                      defaultValue={c[key]}
                    />
                  </label>
                ))}
              </div>
            </div>
            <details className="panel">
              <summary>Workflow history retention</summary>
              <label>
                Days to keep previous run links (0 keeps all)
                <input
                  type="number"
                  required
                  min={0}
                  max={3650}
                  name="history_days"
                  defaultValue={c.history_days}
                />
              </label>
              <small>
                Tasks, datasets and the latest comparison remain available.
              </small>
            </details>
          </fieldset>
          {prefs.data?.admin && (
            <div className="line">
              <button className="primary" disabled={a.busy}>
                Save settings
              </button>
              {saved && <span role="status">Saved</span>}
            </div>
          )}
        </form>
      )}
      {process.env.NEXT_PUBLIC_SELF_HOST !== "1" && (
        <Link href="/app/settings/billing">Billing & team</Link>
      )}
    </Page>
  );
}

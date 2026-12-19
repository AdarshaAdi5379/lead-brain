"use client";
import { useState } from "react";
import Link from "next/link";
import { Page, useAction, useData, Row, call } from "../platform";
export default function Settings() {
  const prefs = useData<Row>("/task-settings"),
    a = useAction();
  const [saved, set] = useState(false);
  const c = prefs.data?.config;
  return (
    <Page title="Settings" error={a.error || prefs.error}>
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
                  allow_ai: data.has("ai"),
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
              <label className="line">
                <input type="checkbox" name="ai" defaultChecked={c.allow_ai} />
                Allow optional AI for research
              </label>
              <small>
                Off for each new task. Requires a server-configured provider and
                applicable workspace consent.
              </small>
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

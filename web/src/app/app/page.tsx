"use client";
import { useState } from "react";
import { useRouter } from "next/navigation";
import Link from "next/link";
import {
  ArrowRight,
  Globe,
  ShoppingBag,
  MapPin,
  FileText,
  BookOpen,
  Radar,
} from "lucide-react";
import {
  call,
  Page,
  Row,
  TaskList,
  useData,
  useAction,
  taskUrl,
} from "./platform";

const icons = [Globe, ShoppingBag, MapPin, FileText, BookOpen, Radar];
const names = [
  "Website crawl",
  "Products",
  "Map discovery",
  "Document",
  "Research",
  "Lead Finder",
];
export default function Home() {
  const router = useRouter();
  const templates = useData<Record<string, string>>("/tasks/templates");
  const recent = useData<Row[]>("/tasks?limit=5");
  const settings = useData<Row>("/task-settings");
  const action = useAction();
  const [text, set] = useState(""),
    [manual, edit] = useState(""),
    [name, rename] = useState("");
  const [pages, limit] = useState(""),
    [count, target] = useState(""),
    [domain, restrict] = useState("");
  const [kind, choose] = useState("");
  const body = () => ({
    instruction: text.trim().replace(/\s+/g, " "),
    ...(kind ? { template: kind } : {}),
    ...(pages ? { execution: { max_pages: Number(pages) } } : {}),
    ...(count ? { target_records: Number(count) } : {}),
    ...(domain
      ? { scope: { allowed_domains: domain.split(",").map((s) => s.trim()) } }
      : {}),
  });
  async function configure() {
    const plan = await call("/tasks/plan", {
      ...body(),
      instruction: body().instruction || templates.data?.[kind || "website"],
    });
    if (plan.question) throw Error(plan.question);
    edit(JSON.stringify(plan, null, 2));
  }
  async function submit() {
    const result = manual
      ? await call("/tasks", JSON.parse(manual))
      : await call("/tasks/instruct", body());
    router.push(taskUrl(result.id));
  }
  let config: Row | undefined;
  try {
    config = manual ? JSON.parse(manual) : undefined;
  } catch {}
  const source = config?.sources?.[0];
  function update(section: string, key: string, value: string | number) {
    const copy = JSON.parse(manual);
    const item =
      section === "source" ? copy.sources[0] : section ? copy[section] : copy;
    if (
      key === "objective" &&
      copy.type === "research" &&
      copy.sources[0].type === "search" &&
      copy.sources[0].query === copy.objective
    )
      copy.sources[0].query = value;
    item[key] = value;
    if (section === "ai") item.destination = value === "optional" ? settings.data?.config.ai_mode : null;
    edit(JSON.stringify(copy, null, 2));
  }
  return (
    <Page
      title="What do you want to find?"
      error={action.error || templates.error || recent.error || settings.error}
    >
      <div className="composer stack">
        {manual ? (
          <div className="stack">
            <div className="gridform">
              {source &&
                ["url", "category", "location", "country", "query"]
                  .filter(
                    (key) =>
                      typeof source[key] === "string" &&
                      !(key === "query" && source.query === config?.objective),
                  )
                  .map((key) => (
                    <label key={key}>
                      {key === "url"
                        ? "Source URL"
                        : key[0].toUpperCase() + key.slice(1)}
                      <input
                        value={source[key]}
                        onChange={(e) => update("source", key, e.target.value)}
                      />
                    </label>
                  ))}
              {config?.objective != null && (
                <label>
                  Topic
                  <input
                    value={String(config.objective)}
                    onChange={(e) => update("", "objective", e.target.value)}
                  />
                </label>
              )}
              {config?.completion?.target_records != null && (
                <label>
                  Result target
                  <input
                    type="number"
                    min={1}
                    value={String(config.completion.target_records)}
                    onChange={(e) =>
                      update(
                        "completion",
                        "target_records",
                        Number(e.target.value),
                      )
                    }
                  />
                </label>
              )}
            </div>
            {(config?.type === "research" || config?.type === "extract") &&
              settings.data?.config.ai_mode !== "disabled" &&
              settings.data?.config.allow_ai &&
              config.ai && (
                <label className="line">
                  <input
                    type="checkbox"
                    checked={config.ai.mode === "optional"}
                    onChange={(e) =>
                      update(
                        "ai",
                        "mode",
                        e.target.checked ? "optional" : "disabled",
                      )
                    }
                  />
                  Allow {settings.data?.config.ai_mode} AI to review this task’s topic, CSV headers or evidence excerpts
                </label>
              )}
            <details>
              <summary>Advanced configuration</summary>
              <label>
                Manual task configuration
                <textarea
                  className="font-mono"
                  rows={14}
                  value={manual}
                  onChange={(e) => edit(e.target.value || " ")}
                />
              </label>
            </details>
          </div>
        ) : (
          <textarea
            aria-label="Task instructions"
            rows={4}
            placeholder="Crawl a site, extract products or research a topic…"
            value={text}
            onChange={(e) => set(e.target.value)}
          />
        )}
        <div className="line">
          {manual ? (
            <button onClick={() => edit("")}>Back to prompt</button>
          ) : (
            <>
              <select
                style={{ width: "auto" }}
                aria-label="Template"
                value={kind}
                onChange={(e) => choose(e.target.value)}
              >
                <option value="">Auto-detect</option>
                {Object.keys(templates.data || {}).map((k, i) => (
                  <option key={k} value={k}>
                    {names[i]}
                  </option>
                ))}
              </select>
              <button
                onClick={() => action.run(configure)}
                disabled={(!text.trim() && !templates.data) || action.busy}
              >
                Configure manually
              </button>
            </>
          )}
          <button
            className="primary ml-auto"
            disabled={action.busy || (manual ? !config : !text.trim())}
            onClick={() => action.run(submit)}
          >
            Create task <ArrowRight size={16} />
          </button>
        </div>
        {!manual && (
          <details>
            <summary>Limits and scope</summary>
            <div className="gridform">
              <label>
                Result target
                <input
                  type="number"
                  min={1}
                  value={count}
                  onChange={(e) => target(e.target.value)}
                />
              </label>
              <label>
                Page limit
                <input
                  type="number"
                  min={1}
                  max={100}
                  value={pages}
                  onChange={(e) => limit(e.target.value)}
                />
              </label>
              <label>
                Allowed domains
                <input
                  placeholder="example.org"
                  value={domain}
                  onChange={(e) => restrict(e.target.value)}
                />
              </label>
            </div>
          </details>
        )}
        {manual && settings.data?.admin && (
          <div className="line">
            <input
              style={{ flex: 1 }}
              placeholder="Workflow name"
              aria-label="Workflow name"
              value={name}
              onChange={(e) => rename(e.target.value)}
            />
            <button
              disabled={!name.trim() || action.busy}
              onClick={() =>
                action.run(async () => {
                  await call("/workflows", { name, spec: JSON.parse(manual) });
                  router.push("/app/workflows");
                })
              }
            >
              Save workflow
            </button>
          </div>
        )}
      </div>
      <div className="line">
        {Object.entries(templates.data || {}).map(([k, v], i) => {
          const Icon = icons[i];
          return (
            <button
              key={k}
              onClick={() => {
                choose(k);
                set(v);
                edit("");
                target("");
                limit("");
                restrict("");
              }}
            >
              <Icon size={16} />
              {names[i]}
            </button>
          );
        })}
      </div>
      <div className="line pt-5">
        <h2>Recent tasks</h2>
        <Link className="ml-auto" href="/app/tasks">
          View all
        </Link>
      </div>
      <TaskList items={recent.data} />
    </Page>
  );
}

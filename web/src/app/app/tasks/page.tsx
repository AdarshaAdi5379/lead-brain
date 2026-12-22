"use client";
import { useState, useEffect } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  Page,
  TaskList,
  Row,
  useData,
  useAction,
  useParam,
  call,
  date,
  label,
  title,
  taskUrl,
  datasetUrl,
  endpoint,
} from "../platform";

export default function Tasks() {
  const id = useParam("id");
  const list = useData<Row[]>(id ? "" : "/tasks?limit=100", id ? 0 : 7000);
  return id ? (
    <Detail key={id} id={id} />
  ) : (
    <Page title="Tasks" error={list.error}>
      <TaskList items={list.data} />
    </Page>
  );
}
function Detail({ id }: { id: string }) {
  const router = useRouter(),
    a = useAction();
  const path = "/tasks/" + encodeURIComponent(id);
  const [answer, set] = useState(""),
    [name, rename] = useState("");
  const [done, stop] = useState(false);
  const { data: t, error, reload } = useData<Row>(path, done ? 0 : 3000);
  const settings = useData<Row>("/task-settings");
  const p = t?.progress,
    status = t?.status,
    lead = t?.spec?.type === "lead_finder";
  const running = ["running", "queued"].includes(status);
  const terminal = ["completed", "failed", "canceled"].includes(status);
  useEffect(() => {
    if (terminal) stop(true);
  }, [terminal]);
  const docs = useData<Row[]>(
    p && t.spec.sources[0].type !== "stored"
      ? path + "/documents?limit=100"
      : "",
    running ? 5000 : 0,
  );
  const history = useData<Row[]>(
    t ? path + "/history" : "",
    running ? 5000 : 0,
  );
  const actions: string[] = lead
    ? running
      ? ["cancel"]
      : []
    : running
      ? ["pause", "cancel"]
      : status === "paused"
        ? ["resume", "cancel"]
        : status === "awaiting_user_decision"
          ? t?.clarification?.actions || [
              ...(p?.reason === "provider_unavailable"
                ? ["retry", "skip"]
                : p?.reason === "conflicting_evidence"
                  ? ["keep_conflicts"]
                  : []),
              ...((p?.records ?? p?.retrieved) > 0 ? ["accept"] : []),
              "cancel",
            ]
          : [];
  async function change(action: string) {
    if (action === "cancel" && !confirm("Cancel this task?")) return;
    const result = await call(
      action === "cancel"
        ? "/jobs/" + id + "/cancel"
        : path + "/" + action + "?round=" + p.round,
      {},
    );
    stop(["completed", "failed", "canceled"].includes(result.status));
    await Promise.all([reload(), docs.reload(), history.reload()]);
  }
  return (
    <Page
      title="Task details"
      error={error || a.error || docs.error || history.error}
    >
      <Link href="/app/tasks">← All tasks</Link>
      {t && (
        <>
          <div className="panel stack">
            <div className="line">
              <h2 className="flex-1">{title(t)}</h2>
              <span className={"pill " + status}>{label(status)}</span>
            </div>
            {p && (
              <div>
                {t.spec?.ai?.mode === "optional" && (
                  <div className="stack">
                    <small>AI requests · {p.ai_attempts || 0} / 2</small>
                    {Object.entries(p.ai_steps || {}).map(([key, entry]) => {
                      const step = entry as Row;
                      return <small key={key}>{step.mode} · {key} · {step.status} {step.ms != null && step.ms + " ms"}</small>;
                    })}
                    {p.highlights?.length > 0 && <strong>AI-selected evidence</strong>}
                    {p.highlights?.map((item: Row, i: number) =>
                      <blockquote key={i}>{item.quote}<br/><small>{item.source}</small></blockquote>)}
                    {p.possible_conflict && <p>Possible contradiction. Check both sources.</p>}
                  </div>
                )}
                <progress
                  value={t.processed_items}
                  max={Math.max(1, t.total_items)}
                />
                <div className="line">
                  <strong>{p.retrieved} retrieved</strong>
                  {p.records != null && (
                    <span>
                      {p.valid} valid of {p.records} records
                    </span>
                  )}
                  <small>
                    {label(p.reason && !running ? p.reason : p.stage || status)}
                  </small>
                </div>
              </div>
            )}
            {p && status === "awaiting_user_decision" && !t.clarification && (
              <p>
                {p.reason === "provider_unavailable"
                  ? "Source unavailable. Retry or skip this source?"
                  : p.reason === "conflicting_evidence"
                    ? "A field has conflicting values. Review the dataset evidence, then keep conflicts to continue or accept the current records."
                    : (p.records ?? p.retrieved) > 0
                      ? "The target was not reached. Keep available results or cancel?"
                      : "No usable results. Cancel and try a different source."}
              </p>
            )}
            {lead && (
              <div className="line">
                <Link href={"/app/leads?job_id=" + id}>View leads</Link>
                <Link href="/app/discover">Discovery decisions</Link>
              </div>
            )}
            {!terminal && t.clarification?.question && (
              <div className="stack">
                <strong>{t.clarification.question}</strong>
                {t.clarification.request && (
                  <div className="line">
                    <input
                      aria-label="Revised instructions"
                      value={answer}
                      onChange={(e) => set(e.target.value)}
                    />
                    <button
                      disabled={!answer.trim() || a.busy}
                      onClick={() =>
                        a.run(async () =>
                          router.push(
                            taskUrl(
                              (
                                await call(path + "/clarify", {
                                  instruction: answer,
                                })
                              ).id,
                            ),
                          ),
                        )
                      }
                    >
                      Submit clarification
                    </button>
                  </div>
                )}
              </div>
            )}
            {t.resolved_task && (
              <Link href={taskUrl(t.resolved_task)}>Open clarified task</Link>
            )}
            <div className="line">
              {actions
                .filter((x) => p || x === "cancel")
                .map((x) => (
                  <button
                    key={x}
                    disabled={a.busy}
                    onClick={() => a.run(() => change(x))}
                  >
                    {x === "accept"
                      ? "Accept partial results"
                      : label(x).replace(/^./, (c) => c.toUpperCase())}
                  </button>
                ))}
              {p?.dataset_id && (
                <Link
                  className="btn primary"
                  href={datasetUrl(p.dataset_id, p.version)}
                >
                  View dataset
                </Link>
              )}
            </div>
          </div>
          {!!docs.data?.length && (
            <div className="panel stack">
              <h2>Documents</h2>
              {docs.data.map((d) => (
                <div key={d.item_id} className="line">
                  <div className="flex-1">
                    {d.title || d.url}
                    <small>
                      {d.status} · {d.engine} · {d.size_bytes.toLocaleString()}{" "}
                      bytes
                    </small>
                  </div>
                  {d.artifact_key && (
                    <a
                      href={endpoint(
                        "/artifacts/download?key=" +
                          encodeURIComponent(d.artifact_key),
                      )}
                    >
                      Original
                    </a>
                  )}
                  {d.rendered && (
                    <a
                      href={endpoint(
                        "/artifacts/download?key=" +
                          encodeURIComponent(d.rendered.artifact_key),
                      )}
                    >
                      Rendered
                    </a>
                  )}
                </div>
              ))}
            </div>
          )}
          {settings.data?.admin && t.spec && (
            <details className="panel">
              <summary>Save as workflow</summary>
              <div className="line">
                <input
                  style={{ flex: 1 }}
                  placeholder="Workflow name"
                  aria-label="Workflow name"
                  value={name}
                  onChange={(e) => rename(e.target.value)}
                />
                <button
                  disabled={!name.trim() || a.busy}
                  onClick={() =>
                    a.run(async () => {
                      await call("/workflows", { name, spec: t.spec });
                      router.push("/app/workflows");
                    })
                  }
                >
                  Save workflow
                </button>
              </div>
            </details>
          )}
          <details className="panel">
            <summary>Execution history</summary>
            {history.data?.map((e) => (
              <p key={e.event_id}>
                {date(e.timestamp)} · {label(e.stage || "status")} ·{" "}
                {e.processed} processed
              </p>
            ))}
          </details>
          <details className="panel">
            <summary>Configuration and diagnostics</summary>
            <pre>{JSON.stringify({ spec: t.spec, progress: p }, null, 2)}</pre>
          </details>
        </>
      )}
    </Page>
  );
}

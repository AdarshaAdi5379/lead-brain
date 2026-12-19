"use client";
import Link from "next/link";
import {
  Page,
  useAction,
  useData,
  call,
  Row,
  taskUrl,
  date,
  title,
} from "../platform";
import { useRef } from "react";
import { useRouter } from "next/navigation";

export default function Workflows() {
  const router = useRouter(),
    a = useAction();
  const list = useData<Row[]>("/workflows", 10000);
  const prefs = useData<Row>("/task-settings");
  const ids = useRef<Record<string, string>>({});
  async function run(id: string) {
    ids.current[id] ??= crypto.randomUUID();
    const job = await call("/workflows/" + id + "/run", {
      request_id: ids.current[id],
    });
    delete ids.current[id];
    router.push(taskUrl(job.id));
  }
  return (
    <Page title="Workflows" error={list.error || a.error || prefs.error}>
      {prefs.data?.admin && (
        <Link className="btn" href="/app/tasks">
          Save a task as a workflow
        </Link>
      )}
      {list.data?.length === 0 && <p>No saved workflows yet.</p>}
      {list.data?.map((f) => (
        <div className="panel stack" key={f.id}>
          <div className="line">
            <div className="flex-1">
              <h2>{f.name}</h2>
              <small>{title(f)}</small>
              <small>
                {f.due ? "Next run · " + date(f.due) : "Manual runs"}
              </small>
            </div>
            {prefs.data?.admin && (
              <>
                {!f.spec.sources.some((s: Row) =>
                  ["business", "maps"].includes(s.type),
                ) && (
                  <select
                    style={{ width: "auto" }}
                    aria-label="Schedule"
                    disabled={a.busy}
                    value={f.minutes}
                    onChange={(e) =>
                      a.run(async () => {
                        await call(
                          "/workflows/" + f.id,
                          { minutes: Number(e.target.value) },
                          "PATCH",
                        );
                        await list.reload();
                      })
                    }
                  >
                    <option value={0}>Manual</option>
                    <option value={60}>Hourly</option>
                    <option value={1440}>Daily</option>
                    <option value={10080}>Weekly</option>
                  </select>
                )}
                <button
                  disabled={
                    a.busy ||
                    [
                      "queued",
                      "running",
                      "paused",
                      "awaiting_user_decision",
                    ].includes(f.runs[0]?.status)
                  }
                  className="primary"
                  onClick={() => a.run(() => run(f.id))}
                >
                  Run now
                </button>
              </>
            )}
          </div>
          {f.error && <p role="alert">{f.error}</p>}
          {f.runs.map((r: Row) => (
            <Link key={r.job_id} className="line" href={taskUrl(r.job_id)}>
              {date(r.created_at)}
              <span className={"pill " + r.status}>{r.change || r.status}</span>
            </Link>
          ))}
          <details>
            <summary>Saved configuration</summary>
            <pre>{JSON.stringify(f.spec, null, 2)}</pre>
          </details>
        </div>
      ))}
    </Page>
  );
}

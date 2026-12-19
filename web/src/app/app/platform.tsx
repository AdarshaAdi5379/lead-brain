"use client";
import { useState, useEffect, useCallback, useRef, ReactNode } from "react";
import { useSearchParams } from "next/navigation";
import Link from "next/link";
import { apiFetch } from "@/lib/api-client";
import { buildApiEndpoint } from "@/lib/runtime-config";
import "./platform.css";

export type Row = Record<string, any>;
export async function call<T = Row>(
  url: string,
  data?: unknown,
  method = "POST",
) {
  return (
    await apiFetch<T>(
      url,
      data === undefined
        ? {}
        : {
            method,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(data),
          },
    )
  ).data;
}
export const endpoint = buildApiEndpoint;
export function useData<T>(path: string, interval = 0) {
  const [data, set] = useState<T>(),
    [error, fail] = useState("");
  const seq = useRef(0);
  const reload = useCallback(async () => {
    const n = ++seq.current;
    if (!path) return;
    try {
      const result = await call<T>(path);
      if (n === seq.current) {
        set(result);
        fail("");
      }
    } catch (e) {
      if (n === seq.current) fail((e as Error).message);
    }
  }, [path]);
  useEffect(() => {
    set(undefined);
    fail("");
    void reload();
    const id = interval ? setInterval(reload, interval) : undefined;
    return () => {
      seq.current++;
      clearInterval(id);
    };
  }, [reload, interval]);
  return { data, error, reload };
}
export function useAction() {
  const [busy, set] = useState(false),
    [error, fail] = useState("");
  const lock = useRef(false);
  async function run(action: () => Promise<unknown>) {
    if (lock.current) return;
    lock.current = true;
    set(true);
    fail("");
    try {
      await action();
    } catch (e) {
      fail((e as Error).message);
    } finally {
      set(false);
      lock.current = false;
    }
  }
  return { busy, error, run };
}
export const date = (v: string) =>
  new Date(v).toLocaleString(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  });
export const label = (s: string) => s.replaceAll("_", " ");
export function title(t: Row) {
  const s = t.spec,
    src = s?.sources[0];
  return (
    t.clarification?.request?.instruction ||
    s?.objective ||
    (src?.url?.length > 120 ? src.url.slice(0, 117) + "…" : src?.url) ||
    src?.query ||
    (src?.category
      ? src.category + " in " + src.location
      : s?.extraction.name) ||
    "Clarification"
  );
}
export function Page({
  title,
  children,
  error,
}: {
  title: string;
  children: ReactNode;
  error?: string;
}) {
  return (
    <section className="platform">
      <h1>{title}</h1>
      {error && <p role="alert">{error}</p>}
      {children}
    </section>
  );
}
export function TaskList({ items }: { items?: Row[] }) {
  if (!items) return <p>Loading tasks…</p>;
  if (!items.length)
    return (
      <p>
        No tasks yet. <Link href="/app">Create a task</Link>
      </p>
    );
  return (
    <div className="panel list">
      {items.map((t) => (
        <Link className="line" key={t.id} href={"/app/tasks?id=" + t.id}>
          <div className="min-w-0 flex-1">
            <strong>{title(t)}</strong>
            <small>
              {label(t.spec?.type || "clarification")}{" "}
              {t.created_at && " · " + date(t.created_at)}
            </small>
          </div>
          <span className={"pill " + t.status}>{label(t.status)}</span>
        </Link>
      ))}
    </div>
  );
}
export function taskUrl(id: string) {
  return "/app/tasks?id=" + id;
}
export function datasetUrl(id: string, version: number) {
  return "/app/datasets?id=" + id + "&version=" + version;
}
export function useParam(key: string) {
  return useSearchParams().get(key) || "";
}

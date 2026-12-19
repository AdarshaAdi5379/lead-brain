"use client";

import { FormEvent, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Compass } from "lucide-react";

export function WorkspaceAuthForm({
  mode,
  selfHosted = false,
  nextPath = "/app",
}: {
  selfHosted?: boolean;
  mode: "login" | "signup";
  nextPath?: string;
}) {
  const router = useRouter();
  const [email, setEmail] = useState(selfHosted ? "owner@leadbrain.local" : "");
  const [password, setPassword] = useState("");
  const [name, setName] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      const response = await fetch("/api/auth/session", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, name, password }),
      });
      const data = (await response.json()) as { success?: boolean; error?: string };
      if (!response.ok || !data.success) {
        setError(data.error || "Unable to sign in.");
        return;
      }
      router.push(selfHosted ? "/app" : nextPath || "/app");
      router.refresh();
    } catch {
      setError("Network error while creating workspace session.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-[#f7f8fa] px-4 py-12">
      <div className="w-full max-w-md rounded-2xl border border-slate-200 bg-white p-8 shadow-sm">
        <Link href="/" className="flex items-center gap-2 text-sm font-bold text-slate-900">
          <span className="flex h-8 w-8 items-center justify-center rounded-lg bg-slate-900 text-white">
            <Compass className="h-4 w-4" />
          </span>
          Lead-Brain
        </Link>

        <h1 className="mt-6 text-2xl font-extrabold text-slate-900">
          {mode === "signup" ? "Create your agency workspace" : "Sign in to Lead-Brain"}
        </h1>
        <p className="mt-1.5 text-sm text-slate-600">
          {mode === "signup"
            ? "Get instant access to lead discovery, 6-engine audits, CRM, and AI strategist chat."
            : selfHosted ? "Enter the owner password shown during installation." : "Continue to your multi-tenant workspace."}
        </p>

        <form onSubmit={handleSubmit} className="mt-6 space-y-4">
          {mode === "signup" && (
            <div>
              <label htmlFor="auth-name" className="block text-xs font-semibold text-slate-700">
                Full name
              </label>
              <input
                id="auth-name"
                type="text"
                required
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="Alex Rivera"
                className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-blue-600"
              />
            </div>
          )}

          <div>
            <label htmlFor="auth-email" className="block text-xs font-semibold text-slate-700">
              Work email
            </label>
            <input
              id="auth-email"
              type="email"
              readOnly={selfHosted}
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="alex@agency.com"
              className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm outline-none focus:border-blue-600"
            />
          </div>

          {selfHosted && (
            <label className="block text-xs font-semibold text-slate-700">
              Owner password
              <input type="password" required autoComplete="current-password"
                value={password} onChange={(e) => setPassword(e.target.value)}
                className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm" />
            </label>
          )}

          {error && (
            <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700">
              {error}
            </p>
          )}

          <button
            type="submit"
            disabled={submitting}
            className="w-full rounded-xl bg-slate-900 px-4 py-2.5 text-sm font-semibold text-white hover:bg-slate-800 disabled:opacity-60"
          >
            {submitting
              ? "Preparing workspace..."
              : mode === "signup"
                ? "Create Workspace & Continue"
                : "Sign in to Workspace"}
          </button>
        </form>

        <p hidden={selfHosted} className="mt-5 text-center text-xs text-slate-500">
          {mode === "signup" ? (
            <>
              Already have a workspace?{" "}
              <Link href="/login" className="font-semibold text-blue-600 hover:text-blue-700">
                Sign in
              </Link>
            </>
          ) : (
            <>
              New to Lead-Brain?{" "}
              <Link href="/signup" className="font-semibold text-blue-600 hover:text-blue-700">
                Create a free workspace
              </Link>
            </>
          )}
        </p>
      </div>
    </div>
  );
}

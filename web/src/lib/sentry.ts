export interface ParsedSentryDsn {
  storeUrl: string;
  authHeader: string;
}

const SECRET_KEYS = [
  "authorization",
  "cookie",
  "password",
  "secret",
  "api_key",
  "apikey",
  "x-api-key",
  "token",
];

function redactObject(input: unknown): unknown {
  if (input === null || input === undefined) return input;
  if (Array.isArray(input)) return input.map((item) => redactObject(item));
  if (typeof input === "object") {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(input as Record<string, unknown>)) {
      const lowered = k.toLowerCase();
      if (SECRET_KEYS.some((part) => lowered.includes(part))) {
        out[k] = "[REDACTED]";
      } else {
        out[k] = redactObject(v);
      }
    }
    return out;
  }
  return input;
}

export function parseSentryDsn(rawDsn?: string | null): ParsedSentryDsn | null {
  const clean = (rawDsn || "").trim();
  if (!clean) return null;
  try {
    const parsed = new URL(clean);
    if (!parsed.username || !parsed.hostname) return null;
    const projectId = parsed.pathname.replace(/^\/+|\/+$/g, "").split("/").pop();
    if (!projectId) return null;
    const port = parsed.port ? `:${parsed.port}` : "";
    return {
      storeUrl: `${parsed.protocol}//${parsed.hostname}${port}/api/${projectId}/store/`,
      authHeader: `Sentry sentry_version=7, sentry_key=${parsed.username}, sentry_client=lead-brain-web/1.0`,
    };
  } catch {
    return null;
  }
}

export async function captureWebException(
  error: unknown,
  context?: {
    surface?: "client" | "server" | "edge";
    path?: string;
    extra?: Record<string, unknown>;
  }
): Promise<void> {
  const dsn = process.env.NEXT_PUBLIC_SENTRY_DSN || process.env.SENTRY_DSN || "";
  const parsed = parseSentryDsn(dsn);
  if (!parsed) return;

  const errObj = error instanceof Error ? error : new Error(String(error));
  const payload = {
    timestamp: new Date().toISOString(),
    platform: "javascript",
    level: "error",
    environment: process.env.NEXT_PUBLIC_ENVIRONMENT || process.env.NODE_ENV || "development",
    tags: {
      service: "lead-web",
      surface: context?.surface || "client",
      path: context?.path || "",
    },
    extra: redactObject(context?.extra || {}),
    exception: {
      values: [
        {
          type: errObj.name || "Error",
          value: errObj.message || "Unknown web error",
        },
      ],
    },
  };

  try {
    await fetch(parsed.storeUrl, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Sentry-Auth": parsed.authHeader,
      },
      body: JSON.stringify(payload),
      signal: typeof AbortSignal.timeout === "function" ? AbortSignal.timeout(2000) : undefined,
    });
  } catch {
    // Telemetry delivery failures must never crash rendering or API routes.
  }
}

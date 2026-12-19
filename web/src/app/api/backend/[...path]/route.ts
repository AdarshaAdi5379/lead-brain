import { auth } from "@clerk/nextjs/server";
import { NextRequest, NextResponse } from "next/server";
import { verifySameOrigin } from "@/lib/security";
import { captureWebException } from "@/lib/sentry";
import { SESSION_COOKIE, WORKSPACE_COOKIE, isClerkEnabled } from "@/lib/session";

function backendBaseUrl(): string {
  return (process.env.BACKEND_API_URL || "http://127.0.0.1:8000").replace(/\/+$/, "");
}

async function resolveBearerToken(request: NextRequest): Promise<string | null> {
  const explicitAuth = request.headers.get("authorization");
  if (explicitAuth && explicitAuth.toLowerCase().startsWith("bearer ")) {
    return explicitAuth.slice(7).trim();
  }
  if (isClerkEnabled()) {
    const clerk = await auth();
    return await clerk.getToken();
  }
  return request.cookies.get(SESSION_COOKIE)?.value ?? null;
}

async function handleProxy(
  request: NextRequest,
  context: { params: Promise<{ path: string[] }> }
): Promise<Response> {
  const originError = verifySameOrigin(request);
  if (originError) return originError;

  const token = await resolveBearerToken(request);
  if (!token) {
    return NextResponse.json(
      { success: false, data: null, error: "Authentication required.", meta: null },
      { status: 401 }
    );
  }

  const { path } = await context.params;
  if (path.some((part) => part === "." || part === "..") || path[0] === "webhooks") {
    return NextResponse.json({ success: false, error: "Invalid route" }, { status: 404 });
  }
  const joined = path.map((seg) => encodeURIComponent(seg)).join("/");
  const upstreamUrl = `${backendBaseUrl()}/api/v1/${joined}${request.nextUrl.search}`;
  const requestId = request.headers.get("x-request-id") || crypto.randomUUID();

  const headers = new Headers();
  headers.set("Authorization", `Bearer ${token}`);
  headers.set("X-Request-Id", requestId);
  const cursor = request.headers.get("last-event-id");
  if (cursor && /^\d+$/.test(cursor)) headers.set("Last-Event-ID", cursor);
  const contentType = request.headers.get("content-type");
  if (contentType) {
    headers.set("Content-Type", contentType);
  }
  const workspaceId =
    request.headers.get("x-workspace-id") ||
    request.cookies.get(WORKSPACE_COOKIE)?.value;
  if (workspaceId) {
    headers.set("X-Workspace-Id", workspaceId);
  }

  const hasBody = !["GET", "HEAD"].includes(request.method.toUpperCase());
  const bodyBuffer = hasBody ? await request.arrayBuffer() : undefined;

  let upstream: Response;
  try {
    upstream = await fetch(upstreamUrl, {
      method: request.method,
      headers,
      body: bodyBuffer && bodyBuffer.byteLength > 0 ? bodyBuffer : undefined,
      cache: "no-store",
    });
  } catch (err) {
    const detail = err instanceof Error ? err.message : "Backend unavailable";
    await captureWebException(err, {
      surface: "server",
      path: `/api/backend/${joined}`,
      extra: { method: request.method, requestId },
    });
    return NextResponse.json(
      { success: false, data: null, error: `Backend API unreachable: ${detail}`, meta: null },
      { status: 502 }
    );
  }

  const responseHeaders = new Headers();
  const source = upstream.headers.get("Link");
  if (source) responseHeaders.set("Link", source);
  responseHeaders.set("Cache-Control", "private, no-store");
  const upstreamType = upstream.headers.get("content-type");
  if (upstreamType) responseHeaders.set("Content-Type", upstreamType);
  const disposition = upstream.headers.get("content-disposition");
  if (disposition) responseHeaders.set("Content-Disposition", disposition);
  const retryAfter = upstream.headers.get("retry-after");
  if (retryAfter) responseHeaders.set("Retry-After", retryAfter);
  responseHeaders.set("X-Request-Id", requestId);
  responseHeaders.set("Cache-Control", "no-store");

  return new Response(upstream.body, {
    status: upstream.status,
    headers: responseHeaders,
  });
}

export const GET = handleProxy;
export const POST = handleProxy;
export const PATCH = handleProxy;
export const DELETE = handleProxy;
export const runtime = "nodejs";

import { NextRequest, NextResponse } from "next/server";
import { SlidingWindowLimiter, authSessionLimiter, normalizeOrigin } from "./security-core";

export { SlidingWindowLimiter, authSessionLimiter, normalizeOrigin };

const MUTATING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

function allowedOriginsForRequest(request: NextRequest): Set<string> {
  const allowed = new Set<string>();
  const reqOrigin = normalizeOrigin(request.nextUrl.origin);
  if (reqOrigin) allowed.add(reqOrigin);

  const host = request.headers.get("x-forwarded-host") || request.headers.get("host");
  const proto =
    request.headers.get("x-forwarded-proto") || request.nextUrl.protocol.replace(":", "");
  if (host) {
    const firstHost = host.split(",")[0].trim().toLowerCase();
    const firstProto = (proto.split(",")[0] || "https").trim().toLowerCase();
    allowed.add(`${firstProto}://${firstHost}`);
    allowed.add(`https://${firstHost}`);
    if (firstHost.startsWith("127.0.0.1") || firstHost.startsWith("localhost")) {
      allowed.add(`http://${firstHost}`);
    }
  }

  for (const envVar of [
    process.env.NEXT_PUBLIC_APP_URL,
    ...(process.env.WEB_ALLOWED_ORIGINS || "").split(","),
  ]) {
    if (!envVar) continue;
    const norm = normalizeOrigin(envVar);
    if (norm) allowed.add(norm);
  }
  return allowed;
}

export function verifySameOrigin(request: NextRequest): NextResponse | null {
  if (!MUTATING_METHODS.has(request.method.toUpperCase())) {
    return null;
  }
  const candidate = request.headers.get("origin") || request.headers.get("referer");
  const localOrigin = process.env.SELF_HOST_ORIGIN;
  if (localOrigin) {
    if (!candidate || normalizeOrigin(candidate) !== localOrigin) {
      return NextResponse.json({ success: false, error: "Local dashboard origin required." }, { status: 403 });
    }
    return null;
  }
  if (!candidate) {
    return null;
  }
  const normalized = normalizeOrigin(candidate);
  const allowed = allowedOriginsForRequest(request);
  if (!normalized || !allowed.has(normalized)) {
    return NextResponse.json(
      {
        success: false,
        data: null,
        error: "Cross-origin state-changing request rejected.",
        meta: null,
      },
      { status: 403 }
    );
  }
  return null;
}

export function isSecureCookieRequest(request: NextRequest): boolean {
  if (request.nextUrl.protocol === "https:") return true;
  const forwardedProto = request.headers.get("x-forwarded-proto") || "";
  return forwardedProto.split(",")[0].trim().toLowerCase() === "https";
}

export function resolveClientIp(request: NextRequest): string {
  const trustProxy = process.env.TRUST_PROXY_HEADERS === "1";
  if (trustProxy) {
    const xff = request.headers.get("x-forwarded-for");
    if (xff) {
      const first = xff.split(",")[0].trim();
      if (first) return first;
    }
  }
  return request.headers.get("x-real-ip")?.trim() || "local";
}

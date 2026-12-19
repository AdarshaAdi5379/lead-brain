import { timingSafeEqual } from "node:crypto";
import { NextRequest, NextResponse } from "next/server";
import {
  authSessionLimiter,
  isSecureCookieRequest,
  resolveClientIp,
  verifySameOrigin,
} from "@/lib/security";
import {
  SESSION_COOKIE,
  WORKSPACE_COOKIE,
  isClerkEnabled,
  isPasswordlessLoginAllowed,
  signSessionToken,
} from "@/lib/session";

export async function POST(request: NextRequest) {
  const originError = verifySameOrigin(request);
  if (originError) return originError;

  const ip = resolveClientIp(request);
  const rate = authSessionLimiter.check(`session:${ip}`);
  if (!rate.allowed) {
    return NextResponse.json(
      {
        success: false,
        data: null,
        error: "Too many sign-in attempts. Please wait and try again.",
        meta: null,
      },
      {
        status: 429,
        headers: { "Retry-After": String(rate.retryAfterSeconds) },
      }
    );
  }

  if (isClerkEnabled()) {
    return NextResponse.json(
      { success: false, data: null, error: "Clerk auth is active.", meta: null },
      { status: 400 }
    );
  }

  const localPassword = process.env.SELF_HOST_PASSWORD;
  if (!localPassword && !isPasswordlessLoginAllowed()) {
    return NextResponse.json(
      {
        success: false,
        data: null,
        error: "Passwordless login is disabled in production.",
        meta: null,
      },
      { status: 403 }
    );
  }

  let body: { email?: unknown; name?: unknown; password?: unknown } = {};
  try {
    body = (await request.json()) as { email?: unknown; name?: unknown; password?: unknown };
  } catch {
    return NextResponse.json(
      { success: false, data: null, error: "Invalid JSON body.", meta: null },
      { status: 422 }
    );
  }

  const email = typeof body.email === "string" ? body.email.trim().toLowerCase() : "";
  if (localPassword) {
    const supplied = Buffer.from(typeof body.password === "string" ? body.password : "");
    const expected = Buffer.from(localPassword);
    if (email !== "owner@leadbrain.local" || supplied.length !== expected.length ||
        !timingSafeEqual(supplied, expected)) {
      return NextResponse.json({ success: false, error: "Invalid owner credentials." }, { status: 401 });
    }
  }
  if (!email || !email.includes("@")) {
    return NextResponse.json(
      { success: false, data: null, error: "Valid email is required.", meta: null },
      { status: 422 }
    );
  }
  const name =
    typeof body.name === "string" && body.name.trim()
      ? body.name.trim()
      : email.split("@")[0];
  const sub = `user_${email.replace(/[^a-z0-9]/g, "_")}`;
  const token = await signSessionToken({ sub, email, name });

  const response = NextResponse.json({
    success: true,
    data: { sub, email, name },
    error: null,
    meta: null,
  });
  response.cookies.set(SESSION_COOKIE, token, {
    httpOnly: true,
    sameSite: "lax",
    secure: isSecureCookieRequest(request),
    path: "/",
    maxAge: 60 * 60 * 24 * 7,
  });
  return response;
}

export async function DELETE(request: NextRequest) {
  const originError = verifySameOrigin(request);
  if (originError) return originError;

  const response = NextResponse.json({
    success: true,
    data: { signedOut: true },
    error: null,
    meta: null,
  });
  response.cookies.delete(SESSION_COOKIE);
  response.cookies.delete(WORKSPACE_COOKIE);
  return response;
}

import { NextRequest, NextResponse } from "next/server";
import { isSecureCookieRequest, verifySameOrigin } from "@/lib/security";
import { WORKSPACE_COOKIE } from "@/lib/session";

export async function POST(request: NextRequest) {
  const originError = verifySameOrigin(request);
  if (originError) return originError;

  const body = (await request.json().catch(() => ({}))) as { workspaceId?: unknown };
  const workspaceId =
    typeof body.workspaceId === "string" ? body.workspaceId.trim() : "";
  if (!workspaceId) {
    return NextResponse.json(
      { success: false, data: null, error: "workspaceId is required", meta: null },
      { status: 422 }
    );
  }
  const response = NextResponse.json({
    success: true,
    data: { workspaceId },
    error: null,
    meta: null,
  });
  response.cookies.set(WORKSPACE_COOKIE, workspaceId, {
    httpOnly: true,
    sameSite: "lax",
    secure: isSecureCookieRequest(request),
    path: "/",
    maxAge: 60 * 60 * 24 * 30,
  });
  return response;
}

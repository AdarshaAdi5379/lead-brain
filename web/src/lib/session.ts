import { SignJWT, jwtVerify } from "jose";

export const SESSION_COOKIE = "lead_brain_session";
export const WORKSPACE_COOKIE = "lead_brain_workspace";

export interface SessionClaims {
  sub: string;
  email: string;
  name: string;
  workspace_id?: string;
}

function getJwtSecretBytes(): Uint8Array {
  const configured = process.env.AUTH_JWT_SECRET?.trim();
  if (!configured && process.env.NODE_ENV === "production") {
    throw new Error("AUTH_JWT_SECRET must be configured in production.");
  }
  const secret = configured || "dev-local-auth-secret-change-in-production-32b";
  return new TextEncoder().encode(secret);
}

export function isClerkEnabled(): boolean {
  return Boolean(process.env.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY?.trim());
}

export function isPasswordlessLoginAllowed(): boolean {
  if (isClerkEnabled()) return false;
  return (
    process.env.NODE_ENV !== "production" ||
    process.env.ALLOW_DEV_PASSWORDLESS_LOGIN === "1"
  );
}

export async function signSessionToken(claims: SessionClaims): Promise<string> {
  const payload: Record<string, string> = {
    sub: claims.sub,
    email: claims.email,
    name: claims.name,
  };
  if (claims.workspace_id) {
    payload.workspace_id = claims.workspace_id;
  }
  return new SignJWT(payload)
    .setProtectedHeader({ alg: "HS256" })
    .setIssuedAt()
    .setExpirationTime("7d")
    .sign(getJwtSecretBytes());
}

export async function verifySessionToken(token: string): Promise<SessionClaims | null> {
  if (!token) return null;
  try {
    const { payload } = await jwtVerify(token, getJwtSecretBytes(), {
      algorithms: ["HS256"],
    });
    const sub = typeof payload.sub === "string" ? payload.sub : "";
    const email = typeof payload.email === "string" ? payload.email : "";
    if (!sub || !email) return null;
    return {
      sub,
      email,
      name: typeof payload.name === "string" ? payload.name : email.split("@")[0],
      workspace_id: typeof payload.workspace_id === "string" ? payload.workspace_id : undefined,
    };
  } catch {
    return null;
  }
}

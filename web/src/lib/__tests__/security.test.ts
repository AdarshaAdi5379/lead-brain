import assert from "node:assert/strict";
import { afterEach, test } from "node:test";
import { SlidingWindowLimiter, normalizeOrigin } from "../security-core.ts";
import { buildApiEndpoint, getDirectApiBaseUrl } from "../runtime-config.ts";
import { parseSentryDsn } from "../sentry.ts";
import {
  isPasswordlessLoginAllowed,
  signSessionToken,
  verifySessionToken,
} from "../session.ts";

const originalEnv = { ...process.env };

afterEach(() => {
  process.env = { ...originalEnv };
});

test("SlidingWindowLimiter bounds memory, normalizes blank keys, and enforces cap", () => {
  const limiter = new SlidingWindowLimiter(2, 60_000, 16);
  for (let i = 0; i < 40; i += 1) {
    const res = limiter.check(`ip:${i}`);
    assert.equal(res.allowed, true);
  }
  assert.ok(limiter.size <= 16, `expected <= 16 tracked keys, got ${limiter.size}`);

  assert.equal(limiter.check("").allowed, true);
  assert.equal(limiter.check("   ").allowed, true);
  const blocked = limiter.check("anonymous");
  assert.equal(blocked.allowed, false);
  assert.ok(blocked.retryAfterSeconds >= 1);
});

test("normalizeOrigin rejects unsafe schemes and normalizes hosts", () => {
  assert.equal(normalizeOrigin("HTTPS://App.Example.com:8443/path"), "https://app.example.com:8443");
  assert.equal(normalizeOrigin("javascript:alert(1)"), null);
  assert.equal(normalizeOrigin("not a url"), null);
});

test("session auth rejects missing AUTH_JWT_SECRET and passwordless login in production", async () => {
  const mutEnv = process.env as Record<string, string | undefined>;
  mutEnv.NODE_ENV = "production";
  delete mutEnv.AUTH_JWT_SECRET;
  delete mutEnv.ALLOW_DEV_PASSWORDLESS_LOGIN;
  delete mutEnv.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY;

  assert.equal(isPasswordlessLoginAllowed(), false);
  await assert.rejects(
    () => signSessionToken({ sub: "user_1", email: "a@example.com", name: "A" }),
    /AUTH_JWT_SECRET/
  );

  mutEnv.ALLOW_DEV_PASSWORDLESS_LOGIN = "1";
  assert.equal(isPasswordlessLoginAllowed(), true);

  mutEnv.NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY = "pk_test_123";
  assert.equal(isPasswordlessLoginAllowed(), false);

  mutEnv.AUTH_JWT_SECRET = "unit-test-secret-with-at-least-32-chars";
  const token = await signSessionToken({ sub: "u1", email: "u1@example.com", name: "User" });
  const claims = await verifySessionToken(token);
  assert.equal(claims?.sub, "u1");
});

test("runtime-config uses explicit NEXT_PUBLIC_DIRECT_API_URL cleanly without BYOK storage", () => {
  delete process.env.NEXT_PUBLIC_DIRECT_API_URL;
  assert.equal(getDirectApiBaseUrl(), null);
  assert.equal(buildApiEndpoint("leads"), "/api/backend/leads");

  process.env.NEXT_PUBLIC_DIRECT_API_URL = "https://api.example.com///";
  assert.equal(getDirectApiBaseUrl(), "https://api.example.com");
  assert.equal(buildApiEndpoint("/leads"), "https://api.example.com/api/v1/leads");
});

test("parseSentryDsn parses valid DSNs and rejects malformed ones", () => {
  const parsed = parseSentryDsn("https://abc123@o1.ingest.sentry.io/42");
  assert.deepEqual(parsed, {
    storeUrl: "https://o1.ingest.sentry.io/api/42/store/",
    authHeader:
      "Sentry sentry_version=7, sentry_key=abc123, sentry_client=lead-brain-web/1.0",
  });
  assert.equal(parseSentryDsn("not-a-dsn"), null);
});

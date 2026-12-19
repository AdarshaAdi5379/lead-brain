import { defineConfig } from "@playwright/test";
import fs from "fs";
import os from "os";
import path from "path";

function findCachedChromium(): string | undefined {
  if (process.env.PW_CHROMIUM_EXECUTABLE) {
    return process.env.PW_CHROMIUM_EXECUTABLE;
  }
  const cacheDir = path.join(os.homedir(), ".cache", "ms-playwright");
  if (!fs.existsSync(cacheDir)) return undefined;
  const dirs = fs
    .readdirSync(cacheDir)
    .filter((d) => d.startsWith("chromium-"))
    .sort()
    .reverse();
  for (const dir of dirs) {
    const candidate = path.join(cacheDir, dir, "chrome-linux64", "chrome");
    if (fs.existsSync(candidate)) {
      return candidate;
    }
  }
  return undefined;
}

const BACKEND_PORT = process.env.E2E_BACKEND_PORT || "8100";
const FRONTEND_PORT = process.env.E2E_FRONTEND_PORT || "3100";
const JWT_SECRET =
  process.env.AUTH_JWT_SECRET || "dev-local-auth-secret-change-in-production-32b";

const chromiumExecutable = findCachedChromium();

export default defineConfig({
  testDir: "./e2e",
  timeout: 45_000,
  expect: {
    timeout: 10_000,
  },
  fullyParallel: false,
  workers: 1,
  reporter: [["list"]],
  use: {
    baseURL: `http://127.0.0.1:${FRONTEND_PORT}`,
    headless: true,
    launchOptions: chromiumExecutable ? { executablePath: chromiumExecutable } : undefined,
    trace: "on-first-retry",
  },
  webServer: [
    {
      command: `cd .. && AUTH_JWT_SECRET=${JWT_SECRET} E2E_BACKEND_PORT=${BACKEND_PORT} .venv/bin/python web/e2e/e2e_server.py`,
      url: `http://127.0.0.1:${BACKEND_PORT}/health`,
      reuseExistingServer: false,
      timeout: 30_000,
    },
    {
      command: `BACKEND_API_URL=http://127.0.0.1:${BACKEND_PORT} AUTH_JWT_SECRET=${JWT_SECRET} ALLOW_DEV_PASSWORDLESS_LOGIN=1 npm run start -- --port ${FRONTEND_PORT}`,
      url: `http://127.0.0.1:${FRONTEND_PORT}/pricing`,
      reuseExistingServer: false,
      timeout: 45_000,
    },
  ],
});

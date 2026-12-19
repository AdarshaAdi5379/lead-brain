import { expect, test } from "@playwright/test";

test.describe("Lead-Brain SaaS End-to-End Flow", () => {
  test("marketing pages + auth gate + signup -> crawl -> inspect -> search/chat -> CSV export", async ({
    page,
  }) => {
    // 1. Public marketing website, security headers & shareable sample audit
    const homeRes = await page.goto("/");
    expect(homeRes?.headers()["x-frame-options"]).toBe("DENY");
    expect(homeRes?.headers()["x-content-type-options"]).toBe("nosniff");

    const csrfRes = await page.request.post("/api/auth/session", {
      headers: { Origin: "https://evil.example.com" },
      data: { email: "attacker@evil.example.com", name: "Attacker" },
    });
    expect(csrfRes.status()).toBe(403);
    await expect(
      page.getByRole("heading", { name: /Find local businesses whose websites/i })
    ).toBeVisible();
    await page.getByRole("button", { name: /Opportunities/i }).click();
    await expect(page.getByText(/Mobile Conversion & Responsive Rebuild/i)).toBeVisible();

    await page.goto("/pricing");
    await expect(page.getByText(/Predictable Lead-Audit Credits/i)).toBeVisible();

    await page.goto("/audit-sample/acme-plumbing-austin");
    await expect(page.getByRole("heading", { name: /Acme Plumbing & Drain Co\./i })).toBeVisible();

    // 2. Unauthenticated request to /app redirects cleanly to /login
    await page.goto("/app");
    await expect(page).toHaveURL(/\/login/);

    // 3. Sign up and enter authenticated workspace
    await page.goto("/signup");
    await page.fill("#auth-name", "Taylor Agency");
    await page.fill("#auth-email", "taylor@e2eagency.com");
    await page.getByRole("button", { name: /Create Workspace/i }).click();
    await expect(page).toHaveURL(/\/app$/);
    await expect(page.getByRole("heading", { name: /What do you want to find/i })).toBeVisible();

    // 4. Create discovery+crawl job on /app/discover and watch SSE drawer finish
    await page.goto("/app/discover");
    await page.getByRole("button", { name: /Queue Audit Job/i }).click();
    const drawer = page.getByTestId("job-progress-drawer");
    await expect(drawer).toBeVisible();
    await expect(drawer.getByText(/completed/i).first()).toBeVisible({ timeout: 15_000 });
    await drawer.getByRole("link", { name: /Inspect Audited Leads/i }).click();

    // 5. Inspect Leads table, test saved preset & export CSV
    await expect(page).toHaveURL(/\/app\/leads/);
    await expect(page.getByRole("link", { name: /Acme E2E Plumbing/i })).toBeVisible();

    await page
      .getByRole("button", { name: /Hot leads missing mobile optimization/i })
      .click();
    await page.getByRole("button", { name: "All Leads", exact: true }).click();

    // Export CSV and verify real downloadable artifact response
    const [download] = await Promise.all([
      page.waitForEvent("download"),
      (async () => {
        await page.getByRole("button", { name: /Export CSV/i }).click();
        const banner = page.getByTestId("csv-export-banner");
        await expect(banner).toBeVisible();
        await banner.getByRole("link", { name: /Download CSV/i }).click();
      })(),
    ]);
    expect(download.suggestedFilename()).toMatch(/leads_.*\.csv/);

    // 6. Inspect deep 6-tab lead audit (including screenshots)
    await page.getByRole("link", { name: /Acme E2E Plumbing/i }).click();
    await expect(page).toHaveURL(/\/app\/leads\/\d+/);
    await expect(page.getByRole("heading", { name: /Acme E2E Plumbing/i })).toBeVisible();

    await page.getByRole("button", { name: /Opportunities/i }).click();
    await page.getByRole("button", { name: /Contact Evidence/i }).click();
    await expect(page.getByText(/dispatch@acme-e2e-plumbing\.example\.com/i)).toBeVisible();
    await page.getByRole("button", { name: /Technical SEO/i }).click();
    await page.getByRole("button", { name: /Visual Audit/i }).click();
    await expect(page.locator("img[alt*='Desktop screenshot']").first()).toBeVisible();
    await page.getByRole("button", { name: /Outreach Context/i }).click();
    await expect(page.getByText(/Deterministic Outreach Brief/i)).toBeVisible();

    // 7. Territory Map, CRM update, Search & Grounded Chat, Billing & Team
    await page.goto("/app/map");
    await expect(page.getByText(/1 pins/i)).toBeVisible();
    await page.getByRole("button", { name: /Acme E2E Plumbing/i }).click();
    await expect(page.getByRole("link", { name: /Inspect Full Audit/i })).toBeVisible();

    await page.goto("/app/crm");
    const stageSelect = page.getByLabel(/Stage for Acme E2E Plumbing/i);
    await stageSelect.selectOption("Qualified");
    await expect(stageSelect).toHaveValue("Qualified");

    await page.goto("/app/search");
    await page.getByLabel(/Semantic search query/i).fill("Acme E2E Plumbing Austin");
    await page.getByRole("button", { name: /Search Leads/i }).click();
    await expect(page.getByRole("link", { name: /Acme E2E Plumbing/i })).toBeVisible();

    await page.goto("/app/chat");
    await page.getByLabel(/Chat message/i).fill("Summarize Acme E2E Plumbing issues");
    await page.getByRole("button", { name: /Send/i }).click();
    await expect(page.getByRole("link", { name: /Lead #\d+/i }).first()).toBeVisible();

    await page.goto("/app/settings/billing");
    await expect(page.getByText(/99 credits available/i)).toBeVisible();
  });
});

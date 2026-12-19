import { expect, test } from "@playwright/test";

test("a completed job opens one stream and a 429 never triggers a refresh loop", async ({ page, baseURL }) => {
  const login = await page.request.post("/api/auth/session", {
    headers: { Origin: baseURL! },
    data: { email: "progress@example.org", name: "Progress fixture" },
  });
  expect(login.ok()).toBeTruthy();
  const job = {
    id: "01234567-1234-1234-1234-123456789012", status: "completed",
    job_type: "discover_and_crawl", total_items: 1, processed_items: 1, failed_items: 0,
  };
  let history = 0;
  let streams = 0;
  let details = 0;
  await page.route(/\/api\/backend\/jobs(?:[/?]|$)/, async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/jobs")) {
      history++;
      return route.fulfill({ json: { success: true, data: [job] } });
    }
    if (!path.endsWith("/events")) {
      details++;
      return route.fulfill({ json: { success: true, data: job } });
    }
    if (++streams > 1) return route.fulfill({ status: 429, headers: { "Retry-After": "60" } });
    return route.fulfill({
      contentType: "text/event-stream",
      body: "event: status\ndata: " + JSON.stringify(job) + "\n\n",
    });
  });
  await page.goto("/app/discover");
  const inspect = page.getByRole("button", { name: "Inspect Events" });
  const drawer = page.getByTestId("job-progress-drawer");
  await inspect.click();
  await expect(drawer.getByText(/^completed$/i)).toBeVisible();
  // Re-render the parent while the completed stream is still selected.
  await page.locator("form input").first().fill("electrician");
  await expect(drawer.getByText("1/1 (100%)")).toBeVisible();
  await drawer.getByRole("button", { name: "Close progress drawer" }).click();
  await inspect.click();
  await expect(drawer.getByRole("alert")).toContainText("Too many requests");
  await page.locator("form input").first().fill("plumber");
  await expect(drawer.getByRole("alert")).toBeVisible();
  expect({ history, streams, details }).toEqual({ history: 1, streams: 2, details: 0 });
});

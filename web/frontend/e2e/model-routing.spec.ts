import { expect, test } from "./fixtures";
import type { Page } from "@playwright/test";
import type { RoutingSettings } from "../src/lib/types";

async function routing(page: Page) {
  const models = ["ordinary", "plan/fast", "plain"].map((id, index) => ({
    id, model: id, provider_id: index === 1 ? "plan" : "key", provider_name: index === 1 ? "Subscription" : "Custom",
    supports_tools: index !== 2, enabled: true, is_default: index === 0, reasoning_levels: ["low", "medium", "high"],
    supports_reasoning: true, supports_vision: true, availability: "ready",
  }));
  const snapshot: RoutingSettings = {
    revision: "initial", policy: { providers: {}, purposes: {}, allow_metered_fallback: true },
    providers: [
      { id: "plan", name: "Subscription", billing: "subscription", active: true, fixed: true },
      { id: "key", name: "Custom", billing: "metered", active: true, fixed: false },
    ],
    purposes: [
      { id: "reply", requires_tools: true, background: false }, { id: "sdk", background: false },
      { id: "task", background: true }, { id: "heartbeat", background: true },
    ],
  };
  const state = { snapshot, writes: 0, failure: 0 };
  await page.route("**/api/models/**", async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname.slice("/api/models/".length);
    if (path === "routing" && req.method() === "PUT") {
      const request = req.postDataJSON();
      expect(request.revision).toBe(snapshot.revision);
      if (state.failure) {
        if (state.failure === 409) snapshot.revision = "updated-elsewhere";
        return route.fulfill({ status: state.failure, json: { detail: "simulated failure" } });
      }
      snapshot.policy = request.policy;
      snapshot.revision = "revision-" + ++state.writes;
      return route.fulfill({ json: snapshot });
    }
    const reads: Record<string, unknown> = {
      routing: snapshot, priorities: { chat: models }, "routing/history": { recent: [{
        model_id: "ordinary", provider_id: "key", billing: "metered", requested: "plan/fast", purpose: "reply",
        fallback: true, status: "ok", at: 1780000000, duration_ms: 78, effort: "high", input_tokens: 11, output_tokens: 4,
        requested_speed: "fast", actual_speed: "standard", speed_downgraded: false,
        steps: [
          { model_id: "plan/fast", provider_id: "plan", outcome: "skipped", billing: "subscription", reason: "quota_paused", duration_ms: 0 },
          { model_id: "ordinary", provider_id: "key", outcome: "used", billing: "metered", reason: "", duration_ms: 78,
            builtin_tools: ["web_search"], builtin_events: ["web_search_call"], builtin_fallback: "tool_only", intermediate_tokens: 18 },
        ],
      }] },
    };
    return route.fulfill({ json: reads[path] ?? {} });
  });
  await page.goto("/webui/models?tab=routing");
  return state;
}

test("model routing preserves a draft, sets limits and shows the actual fallback", async ({ page }, info) => {
  const state = await routing(page);
  const button = (name: string) => page.getByRole("button", { name, exact: true });
  const global = page.getByRole("switch", { name: "Allow metered fallback" });
  await expect(global).toHaveAttribute("aria-checked", "true");
  state.failure = 503;
  await global.click();
  await expect(page.getByText("simulated failure")).toBeVisible();
  await expect(global).toHaveAttribute("aria-checked", "true");
  state.failure = 0;
  await global.click();
  await expect(global).toHaveAttribute("aria-checked", "false");
  await button("Edit Chat replies").click();
  const dialog = page.getByRole("dialog", { name: "Edit Chat replies" });
  await expect(dialog.getByRole("switch", { name: "Allow metered fallback" })).toBeDisabled();
  for (const id of ["ordinary", "plan/fast"]) {
    await dialog.getByRole("button", { name: "Add a candidate" }).click();
    await expect(page.getByRole("option", { name: /plain/ })).toHaveCount(0);
    await page.getByRole("option", { name: new RegExp(id) }).click();
  }
  await button("Move plan/fast up").click();
  await dialog.getByRole("switch", { name: /Include default/ }).click();
  await dialog.getByLabel("Default reasoning effort").selectOption("high");
  await dialog.getByRole("slider", { name: "Purpose temperature" }).press("Home");
  await page.screenshot({ path: info.outputPath("edit-routing.png") });
  state.failure = 503;
  await button("Save").click();
  await expect(dialog.getByText("simulated failure")).toBeVisible();
  await expect(dialog.getByLabel("Default reasoning effort")).toHaveValue("high");
  expect(state.snapshot.policy.purposes).toEqual({});
  state.failure = 0;
  await button("Save").click();
  await expect(dialog).toHaveCount(0);
  expect(state.snapshot.policy.purposes.reply).toMatchObject({ effort: "high", temperature: 0, models: ["plan/fast", "ordinary"], include_remaining: false });
  await page.screenshot({ path: info.outputPath("routing.png") });
  await page.getByRole("tab", { name: "Billing & fallback" }).click();
  await button("Edit Custom").click();
  await page.getByLabel("Billing", { exact: true }).selectOption("local");
  await page.getByRole("switch", { name: "Allow background requests" }).click();
  await button("Save").click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(state.snapshot.policy.providers.key).toEqual({ billing: "local", allow_background: false, accept_fallback: true });
  await button("Edit Subscription").click();
  await expect(page.getByRole("dialog").getByRole("combobox")).toHaveCount(0);
  await button("Cancel").click();
  await page.getByRole("tab", { name: "History", exact: true }).click();
  await page.getByText("Fallback", { exact: true }).click();
  await expect(page.getByText(/Quota or service paused/)).toBeVisible();
  await expect(page.getByText("Input 11 tokens")).toBeVisible();
  await expect(page.getByText("Requested Fast · served at Standard")).toBeVisible();
  await expect(page.getByText("Built-in tool fallback")).toBeVisible();
  await expect(page.getByText("Tool events received · web_search_call")).toBeVisible();
  await expect(page.getByText("Tool activity ended without an answer. Local tools were restored.")).toBeVisible();
  await expect(page.getByText("Additional usage for undelivered requests · 18 tokens")).toBeVisible();
  expect(state.writes).toBe(3);
  await page.screenshot({ path: info.outputPath("history.png") });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("a concurrent policy change preserves the local draft and blocks stale saves", async ({ page }) => {
  const state = await routing(page);
  state.failure = 409;
  await page.getByRole("button", { name: "Edit Tasks" }).click();
  const dialog = page.getByRole("dialog", { name: "Edit Tasks" });
  await dialog.getByRole("switch", { name: /Include default/ }).click();
  await expect(dialog.getByText(/No eligible models/)).toBeVisible();
  const save = dialog.getByRole("button", { name: "Save" });
  await save.click();
  await expect(dialog.getByText(/Routing changed elsewhere/)).toBeVisible();
  await expect(save).toBeDisabled();
  await expect(dialog.getByRole("switch", { name: /Include default/ })).toHaveAttribute("aria-checked", "false");
  expect(state.writes).toBe(0);
});

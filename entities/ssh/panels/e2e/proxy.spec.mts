import { test, expect } from "../../../../web/frontend/e2e/fixtures";

const connection = {
  name: "test-host", host: "192.168.1.10", port: 22, username: "test", description: "Local test",
  status: "disconnected", proxy_mode: "direct", last_error: "", connected_at: 0, last_used_at: 0,
  is_default: true, has_password: true, has_key: false, auto_connect: false,
};

test.beforeEach(async ({ page }) => {
  await page.route("**/api/entities/ssh", (route) => route.fulfill({ json: {
    name: "ssh", group: "ssh", type: "tool", source: "entities", enabled: true,
    description: "SSH", config_group: "entity/ssh", tools: [], apis: [], providers: [],
    manifest: { display_name: "SSH", description: "SSH", version: "1.0.0" },
  } }));
  await page.route("**/api/entities/ssh/config", (route) => route.fulfill({ json: { config_group: "entity/ssh", items: [] } }));
  await page.route("**/api/entity/ssh/stream", (route) => route.fulfill({ contentType: "text/event-stream", body: ": connected\n\n" }));
});

test("SSH private key entry submits only the selected source and preserves saved credentials", async ({ page }, testInfo) => {
  const calls: Record<string, unknown>[] = [];
  const saved = { ...connection, has_password: false, has_key: true };
  await page.route(/\/api\/entity\/ssh\/connections(\/test-host)?$/, async (route) => {
    if (route.request().method() === "GET") {
      await route.fulfill({ json: { default: saved.name, connections: calls.length ? [saved] : [] } });
      return;
    }
    const payload = route.request().postDataJSON();
    calls.push(payload);
    if (payload.password) {
      saved.has_password = true;
      saved.has_key = false;
    } else if (payload.private_key || payload.key_path) {
      saved.has_password = false;
      saved.has_key = true;
    }
    await route.fulfill({ json: saved });
  });
  await page.goto("/webui/entities/ssh");
  await page.getByRole("button", { name: "Add", exact: true }).click();
  await page.getByLabel("Name", { exact: true }).fill(saved.name);
  await page.getByLabel("Host", { exact: true }).fill(saved.host);
  await page.getByLabel("Username", { exact: true }).fill(saved.username);
  const save = page.getByRole("button", { name: "Save", exact: true });
  const edit = page.getByRole("button", { name: "Edit", exact: true });
  const loginPassword = page.getByLabel("Login password", { exact: true });
  const auth = page.getByRole("group", { name: "Authentication method" });
  const sources = page.getByRole("group", { name: "Private key source" });
  await expect(auth.getByRole("radio", { name: "Password" })).toBeChecked();
  await expect(sources).toHaveCount(0);
  await expect(save).toBeDisabled();
  await loginPassword.fill("unsaved password");
  await expect(save).toBeEnabled();
  await auth.getByText("Private key", { exact: true }).click();
  await expect(loginPassword).toHaveCount(0);
  await expect(sources.getByRole("radio")).toHaveCount(3);
  await expect(sources.getByRole("radio", { name: "Private key path" })).toBeChecked();
  await expect(save).toBeDisabled();
  const paste = "-----BEGIN OPENSSH PRIVATE KEY-----\nmock-paste\n-----END OPENSSH PRIVATE KEY-----";
  await page.getByText("Paste private key", { exact: true }).click();
  await expect(save).toBeDisabled();
  await page.getByLabel("Private key content").fill(paste);
  await page.getByLabel("Key passphrase").fill("test phrase");
  await page.screenshot({ path: testInfo.outputPath("ssh-paste.png"), fullPage: true });
  await save.click();
  await edit.click();
  expect(calls[0]).toMatchObject({ private_key: paste, passphrase: "test phrase" });
  expect(calls[0]).not.toHaveProperty("key_path");
  expect(calls[0]).not.toHaveProperty("password");
  await expect(auth.getByRole("radio", { name: "Private key" })).toBeChecked();
  await expect(page.getByRole("radio", { name: "Keep saved key" })).toBeChecked();
  await expect(page.getByLabel("Key passphrase")).toHaveValue("");
  await page.getByLabel("Description").fill("Revised");
  await save.click();
  await edit.click();
  expect(calls[1]).toEqual({ name: saved.name, host: saved.host, username: saved.username, port: 22, description: "Revised" });

  await page.getByText("Upload private key", { exact: true }).click();
  const file = page.getByLabel("Local private key file");
  await file.setInputFiles({ name: "id.pub", mimeType: "text/plain", buffer: Buffer.from("ssh-ed25519 public") });
  await save.click();
  await expect(page.getByText(/Select or paste a complete OpenSSH/)).toBeVisible();
  await file.setInputFiles({ name: "oversize.pem", mimeType: "text/plain", buffer: Buffer.alloc(65537) });
  await save.click();
  await expect(page.getByText(/64 KiB or smaller/)).toBeVisible();
  const uploaded = paste.replace("mock-paste", "mock-file");
  await file.setInputFiles({ name: "id_ed25519", mimeType: "application/octet-stream", buffer: Buffer.from(uploaded) });
  expect(calls).toHaveLength(2);
  await expect(page.getByText("id_ed25519", { exact: true })).toBeVisible();
  await expect(page.getByText(/mock-file/)).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("ssh-upload.png"), fullPage: true });
  await save.click();
  await edit.click();
  expect(calls[2]).toMatchObject({ private_key: uploaded, passphrase: "" });
  expect(calls[2]).not.toHaveProperty("key_path");
  await page.getByText("Private key path", { exact: true }).click();
  await page.getByLabel("Private key path on the Agent host").fill("~/.ssh/id_rsa");
  await save.click();
  await edit.click();
  expect(calls[3]).toMatchObject({ key_path: "~/.ssh/id_rsa" });
  expect(calls[3]).not.toHaveProperty("private_key");
  await auth.getByText("Password", { exact: true }).click();
  await expect(sources).toHaveCount(0);
  await expect(page.getByLabel("Key passphrase")).toHaveCount(0);
  await expect(page.getByText(/Saving removes the private key/)).toBeVisible();
  await expect(save).toBeDisabled();
  await loginPassword.fill("test password");
  await save.click();
  await edit.click();
  expect(calls[4]).toMatchObject({ password: "test password", key_path: "", private_key: "", passphrase: "" });
  await expect(loginPassword).toHaveValue("");
  await expect(save).toBeEnabled();
  await auth.getByText("Private key", { exact: true }).click();
  await expect(page.getByText(/Saving removes the previous login password/)).toBeVisible();
  await expect(save).toBeDisabled();
  await page.getByLabel("Private key path on the Agent host").fill("~/.ssh/new");
  await save.click();
  await expect(edit).toBeVisible();
  expect(calls[5]).toMatchObject({ password: "", key_path: "~/.ssh/new", passphrase: "" });
});

test("SSH startup reconnect can be cancelled while the host is offline", async ({ page }) => {
  const saved = { ...connection, auto_connect: true, status: "error", last_error: "Host offline" };
  await page.route("**/api/entity/ssh/connections", (route) =>
    route.fulfill({ json: { default: saved.name, connections: [saved] } }));
  await page.route("**/api/entity/ssh/connections/test-host/disconnect", (route) => {
    Object.assign(saved, { auto_connect: false, status: "disconnected", last_error: "" });
    return route.fulfill({ json: saved });
  });
  await page.goto("/webui/entities/ssh");
  await expect(page.getByText("Host offline")).toBeVisible();
  const disable = page.getByRole("button", { name: "Cancel startup reconnect" });
  await disable.click();
  await expect(disable).toHaveCount(0);
  await expect(page.getByText("Disconnected", { exact: true }).first()).toBeVisible();
  await expect(page.getByRole("button", { name: "Connect", exact: true })).toBeEnabled();
});

test("SSH route override keeps the saved default and exposes configuration links", async ({ page }, testInfo) => {
  await page.route("**/api/entity/ssh/connections", (route) => route.fulfill({ json: { default: "test-host", connections: [connection] } }));
  const calls: Record<string, unknown>[] = [];
  await page.route("**/api/entity/ssh/connections/test-host/exec", async (route) => {
    calls.push(route.request().postDataJSON());
    const failed = calls.length === 3;
    const interrupted = calls.length === 2;
    await route.fulfill({ json: {
      ok: !failed && !interrupted, exit_code: interrupted ? null : failed ? 1 : 0,
      stdout: interrupted ? "3 processed" : failed ? "NO_SUDO\n/mihomo" : "test result",
      stderr: "", connection: "test-host", truncated: interrupted, work_dir: interrupted ? "" : "/home/test",
      requested_work_dir: "", work_dir_tracking: !interrupted, login_user: "test", host: "192.168.1.10",
      proxy_mode: "direct", elapsed_ms: 23,
      error: interrupted ? "Command timed out" : failed ? "Exit code 1; stdout: NO_SUDO /mihomo" : null,
      hint: failed ? "The command may have partially succeeded. Check the result before retrying." : null,
    } });
  });
  await page.goto("/webui/entities/ssh");
  await page.getByRole("tab", { name: "Run Command", exact: true }).click();
  const mode = page.getByLabel("Connection route for this command");
  await expect(mode).toHaveValue("");
  await expect(page.getByRole("link", { name: "SSH defaults" })).toHaveAttribute("href", /key=ssh_proxy_mode/);
  await page.getByPlaceholder("uname -a && df -h").fill("echo test");
  const run = page.getByRole("button", { name: "Run", exact: true });
  await run.click();
  await expect(page.getByText("test result", { exact: true })).toBeVisible();
  expect(calls[0]).not.toHaveProperty("proxy_mode");
  expect(calls[0]).not.toHaveProperty("raw");
  const raw = page.getByRole("switch", { name: /Run as entered/ });
  await raw.click();
  await mode.selectOption("proxy");
  await run.click();
  await expect.poll(() => calls.length).toBe(2);
  expect(calls[1]).toMatchObject({ proxy_mode: "proxy", command: "echo test", raw: true });
  await expect(page.getByText("3 processed", { exact: true })).toBeVisible();
  await expect(page.getByText(/No exit status received.*23 ms.*Middle of output omitted/)).toBeVisible();
  await expect(page.getByRole("status")).toContainText("Command timed out");
  await page.screenshot({ path: testInfo.outputPath("ssh-partial.png"), fullPage: true });
  await raw.click();
  await mode.selectOption("direct");
  await run.click();
  await expect.poll(() => calls.length).toBe(3);
  expect(calls[2]).toMatchObject({ proxy_mode: "direct" });
  await expect(page.getByRole("status")).toContainText("Exit code 1; stdout: NO_SUDO");
  await expect(page.getByRole("status")).toContainText("partially succeeded");
  await expect(page.getByText("test@192.168.1.10", { exact: true })).toBeVisible();
  await expect(page.getByText("/home/test", { exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.getByRole("status").scrollIntoViewIfNeeded();
  await expect(page.getByRole("status")).toBeInViewport();
  await page.screenshot({ path: testInfo.outputPath("ssh-route.png"), fullPage: true });
  let removes = 0;
  let finish: () => void = () => {};
  const pending = new Promise<void>((resolve) => { finish = resolve; });
  await page.route("**/api/entity/ssh/connections/test-host", async (route) => {
    removes++;
    await pending;
    await route.fulfill({ json: { status: "ok" } });
  });
  await page.getByRole("tab", { name: "Connections", exact: true }).click();
  const remove = page.getByRole("button", { name: "Delete", exact: true });
  await remove.click();
  const confirmation = page.getByRole("dialog", { name: "Delete", exact: true });
  await expect(confirmation).toContainText("test-host");
  await confirmation.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(confirmation).toBeHidden();
  await expect(remove).toBeFocused();
  expect(removes).toBe(0);
  await remove.click();
  await confirmation.getByRole("button", { name: "Confirm", exact: true }).click();
  await expect.poll(() => removes).toBe(1);
  await expect(confirmation.getByRole("button", { name: "Confirm", exact: true })).toBeDisabled();
  await expect(confirmation.getByRole("button", { name: "Cancel", exact: true })).toBeDisabled();
  await page.keyboard.press("Escape");
  await expect(confirmation).toBeVisible();
  finish();
  await expect(confirmation).toBeHidden();
});

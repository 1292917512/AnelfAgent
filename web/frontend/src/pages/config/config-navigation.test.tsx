import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryRouter, Outlet, RouterProvider } from "react-router-dom";
import { AxiosHeaders } from "axios";
import { beforeEach, expect, it, vi } from "vitest";
import { configMetaApi } from "@/lib/api";
import { applyConfigUpdates, configMetaQuery } from "@/lib/config-queries";
import { configHref, configItemId } from "@/lib/config-navigation";
import type { ConfigMetaItem } from "@/lib/types";
import { ConfigLink } from "@/components/common/ConfigLink";
import { ExecutionLimitNotice } from "@/components/activity/ExecutionLimitNotice";
import Config from "@/pages/Config";

function item(key: string, description: string, advanced = false): ConfigMetaItem {
  return { key, description, advanced, type: "integer", value: 12, default: 0, editable: true,
    min: 0, max: null, step: null, unit: "", tag: "", options: null, source: "mind",
    value_source: "configured", environment_variable: null };
}
const response = { data: { groups: [
  { group: "mind/core", items: [item("max_tool_iterations", "Maximum tool rounds", true)] },
  { group: "context/window", items: [item("max_conversation_size", "Window size"), item("conversation_raw_keep_percent", "Keep percentage")] },
] }, status: 200, statusText: "OK", headers: {}, config: { headers: new AxiosHeaders() } };

beforeEach(() => { vi.spyOn(configMetaApi, "list").mockResolvedValue(response); });

function open(initial = "/webui/") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const router = createMemoryRouter([{ path: "/", element: <>
    <ConfigLink config={{ key: "max_tool_iterations" }}>Round limit settings</ConfigLink><Outlet />
  </>, children: [
    { index: true, element: <ExecutionLimitNotice limit={{ kind: "iterations", value: 12, config_keys: ["max_tool_iterations"] }} /> },
    { path: "config", element: <Config /> },
  ] }], { basename: "/webui", initialEntries: [initial] });
  render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>);
  return { router, client };
}

it("encodes keys and groups once without assuming a deployment base path", () => {
  const target = { key: "module/key +#&", group: "module/group" };
  const url = new URL(configHref(target), "https://example.test");
  expect(url.pathname).toBe("/config");
  expect(url.searchParams.get("key")).toBe(target.key);
  expect(url.searchParams.get("group")).toBe(target.group);
  expect(configHref({ group: "network/proxy" })).toBe("/config?group=network%2Fproxy");
  expect(configHref({ page: "models" })).toBe("/models");
});

it("applies the effective value and linked fields without refetching or changing unrelated items", async () => {
  const key = "max_tool_iterations";
  const updates = [
    { ...item(key, "Maximum tool rounds", true), value: 15 },
    { ...item("max_conversation_size", "Window size"), editable: false, options: [""] },
  ];
  const save = vi.spyOn(configMetaApi, "save").mockResolvedValue({
    ...response, data: { key, value: 15, status: "ok", updates },
  });
  const { client } = open("/webui/config?key=" + key);
  const input = await screen.findByRole<HTMLInputElement>("spinbutton", { name: "Maximum tool rounds" });
  const user = userEvent.setup();
  const untouched = client.getQueryData(configMetaQuery.queryKey)?.groups[1]?.items[1];
  await user.clear(input);
  await user.type(input, "16{Enter}");
  await waitFor(() => expect(input.value).toBe("15"));
  expect(save).toHaveBeenCalledWith(key, 16);
  expect(configMetaApi.list).toHaveBeenCalledTimes(1);
  const cached = client.getQueryData(configMetaQuery.queryKey);
  expect(cached?.groups[1]?.items[0]).toMatchObject({ editable: false, options: [""] });
  expect(cached?.groups[1]?.items[1]).toBe(untouched);
  await user.clear(input);
  await user.type(input, "20{Enter}");
  await waitFor(() => expect(input.value).toBe("15"));
  expect(save).toHaveBeenLastCalledWith(key, 20);
});

it.each([
  { type: "password", value: "****", draft: "example", display: "****" },
  { type: "json", value: { limit: 10 }, draft: '{"limit":100}', display: '{\n  "limit": 10\n}' },
])("retains the failed $type draft until the server acknowledges an effective value", async ({ type, value, draft, display }) => {
  const key = "provider_option";
  const field = { ...item(key, "Provider option"), type, value, default: "" };
  vi.mocked(configMetaApi.list).mockResolvedValue({ ...response, data: { groups: [{ group: "mind/core", items: [field] }] } });
  const save = vi.spyOn(configMetaApi, "save").mockRejectedValueOnce(new Error("offline")).mockResolvedValue({
    ...response, data: { key, value, status: "ok", updates: [field] },
  });
  open("/webui/config?key=" + key);
  const input = await screen.findByLabelText<HTMLInputElement | HTMLTextAreaElement>("Provider option");
  const user = userEvent.setup();
  await user.clear(input);
  await user.paste(draft);
  await user.tab();
  expect((await screen.findByRole("alert")).textContent).toContain("offline");
  expect(input.value).toBe(draft);
  await user.click(input);
  await user.tab();
  await waitFor(() => expect(input.value).toBe(display));
  expect(save).toHaveBeenCalledTimes(2);
  expect(screen.queryByRole("alert")).toBeNull();
});

it("discards a background response started before a save and preserves independent concurrent writes", async () => {
  const client = new QueryClient();
  const { queryKey } = configMetaQuery;
  client.setQueryData(queryKey, response.data);
  let release = () => {};
  const gate = new Promise<void>((resolve) => { release = resolve; });
  const refresh = client.fetchQuery({ queryKey, queryFn: async () => { await gate; return response.data; } }).catch(() => null);
  const first = { ...item("max_tool_iterations", "Maximum tool rounds", true), value: 13 };
  const second = { ...item("max_conversation_size", "Window size"), value: 25 };
  await Promise.all([applyConfigUpdates(client, [first.key], [first]), applyConfigUpdates(client, [second.key], [second])]);
  release();
  await refresh;
  expect(client.getQueryData(queryKey)?.groups.map((group) => group.items[0]?.value)).toEqual([13, 25]);
  client.clear();
});

it("opens the actual limit setting after loading, expands advanced fields and supports Back", async () => {
  let release = () => {};
  const gate = new Promise<void>((resolve) => { release = resolve; });
  vi.mocked(configMetaApi.list).mockImplementation(async () => { await gate; return response; });
  const scroll = vi.spyOn(HTMLElement.prototype, "scrollIntoView");
  const user = userEvent.setup();
  const { router } = open();
  expect(screen.getByRole("alert").textContent).toContain("12-round limit");
  const link = screen.getByRole("link", { name: /Open settings.*max_tool_iterations/ });
  expect(link.getAttribute("href")).toBe("/webui/config?key=max_tool_iterations");
  await user.click(link);
  expect(screen.queryByRole("spinbutton")).toBeNull();
  await act(async () => { release(); });
  expect((await screen.findByRole("spinbutton", { name: "Maximum tool rounds" })).getAttribute("min")).toBe("0");
  await waitFor(() => expect(document.activeElement?.id).toBe(configItemId("max_tool_iterations")));
  expect(document.activeElement?.getAttribute("data-config-highlight")).toBe("true");
  expect(scroll).toHaveBeenCalled();
  await act(async () => { await router.navigate(-1); });
  expect(screen.getByRole("alert").textContent).toContain("12-round limit");
});

it("clears a previous search and refocuses when navigating to the same key again", async () => {
  const scroll = vi.spyOn(HTMLElement.prototype, "scrollIntoView");
  const user = userEvent.setup();
  const { router, client } = open("/webui/config?q=does-not-match");
  await screen.findByText("No matching config items");
  const search = () => screen.getByRole<HTMLInputElement>("textbox", { name: "Search config (key / description)" });
  expect(search().value).toBe("does-not-match");
  await user.click(screen.getByRole("link", { name: "Round limit settings" }));
  await waitFor(() => expect(document.activeElement?.id).toBe(configItemId("max_tool_iterations")));
  expect(router.state.location.search).toBe("?key=max_tool_iterations");
  expect(search().value).toBe("");
  const previous = scroll.mock.calls.length;
  const input = screen.getByRole("spinbutton", { name: "Maximum tool rounds" });
  input.focus();
  await act(async () => { client.setQueryData(["configMeta"], { groups: response.data.groups.map((group) => ({
    ...group, items: group.items.map((field) => ({ ...field, value: 13 })),
  })) }); });
  expect(document.activeElement).toBe(input);
  expect(scroll.mock.calls.length).toBe(previous);
  await user.click(screen.getByRole("link", { name: "Round limit settings" }));
  await waitFor(() => expect(scroll.mock.calls.length).toBeGreaterThan(previous));
  await act(async () => { await router.navigate(-2); });
  expect(search().value).toBe("does-not-match");
  await act(async () => { await router.navigate(1); });
  expect(search().value).toBe("");
});

it("locates either key in a compound configuration row", async () => {
  open("/webui/config?key=conversation_raw_keep_percent");
  await waitFor(() => expect(document.activeElement?.id).toBe(configItemId("conversation_raw_keep_percent")));
  expect(document.activeElement?.className).toContain("ring-accent");
});

it("reports unregistered targets instead of silently showing an unrelated group", async () => {
  open("/webui/config?key=missing_key");
  expect((await screen.findByRole("alert")).textContent).toContain("missing_key is not registered");
  expect(screen.queryByRole("spinbutton")).toBeNull();
});

it("directs explicitly budgeted tasks to change their call budget", () => {
  render(<ExecutionLimitNotice limit={{ kind: "iterations", value: 5, config_keys: [] }} />);
  expect(screen.getByRole("alert").textContent).toContain("explicit round budget");
  expect(screen.queryByRole("link")).toBeNull();
});

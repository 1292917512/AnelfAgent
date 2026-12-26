import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { AxiosHeaders } from "axios";
import { expect, it, vi } from "vitest";
import { providersApi } from "@/lib/api";
import type { AccountStatus, ProviderConfig } from "@/lib/types";
import { AccountConnection, useConnection } from "./AccountConnection";

const provider: ProviderConfig = {
  id: "myplan", name: "Plan", api_type: "chatgpt_plan", api_key: "", media_protocol: "", model_count: 0,
  base_url: "https://api.openai.com/v1", proxy_mode: "system", account_enabled: false,
  account: { title: "ChatGPT", usage_url: "https://chatgpt.com/settings/usage", features: [], protocol: "responses" },
};

const reply = (status: Partial<AccountStatus>) => ({
  data: { pending: false, signed_in: false, authorized: false, account: "", paused: false, until: 0, error: "", ...status },
  status: 200, statusText: "OK", headers: {}, config: { headers: new AxiosHeaders() },
});

function Panel({ config }: { config: ProviderConfig }) {
  const connection = useConnection(config);
  return <AccountConnection provider={config} connection={connection} />;
}

function mount(config = provider) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  render(<QueryClientProvider client={client}><Panel config={config} /></QueryClientProvider>);
  return userEvent.setup();
}

it("does not contact account routes for ordinary providers", () => {
  const status = vi.spyOn(providersApi, "account").mockResolvedValue(reply({}));
  mount({ ...provider, api_type: "openai", account: undefined });
  expect(screen.queryByRole("switch")).toBeNull();
  expect(status).not.toHaveBeenCalled();
});

it("requires a separate enable action after authorization", async () => {
  vi.spyOn(providersApi, "account").mockResolvedValue(reply({}));
  const action = vi.spyOn(providersApi, "accountAction").mockResolvedValue(
    reply({ signed_in: true, authorized: true, account: "user@example.invalid" }),
  );
  const user = mount();
  await screen.findByText("Signed out");
  const toggle = screen.getByRole<HTMLButtonElement>("switch", { name: "Enable provider" });
  expect(toggle.disabled).toBe(true);
  await user.click(screen.getByRole("button", { name: "Continue with ChatGPT" }));
  await screen.findByText("user@example.invalid");
  await user.click(await screen.findByRole("button", { name: "Got it" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(action).toHaveBeenCalledExactlyOnceWith("myplan", "login");
  expect(toggle.getAttribute("aria-checked")).toBe("false");
  await waitFor(() => expect(toggle.disabled).toBe(false));
  await user.click(toggle);
  expect(action).toHaveBeenLastCalledWith("myplan", "enable");
});

it("keeps usage and recovery available while requests are paused", async () => {
  vi.spyOn(providersApi, "account").mockResolvedValue(reply({ signed_in: true, authorized: true, paused: true }));
  const action = vi.spyOn(providersApi, "accountAction").mockResolvedValue(reply({ signed_in: true, authorized: true }));
  const user = mount({ ...provider, account_enabled: true });
  const resume = await screen.findByRole("button", { name: "Resume requests" });
  expect(screen.getByRole("link").getAttribute("href")).toBe(provider.account?.usage_url);
  await user.click(resume);
  await waitFor(() => expect(screen.queryByRole("button", { name: "Resume requests" })).toBeNull());
  expect(action).toHaveBeenCalledExactlyOnceWith("myplan", "resume");
});

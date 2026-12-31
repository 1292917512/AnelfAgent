import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { AxiosHeaders } from "axios";
import { expect, it, vi } from "vitest";
import { judgmentApi } from "@/lib/api";
import type { JudgmentCatalog } from "@/lib/types";
import { JudgmentPriority } from "./JudgmentPriority";

it("sets the selected default directly and keeps adding a fallback a separate action", async () => {
  const catalog: JudgmentCatalog = {
    revision: "1", default_model: "first", fallback_models: [],
    providers: { local: { name: "Local", base_url: "http://localhost", api_key: "", use_proxy: false,
      models: { first: { name: "Same name", model: "a" }, second: { name: "Same name", model: "b" } } } },
  };
  const response = { data: catalog, status: 200, statusText: "OK", headers: {}, config: { headers: new AxiosHeaders() } };
  const select = vi.spyOn(judgmentApi, "setDefault").mockResolvedValue(response);
  const order = vi.spyOn(judgmentApi, "setPriority").mockResolvedValue(response);
  const client = new QueryClient();
  render(<QueryClientProvider client={client}><JudgmentPriority catalog={catalog} /></QueryClientProvider>);
  const user = userEvent.setup();
  await user.selectOptions(screen.getByRole("combobox", { name: "Default judgment model" }), "second");
  await waitFor(() => expect(select).toHaveBeenCalledExactlyOnceWith("second"));
  expect(order).not.toHaveBeenCalled();
  await user.selectOptions(screen.getByRole("combobox", { name: "Add candidate model" }), "second");
  await waitFor(() => expect(order).toHaveBeenCalledExactlyOnceWith(["first", "second"]));
});

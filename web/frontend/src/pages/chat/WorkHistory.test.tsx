import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { AxiosHeaders } from "axios";
import { expect, it, vi } from "vitest";
import i18n from "@/i18n";
import { chatApi } from "@/lib/api";
import { WorkHistory } from "./WorkHistory";

it("loads receipts only after opening and isolates the selected chat", async () => {
  await i18n.changeLanguage("zh");
  const fetch = vi.spyOn(chatApi, "workHistory").mockImplementation(async (id) => ({
    data: [{ row_id: 1, timestamp: 1, coverage: "observed", summary: id + " 的回执" }],
    status: 200, statusText: "OK", headers: {}, config: { headers: new AxiosHeaders() },
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = (id: string) => <QueryClientProvider client={client}><WorkHistory key={id} chatId={id} /></QueryClientProvider>;
  const app = render(view("a"));
  const user = userEvent.setup();
  expect(fetch).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "最近工作回执" }));
  expect(await screen.findByText("a 的回执")).toBeTruthy();
  app.rerender(view("b"));
  expect(screen.queryByText("a 的回执")).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(1);
  await user.click(screen.getByRole("button", { name: "最近工作回执" }));
  expect(await screen.findByText("b 的回执")).toBeTruthy();
});

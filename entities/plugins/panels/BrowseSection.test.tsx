import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import { BrowseSection } from "./BrowseSection";

const search = vi.hoisted(() => vi.fn());
vi.mock("./api", () => ({
  pluginsApi: {
    listMarketplaces: async () => ({ data: [{ name: "ready", enabled: true }] }),
    search,
  },
}));

test("partial catalogs restart from the first page and only complete pages share a version", async () => {
  const page = { count: 42, plugins: [{ name: "available", marketplace: "ready" }], errors: {},
    catalog_version: "catalog-a", next_offset: 36, restart_required: false };
  search.mockResolvedValueOnce({ data: { ...page, errors: { slow: "pending" }, next_offset: null, catalog_version: "" } })
    .mockResolvedValueOnce({ data: page })
    .mockResolvedValueOnce({ data: { ...page, plugins: [], next_offset: null, restart_required: true } })
    .mockResolvedValueOnce({ data: { ...page, catalog_version: "catalog-b" } });

  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  render(<QueryClientProvider client={client}><BrowseSection onViewMarkets={vi.fn()} /></QueryClientProvider>);

  expect(await screen.findByText("available")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Next" })).toBeNull();
  fireEvent.click(await screen.findByRole("button", { name: "Reload first page" }));
  fireEvent.click(await screen.findByRole("button", { name: "Next" }));
  expect(await screen.findByText(/catalog has changed/i)).toBeTruthy();
  expect(screen.queryByText(/no matching plugins/i)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Reload first page" }));
  expect(await screen.findByRole("button", { name: "Next" })).toBeTruthy();
  expect(search.mock.calls.map((args) => [args[2], args[5]])).toEqual([
    [0, ""], [0, ""], [36, "catalog-a"], [0, ""],
  ]);
  client.clear();
});

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { AxiosHeaders } from "axios";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import i18n from "@/i18n";
import { memoryApi } from "@/lib/api";
import type { MemoryNavigationPage } from "@/lib/types";
import { MemoryNavigationPanel } from "./MemoryNavigationPanel";

it("reads on demand and follows typed sources, pages and the original line", async () => {
  await i18n.changeLanguage("zh");
  const get = vi.spyOn(memoryApi, "navigate").mockImplementation(async (reference, offset) => {
    const data: MemoryNavigationPage = reference === "mem:18" ? { status: "unavailable" }
      : reference === "mem:42" ? { status: "available", reference, resource: { label: "Orchid" }, citations: [],
        coverage: "partial", next_offset: null } : {
      status: "available", reference, resource: { label: "Orchid" }, coverage: "indexed",
      next_offset: offset ? null : 8, members: offset ? ["mem:18"] : ["mem:42"],
      citations: offset ? [] : [
        { direction: "incoming", path: "memory/topics/dock.md", line: 9, heading: "核验", target: reference },
        { direction: "outgoing", path: "memory/topics/dock.md", line: 11, heading: "记录", target: "mem:20",
          source_version: 3, source_state: "needs_review" },
      ],
    };
    return { data, status: 200, statusText: "OK", headers: {}, config: { headers: new AxiosHeaders() } };
  });
  const user = userEvent.setup();
  render(<MemoryRouter><QueryClientProvider client={new QueryClient()}>
    <MemoryNavigationPanel reference="anelf-ref:tag/project%3Aorchid" chatId="dock" />
  </QueryClientProvider></MemoryRouter>);
  const toggle = await screen.findByText("原件与引用");
  expect(get).not.toHaveBeenCalled();
  await user.click(toggle);
  expect((await screen.findByRole("link", { name: /dock.md:9/ })).getAttribute("href")).toContain("#L9");
  expect(screen.getByText(/结论引用 v3.*结论待复核/)).toBeTruthy();
  await user.click(await screen.findByRole("button", { name: "mem:42" }));
  expect(await screen.findByText("部分引用仍在索引中。")).toBeTruthy();
  expect(screen.queryByText("本页没有关联引用。")).toBeNull();
  await user.click(screen.getByRole("button", { name: "返回上个原件" }));
  await user.click(await screen.findByRole("button", { name: "下一页" }));
  await user.click(await screen.findByRole("button", { name: "mem:18" }));
  expect(await screen.findByText("当前无法读取这份原件。")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "返回上个原件" }));
  expect(await screen.findByRole("button", { name: "mem:18" })).toBeTruthy();
  expect(get.mock.calls.map(call => call[2])).toEqual(expect.arrayContaining(["dock"]));
});

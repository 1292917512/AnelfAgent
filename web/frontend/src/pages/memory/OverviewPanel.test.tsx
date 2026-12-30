import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { AxiosHeaders } from "axios";
import { MemoryRouter } from "react-router-dom";
import i18n from "@/i18n";
import { memoryApi } from "@/lib/api";
import { OverviewPanel } from "./OverviewPanel";

it("recovers only the selected blocked index after confirmation and refreshes health", async () => {
  await i18n.changeLanguage("zh");
  const response = { status: 200, statusText: "OK", headers: {}, config: { headers: new AxiosHeaders() } };
  const health = {
    total_memories: 1, type_counts: { semantic: 1 }, warnings: [], warn_threshold: 200,
    files: 1, chunks: 1, embedding_cache: 1, embedding_available: true, fts_available: true,
    embedding_pending: { total: 0 },
  };
  const fetch = vi.spyOn(memoryApi, "health").mockResolvedValueOnce({
    ...response, data: { ...health, embedding_indexes: {
      memory: { state: "incompatible", rebuild_required: true, indexed_dims: 4, current_dims: 4 },
      conversations: { state: "unverified", rebuild_required: true, indexed_dims: null, current_dims: 4 },
    } },
  }).mockResolvedValue({ ...response, data: health });
  const status = vi.spyOn(memoryApi.index, "status").mockResolvedValue({ ...response, data: {} });
  const rebuild = vi.spyOn(memoryApi.index, "rebuildVectors");
  const recover = vi.spyOn(memoryApi.index, "recoverVectors").mockResolvedValue({ ...response, data: { ok: true } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<MemoryRouter><QueryClientProvider client={client}><OverviewPanel /></QueryClientProvider></MemoryRouter>);
  try {
    expect(await screen.findByText("需重建")).toBeTruthy();
    expect(screen.getByText(/记忆与文件的向量与当前模型不兼容/)).toBeTruthy();
    expect(screen.getByText(/对话历史的向量来源无法确认/)).toBeTruthy();
    expect(screen.queryByText("已全部同步")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "仅重建对话历史向量" }));
    expect(recover).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole("button", { name: "确认" }));
    expect(await screen.findByText("已全部同步")).toBeTruthy();
    expect(recover).toHaveBeenCalledExactlyOnceWith("conversations");
    expect(screen.queryByText("需重建")).toBeNull();
    expect(rebuild).not.toHaveBeenCalled();
  } finally {
    view.unmount();
    client.clear();
    fetch.mockRestore();
    status.mockRestore();
    rebuild.mockRestore();
    recover.mockRestore();
  }
});

import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { AxiosHeaders } from "axios";
import { MemoryRouter } from "react-router-dom";
import i18n from "@/i18n";
import { memoryApi } from "@/lib/api";
import { OverviewPanel } from "./OverviewPanel";

it.each(["reuse", "rebuild"])("confirms %s for only the selected volume and refreshes health", async action => {
  await i18n.changeLanguage("zh");
  const response = { status: 200, statusText: "OK", headers: {}, config: { headers: new AxiosHeaders() } };
  const health = {
    total_memories: 1, type_counts: { semantic: 1 }, warnings: [], warn_threshold: 200,
    files: 1, chunks: 1, embedding_cache: 1, embedding_available: true, fts_available: true,
    embedding_pending: { total: 0 },
    embedding_domains: { text: { model: "north", available: true, dims: 4 } },
  };
  const fetch = vi.spyOn(memoryApi, "health").mockResolvedValueOnce({
    ...response, data: { ...health, embedding_indexes: {
      memory: { state: "incompatible", rebuild_required: true, indexed_dims: 4, current_dims: 4 },
      conversations: { state: "unverified", rebuild_required: false, indexed_dims: null, current_dims: 4, reuse_revision: "rev" },
    } },
  }).mockResolvedValue({ ...response, data: health });
  const status = vi.spyOn(memoryApi.index, "status").mockResolvedValue({ ...response, data: {} });
  const rebuild = vi.spyOn(memoryApi.index, "rebuildVectors");
  const reuse = vi.spyOn(memoryApi.index, "reuseVectors").mockResolvedValue({ ...response, data: { ok: true, dims: 4 } });
  const recover = vi.spyOn(memoryApi.index, "recoverVectors").mockResolvedValue({ ...response, data: { ok: true } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<MemoryRouter><QueryClientProvider client={client}><OverviewPanel /></QueryClientProvider></MemoryRouter>);
  try {
    expect(await screen.findByText("语义检索暂停")).toBeTruthy();
    expect(screen.getByText(/记忆与文件的向量与当前模型不兼容/)).toBeTruthy();
    expect(screen.getByText(/对话历史的旧向量缺少来源记录/)).toBeTruthy();
    expect(screen.queryByText("已全部同步")).toBeNull();
    expect(screen.queryByRole("button", { name: "复用记忆与文件旧向量" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: action === "reuse" ? "复用对话历史旧向量" : "仅重建对话历史向量" }));
    if (action === "reuse") expect(await screen.findByText(/north.*不调用模型/)).toBeTruthy();
    expect(reuse).not.toHaveBeenCalled();
    expect(recover).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole("button", { name: "确认" }));
    expect(await screen.findByText("已全部同步")).toBeTruthy();
    if (action === "reuse") {
      expect(reuse).toHaveBeenCalledExactlyOnceWith("conversations", "rev");
      expect(recover).not.toHaveBeenCalled();
    } else {
      expect(recover).toHaveBeenCalledExactlyOnceWith("conversations");
      expect(reuse).not.toHaveBeenCalled();
    }
    expect(screen.queryByText("语义检索暂停")).toBeNull();
    expect(rebuild).not.toHaveBeenCalled();
  } finally {
    view.unmount();
    client.clear();
    fetch.mockRestore();
    status.mockRestore();
    rebuild.mockRestore();
    reuse.mockRestore();
    recover.mockRestore();
  }
});

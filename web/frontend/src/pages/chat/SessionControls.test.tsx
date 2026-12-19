import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { AxiosHeaders } from "axios";
import { expect, it, vi } from "vitest";
import i18n from "@/i18n";
import { chatApi } from "@/lib/api";
import { MemoryAccess, ReceiptStatus } from "./SessionControls";

function response<T>(data: T) {
  return { data, status: 200, statusText: "OK", headers: {}, config: { headers: new AxiosHeaders() } };
}

it("keeps memory policy scoped and checks delivery without another send", async () => {
  await i18n.changeLanguage("zh");
  vi.spyOn(chatApi, "memoryMode").mockResolvedValue(response("normal" as const));
  const save = vi.spyOn(chatApi, "setMemoryMode").mockImplementation(async (_, mode) => response(mode));
  const receipt = vi.spyOn(chatApi, "receipt").mockResolvedValue(response({
    status: "delivered" as const, row_id: 4, turn_id: "example",
  }));
  const send = vi.spyOn(chatApi, "send");
  const client = new QueryClient();
  const user = userEvent.setup();
  render(<QueryClientProvider client={client}>
    <MemoryAccess chatId="one" /><ReceiptStatus cid="input" />
  </QueryClientProvider>);
  const select = screen.getByRole("combobox", { name: "长期记忆" });
  await waitFor(() => expect(select.hasAttribute("disabled")).toBe(false));
  await user.selectOptions(select, "read-only");
  expect(save).toHaveBeenCalledWith("one", "read-only");
  expect(receipt).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "查询消息回执" }));
  expect(await screen.findByText("已确认投递")).toBeTruthy();
  expect(send).not.toHaveBeenCalled();
});

import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it } from "vitest";
import { MemoryRouter } from "react-router-dom";
import i18n from "@/i18n";
import type { RecallTestItem } from "@/lib/types";
import { RecallAttribution } from "./RecallAttribution";

it("keeps provenance collapsed and distinguishes the subject from the material conversation", async () => {
  await i18n.changeLanguage("zh");
  const item: RecallTestItem = {
    id: "mem:7", source: "memory", score: .8, content: "乙喜欢安静", type: "semantic",
    tags: ["user:telegram:2"], dataset: "", path: "", sensitivity: "private",
    provenance: { via_note: "memory/projects/guide.md:4",
      origins: [{ kind: "conversation_summary", scope: "group_qq:3", message_ids: [41, 42] }] },
  };
  const { container } = render(<MemoryRouter><RecallAttribution item={item} /></MemoryRouter>);
  expect(screen.queryByText("group_qq:3")).toBeNull();
  expect(screen.queryByText("user:telegram:2")).toBeNull();
  expect(screen.queryByText(/guide\.md/)).toBeNull();
  const summary = container.querySelector("summary");
  if (!summary) throw new Error("Missing attribution control");
  const user = userEvent.setup();
  await user.click(summary);
  await waitFor(() => expect(screen.getByText("group_qq:3")).toBeTruthy());
  expect(screen.getByText(/memory\/projects\/guide\.md:4/)).toBeTruthy();
  expect(screen.getByRole("link", { name: /mem:7/ }).getAttribute("href")).toBe("/memory?tab=ltm&memory=7");
  expect(screen.getByRole("link", { name: /guide\.md/ }).getAttribute("href")).toBe("/memory?tab=notes&note=memory%2Fprojects%2Fguide.md#L4");
  expect(screen.getByText("user:telegram:2")).toBeTruthy();
  expect(screen.getByText(/41, 42/)).toBeTruthy();
  await user.click(summary);
  await waitFor(() => expect(screen.queryByText("group_qq:3")).toBeNull());
});

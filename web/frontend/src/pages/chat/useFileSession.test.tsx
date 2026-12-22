import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { WorkspaceFile } from "@/lib/types";
import { workspaceFileId, type WorkspaceFileRef } from "@/lib/workspace-file";
import { useChangesStore } from "@/stores/changes-store";
import { useFileEditorStore } from "@/stores/file-editor-store";
import { useFileSession } from "./useFileSession";

const api = vi.hoisted(() => ({ read: vi.fn(), write: vi.fn() }));
vi.mock("@/lib/api", () => ({ workspaceApi: api }));

const target: WorkspaceFileRef = { root: "workspace", path: "a.txt" };
const id = workspaceFileId(target);
const file = (version: string): WorkspaceFile => ({
  name: target.path, path: target.path, version, content: version, size: 2, modified: 1, truncated: false, binary: false,
});
const tab = () => useFileEditorStore.getState().tabs.get(id);
const edit = (draft: string) => act(() => useFileEditorStore.getState().setTabs((tabs) =>
  new Map(tabs).set(id, { ...tabs.get(id)!, draft })));

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
  useChangesStore.setState(useChangesStore.getInitialState());
  useFileEditorStore.setState(useFileEditorStore.getInitialState());
});

it("reads each observed file revision once, deferring changes until local edits are undone", async () => {
  api.read.mockResolvedValueOnce({ data: file("v1") }).mockResolvedValueOnce({ data: file("v2") });
  const changed = () => act(() => useChangesStore.getState().bumpFileVersion(target.path));
  changed();
  const session = renderHook((open: boolean) => useFileSession(open ? target : undefined), { initialProps: true });
  await waitFor(() => expect(tab()?.draft).toBe("v1"));
  session.rerender(false);
  session.rerender(true);
  expect(api.read).toHaveBeenCalledTimes(1);
  edit("personal draft");
  changed();
  changed();
  expect(tab()?.draft).toBe("personal draft");
  expect(api.read).toHaveBeenCalledTimes(1);
  edit("v1");
  await waitFor(() => expect(tab()?.draft).toBe("v2"));
  expect(api.read).toHaveBeenCalledTimes(2);
});

it("ignores the save receipt for an earlier tab at the same path", async () => {
  const open = (version: string) => useFileEditorStore.setState({ tabs: new Map([[id, { file: file(version), draft: version }]]) });
  open("v1");
  let finish!: (response: { data: WorkspaceFile }) => void;
  api.write.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
  const session = renderHook(() => useFileSession(target));
  edit("submitted");
  act(() => session.result.current.save());
  act(() => { useFileEditorStore.getState().prune([]); open("v3"); });
  await act(async () => finish({ data: file("v2") }));
  expect(tab()).toMatchObject({ draft: "v3", file: { version: "v3" } });
  expect(session.result.current.saved).toBe(false);
});

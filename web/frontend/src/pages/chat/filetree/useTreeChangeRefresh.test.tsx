import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useChangesStore } from "@/stores/changes-store";
import type { WorkspaceNode } from "@/lib/types";
import { filterChangedTree } from "./file-tree-utils";
import { useTreeChangeRefresh } from "./useTreeChangeRefresh";

const fixture = vi.hoisted(() => ({ refresh: vi.fn().mockResolvedValue(undefined), children: [] as WorkspaceNode[] }));
vi.mock("./file-tree-store", () => ({ useFileTreeStore: { getState: () => ({
  trees: { workspace: { children: fixture.children } }, refreshDir: fixture.refresh,
}) } }));

beforeEach(() => { vi.useFakeTimers(); fixture.refresh.mockClear(); fixture.children = []; useChangesStore.setState(useChangesStore.getInitialState()); });
afterEach(() => { vi.clearAllTimers(); vi.useRealTimers(); });
const record = (path: string, move_from?: string) => act(() => useChangesStore.getState().record({ path, move_from, diff: "", additions: 1, removals: 0 }));

it("keeps ancestor badges and filtering consistent when repeated paths displace older changes", () => {
  record("old/only/file.ts");
  record("app/nested/a.ts");
  for (let i = 0; i < 198; i++) record(`apple/${i}.ts`);
  record("app/nested/a.ts");
  const previous = useChangesStore.getState().tree;
  record("__proto__");
  const { tree } = useChangesStore.getState();
  expect(previous.entries.size).toBe(200);
  expect(previous.directories.get("old/only")).toBe(1);
  expect(tree.directories).toEqual(new Map([["app", 1], ["app/nested", 1], ["apple", 198]]));
  expect(tree.entries.get("app/nested/a.ts")?.additions).toBe(2);
  const nodes: WorkspaceNode[] = ["app", "old"].map((path) => ({ type: "dir", name: path, path, modified: 0 }));
  for (const path of ["constructor", "__proto__"]) nodes.push({ type: "file", name: path, path, modified: 0 });
  expect(filterChangedTree(nodes, tree).map((node) => node.path)).toEqual(["app", "__proto__"]);
});

it("refreshes during continuous traffic and stops pending work when the tree closes", async () => {
  const hook = renderHook(() => useTreeChangeRefresh("workspace"));
  for (let i = 0; i < 20; i++) {
    record(`file-${i}.ts`);
    await act(() => vi.advanceTimersByTimeAsync(100));
  }
  expect(fixture.refresh.mock.calls).toEqual(Array.from({ length: 3 }, () => ["workspace", ""]));
  hook.unmount();
  record("closed.ts");
  await vi.advanceTimersByTimeAsync(1000);
  expect(fixture.refresh).toHaveBeenCalledTimes(3);
});

it("drains all loaded directories in bounded batches and retains a rename source after later edits", async () => {
  fixture.children = Array.from({ length: 12 }, (_, i) => ({ name: `dir-${i}`, path: `dir-${i}`, type: "dir", modified: 0, children: [] }));
  const hook = renderHook(() => useTreeChangeRefresh("workspace"));
  record("dir-1/target.ts", "dir-0/source.ts");
  record("dir-1/target.ts");
  for (let i = 2; i < 12; i++) record(`dir-${i}/file.ts`);
  record("unloaded/file.ts");
  await act(() => vi.advanceTimersByTimeAsync(600));
  expect(fixture.refresh).toHaveBeenCalledTimes(8);
  await act(() => vi.advanceTimersByTimeAsync(600));
  expect(fixture.refresh).toHaveBeenCalledTimes(12);
  expect(new Set(fixture.refresh.mock.calls.map((call) => call[1]))).toEqual(new Set(fixture.children.map((dir) => dir.path)));
  hook.unmount();
});

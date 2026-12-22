import { create } from "zustand";
import type { ChatStreamingDiff, WorkspaceRoot } from "@/lib/types";
import { workspaceFileId } from "@/lib/workspace-file";
import { useFileEditorStore } from "./file-editor-store";

const MAX_RECENT_FILES = 512;
const MAX_TREE_CHANGES = 200;

interface TreeChange {
  path: string;
  revision: number;
  additions: number;
  removals: number;
  move_from?: string;
  ts: number;
}

export interface TreeChanges {
  entries: ReadonlyMap<string, TreeChange>;
  directories: ReadonlyMap<string, number>;
  latest: TreeChange | null;
}

interface ChangesState {
  fileVersions: ReadonlyMap<string, number>;
  tree: TreeChanges;
  revision: number;
  bumpFileVersion: (path: string, root?: WorkspaceRoot) => void;
  record: (diff: ChatStreamingDiff) => void;
}

/** 文件树只装饰工作区内的 AI 改动。每条变更只更新受影响路径的祖先计数。 */
function recordTreeChange(previous: TreeChanges, diff: ChatStreamingDiff, revision: number): TreeChanges {
  const { path, move_from } = diff;
  const before = previous.entries.get(path);
  const latest = {
    path, move_from, revision, ts: Date.now() / 1000,
    additions: (before?.additions ?? 0) + diff.additions,
    removals: (before?.removals ?? 0) + diff.removals,
  };
  const entries = new Map(previous.entries);
  entries.delete(path);
  entries.set(path, latest);
  if (before) return { entries, directories: previous.directories, latest };

  const directories = new Map(previous.directories);
  const adjust = (file: string, delta: number) => {
    for (let i = file.indexOf("/"); i >= 0; i = file.indexOf("/", i + 1)) {
      const dir = file.slice(0, i);
      const count = (directories.get(dir) ?? 0) + delta;
      if (count) directories.set(dir, count);
      else directories.delete(dir);
    }
  };
  adjust(path, 1);
  if (entries.size > MAX_TREE_CHANGES) {
    const oldest = entries.keys().next().value!;
    entries.delete(oldest);
    adjust(oldest, -1);
  }
  return { entries, directories, latest };
}

/** 编辑器刷新和文件树装饰共用一次修订，保留已打开标签的刷新信号。 */
function updateFiles(state: ChangesState, path: string, root: WorkspaceRoot, diff?: ChatStreamingDiff) {
  const revision = state.revision + 1;
  const fileVersions = new Map(state.fileVersions);
  const touch = (name: string) => {
    const id = workspaceFileId({ path: name, root });
    fileVersions.delete(id);
    fileVersions.set(id, revision);
    return id;
  };
  if (diff?.move_from) touch(diff.move_from);
  const current = touch(path);
  if (fileVersions.size > MAX_RECENT_FILES) {
    const open = useFileEditorStore.getState().tabs;
    for (const key of fileVersions.keys()) {
      if (key !== current && !open.has(key)) fileVersions.delete(key);
      if (fileVersions.size <= MAX_RECENT_FILES) break;
    }
  }
  return { revision, fileVersions, tree: diff ? recordTreeChange(state.tree, diff, revision) : state.tree };
}

export const useChangesStore = create<ChangesState>((set) => ({
  fileVersions: new Map(),
  tree: { entries: new Map(), directories: new Map(), latest: null },
  revision: 0,
  bumpFileVersion: (path, root = "workspace") => set((state) => updateFiles(state, path, root)),
  record: (diff) => set((state) => updateFiles(state, diff.path, "workspace", diff)),
}));

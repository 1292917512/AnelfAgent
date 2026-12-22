import { useEffect } from "react";
import type { WorkspaceRoot } from "@/lib/types";
import { useChangesStore } from "@/stores/changes-store";
import { useFileTreeStore } from "./file-tree-store";
import { findNode, parentPath } from "./file-tree-utils";

const REFRESH_WINDOW_MS = 600;
const REFRESH_MAX_DIRS = 8;

/** 按固定窗口刷新已加载目录；持续事件不推迟刷新，关闭面板后释放队列与订阅。 */
export function useTreeChangeRefresh(root: WorkspaceRoot): void {
  useEffect(() => {
    if (root !== "workspace") return;
    const pending = new Set<string>();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let flushing = false;
    let active = true;
    const loaded = (path: string) => {
      const children = useFileTreeStore.getState().trees[root].children;
      return children !== null && (path === "" || findNode(children, path)?.children !== undefined);
    };
    const schedule = () => {
      if (active && pending.size && !flushing && timer === undefined) timer = setTimeout(() => { void flush(); }, REFRESH_WINDOW_MS);
    };
    const flush = async () => {
      timer = undefined;
      flushing = true;
      const batch = [...pending].slice(0, REFRESH_MAX_DIRS);
      for (const path of batch) pending.delete(path);
      try {
        await Promise.all(batch.filter(loaded).map((path) => useFileTreeStore.getState().refreshDir(root, path)));
      } finally {
        flushing = false;
        schedule();
      }
    };
    const collect = (path: string) => {
      const directory = parentPath(path);
      if (!pending.has(directory) && loaded(directory)) pending.add(directory);
    };
    for (const entry of useChangesStore.getState().tree.entries.values()) {
      collect(entry.path);
      if (entry.move_from) collect(entry.move_from);
    }
    schedule();
    const unsubscribe = useChangesStore.subscribe(({ tree }, previous) => {
      if (tree === previous.tree || !tree.latest) return;
      collect(tree.latest.path);
      if (tree.latest.move_from) collect(tree.latest.move_from);
      schedule();
    });
    return () => { active = false; clearTimeout(timer); pending.clear(); unsubscribe(); };
  }, [root]);
}

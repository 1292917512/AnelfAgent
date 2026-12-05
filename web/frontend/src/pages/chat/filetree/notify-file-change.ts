import type { WorkspaceFileRef } from "@/lib/workspace-file";
import { workspaceFileId } from "@/lib/workspace-file";
import { useChangesStore } from "@/stores/changes-store";
import { useFileEditorStore } from "@/stores/file-editor-store";
import { useWorkbenchStore } from "@/stores/workbench-store";
import { useFileTreeStore } from "./file-tree-store";
import { findNode, parentPath } from "./file-tree-utils";

/** Reload clean editors and refresh the nearest visible directory after an external file operation. */
export function notifyFileChange(ref: WorkspaceFileRef, exists: boolean, refreshDir: string) {
  const tab = useFileEditorStore.getState().tabs.get(workspaceFileId(ref));
  if (!exists && (!tab || tab.draft === tab.file.content)) {
    useWorkbenchStore.getState().closeFilesUnder(ref.path, ref.root);
  }
  useChangesStore.getState().bumpFileVersion(ref.path, ref.root);
  const tree = useFileTreeStore.getState();
  const children = tree.trees[ref.root].children;
  if (!children) return;
  let dir = refreshDir;
  while (dir && !findNode(children, dir)?.children) dir = parentPath(dir);
  void tree.refreshDir(ref.root, dir);
}

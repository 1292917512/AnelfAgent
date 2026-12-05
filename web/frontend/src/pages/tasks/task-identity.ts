import type { TaskConfig } from "@/lib/types";

export function taskIdentity(task: Pick<TaskConfig, "name" | "folder">): string {
  return JSON.stringify([task.folder ?? "", task.name]);
}

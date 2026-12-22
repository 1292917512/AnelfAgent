import { create } from "zustand";
import { replaceEqualDeep } from "@tanstack/react-query";
import { api } from "@/lib/api/client";
import { hasActiveWork } from "@/lib/chat-activity";
import type { ActivityEntry, ActivityRun, ActivitySnapshot } from "@/lib/types/activity";

function retainRuns(runs: ActivityRun[]): ActivityRun[] {
  const ordered = [...runs].sort((a, b) => a.started_at - b.started_at || a.id.localeCompare(b.id));
  while (ordered.length > 20) {
    const completed = ordered.findIndex((run) => run.status !== "running" && !run.entries.some((entry) => "status" in entry && ["running", "queued"].includes(entry.status)));
    ordered.splice(completed < 0 ? 0 : completed, 1);
  }
  return ordered;
}

/** 只有位置变化时才按 ID 建索引，流式正文直接沿用解码器的未变步骤。 */
function reconcileEntries(previous: ActivityEntry[], incoming: ActivityEntry[]): ActivityEntry[] {
  if (previous === incoming) return previous;
  let byId: Map<string, ActivityEntry> | undefined;
  let merged: ActivityEntry[] | undefined;
  let unchanged = previous.length === incoming.length;
  for (let i = 0; i < incoming.length; i++) {
    const entry = incoming[i]!;
    const before = previous[i];
    if (before === entry) continue;
    if (before?.id !== entry.id) byId ??= new Map(previous.map((item) => [item.id, item]));
    const value = replaceEqualDeep(byId ? byId.get(entry.id) : before, entry);
    if (value !== before) unchanged = false;
    if (value !== entry) {
      merged ??= incoming.slice();
      merged[i] = value;
    }
  }
  return unchanged ? previous : merged ?? incoming;
}

function reconcileRun(previous: ActivityRun | undefined, incoming: ActivityRun): ActivityRun {
  if (!previous) return incoming;
  const entries = reconcileEntries(previous.entries, incoming.entries);
  const source = replaceEqualDeep(previous.source, incoming.source);
  const skills = replaceEqualDeep(previous.skills, incoming.skills);
  if (entries === incoming.entries && source === incoming.source && skills === incoming.skills) return incoming;
  return { ...incoming, source, skills, entries };
}

interface ActivityState {
  epoch: string;
  snapshotRevision: number;
  syncedAt: number;
  checkedAt: number;
  runs: ActivityRun[];
  loaded: boolean;
  loading: boolean;
  clearing: boolean;
  error: unknown;
  load: () => Promise<void>;
  /** 合并前台健康检查与会话静默核对；持续收帧也不能无限推迟快照核对。 */
  reconcile: (waiting?: boolean) => Promise<void>;
  clearHistory: () => Promise<void>;
  receive: (epoch: string, run: ActivityRun) => void;
  receiveMany: (epoch: string, runs: ActivityRun[]) => void;
  restore: (snapshot: ActivitySnapshot) => void;
}

/** 全局过程独立保存，快照与实时帧按修订归并，不修改任何 Web 会话。 */
export const useActivityStore = create<ActivityState>((set, get) => {
  let pendingLoad: Promise<void> | null = null;
  return {
    epoch: "", snapshotRevision: 0, syncedAt: 0, checkedAt: 0, runs: [], loaded: false, loading: false, clearing: false, error: null,
    load: () => {
      if (pendingLoad) return pendingLoad;
      const epoch = get().epoch;
      const revision = get().loaded ? get().snapshotRevision : undefined;
      set({ loading: true, checkedAt: Date.now(), error: null });
      pendingLoad = (async () => {
        try {
          const { data } = await api.get<ActivitySnapshot>("/workspace/activity", {
            params: revision != null ? { epoch, since_revision: revision } : undefined,
          });
          if (get().epoch === epoch || get().epoch === data.epoch) get().restore(data);
        } catch (error) { if (get().epoch === epoch) set({ error }); }
        finally { pendingLoad = null; set({ loading: false }); }
      })();
      return pendingLoad;
    },
    reconcile: (waiting = false) => {
      if (pendingLoad) return pendingLoad;
      const state = get();
      const elapsed = Date.now() - state.checkedAt;
      return elapsed >= 30_000 || (elapsed >= 10_000 && (waiting || (Date.now() - state.syncedAt >= 10_000 && state.runs.some(hasActiveWork))))
        ? state.load() : Promise.resolve();
    },
    clearHistory: async () => {
      if (get().clearing) return;
      const epoch = get().epoch;
      set({ clearing: true, error: null });
      try {
        const { data } = await api.delete<ActivitySnapshot>("/workspace/activity/history");
        if (get().epoch === epoch || get().epoch === data.epoch) get().restore(data);
      } catch (error) { if (get().epoch === epoch) set({ error }); }
      finally { set({ clearing: false }); }
    },
    receive: (epoch, run) => get().receiveMany(epoch, [run]),
    receiveMany: (epoch, incoming) => set((state) => {
      const runs = state.epoch === epoch ? state.runs : [];
      const snapshotRevision = state.epoch === epoch ? state.snapshotRevision : 0;
      const records = new Map(runs.map((run) => [run.id, run]));
      let changed = false;
      for (const run of incoming) {
        const previous = records.get(run.id);
        if ((!previous && run.revision <= snapshotRevision) || (previous && previous.revision >= run.revision)) continue;
        records.set(run.id, reconcileRun(previous, run));
        changed = true;
      }
      return changed ? { epoch, snapshotRevision, syncedAt: Date.now(), runs: retainRuns([...records.values()]) } : state;
    }),
    restore: (snapshot) => set((state) => {
      if (state.epoch === snapshot.epoch && snapshot.revision < state.snapshotRevision) return state;
      const current = state.epoch === snapshot.epoch ? state.runs : [];
      const records = new Map(snapshot.runs.map((run) => [run.id, run]));
      const retained = new Set(snapshot.retained_ids);
      for (const run of current) {
        const incoming = records.get(run.id);
        if (incoming) records.set(run.id, run.revision >= incoming.revision ? run : reconcileRun(run, incoming));
        else if (run.revision > snapshot.revision || retained.has(run.id)) records.set(run.id, run);
      }
      const ordered = retainRuns([...records.values()]);
      const runs = ordered.length === state.runs.length && ordered.every((run, index) => run === state.runs[index]) ? state.runs : ordered;
      return { epoch: snapshot.epoch, snapshotRevision: snapshot.revision, syncedAt: Date.now(), checkedAt: Date.now(), runs, loaded: true, error: null };
    }),
  };
});

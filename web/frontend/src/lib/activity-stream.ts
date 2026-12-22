import type { ActivityDelta, ActivityEntry, ActivityRun, ActivitySnapshot } from "./types/activity";

function appendText(entry: ActivityEntry | undefined, text: string): ActivityEntry | null {
  if (typeof text !== "string" || !entry || (entry.kind !== "text" && entry.kind !== "thinking")) return null;
  return { ...entry, content: entry.content + text };
}

function patchEntries(previous: ActivityEntry[], delta: ActivityDelta): ActivityEntry[] | null {
  const { entries, appends, entry_order: order } = delta;
  if (!Array.isArray(entries) || !Array.isArray(appends) || (order !== undefined && !Array.isArray(order))) return null;

  // 连续输出通常只追加最后一项，元数据更新不需要分配步骤列表。
  if (!order && !entries.length && appends.length <= 1) {
    if (!appends.length) return previous;
    const append = appends[0]!;
    if (!append?.id) return null;
    const last = previous.length - 1;
    const index = previous[last]?.id === append.id ? last : previous.findIndex((entry) => entry.id === append.id);
    const updated = appendText(previous[index], append.text);
    if (!updated) return null;
    const next = previous.slice();
    next[index] = updated;
    return next;
  }

  const byId = new Map(previous.map((entry) => [entry.id, entry]));
  const changed = new Set<string>();
  for (const entry of entries) {
    if (!entry?.id || changed.has(entry.id) || (!order && !byId.has(entry.id))) return null;
    byId.set(entry.id, entry);
    changed.add(entry.id);
  }
  for (const append of appends) {
    if (!append?.id || changed.has(append.id)) return null;
    const updated = appendText(byId.get(append.id), append.text);
    if (!updated) return null;
    byId.set(append.id, updated);
    changed.add(append.id);
  }
  if (!order) return Array.from(byId.values());

  // 新顺序允许淘汰旧步骤，不能遗漏本次更新或重复使用同一步骤。
  const next: ActivityEntry[] = [];
  for (const id of order) {
    const entry = byId.get(id);
    if (!entry) return null;
    next.push(entry);
    byId.delete(id);
    changed.delete(id);
  }
  return changed.size ? null : next;
}

/** 连接内重建过程增量；独立于 HTTP 快照，避免两条传输的修订交错破坏正文基线。 */
export class ActivityStreamDecoder {
  private epoch = "";
  private runs = new Map<string, ActivityRun>();

  receive(epoch: string, run: ActivityRun): ActivityRun {
    if (epoch !== this.epoch) { this.epoch = epoch; this.runs.clear(); }
    this.runs.delete(run.id);
    this.runs.set(run.id, run);
    while (this.runs.size > 20) this.runs.delete(this.runs.keys().next().value!);
    return run;
  }

  restore(snapshot: ActivitySnapshot): void {
    this.runs.clear();
    this.epoch = snapshot.epoch;
    for (const run of snapshot.runs) this.receive(snapshot.epoch, run);
  }

  apply(delta: ActivityDelta): ActivityRun | null {
    const previous = this.epoch === delta.epoch ? this.runs.get(delta.run.id) : undefined;
    if (!previous || !Number.isSafeInteger(delta.run.revision)) return null;
    if (previous.revision >= delta.run.revision) return previous;
    if (previous.revision !== delta.base_revision) return null;
    const entries = patchEntries(previous.entries, delta);
    return entries ? this.receive(delta.epoch, { ...previous, ...delta.run, entries }) : null;
  }
}

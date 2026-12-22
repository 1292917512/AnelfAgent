import { useEffect, useState } from "react";

export function sameValue(left: unknown, right: unknown): boolean {
  return Object.is(left, right) || JSON.stringify(left) === JSON.stringify(right);
}

function isConfirmed<T extends object>(source: T, pending: Partial<T> | undefined, key: keyof T, value: unknown) {
  return !(pending && key in pending) && sameValue(source[key], value);
}

/** 正在写入的键尚未确认，用户改回旧值也必须保留为新的编辑。 */
export function useDraft<T extends object>(source: T) {
  const [{ changes, pending }, setDraft] = useState<{ changes: Partial<T>; pending?: Partial<T> }>({ changes: {} });
  useEffect(() => {
    setDraft((current) => {
      const acknowledged = (Object.keys(current.changes) as (keyof T)[]).filter((key) =>
        isConfirmed(source, current.pending, key, current.changes[key]));
      if (!acknowledged.length) return current;
      const next = { ...current.changes };
      for (const key of acknowledged) delete next[key];
      return { ...current, changes: next };
    });
  }, [source, pending]);
  const dirtyKeys = (Object.keys(changes) as (keyof T)[]).filter((key) =>
    !isConfirmed(source, pending, key, changes[key]));
  const update = <K extends keyof T>(key: K, value: T[K]) => setDraft((current) => {
    const next = { ...current.changes };
    if (isConfirmed(source, current.pending, key, value)) delete next[key];
    else next[key] = value;
    return { ...current, changes: next };
  });
  const acknowledge = (submitted: Partial<T>) => setDraft((current) => {
    const next = { ...current.changes };
    for (const key of Object.keys(submitted) as (keyof T)[]) {
      if (sameValue(next[key], submitted[key])) delete next[key];
    }
    return { ...current, changes: next };
  });
  const patch: Partial<T> = {};
  for (const key of dirtyKeys) patch[key] = changes[key];
  // 直接在提交事件里登记写入，比异步请求的状态通知更早。
  const beginSave = (submitted = patch) => {
    setDraft((current) => ({ ...current, pending: submitted }));
    return submitted;
  };
  return {
    values: { ...source, ...changes }, dirtyKeys, dirty: dirtyKeys.length > 0,
    patch, update, acknowledge, reset: () => setDraft({ changes: {} }),
    saving: !!pending, beginSave, finishSave: () => setDraft((current) => ({ changes: current.changes })),
  };
}

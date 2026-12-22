import { useEffect, useState } from "react";

export function sameValue(left: unknown, right: unknown): boolean {
  return Object.is(left, right) || JSON.stringify(left) === JSON.stringify(right);
}

function isConfirmed<T extends object>(source: T, pending: Partial<T> | undefined, key: keyof T, value: unknown) {
  return !(pending && key in pending) && sameValue(source[key], value);
}

/** 正在写入的键尚未确认，用户改回旧值也必须保留为新的编辑。 */
export function useDraft<T extends object>(source: T, pending?: Partial<T>) {
  const [changes, setChanges] = useState<Partial<T>>({});
  useEffect(() => {
    setChanges((current) => {
      const acknowledged = (Object.keys(current) as (keyof T)[]).filter((key) =>
        isConfirmed(source, pending, key, current[key]));
      if (!acknowledged.length) return current;
      const next = { ...current };
      for (const key of acknowledged) delete next[key];
      return next;
    });
  }, [source, pending]);
  const dirtyKeys = (Object.keys(changes) as (keyof T)[]).filter((key) =>
    !isConfirmed(source, pending, key, changes[key]));
  const update = <K extends keyof T>(key: K, value: T[K]) => setChanges((current) => {
    const next = { ...current };
    if (isConfirmed(source, pending, key, value)) delete next[key];
    else next[key] = value;
    return next;
  });
  const acknowledge = (submitted: Partial<T>) => setChanges((current) => {
    const next = { ...current };
    for (const key of Object.keys(submitted) as (keyof T)[]) {
      if (sameValue(next[key], submitted[key])) delete next[key];
    }
    return next;
  });
  const patch: Partial<T> = {};
  for (const key of dirtyKeys) patch[key] = changes[key];
  return {
    values: { ...source, ...changes }, dirtyKeys, dirty: dirtyKeys.length > 0,
    patch, update, acknowledge, reset: () => setChanges({}),
  };
}

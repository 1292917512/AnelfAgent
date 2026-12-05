import { useLayoutEffect, useRef } from "react";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";

/** 目录重新挂载后，键盘焦点回到进入详情的卡片。 */
export function useResourceFocus(selected: string | null) {
  const last = useRef<string | null>(null);
  useLayoutEffect(() => {
    if (selected) { last.current = selected; return; }
    if (!last.current) return;
    const grid = document.querySelector(".resource-grid");
    if (!grid) return;
    grid.querySelector<HTMLButtonElement>(`[data-resource-key="${CSS.escape(last.current)}"]`)?.focus();
    last.current = null;
  });
}

/** 二级页使用可刷新地址，浏览器返回时保留目录的筛选与分页。 */
export function useDetailSelection(key: string, directoryParams?: Record<string, string>) {
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const navigate = useNavigate();
  const selected = params.get(key);
  useResourceFocus(selected);
  const open = (value: string) => {
    const next = new URLSearchParams(params);
    next.set(key, value);
    setParams(next, { replace: !!selected, state: { ...location.state, resourceDirectory: selected ? location.state?.resourceDirectory : key } });
  };
  const close = () => {
    if (location.state?.resourceDirectory === key) { void navigate(-1); return; }
    const next = new URLSearchParams(params);
    next.delete(key);
    for (const [name, value] of Object.entries(directoryParams ?? {})) next.set(name, value);
    setParams(next, { replace: true });
  };
  return { selected, open, close };
}

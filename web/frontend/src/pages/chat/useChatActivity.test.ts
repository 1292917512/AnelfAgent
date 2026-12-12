import { act, renderHook } from "@testing-library/react";
import { expect, it } from "vitest";
import type { ActivityRun } from "@/lib/types";
import { useActivityStore } from "@/stores/activity-store";
import { useChatControls } from "./useChatActivity";

const run: ActivityRun = { id: "run-A", scope: "scope-A", label: "Task", kind: "conversation", status: "running", revision: 1,
  source: { scope: "scope-A", kind: "user", channel: "webui", target: "web_user", session: "A" },
  origin_scope: "scope-A", actor: "", input: "", owner_id: "", parent_id: "", updated_at: 1, ended_at: null,
  entry_count: 0, truncated: false, started_at: 1, entries: [], can_stop: true };

it("updates the composer on control changes without rerendering for every streamed entry", () => {
  useActivityStore.setState({ runs: [run] });
  let renders = 0;
  const hook = renderHook(() => {
    renders++;
    return useChatControls("A");
  });
  expect(hook.result.current).toMatchObject({ busy: true, canStop: true, stopping: false });
  const initial = renders;
  for (let i = 1; i <= 100; i++) {
    act(() => useActivityStore.setState({ runs: [{ ...run, revision: i + 1, entry_count: 1, entries: [
      { id: "stream", kind: "thinking", content: "a".repeat(i), ts: 1 },
    ] }] }));
  }
  expect(renders - initial).toBe(0);
  act(() => useActivityStore.setState({ runs: [{ ...run, control: "stopping" }] }));
  expect(hook.result.current.stopping).toBe(true);
  act(() => useActivityStore.setState({ runs: [] }));
  expect(hook.result.current).toMatchObject({ busy: false, canStop: false, stopping: false });
  hook.unmount();
});

import type { TaskSchedule } from "@/lib/types";

export const scheduleModeLabels = {
  heartbeat: "schedule.modeHeartbeat", scheduled: "schedule.modeScheduled", idle: "schedule.modeIdle", manual: "schedule.modeManual",
} as const satisfies Record<TaskSchedule["mode"], string>;

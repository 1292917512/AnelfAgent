import { api } from "@/lib/api";
import type { LoginSession, LoginStatus, Member, Probe, Setup } from "./types";

const root = "/channels/wecom";
const local = { errorFeedback: "local" } as const;
export const wecom = {
  setup: async () => (await api.get<Setup>(`${root}/setup`)).data,
  identity: async (signal: AbortSignal) =>
    (await api.post<Member>(`${root}/identity`, {}, { ...local, signal, timeout: 45000 })).data,
  install: () => api.post<Setup>(`${root}/install`, {}, { ...local, timeout: 110000 }),
  check: (probe: Probe) => api.post<{ groups: boolean; direct: boolean }>(`${root}/check`, probe, { ...local, timeout: 90000 }),
  groups: () => api.post<Member[]>(`${root}/groups`, {}, local),
  authorize: () => api.post<LoginSession>(`${root}/qr/start`, {}, { ...local, timeout: 30000 }),
  status: (id: string) => api.get<LoginStatus>(`${root}/qr/${encodeURIComponent(id)}/status`),
  discard: (id: string) => api.delete(`${root}/qr/${encodeURIComponent(id)}`, local),
  contacts: (name: string) => api.post<Member[]>(`${root}/contacts`, { name }, local),
};

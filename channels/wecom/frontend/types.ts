export interface LoginSession {
  session_id: string;
  qr_png: string;
}

export interface LoginStatus {
  status: "wait" | "confirmed" | "timeout" | "error";
  error?: string;
}

export interface Member {
  userid: string;
  name: string;
}

export interface Setup {
  installed: boolean;
  ready: boolean;
  authorized: boolean;
  supported: boolean;
  installing: boolean;
  source: "" | "system" | "channel";
  version: string;
  recommended: string;
  issue: string;
  connection_error?: string;
  status: string;
}

export interface Probe {
  name: string;
  userid: string;
  peers: string;
  groups: boolean;
}

/** 实时语音通话的连接、重挂与会话状态。 */
import i18n from "@/i18n";
import { CAPTURE_RATE, RealtimeAudio } from "./realtime-audio";
import type { VoiceDesktopReceipt, VoiceDesktopTask } from "./types";

export type RtState = "listening" | "thinking" | "speaking";

/** 通话模式：free=自由通话（端点检测裁决轮次）/ ptt=点按通话（按住说话） */
export type CallMode = "free" | "ptt";

export interface RtEvent {
  type: string;
  [key: string]: unknown;
}

export interface RealtimeVoiceCallbacks {
  onState?: (state: RtState, turnId: number) => void;
  onPartial?: (text: string) => void;
  onFinal?: (text: string, role?: string) => void;
  /** 语音收束进入定稿（转写进行中，直至 rt_final/rt_error） */
  onFinalizing?: () => void;
  /** 上行输入电平（0..1，麦克风 RMS；约每帧回调一次） */
  onLevel?: (level: number) => void;
  onAudioDone?: (turnId: number, interrupted: boolean) => void;
  onDesktop?: (receipt?: VoiceDesktopReceipt) => void;
  onDesktopTask?: (state?: VoiceDesktopTask) => void;
  onDesktopMode?: (enabled: boolean) => void;
  onError?: (message: string, level?: string) => void;
  onReconnecting?: (connecting: boolean) => void;
  onClose?: () => void;
}

export interface RealtimeVoiceOptions {
  userId?: string;
  userName?: string;
  chatId?: string;
  /** 通话模式（默认 free）；ptt 模式下仅在按住期发送音频帧 */
  callMode?: CallMode;
}

function parseEvent(data: string): RtEvent | undefined {
  try {
    const event: RtEvent = JSON.parse(data);
    if (typeof event?.type === "string") return event;
  } catch { /* 忽略非协议帧 */ }
}

function statusDetail(event: RtEvent): string {
  const detail = event.message;
  return detail && typeof detail === "object" && "details" in detail && typeof detail.details === "string"
    ? detail.details : i18n.t("voiceError", { ns: "chat" });
}

class VoiceRejected extends Error {}

/** 每次通话只有一个生命周期。初始握手失败直接释放，已接通后的断线才尝试重挂。 */
export class RealtimeVoiceClient {
  private call?: AbortController;
  private socket?: WebSocket;
  private readonly audio = new RealtimeAudio();
  private active = false;
  private mode: CallMode;
  private pttPressed = false;
  private backlog: "clear" | "dropping" | "reported" = "clear";
  private inputMode: CallMode = "free";
  private inputOpen = false;
  private releasing = false;
  private latestTurn = 0;
  private desktopRevision = 0;
  private desktopId = "";
  private captionRole = "";

  constructor(
    private cb: RealtimeVoiceCallbacks,
    private opts: RealtimeVoiceOptions = {},
  ) {
    this.mode = opts.callMode ?? "free";
  }

  get isActive(): boolean {
    return this.active;
  }

  get callMode(): CallMode {
    return this.mode;
  }

  async start(): Promise<void> {
    if (this.call) return;
    const call = new AbortController();
    this.call = call;
    try {
      await this.audio.start(call.signal, ({ frame, level }) => {
        if (!this.inputOpen || this.socket?.readyState !== WebSocket.OPEN) return;
        // 不让过期语音跟在新一轮输入后到达。队列恢复后只发送新帧。
        const congested = this.backlog !== "clear";
        if (this.socket.bufferedAmount > (congested ? CAPTURE_RATE / 2 : CAPTURE_RATE * 2)) {
          // 每轮残缺录音分别通知服务端，持续拥塞只提醒用户一次。
          if (this.backlog !== "reported") this.send({ action: "voice_gap" });
          this.backlog = "reported";
          if (!congested) this.cb.onError?.(i18n.t("call.slowUpload", { ns: "chat" }), "info");
          return;
        }
        this.backlog = "clear";
        this.socket.send(frame);
        this.cb.onLevel?.(level);
      }, () => {
        if (this.call !== call) return;
        this.stop();
        this.cb.onError?.(i18n.t("call.micEnded", { ns: "chat" }));
        this.cb.onClose?.();
      });
      if (!call.signal.aborted) await this.connect(call.signal);
    } catch (error) {
      if (call.signal.aborted) return;
      this.stop();
      throw error;
    }
  }

  private async connect(signal: AbortSignal): Promise<void> {
    const url = new URL("/api/chat/ws", location.href);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const { userId, userName, chatId } = this.opts;
    if (userId) url.searchParams.set("user_id", userId);
    if (userName) url.searchParams.set("user_name", userName);
    if (chatId) url.searchParams.set("chat_id", chatId);
    const ws = new WebSocket(url);
    this.socket = ws;
    this.latestTurn = 0;
    this.captionRole = "";
    ws.binaryType = "arraybuffer";

    let sentMode = this.mode;
    try {
      await new Promise<void>((resolve, reject) => {
        const finish = (error?: Error) => {
          clearTimeout(timer);
          signal.removeEventListener("abort", cancel);
          ws.onopen = ws.onerror = ws.onclose = null;
          if (error) reject(error);
          else resolve();
        };
        const cancel = () => finish(new Error("Aborted"));
        const failed = () => finish(new Error(i18n.t("voiceConnectFailed", { ns: "chat" })));
        const timer = setTimeout(() => finish(new Error(i18n.t("voiceServiceTimeout", { ns: "chat" }))), 8000);
        signal.addEventListener("abort", cancel, { once: true });
        ws.onclose = ws.onerror = failed;
        ws.onopen = () => {
          sentMode = this.mode;
          ws.send(JSON.stringify({
            action: "voice_start", mode: "realtime", sample_rate: CAPTURE_RATE, input_type: "audio", playback_ack: true,
            user_id: userId, user_name: userName, chat_id: chatId, call_mode: sentMode,
          }));
        };
        ws.onmessage = (event) => {
          if (ws !== this.socket) return;
          if (event.data instanceof ArrayBuffer) {
            this.audio.play(event.data);
            return;
          }
          if (typeof event.data !== "string") return;
          const message = parseEvent(event.data);
          if (!message) return;
          if (message.type === "voice_ack") {
            finish(message.active === false || message.ok === false
              ? new VoiceRejected(i18n.t("voiceStartFailed", { ns: "chat" })) : undefined);
          } else if (message.type === "status") {
            finish(new VoiceRejected(statusDetail(message)));
          } else this.handleEvent(message);
        };
      });
    } catch (error) {
      if (this.socket === ws) this.closeSocket();
      throw error;
    }
    if (signal.aborted) return;
    this.active = true;
    this.backlog = "clear";
    ws.onmessage = (event) => {
      if (ws !== this.socket) return;
      if (event.data instanceof ArrayBuffer) {
        this.audio.play(event.data);
      } else {
        const message = parseEvent(event.data);
        if (message) this.handleEvent(message);
      }
    };
    ws.onclose = () => {
      if (this.socket !== ws || signal.aborted) return;
      this.closeSocket();
      this.cb.onPartial?.("");
      void this.reconnect(signal);
    };
    this.inputMode = sentMode;
    if (sentMode === "ptt" && !this.pttPressed) this.send({ action: "ptt_state", active: false });
    this.updateMic();
  }

  private async reconnect(signal: AbortSignal): Promise<void> {
    this.cb.onReconnecting?.(true);
    for (let attempt = 1; attempt <= 3; attempt++) {
      await new Promise<void>((resolve) => {
        const timer = setTimeout(finish, 400 * attempt);
        function finish() {
          clearTimeout(timer);
          signal.removeEventListener("abort", finish);
          resolve();
        }
        signal.addEventListener("abort", finish, { once: true });
      });
      if (signal.aborted) return;
      try {
        await this.connect(signal);
        if (!signal.aborted) this.cb.onReconnecting?.(false);
        return;
      } catch (error) {
        if (signal.aborted) return;
        if (error instanceof VoiceRejected) {
          this.cb.onError?.(error.message);
          break;
        }
        if (attempt === 3) this.cb.onError?.(i18n.t("voiceConnectFailed", { ns: "chat" }));
      }
    }
    this.stop();
    this.cb.onClose?.();
  }

  private send(message: { action: string; active?: boolean; call_mode?: CallMode; enabled?: boolean; operation_id?: string }): void {
    if ((this.active || message.action === "voice_end") && this.socket?.readyState === WebSocket.OPEN) {
      this.socket.send(JSON.stringify(message));
    }
  }

  /** 本地按键可随时改变。上行按旧轮尾音、松开、切模式、下一次按下的顺序发送。 */
  private updateMic(): void {
    const ws = this.socket;
    if (!ws || !this.active || this.releasing) return;
    const enabled = this.mode === "free" || this.pttPressed;
    if (this.inputOpen && (this.inputMode !== this.mode || !enabled)) {
      this.releasing = true;
      void this.audio.flushMic().then(() => {
        if (ws !== this.socket) return;
        this.inputOpen = false;
        this.releasing = false;
        if (this.inputMode === "ptt") this.send({ action: "ptt_state", active: false });
        this.cb.onLevel?.(0);
        this.updateMic();
      });
      return;
    }
    if (this.inputMode !== this.mode) {
      this.inputMode = this.mode;
      this.send({ action: "call_mode", call_mode: this.mode });
    }
    if (enabled === this.inputOpen) return;
    this.inputOpen = enabled;
    if (enabled && this.backlog === "reported") this.backlog = "dropping";
    if (enabled && this.mode === "ptt") this.send({ action: "ptt_state", active: true });
    this.audio.enableMic(enabled);
  }

  setCallMode(mode: CallMode): void {
    if (mode === this.mode) return;
    this.pttPressed = false;
    this.cb.onDesktopMode?.(false);
    this.mode = mode;
    this.updateMic();
  }

  setDesktopMode(enabled: boolean): void {
    if (this.mode === "ptt") this.send({ action: "voice_desktop_mode", enabled });
  }

  stopDesktop(operationId: string): void {
    if (operationId && operationId === this.desktopId) {
      this.send({ action: "voice_desktop_stop", operation_id: operationId });
    }
  }

  private desktopEvent(msg: RtEvent): void {
    const { state, operation_id: operationId, revision } = msg;
    if (typeof operationId !== "string" || !operationId || typeof revision !== "number" ||
        !Number.isSafeInteger(revision) || revision <= this.desktopRevision) return;
    if (state !== "running" && state !== "paused" && state !== "verifying" &&
        state !== "stopping" && state !== "settled") return;
    this.desktopRevision = revision;
    this.desktopId = state === "settled" ? "" : operationId;
    this.cb.onDesktop?.({
      operationId, state,
      completed: typeof msg.completed === "number" ? msg.completed : undefined,
      total: typeof msg.total === "number" ? msg.total : undefined,
      inputReleased: typeof msg.input_released === "boolean" ? msg.input_released : undefined,
      partial: msg.input_outcome === "partial",
      notStarted: msg.input_outcome === "not_started",
      cancelled: msg.status === "cancelled",
      confirmed: msg.effect === "confirmed",
    });
  }

  pttDown(): void {
    if (!this.active || this.mode !== "ptt" || this.pttPressed) return;
    this.pttPressed = true;
    this.cb.onDesktopTask?.();
    if (!this.desktopId && this.desktopRevision) this.cb.onDesktop?.();
    this.updateMic();
  }

  pttUp(): void {
    if (!this.pttPressed) return;
    this.pttPressed = false;
    this.updateMic();
  }

  private finishPlayback(msg: RtEvent): void {
    const ws = this.socket;
    const turnId = Number(msg.turn_id ?? 0);
    if (msg.interrupted) {
      this.audio.interrupt();
      this.cb.onAudioDone?.(turnId, true);
      return;
    }
    this.audio.finishPlayback((samples) => {
      if (!ws || ws !== this.socket || ws.readyState !== WebSocket.OPEN) return;
      if (typeof msg.playback_id === "string") {
        ws.send(JSON.stringify({
          action: "voice_play_end", turn_id: turnId, playback_id: msg.playback_id, samples,
        }));
      }
      this.cb.onAudioDone?.(turnId, false);
    });
  }

  private handleEvent(msg: RtEvent): void {
    if (["rt_partial", "rt_finalizing", "rt_final", "rt_state"].includes(msg.type) && typeof msg.turn_id === "number") {
      if (msg.turn_id < this.latestTurn) return;
      this.latestTurn = msg.turn_id;
    }
    switch (msg.type) {
      case "rt_desktop":
        this.desktopEvent(msg);
        break;
      case "rt_desktop_task":
        if (!this.pttPressed && typeof msg.turn_id === "number" && msg.turn_id >= this.latestTurn &&
            (msg.state === "accepted" || msg.state === "failed" || msg.state === "replied")) {
          this.cb.onDesktopTask?.(msg.state);
        }
        break;
      case "rt_desktop_mode":
        this.cb.onDesktopMode?.(this.mode === "ptt" && msg.ok === true && msg.enabled === true);
        break;
      case "voice_desktop_stop_ack":
        if (msg.ok === false && msg.operation_id === this.desktopId) {
          this.cb.onError?.(i18n.t("call.stopExpired", { ns: "chat" }), "info");
        }
        break;
      case "rt_state":
        if (msg.state === "listening" || msg.state === "thinking" || msg.state === "speaking") {
          this.cb.onState?.(msg.state, Number(msg.turn_id ?? 0));
        }
        break;
      case "rt_partial":
        this.captionRole = String(msg.role ?? "user");
        this.cb.onPartial?.(String(msg.text ?? ""));
        break;
      case "rt_finalizing":
        this.cb.onFinalizing?.();
        break;
      case "rt_final":
        if (this.captionRole === "assistant" && msg.role === "assistant") {
          this.captionRole = "";
          this.cb.onPartial?.("");
        }
        this.cb.onFinal?.(String(msg.text ?? ""), msg.role ? String(msg.role) : undefined);
        break;
      case "audio_done":
        this.finishPlayback(msg);
        break;
      case "reply":
        // 思维回复定稿（与语音同轮）：进轮次日志
        this.cb.onFinal?.(String(msg.content ?? ""), "assistant");
        break;
      case "rt_error":
        this.cb.onError?.(
          String(msg.message ?? i18n.t("voiceChannelError", { ns: "chat" })),
          msg.level ? String(msg.level) : undefined);
        if (msg.closed === true) {
          this.stop();
          this.cb.onClose?.();
        }
        break;
      case "status":
        this.cb.onError?.(statusDetail(msg));
        break;
    }
  }

  setOutputVolume(volume: number): void {
    this.audio.setVolume(volume);
  }

  private closeSocket(): void {
    this.active = false;
    this.pttPressed = false;
    this.desktopId = "";
    this.latestTurn = this.desktopRevision = 0;
    this.cb.onDesktop?.();
    this.cb.onDesktopTask?.();
    this.cb.onDesktopMode?.(false);
    const ws = this.socket;
    this.socket = undefined;
    this.inputOpen = false;
    this.releasing = false;
    this.audio.enableMic(false);
    this.audio.interrupt();
    this.cb.onLevel?.(0);
    if (!ws) return;
    ws.onopen = ws.onmessage = ws.onclose = ws.onerror = null;
    ws.close();
  }

  stop(): void {
    if (!this.call) return;
    this.call?.abort();
    this.call = undefined;
    this.send({ action: "voice_end" });
    this.closeSocket();
    this.audio.stop();
  }
}

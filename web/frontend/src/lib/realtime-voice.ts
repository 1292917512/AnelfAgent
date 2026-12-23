/** 实时语音通话的连接、重挂与会话状态。 */
import i18n from "@/i18n";
import { CAPTURE_RATE, RealtimeAudio } from "./realtime-audio";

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
  private congested = false;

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
        if (!this.shouldSendAudio() || this.socket?.readyState !== WebSocket.OPEN) return;
        // 不让过期语音跟在新一轮输入后到达。队列恢复后只发送新帧。
        const queued = this.socket.bufferedAmount;
        if (queued > CAPTURE_RATE * 2) {
          if (!this.congested) this.cb.onError?.(i18n.t("call.slowUpload", { ns: "chat" }), "info");
          this.congested = true;
          return;
        }
        if (this.congested && queued > CAPTURE_RATE / 2) return;
        this.congested = false;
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
            action: "voice_start", mode: "realtime", sample_rate: CAPTURE_RATE, input_type: "audio",
            user_id: userId, user_name: userName, chat_id: chatId, call_mode: sentMode,
          }));
        };
        ws.onmessage = (event) => {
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
    this.congested = false;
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
      this.updateMic();
      void this.reconnect(signal);
    };
    if (sentMode !== this.mode) this.send({ action: "call_mode", call_mode: this.mode });
    if (this.pttPressed) this.send({ action: "ptt_state", active: true });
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

  private send(message: { action: string; active?: boolean; call_mode?: CallMode }): void {
    if ((this.active || message.action === "voice_end") && this.socket?.readyState === WebSocket.OPEN) {
      this.socket.send(JSON.stringify(message));
    }
  }

  private shouldSendAudio(): boolean {
    return this.active && (this.mode === "free" || this.pttPressed);
  }

  private updateMic(): void {
    const enabled = this.shouldSendAudio();
    this.audio.enableMic(enabled);
    if (!enabled) this.cb.onLevel?.(0);
  }

  setCallMode(mode: CallMode): void {
    if (mode === this.mode) return;
    this.pttUp();
    this.mode = mode;
    this.send({ action: "call_mode", call_mode: mode });
    this.updateMic();
  }

  pttDown(): void {
    if (this.mode !== "ptt" || this.pttPressed) return;
    this.pttPressed = true;
    this.send({ action: "ptt_state", active: true });
    this.updateMic();
  }

  pttUp(): void {
    if (!this.pttPressed) return;
    this.pttPressed = false;
    this.updateMic();
    this.send({ action: "ptt_state", active: false });
  }

  private handleEvent(msg: RtEvent): void {
    switch (msg.type) {
      case "rt_state":
        if (msg.state === "listening" || msg.state === "thinking" || msg.state === "speaking") {
          this.cb.onState?.(msg.state, Number(msg.turn_id ?? 0));
        }
        break;
      case "rt_partial":
        this.cb.onPartial?.(String(msg.text ?? ""));
        break;
      case "rt_finalizing":
        this.cb.onFinalizing?.();
        break;
      case "rt_final":
        this.cb.onFinal?.(String(msg.text ?? ""), msg.role ? String(msg.role) : undefined);
        break;
      case "audio_done":
        if (msg.interrupted) this.audio.interrupt();
        this.cb.onAudioDone?.(Number(msg.turn_id ?? 0), Boolean(msg.interrupted));
        break;
      case "reply":
        // 思维回复定稿（与语音同轮）：进轮次日志
        this.cb.onFinal?.(String(msg.content ?? ""), "assistant");
        break;
      case "rt_error":
        this.cb.onError?.(
          String(msg.message ?? i18n.t("voiceChannelError", { ns: "chat" })),
          msg.level ? String(msg.level) : undefined);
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
    const ws = this.socket;
    this.socket = undefined;
    if (!ws) return;
    ws.onopen = ws.onmessage = ws.onclose = ws.onerror = null;
    ws.close();
  }

  stop(): void {
    this.call?.abort();
    this.call = undefined;
    this.pttPressed = false;
    this.send({ action: "voice_end" });
    this.closeSocket();
    this.audio.stop();
  }
}

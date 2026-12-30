import { expect, installEventStream, openWebChat, test, type Page } from "./fixtures";

declare global {
  interface Window {
    testVoiceTracks: MediaStreamTrack[];
  }
}

/** 只向真实 AudioWorklet 送合成信号，不访问浏览器的录音设备。 */
async function openCall(page: Page, delayInput = false) {
  await installEventStream(page);
  await page.addInitScript((wait) => {
    window.testVoiceTracks = [];
    Object.defineProperty(navigator, "mediaDevices", { value: {
      getUserMedia: async () => {
        const context = new AudioContext({ sampleRate: 16000 });
        const input = context.createMediaStreamDestination();
        const tone = context.createOscillator();
        tone.connect(input);
        tone.start();
        window.testVoiceTracks.push(...input.stream.getTracks());
        if (wait) await new Promise((resolve) => window.addEventListener("grant-input", resolve, { once: true }));
        return input.stream;
      },
    } });
  }, delayInput);
  await page.goto("/webui/");
  await openWebChat(page);
  await page.getByTitle("Start realtime voice call (this chat)").click();
  await expect.poll(() => page.evaluate(() => window.testVoiceTracks.length)).toBe(1);
}

function tracks(page: Page) {
  return page.evaluate(() => window.testVoiceTracks.map((track) => track.readyState));
}

test("hanging up while waiting for input stops a late track without connecting", async ({ page }) => {
  let connected = false;
  await page.routeWebSocket("**/api/chat/ws**", () => { connected = true; });
  await openCall(page, true);
  await page.getByTitle("Hang up").click();
  await page.evaluate(() => window.dispatchEvent(new Event("grant-input")));
  await expect.poll(() => tracks(page)).toEqual(["ended"]);
  expect(connected).toBe(false);
  await expect(page.getByTitle("Start realtime voice call (this chat)")).toBeVisible();
});

test("playback reports the sample count and never acknowledges interrupted audio", async ({ page }) => {
  const receipts: { playback_id: string; turn_id: number; samples: number }[] = [];
  let negotiated = false;
  const silence = Buffer.alloc(8 + 2 * 1920);
  silence.write("NEKO");
  silence.writeUInt32LE(16000, 4);
  await page.routeWebSocket("**/api/chat/ws**", (socket) => {
    socket.onMessage((raw) => {
      if (typeof raw !== "string") return;
      const command = JSON.parse(raw);
      if (command.action === "voice_start") {
        negotiated = command.playback_ack;
        socket.send(JSON.stringify({ type: "voice_ack", active: true }));
        socket.send(silence);
        socket.send(JSON.stringify({ type: "audio_done", turn_id: 1, playback_id: "cancel" }));
        socket.send(JSON.stringify({ type: "audio_done", turn_id: 1, interrupted: true }));
        socket.send(silence);
        socket.send(silence);
        socket.send(JSON.stringify({ type: "audio_done", turn_id: 2, playback_id: "current" }));
      } else if (command.action === "voice_play_end") {
        receipts.push(command);
      }
    });
  });
  await openCall(page);
  await expect.poll(() => receipts).toEqual([
    { action: "voice_play_end", turn_id: 2, playback_id: "current", samples: 3840 },
  ]);
  expect(negotiated).toBe(true);
  await page.getByTitle("Hang up").click();
  await expect.poll(() => tracks(page)).toEqual(["ended"]);
});

test("keyboard PTT stops on focus loss and stops sending microphone frames", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("realtime_call_mode", "ptt"));
  let pressed = false;
  let frames = 0;
  let leaks = 0;
  await page.routeWebSocket("**/api/chat/ws**", (socket) => {
    socket.onMessage((raw) => {
      if (typeof raw !== "string") {
        if (!pressed) leaks++;
        frames++;
        return;
      }
      const command = JSON.parse(raw);
      if (command.action === "voice_start") socket.send(JSON.stringify({ type: "voice_ack", active: true }));
      if (command.action === "ptt_state") pressed = command.active;
    });
  });
  await openCall(page);
  await page.getByRole("button", { name: "Hold to talk" }).focus();
  await page.keyboard.down("Space");
  await expect.poll(() => frames).toBeGreaterThan(1);
  await page.getByRole("button", { name: "PTT", exact: true }).focus();
  await expect.poll(() => pressed).toBe(false);
  await page.keyboard.up("Space");
  await expect.poll(() => page.evaluate(() => window.testVoiceTracks[0]?.enabled)).toBe(false);
  await page.getByTitle("Hang up").click();
  expect(leaks).toBe(0);
});

test("a dropped call resumes once with the same microphone and valid PCM frames", async ({ page }) => {
  const starts: number[] = [];
  const frames: Buffer[] = [];
  let ended = false;
  await page.routeWebSocket("**/api/chat/ws**", (socket) => {
    socket.onMessage((data) => {
      if (typeof data !== "string") {
        if (data.subarray(8).some((byte) => byte !== 0)) frames.push(data);
        if (starts.length === 1 && frames.length === 1) void socket.close({ code: 1001 });
        return;
      }
      const command = JSON.parse(data);
      if (command.action === "voice_start") {
        starts.push(command.sample_rate);
        socket.send(JSON.stringify({ type: "voice_ack", active: true }));
      }
      if (command.action === "voice_end") ended = true;
    });
  });
  await openCall(page);
  await expect.poll(() => starts).toEqual([16000, 16000]);
  await expect.poll(() => frames.length).toBeGreaterThan(1);
  await expect(page.getByText("Listening", { exact: true })).toBeVisible();
  expect(await tracks(page)).toEqual(["live"]);
  await page.getByTitle("Hang up").click();
  await expect.poll(() => ended).toBe(true);
  expect(await tracks(page)).toEqual(["ended"]);
  for (const frame of frames) {
    expect(frame.toString("ascii", 0, 4)).toBe("NEKO");
    expect(frame.readUInt32LE(4)).toBe(16000);
    expect(frame.length).toBe(8 + 960 * 2);
  }
});

test("desktop shortcuts require opt-in and stopping waits for the release receipt", async ({ page }) => {
  const commands: unknown[] = [];
  await page.routeWebSocket("**/api/chat/ws**", (socket) => {
    const action = { type: "rt_desktop", operation_id: "voice-id", turn_id: 2 };
    socket.onMessage((raw) => {
      if (typeof raw !== "string") return;
      const command = JSON.parse(raw);
      if (command.action === "voice_start") socket.send(JSON.stringify({ type: "voice_ack", active: true }));
      if (command.action === "voice_desktop_mode") {
        commands.push(command);
        socket.send(JSON.stringify({ type: "rt_desktop_mode", enabled: command.enabled, ok: true }));
        socket.send(JSON.stringify({ ...action, revision: 1, state: "running" }));
      }
      if (command.action === "voice_desktop_stop") {
        commands.push(command);
        socket.send(JSON.stringify({ ...action, revision: 2, state: "stopping" }));
        socket.send(JSON.stringify({ ...action, revision: 3, state: "settled", completed: 3, total: 5,
          input_released: true, input_outcome: "partial", status: "cancelled" }));
      }
    });
  });
  await openCall(page);
  const optIn = page.getByRole("button", { name: "Desktop shortcuts" });
  await page.getByRole("button", { name: "PTT", exact: true }).click();
  await expect(optIn).toHaveAttribute("aria-pressed", "false");
  await optIn.click();
  await expect(optIn).toHaveAttribute("aria-pressed", "true");
  const stop = page.getByRole("button", { name: "Stop desktop action" });
  await stop.click();
  await expect(page.getByText("Partial input sent. Controls released. · 3 / 5")).toBeVisible();
  await expect(stop).toHaveCount(0);
  expect(commands).toEqual([{ action: "voice_desktop_mode", enabled: true },
    { action: "voice_desktop_stop", operation_id: "voice-id" }]);
  await page.getByTitle("Hang up").click();
});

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

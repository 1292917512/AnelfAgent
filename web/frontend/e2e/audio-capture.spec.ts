import { test, expect } from "./fixtures";

test.beforeEach(async ({ page }) => {
  await page.route("**/api/audio/status", route => route.fulfill({ json: {
    asr_available: true, voiceprint_available: false, tts_available: false,
    realtime: { enabled: true, mode: "cascade", sessions: 0, states: {} },
    capture: { max_ms: 3000, can_retain: true, retention_days: 7 },
    injection: { active: true }, library: {},
  } }));
  await page.addInitScript(() => {
    const devices = navigator.mediaDevices;
    devices.enumerateDevices = async () => [
      { kind: "audioinput", deviceId: "test", label: "Test input", groupId: "", toJSON() { return {}; } },
    ];
    const stream = () => {
      const context = new AudioContext({ sampleRate: 48000 });
      const sound = context.createOscillator();
      const destination = context.createMediaStreamDestination();
      sound.connect(destination);
      sound.start();
      const track = destination.stream.getAudioTracks()[0];
      if (!track) throw new Error("No synthetic audio");
      const stop = track.stop.bind(track);
      track.stop = () => {
        document.body.dataset.audioStopped = "yes";
        stop();
        sound.stop();
        void context.close();
      };
      return destination.stream;
    };
    devices.getUserMedia = async (options) => {
      document.body.dataset.mic = JSON.stringify(options?.audio);
      return stream();
    };
    devices.getDisplayMedia = async () => {
      const video = document.createElement("canvas").captureStream(1);
      const track = video.getVideoTracks()[0];
      if (!track) throw new Error("No synthetic video");
      const stop = track.stop.bind(track);
      track.stop = () => { stop(); document.body.dataset.videoStopped = track.readyState; };
      if (document.body.dataset.silent) return video;
      const result = stream();
      result.addTrack(track);
      return result;
    };
  });
});

test("shared audio stops video, previews locally and uploads a bounded voice stream on request", async ({ page }, info) => {
  const requests: { body: Buffer | null; params: URLSearchParams; mime: string | undefined }[] = [];
  await page.route("**/api/audio/capture?*", route => {
    const request = route.request();
    requests.push({ body: request.postDataBuffer(), params: new URL(request.url()).searchParams,
      mime: request.headers()["content-type"] });
    return route.fulfill({ json: { segments: 1, ids: [73], retained: true, duration_ms: 3000 } });
  });
  await page.goto("/webui/sound");
  await page.getByRole("button", { name: "Record shared audio" }).click();
  await expect(page.locator("body")).toHaveAttribute("data-video-stopped", "ended");
  await expect(page.getByRole("meter")).toBeVisible();
  await expect.poll(() => page.getByRole("meter").evaluate((e: HTMLMeterElement) => e.value)).toBeGreaterThan(0);
  const audio = page.locator('audio[aria-label="Local preview"]');
  await expect(audio).toBeVisible({ timeout: 8000 });
  await expect(page.locator("body")).toHaveAttribute("data-audio-stopped", "yes");
  await expect.poll(() => audio.evaluate((e: HTMLAudioElement) => e.duration)).toBeGreaterThan(1);
  expect(await audio.evaluate((e: HTMLAudioElement) => e.duration)).toBeLessThanOrEqual(3);
  expect(requests).toHaveLength(0);
  const keep = page.getByRole("switch", { name: "Keep audio for replay" });
  await expect(keep).not.toBeChecked();
  await keep.click();
  await expect(keep).toBeChecked();
  await page.screenshot({ path: info.outputPath("capture-preview.png"), fullPage: true, animations: "disabled" });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.getByRole("button", { name: "Transcribe and save" }).click();
  await expect(page.getByText(/Saved transcript #73/)).toBeVisible();
  await expect(audio).toHaveCount(0);
  expect(requests).toHaveLength(1);
  const uploaded = requests[0];
  if (!uploaded?.body) throw new Error("Missing clip");
  expect(uploaded.params.get("source")).toBe("shared");
  expect(uploaded.params.get("keep")).toBe("true");
  expect(uploaded.mime).toBe("application/octet-stream");
  expect(uploaded.body.length).toBeLessThanOrEqual(50 * 1928);
  for (let i = 0; i < uploaded.body.length; i += 1928) {
    expect(uploaded.body.toString("ascii", i, i + 4)).toBe("NEKO");
    expect(uploaded.body.readUInt32LE(i + 4)).toBe(16000);
  }
});

test("a share without audio never falls back to a mic, device selection and discard stay local", async ({ page }) => {
  let sent = false;
  await page.route("**/api/audio/capture?*", route => { sent = true; return route.abort(); });
  await page.goto("/webui/sound");
  const mic = page.getByRole("button", { name: "Record microphone" });
  await expect(mic).toBeVisible();
  await page.evaluate(() => { document.body.dataset.silent = "1"; });
  await page.getByRole("button", { name: "Record shared audio" }).click();
  await expect(page.getByText(/No audio track received/)).toBeVisible();
  expect(await page.locator("body").getAttribute("data-mic")).toBeNull();
  await page.getByRole("combobox", { name: /Microphone for recordings/ }).selectOption("test");
  await mic.click();
  await expect(page.locator("body")).toHaveAttribute("data-mic", /"exact":"test"/);
  await expect(page.locator("body")).toHaveAttribute("data-mic", /"autoGainControl":false/);
  await expect(page.getByText(/Microphone · 0\.[3-9] s|Microphone · [1-3]\./)).toBeVisible();
  await page.getByRole("button", { name: "Stop and preview" }).click();
  await expect(page.locator('audio[aria-label="Local preview"]')).toBeVisible();
  await page.getByRole("button", { name: "Discard" }).click();
  await expect(page.getByRole("combobox", { name: /Microphone for recordings/ })).toHaveValue("test");
  await expect(page.locator("body")).toHaveAttribute("data-audio-stopped", "yes");
  expect(sent).toBe(false);
});

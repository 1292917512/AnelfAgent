import { useEffect, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Mic, MonitorSpeaker, Square } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Card } from "@/components/common/Card";
import { Button, Select, Switch } from "@/components/ui";
import { apiErrorMessage, audioApi } from "@/lib/api";
import { preferredMicrophone, selectMicrophone } from "@/lib/audio-input";
import type { CaptureSettings, CaptureSource } from "@/lib/types";
import { previewWav, useAudioCapture } from "./useAudioCapture";

function MicrophonePicker() {
  const { t } = useTranslation("sound");
  const [devices, setDevices] = useState<MediaDeviceInfo[]>([]);
  const [id, setId] = useState(preferredMicrophone);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const media = navigator.mediaDevices;
    if (!media?.enumerateDevices) return;
    let active = true;
    const refresh = () => {
      void media.enumerateDevices().then((list) => {
        if (active) setDevices(list.filter((d) => d.kind === "audioinput" && d.deviceId && d.deviceId !== "default"));
      }).catch(() => { if (active) setDevices([]); });
    };
    refresh();
    media.addEventListener?.("devicechange", refresh);
    return () => { active = false; media.removeEventListener?.("devicechange", refresh); };
  }, []);
  return <>
    <label className="grid min-w-0 gap-1.5 text-xs text-muted">
      {t("capture.device")}
      <Select value={id} onChange={(event) => {
        try {
          selectMicrophone(event.target.value);
          setId(event.target.value);
          setFailed(false);
        } catch { setFailed(true); }
      }}>
        <option value="">{t("capture.defaultDevice")}</option>
        {id && !devices.some((d) => d.deviceId === id) && <option value={id}>{t("capture.missingDevice")}</option>}
        {devices.map((d, i) => <option value={d.deviceId} key={d.deviceId}>{d.label || t("capture.unnamed", { number: i + 1 })}</option>)}
      </Select>
    </label>
    {failed && <p role="alert" className="text-xs text-danger">{t("capture.preferenceFailed")}</p>}
  </>;
}

export function BrowserCapturePanel({ settings, available }: { settings: CaptureSettings; available: boolean }) {
  const { t } = useTranslation("sound");
  const client = useQueryClient();
  const { clip, phase, source, duration, level, begin, discard, finish, error } = useAudioCapture(settings.max_ms);
  const [keep, setKeep] = useState(false);
  const player = useRef<HTMLAudioElement>(null);
  const mic = !!navigator.mediaDevices?.getUserMedia;
  const shared = !!navigator.mediaDevices?.getDisplayMedia;
  const submit = useMutation({
    mutationFn: async () => {
      if (!clip) throw new Error(t("capture.tooShort"));
      const frames = new Blob(clip.frames, { type: "application/octet-stream" });
      return (await audioApi.capture(frames, clip.source, clip.startedMs, keep && settings.can_retain)).data;
    },
    retry: false, gcTime: 0,
    onSuccess: () => {
      discard();
      for (const key of ["audioStatus", "audioStats", "audioRecordings", "audioSegments", "audioTimeline"]) {
        void client.invalidateQueries({ queryKey: [key] });
      }
    },
  });
  useEffect(() => {
    const audio = player.current;
    if (!clip || !audio) return;
    const url = URL.createObjectURL(previewWav(clip));
    audio.src = url;
    return () => {
      audio.pause();
      audio.removeAttribute("src");
      URL.revokeObjectURL(url);
    };
  }, [clip]);

  function record(next: CaptureSource) {
    submit.reset();
    setKeep(false);
    void begin(next);
  }
  const result = submit.data;
  const seconds = (duration / 1000).toFixed(1);
  return <Card title={t("capture.title")} subtitle={t("capture.hint", { seconds: settings.max_ms / 1000 })}>
    <div className="grid min-w-0 grid-cols-1 gap-3 text-sm">
      {phase === "idle" && <>
        {mic && <MicrophonePicker />}
        <div className="flex flex-wrap gap-2">
          <Button disabled={!available || !mic} onClick={() => record("microphone")}><Mic size={15} />{t("capture.mic")}</Button>
          <Button disabled={!available || !shared} onClick={() => record("shared")}><MonitorSpeaker size={15} />{t("capture.share")}</Button>
        </div>
        <p className="text-xs leading-relaxed text-muted">{t(!available ? "analyzeUnavailable" : !mic && !shared
          ? "capture.unsupported" : shared ? "capture.shareHint" : "capture.noSharing")}</p>
      </>}
      {phase === "asking" && <p role="status">{t("capture.asking")}</p>}
      {(phase === "listening" || phase === "stopping" || phase === "ready") && <div className="flex items-center gap-3">
        <span className="shrink-0 tabular-nums">{t("capture." + source)} · {t("capture.seconds", { seconds })}</span>
        {phase === "listening" && <meter className="h-3 min-w-0 flex-1" aria-label={t("capture.level")} value={level} />}
      </div>}
      {clip && <>
        <audio controls preload="metadata" aria-label={t("capture.preview")} ref={player} className="w-full min-w-0" />
        {settings.can_retain && <div className="flex items-center gap-2">
          <Switch checked={keep} disabled={submit.isPending} onChange={setKeep} label={t("capture.keep")} />
          <span>{t("capture.keep")} · {settings.retention_days > 0
            ? t("capture.days", { count: settings.retention_days }) : t("capture.indefinite")}</span>
        </div>}
        <p className="text-xs leading-relaxed text-muted">{t("capture.consent")}</p>
      </>}
      {phase !== "idle" && <div className="flex flex-wrap gap-2">
        {(phase === "listening" || phase === "stopping") &&
          <Button loading={phase === "stopping"} onClick={() => void finish()}><Square size={14} />{t("capture.stop")}</Button>}
        {clip && <Button variant="primary" loading={submit.isPending} disabled={!available} onClick={() => submit.mutate()}>
          {t("capture.submit")}
        </Button>}
        <Button variant="ghost" disabled={submit.isPending} onClick={() => { discard(); submit.reset(); }}>{t("capture.discard")}</Button>
      </div>}
      {error && <p role="alert" className="text-danger">{t("capture." + error)}</p>}
      {submit.isError && <p role="alert" className="text-danger">{apiErrorMessage(submit.error, t("analyzeFailed"))}</p>}
      {result && <p role="status" className="break-words text-ok">{result.segments
        ? t("capture.done", { count: result.segments, id: result.ids[0], saved: t(result.retained ? "capture.saved" : "capture.unsaved") })
        : t("capture.empty")}</p>}
    </div>
  </Card>;
}

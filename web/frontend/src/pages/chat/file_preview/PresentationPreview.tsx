import { useState } from "react";
import { useTranslation } from "react-i18next";
import { ChevronLeft, ChevronRight, Presentation } from "lucide-react";
import { ReactPptxViewer, setWasmSource, type ViewerZoomLevel } from "@extend-ai/react-pptx";
import wasmUrl from "@extend-ai/react-pptx/pptx_wasm_bg.wasm?url";
import "@extend-ai/react-pptx/styles.css";
import { Button, LoadingBlock, Select } from "@/components/ui";
import "./presentation.css";

setWasmSource(wasmUrl);

export default function PresentationPreview({ source, name }: { source: string; name: string }) {
  const { t } = useTranslation("workbench");
  const [slide, setSlide] = useState(0);
  const [count, setCount] = useState(0);
  const [attempt, setAttempt] = useState(0);
  const [zoom, setZoom] = useState<ViewerZoomLevel>("fit-page");
  const pageLabel = t("editor.slideNumber", { current: slide + 1, total: count });
  return <section aria-label={name} tabIndex={0} className="presentation-preview flex min-h-0 flex-1 flex-col overflow-hidden rounded-lg border border-border"
    onKeyDown={event => {
      if (event.currentTarget !== event.target || !count) return;
      if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
        event.preventDefault();
        setSlide(Math.min(count - 1, Math.max(0, slide + (event.key === "ArrowLeft" ? -1 : 1))));
      }
    }}>
    {count > 0 && <div className="flex shrink-0 flex-wrap items-center justify-between gap-1 border-b border-border bg-card px-2 py-1.5">
      <div className="flex min-w-0 items-center gap-1">
        <Button size="icon" variant="ghost" disabled={!slide} aria-label={t("editor.previousSlide")} onClick={() => setSlide(slide - 1)}><ChevronLeft size={16} /></Button>
        <span aria-live="polite" className="text-xs font-medium tabular-nums text-heading">{pageLabel}</span>
        <Button size="icon" variant="ghost" disabled={slide + 1 >= count} aria-label={t("editor.nextSlide")} onClick={() => setSlide(slide + 1)}><ChevronRight size={16} /></Button>
      </div>
      <Select aria-label={t("editor.slideZoom")} value={zoom} onChange={event => setZoom(event.target.value === "fit-page" ? "fit-page" : Number(event.target.value))}>
        <option value="fit-page">{t("editor.fitSlide")}</option>
        {[100, 150, 200].map(value => <option key={value} value={value}>{value}%</option>)}
      </Select>
    </div>}
    <div className="min-h-0 flex-1">
      <ReactPptxViewer key={attempt} source={source} mode="slide" slideIndex={slide} onSlideChange={setSlide}
        zoom={zoom} height="100%" className="h-full" viewportClassName={zoom === "fit-page" ? "presentation-fit" : undefined}
        onLoad={parsed => setCount(parsed.document.slides.length)}
        renderLoading={() => <LoadingBlock label={t("editor.loading")} />}
        emptyState={t("editor.emptyPresentation")}
        renderError={error => <div role="alert" className="space-y-3 text-sm">
          <Presentation size={24} aria-hidden className="mx-auto text-muted" />
          <p>{t(error.code === "encrypted-document" ? "editor.encryptedPresentation"
            : error.code === "resource-limit" ? "editor.presentationLimit" : "editor.presentationFailed")}</p>
          <Button size="sm" onClick={() => { setCount(0); setSlide(0); setAttempt(attempt + 1); }}>{t("common:retry")}</Button>
        </div>} />
    </div>
  </section>;
}

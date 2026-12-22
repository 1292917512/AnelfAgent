import { useTranslation } from "react-i18next";
import { Markdown } from "../render/Markdown";
import { renderTaggedText, TaggedText, MemoryTags } from "./ActivityReferences";
import { TerminalBlock, toolText } from "@/components/activity/ToolPresentation";
import { RecallEvidencePath } from "@/components/common/RecallEvidencePath";
import { CitingNoteLink, MemoryRecordLink, NoteSourceLink } from "@/components/common/MemorySourceLink";

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function resultItems(value: unknown): Record<string, unknown>[] {
  return Array.isArray(value) ? value.filter((item): item is Record<string, unknown> =>
    record(item) && typeof item.id === "string" && typeof item.content === "string") : [];
}

function RecallSource({ item }: { item: Record<string, unknown> }) {
  if (item.source === "memory" || (item.source === "cognee_chunk" && typeof item.memory_id === "number")) {
    return <MemoryRecordLink reference={String(item.id)} />;
  }
  if (item.source === "file" && typeof item.path === "string") {
    const line = (record(item.provenance) ? item.provenance.note_section_line : undefined) ?? item.start_line;
    return <NoteSourceLink path={item.path} line={typeof line === "number" ? line : undefined}>{item.path}</NoteSourceLink>;
  }
  return <>{String(item.id)}</>;
}

/** 优先展示结构化回执中的正文与纠错提示，原始数据保留供完整核验。 */
export function ActivityToolResult({ result, toolName }: { result: string; toolName?: string }) {
  const { t } = useTranslation(toolName === "recall" ? ["workbench", "memory"] : "workbench");
  let payload: unknown;
  try { payload = JSON.parse(result); } catch { payload = null; }
  if (!record(payload)) return <div className="activity-result-text"><Markdown content={result} renderText={renderTaggedText} /></div>;
  const fields = ["error", "hint", "stdout", "stderr", "content", "output", "message"]
    .flatMap((key) => typeof payload[key] === "string" && payload[key] ? [{ key, value: payload[key] }] : []);
  const groups = [
    { key: "results", items: resultItems(payload.results) },
    { key: "related", items: toolName === "recall" ? resultItems(payload.related) : [] },
  ].filter(group => group.items.length);
  const facts = Object.entries(payload).filter(([key, value]) => !fields.some((field) => field.key === key) && toolText(value) !== "");
  if (!fields.length && !groups.length && !facts.length) return <pre>{JSON.stringify(payload, null, 2)}</pre>;
  return <>
    {facts.length > 0 && <dl className="tool-facts">{facts.map(([key, value]) => <div key={key}><dt>{t(`toolFields.${key}`, { defaultValue: key })}</dt><dd>{toolText(value)}</dd></div>)}</dl>}
    {groups.map(group => <div key={group.key} className="activity-recall-results">
      {group.key === "related" && <h4>{t("memory:recall.relatedSources")}</h4>}
      {group.items.map((item, index) => <article key={index}>
      <header><span>{toolName === "recall" ? <RecallSource item={item} /> : String(item.id)}</span>
        {typeof item.score === "number" && <span>{t("activity.recallScore", { score: item.score.toFixed(2) })}</span>}</header>
      <p><TaggedText content={String(item.content)} /></p>
      {Array.isArray(item.tags) && <MemoryTags tags={item.tags.filter((tag): tag is string => typeof tag === "string")} linkToMemory={toolName === "recall"} />}
      {toolName === "recall" && item.source === "memory" && record(item.provenance) &&
        <RecallEvidencePath provenance={item.provenance} reference={item.id} />}
      {toolName === "recall" && item.source !== "memory" && record(item.provenance) && typeof item.provenance.via_note === "string" &&
        <CitingNoteLink location={item.provenance.via_note} />}
    </article>)}</div>)}
    <div className="activity-result-text">{fields.map(({ key, value }) => key === "stdout" || key === "stderr" ? <TerminalBlock key={key} label={key} text={value} warning={key === "stderr"} /> : <div key={key} className={key === "error" ? "text-warn" : undefined}>
      <h4>{t(`activity.resultFields.${key}`)}</h4><Markdown content={value} renderText={renderTaggedText} />
    </div>)}</div>
  </>;
}

import { Children, createContext, createElement, isValidElement, lazy, memo, Suspense, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import type { Components, ExtraProps } from "react-markdown";
import { Check, Copy, ExternalLink, Image, Link2 } from "lucide-react";
import { useLightbox } from "./Lightbox";
import { highlightCode } from "@/lib/shiki";
import { useCopyFeedback } from "@/hooks/useCopyFeedback";
import { useInViewport } from "@/lib/useInViewport";
import { resolveDocumentReference } from "@/lib/file-reference";
import { mediaSource } from "@/lib/media-source";
import type { WorkspaceFileRef } from "@/lib/workspace-file";
import { FileReferenceLink } from "./FileReferenceLink";

const MarkdownDocument = lazy(() => import("./MarkdownDocument"));
/** 链接内的图片是链接的内容，点击只走外层链接。 */
const InsideLink = createContext(false);

/** 仅放行无标记的单行段落。链接、转义、缩进、列表及结构化标签都交给 GFM。 */
function plainParagraphs(content: string): string[] | null {
  const paragraphs = content.split("\n\n");
  return paragraphs.every((line) => /^[\p{L}\p{N}][\p{L}\p{M}\p{N} ,.!?，。！？：；、（）…“”‘’]*$/u.test(line)
    && !/^\d{1,9}\.|www\./i.test(line)) ? paragraphs : null;
}

/** GFM 加载时按源码换行展示围栏代码，避免先对整页代码做段落折行。 */
function MarkdownFallback({ content }: { content: string }) {
  const fenced = content.includes("```") || content.includes("~~~");
  return <p className={fenced ? "overflow-x-auto whitespace-pre font-mono text-[12.5px] leading-[1.6]" : "whitespace-pre-wrap"}>
    {content}
  </p>;
}

/** 从 URL 提取域名（失败返回空串） */
function domainOf(href: string): string {
  try {
    return new URL(href).hostname.replace(/^www\./, "");
  } catch {
    return "";
  }
}

/** 链接卡片：favicon + 域名 + 新窗口打开 */
function LinkCard({ href, children, fileBase, deferExternalMedia }: {
  href?: string; children?: ReactNode; fileBase?: WorkspaceFileRef; deferExternalMedia?: boolean;
}) {
  const [faviconFailed, setFaviconFailed] = useState(false);
  const url = href || "";
  const domain = deferExternalMedia ? "" : domainOf(url);
  const isExternal = /^https?:\/\//.test(url);
  const reference = resolveDocumentReference(url, fileBase);
  if (reference) return <FileReferenceLink reference={reference}>{children}</FileReferenceLink>;

  if (!isExternal) {
    return (
      <a href={url} className="text-accent no-underline hover:underline">
        {children}
      </a>
    );
  }

  return (
    <a
      href={url}
      target="_blank"
      rel="noreferrer noopener"
      title={url}
      className="inline-flex items-center gap-1.5 max-w-full align-baseline px-1.5 py-0.5 mx-0.5 rounded-md bg-elevated border border-border text-accent no-underline hover:border-accent/50 hover:bg-accent-subtle transition-colors"
    >
      {faviconFailed || !domain ? (
        <Link2 size={12} className="shrink-0 text-muted" />
      ) : (
        <img
          src={`https://www.google.com/s2/favicons?domain=${domain}&sz=32`}
          alt=""
          loading="lazy"
          onError={() => setFaviconFailed(true)}
          className="w-3.5 h-3.5 rounded-sm shrink-0"
        />
      )}
      <span className="truncate">{children}</span>
      <ExternalLink size={11} className="shrink-0 opacity-60" />
    </a>
  );
}

/** 代码块：Shiki 语法高亮 + 语言标签 + 复制按钮（高亮完成前用纯文本占位，避免布局跳动） */
function CodeBlock({ className, children, live = false }: { className?: string; children?: ReactNode; live?: boolean }) {
  const { ref, inView } = useInViewport();
  const [copied, triggerCopied] = useCopyFeedback(1500);
  const match = /language-(\w+)/.exec(className || "");
  const lang = match?.[1] || "";
  const code = String(children ?? "").replace(/\n$/, "");
  const [html, setHtml] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    setHtml(null);
    if (live || !inView) return;
    highlightCode(code, lang).then((h) => {
      if (alive) setHtml(h);
    });
    return () => {
      alive = false;
    };
  }, [code, lang, live, inView]);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(code);
      triggerCopied();
    } catch { /* 剪贴板不可用时忽略 */ }
  };

  return (
    <div ref={ref} className="rounded-md overflow-hidden border border-border my-2">
      <div className="flex items-center justify-between px-3 py-1.5 bg-elevated border-b border-border">
        <span className="text-[11px] font-mono text-muted">{lang || "text"}</span>
        <button
          onClick={copy}
          className="flex items-center gap-1 text-[11px] text-muted hover:text-foreground transition-colors"
        >
          {copied ? <Check size={12} className="text-ok" /> : <Copy size={12} />}
          {copied ? "OK" : "Copy"}
        </button>
      </div>
      {html ? (
        // Shiki 产物（代码已转义），主题色由 .shiki 相关 CSS 变量接管
        <div className="bg-elevated" dangerouslySetInnerHTML={{ __html: html }} />
      ) : (
        <pre className="m-0 px-3.5 py-2.5 overflow-x-auto bg-elevated text-[12.5px] leading-[1.6] font-mono text-foreground">
          <code>{code}</code>
        </pre>
      )}
    </div>
  );
}

interface MarkdownProps {
  content: string;
  renderText?: (text: string) => ReactNode;
  fileBase?: WorkspaceFileRef;
  live?: boolean;
  /** 浏览历史时不为外链请求图标，站外图片由读者主动打开。 */
  deferExternalMedia?: boolean;
}

/** 统一 Markdown 渲染：GFM + 代码高亮 + 链接卡片 + 图片灯箱（memo：content 稳定时不重解析） */
export const Markdown = memo(function Markdown({ content, renderText, fileBase, live = false, deferExternalMedia }: MarkdownProps) {
  const { lightbox, openLightbox } = useLightbox();
  const paragraphs = useMemo(() => plainParagraphs(content), [content]);
  const components = useMemo<Components>(() => {
    const text = (children: ReactNode) => renderText
      ? Children.map(children, (child) => typeof child === "string" ? renderText(child) : child)
      : children;
    const heading = ({ node, children }: ExtraProps & { children?: ReactNode }) =>
      createElement(node?.tagName ?? "h2", null, text(children));
    return {
      ...(renderText && { h1: heading, h2: heading, h3: heading, h4: heading, h5: heading, h6: heading }),
      p: ({ children }) => <p>{text(children)}</p>,
      li: ({ children }) => <li>{text(children)}</li>,
      strong: ({ children }) => <strong>{text(children)}</strong>,
      em: ({ children }) => <em>{text(children)}</em>,
      td: ({ children }) => <td>{text(children)}</td>,
      th: ({ children }) => <th>{text(children)}</th>,
      table: ({ children }) => <div className="markdown-table"><table>{children}</table></div>,
      a: ({ href, children }) => <InsideLink.Provider value>
        <LinkCard href={href} fileBase={fileBase} deferExternalMedia={deferExternalMedia}>{text(children)}</LinkCard>
      </InsideLink.Provider>,
      pre: ({ children }) => {
        // react-markdown 将代码块渲染为 pre > code
        const child = Array.isArray(children) ? children[0] : children;
        if (isValidElement<{ className?: string; children?: ReactNode }>(child)) {
          return <CodeBlock className={child.props.className} live={live}>{child.props.children}</CodeBlock>;
        }
        return <pre>{children}</pre>;
      },
      img: function MarkdownImage({ src, alt }) {
        const linked = useContext(InsideLink);
        if (deferExternalMedia) {
          const { url, host } = mediaSource(src ?? "");
          if (!url) return <span>{alt}</span>;
          if (host && linked) return <span>{alt || host}</span>;
          if (host) return <button type="button" className="inline-flex max-w-full items-center gap-1 rounded-md bg-elevated px-2 py-1 text-accent"
            onClick={() => openLightbox(url, alt)}>
            <Image size={14} className="shrink-0" /><span className="truncate">{alt ? alt + " · " : ""}{host}</span>
          </button>;
        }
        return <img src={src} alt={alt || ""} loading="lazy" referrerPolicy="no-referrer"
          onClick={linked ? undefined : () => typeof src === "string" && openLightbox(src, alt)}
          className={linked ? undefined : "cursor-zoom-in hover:opacity-90 transition-opacity"} />;
      },
    };
  }, [renderText, fileBase, live, deferExternalMedia, openLightbox]);

  return (
    <div
      className="markdown-content max-w-none break-words
        [&_p]:my-1 [&_ul]:my-1 [&_ol]:my-1 [&_li]:my-0.5
        [&_h1]:text-base [&_h1]:font-semibold [&_h1]:mt-3 [&_h1]:mb-1
        [&_h2]:text-[15px] [&_h2]:font-semibold [&_h2]:mt-3 [&_h2]:mb-1
        [&_h3]:text-sm [&_h3]:font-semibold [&_h3]:mt-2 [&_h3]:mb-1
        [&_blockquote]:border-l-2 [&_blockquote]:border-border [&_blockquote]:pl-3 [&_blockquote]:text-muted
        [&_table]:text-xs [&_th]:border [&_th]:border-border [&_th]:px-2 [&_th]:py-1
        [&_td]:border [&_td]:border-border [&_td]:px-2 [&_td]:py-1
        [&_code]:font-mono [&_code]:text-[12.5px]
        [&_:not(pre)>code]:bg-elevated [&_:not(pre)>code]:px-1 [&_:not(pre)>code]:py-0.5 [&_:not(pre)>code]:rounded
        [&_hr]:border-border [&_img]:rounded-md [&_img]:max-w-full"
    >
      {paragraphs ? paragraphs.map((line, index) => <p key={index}>{renderText ? renderText(line) : line}</p>) :
        <Suspense fallback={<MarkdownFallback content={content} />}>
          <MarkdownDocument components={components} content={content} />
        </Suspense>}
      {lightbox}
    </div>
  );
});

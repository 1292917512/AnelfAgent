import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";

export default function MarkdownDocument({ components, content }: { components: Components; content: string }) {
  return <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>{content}</ReactMarkdown>;
}

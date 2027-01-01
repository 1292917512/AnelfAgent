import { render, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { Markdown } from "./Markdown";
import { highlightCode } from "@/lib/shiki";

vi.mock("@/lib/shiki", () => ({ highlightCode: vi.fn(async () => "<pre><code>Highlighted</code></pre>") }));

it("preserves live code nodes across chunks and highlights only the settled result", async () => {
  const { container, rerender } = render(<Markdown live content={'Paragraph\n\n```python\nprint(1)\n```'} />);
  await waitFor(() => expect(container.querySelector("pre")).not.toBeNull());
  const paragraph = container.querySelector("p");
  const code = container.querySelector("pre");
  for (let i = 2; i <= 20; i++) rerender(<Markdown live content={`Paragraph\n\n\`\`\`python\nprint(${i})\n\`\`\``} />);
  expect(container.querySelector("p")).toBe(paragraph);
  expect(container.querySelector("pre")).toBe(code);
  expect(highlightCode).not.toHaveBeenCalled();
  rerender(<Markdown content={'Paragraph\n\n```python\nprint(20)\n```'} />);
  await waitFor(() => expect(highlightCode).toHaveBeenCalledOnce());
  expect(highlightCode).toHaveBeenCalledWith("print(20)", "python");
});

it("keeps plain messages lightweight without swallowing GFM or tagged text", async () => {
  const { container, rerender } = render(<Markdown content={"消息到了。\n\n收到"} renderText={s => <span>{s}</span>} />);
  expect(container.querySelectorAll("p > span")).toHaveLength(2);
  rerender(<Markdown content="1. item" />);
  await waitFor(() => expect(container.querySelector("ol li")?.textContent).toBe("item"));
  rerender(<Markdown content="See www.example.org" />);
  expect(container.querySelector("a")?.getAttribute("href")).toBe("http://www.example.org");
});

it("does not request remote Markdown images, arbitrary API paths or link icons in an archive", async () => {
  const content = "[Link](https://outside.test/) ![Photo](https://cdn.test/abc) ![Blocked](/api/other) ![Local](/api/chat/files/image/local.png)";
  const { container, findByRole } = render(<Markdown content={content} deferExternalMedia />);
  await findByRole("button", { name: /Photo.*cdn.test/ });
  expect(container.querySelector("a")?.getAttribute("href")).toBe("https://outside.test/");
  expect(Array.from(container.querySelectorAll("img"), img => img.getAttribute("src"))).toEqual(["/api/chat/files/image/local.png"]);
});

it("keeps linked images a single action and defers their remote artwork", async () => {
  const content = "[![Guide](https://cdn.test/badge.svg)](https://docs.test/)";
  const { container, findByRole } = render(<Markdown content={content} deferExternalMedia />);
  const link = await findByRole("link", { name: /Guide/ });
  expect(link.getAttribute("href")).toBe("https://docs.test/");
  expect(container.querySelector("img, button")).toBeNull();
});

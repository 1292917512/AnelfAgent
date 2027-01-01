import { expect, it } from "vitest";
import type { ConvMessage } from "@/lib/types";
import { conversationContent, conversationPreview, inlineReferences, participantNames } from "./content";

function message(content: string, extra: Partial<ConvMessage> = {}) {
  return conversationContent({ id: 2, role: "user", ts_ns: 2, cursor_ts: "2", content, ...extra });
}

it("keeps per-attachment fields, escaped punctuation and adjacent references in order", () => {
  const group = String.raw`[media_type:image][media_path:https://img.test/get?f=\[a\]&sig=1][media_group:album]`
    + "[media_type:voice][media_path:未下载][media_file_id:secret][media_status:pending][media_duration:3.2s][media_hint:note.ogg · fetch(id)]"
    + "\n[media_file:video:https://cdn.test/movie]";
  const body = "\n引用内容：previous\n  你好 [at_uid:42]\n" + group;
  const view = message(String.raw`[uid:7][name:林\[晓\]][reply_to:abc]` + body, { display_content: body });
  expect(view.header.get("name")).toBe("林[晓]");
  expect(view.quote).toBe("previous");
  expect(view.text).toBe("  你好 [at_uid:42]");
  expect(inlineReferences(view.text)[0]?.value).toBe("42");
  expect(view.attachments).toEqual([
    expect.objectContaining({ kind: "image", host: "img.test", url: "https://img.test/get?f=[a]&sig=1" }),
    expect.objectContaining({ kind: "voice", status: "pending", duration: "3.2s", name: "note.ogg" }),
    expect.objectContaining({ kind: "video", host: "cdn.test" }),
  ]);
  expect(view.hasOriginal).toBe(true);
});

it("resolves mentions only from unambiguous names in a single channel's actual headers", () => {
  const person = (uid: number, name: string, channel = "one"): ConvMessage => ({
    id: uid, role: "user", ts_ns: 1, cursor_ts: "1", display_content: "Hello [at_uid:4]",
    content: `[channel:${channel}][uid:${uid}][name:${name}]\nHello [at_uid:4]`,
  });
  const people = [person(2, "Sam"), person(4, "Ari")];
  expect(participantNames(people)?.get("4")).toBe("Ari");
  expect(participantNames([...people, person(4, "Ren")])?.has("4")).toBe(false);
  expect(participantNames([...people, person(2, "Ari")])?.size).toBe(0);
  expect(participantNames([...people, person(7, "Ren", "two")])).toBeUndefined();
});

it("coalesces only matching representations of an upload and keeps its original caption", () => {
  const path = "C:/uploads/image/1788000000000_a.png";
  const url = "/api/chat/files/image/1788000000000_a.png";
  const view = message("[file:" + path + "] [dir:/docs]\n[media_type:image][media_path:" + path + "]", {
    media: { media_type: "image", url, caption: "Photo" },
    uploads: { [path]: { media_type: "image", url, caption: "a.png" } },
  });
  expect(view.text).toBe("Photo");
  expect(view.attachments).toMatchObject([{ kind: "dir", name: "docs" }, { kind: "image", url, name: "a.png" }]);
  expect(message("[图片]", { media: { media_type: "image", url, caption: "" } }).text).toBe("");
  const text = "Read [file:notes.txt]\n[media_type:file][media_path:/api/chat/files/file/b.txt]";
  expect(message(text)).toMatchObject({ text: "Read [file:notes.txt]", attachments: [{ kind: "file", name: "b.txt" }] });
});

it("keeps code, unknown tags, non-terminal examples and malformed pairs literal", () => {
  const group = "[media_type:image][media_path:https://img.test/p]";
  for (const content of [
    "`" + group + "`", "```text\n" + group, "~~~\n" + group + "\n~~~", "    " + group,
    "before " + group + " after", "[unrecognized:value]", "[media_type:image][media_path:bad", "[media_type:new][media_path:x]",
    "text [name:body][uid:9]", "引用内容：without a reply header\n正文",
  ]) {
    expect(message(content)).toMatchObject({ text: content, attachments: [], hasOriginal: false });
  }
  expect(message("```\n" + group + "\n```\n" + group).attachments).toHaveLength(1);
  expect(message("[uid:7]\n[name:impostor] hello", { display_content: "\n[name:impostor] hello" }).header.has("name")).toBe(false);
});

it("never promotes arbitrary paths, schemes, credentials or traversal into media requests", () => {
  for (const path of ["javascript:alert(1)", "data:image/png;base64,123", "file:///private/a", "C:/images/a",
    "//example.test/x", "https://user:pw@site.test/a", "/api/status", "/api/chat/files/file/%2e%2e",
    "/api/chat/files/image/%2fsecret", "/api/chat/files/image/abc%zz", "/api/chat/files/image/../file/x", "https://"]) {
    const result = message("[media_type:image][media_path:" + path + "]");
    expect(result.attachments).toHaveLength(1);
    expect(result.attachments[0]?.url, path).toBeUndefined();
  }
  expect(message("[media_type:file][media_path:/api/chat/files/file/a%20b]").attachments[0]?.url).toBe("/api/chat/files/file/a%20b");
});

it("shows compact media labels even when a directory excerpt ends inside a signed URL", () => {
  const excerpt = "hi [at_uid:42] [media_type:image][media_path:https://img.test/file?sig=123";
  expect(conversationPreview(excerpt, kind => kind)).toBe("hi @42 〔image〕");
  expect(conversationPreview(excerpt + "][media_hint:tool(x)][media_group:g]", kind => kind)).toBe("hi @42 〔image〕");
  expect(conversationPreview("[abc:def] README [file:/docs/report.txt]", kind => kind)).toBe("[abc:def] README report.txt");
});

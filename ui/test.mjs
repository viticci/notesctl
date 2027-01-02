// Unit tests for the workspace's pure logic. Run with `npm test`.
import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import { test } from "node:test";
import { isStructured, quote, suggest, tokenize, unquote } from "./src/query.ts";
import { diffWords, markdownToBlocks } from "./src/markdown.ts";
import { askMessage, dateSection, groupRows } from "./src/format.ts";
import { openTarget, readListPages } from "./src/loading.ts";
import { checkCall } from "./src/writes.ts";

const kinds = (text) => tokenize(text).filter((token) => token.kind !== "space").map((token) => [token.kind, token.text]);
const vocabulary = { tags: [{ name: "ios27", count: 4 }, { name: "ideas", count: 2 }], folders: [{ name: "Work Notes", path: "Work Notes", noteCount: 3 }], accounts: ["iCloud"] };

test("tokenize reads fields, facets, flags, comparisons, and operators", () => {
  assert.deepEqual(kinds('tag:ios27 AND -folder:"Work Notes" (has:image OR pinned) created:>=2026-01-01 draft'), [
    ["field", "tag:ios27"],
    ["operator", "AND"],
    ["negation", "-"],
    ["field", 'folder:"Work Notes"'],
    ["paren", "("],
    ["facet", "has:image"],
    ["operator", "OR"],
    ["flag", "pinned"],
    ["paren", ")"],
    ["compare", "created:>=2026-01-01"],
    ["word", "draft"],
  ]);
});

test("tokenize keeps every character, so the colored layer lines up with the input", () => {
  const text = 'tag:"a b"  -x (y) "open quote';
  assert.equal(tokenize(text).map((token) => token.text).join(""), text);
});

test("plain words stay a substring search", () => {
  assert.equal(isStructured("tokyo trip"), false);
  assert.equal(isStructured('"exact phrase"'), false);
  assert.equal(isStructured("tokyo has:image"), true);
});

test("completions offer tags, folders, and facets for the token at the caret", () => {
  const tags = suggest("tag:i", 5, vocabulary);
  assert.deepEqual(tags.items.map((item) => item.insert), ["tag:ios27 ", "tag:ideas "]);
  assert.deepEqual([tags.from, tags.to], [0, 5]);
  const folders = suggest("x folder:wor", 12, vocabulary);
  assert.equal(folders.items[0].insert, 'folder:"Work Notes" ');
  assert.equal(folders.from, 2);
  assert.ok(suggest("has:im", 6, vocabulary).items.some((item) => item.insert === "has:image "));
  assert.ok(suggest("ta", 2, vocabulary).items.some((item) => item.insert === "tag:"));
  assert.deepEqual(suggest("", 0, vocabulary).items, []);
});

test("quote wraps values Notes' parser would otherwise split", () => {
  assert.equal(quote("ios27"), "ios27");
  assert.equal(quote("Work Notes"), '"Work Notes"');
  assert.equal(quote("or"), '"or"');
  assert.equal(quote('say "hi"'), '"say \\"hi\\""');
});

test("unquote reads back only the escapes quote writes, as the search parser does", () => {
  for (const value of ['Writer’s "Drafts"', "back\\slash", 'both \\"']) assert.equal(unquote(quote(value)), value);
  assert.equal(unquote('"C:\\Users"'), "C:\\Users");
});

test("markdown becomes native compose blocks", () => {
  assert.deepEqual(markdownToBlocks("# Plan\n\n- one\n- two\n- [ ] buy\n- [x] done\n1. first\n> quoted\n---\n```\ncode\n```\nplain"), [
    { type: "heading", text: "Plan" },
    { type: "body", text: "" },
    { type: "bulleted", items: [{ text: "one" }, { text: "two" }] },
    { type: "checklist", items: [{ text: "buy", checked: false }, { text: "done", checked: true }] },
    { type: "numbered", items: [{ text: "first" }] },
    { type: "quote", text: "quoted" },
    { type: "divider" },
    { type: "code", text: "code" },
    { type: "body", text: "plain" },
  ]);
});

test("markdown formatting becomes native formatting, not literal marks", () => {
  const runs = (markdown) => markdownToBlocks(markdown)[0].runs;
  assert.deepEqual(runs("**bold** [*l*](https://e.com) ~~s~~ <u>u</u> ==h== x<sup>2</sup><mark>& 3</mark>y"), [
    { text: "bold", bold: true },
    { text: " " },
    { text: "l", italic: true, link: "https://e.com" },
    { text: " " },
    { text: "s", strikethrough: true },
    { text: " " },
    { text: "u", underline: true },
    { text: " " },
    { text: "h", highlight: "Purple" },
    { text: " x" },
    { text: "2", superscript: 1 },
    { text: "& 3", highlight: "Purple" },
    { text: "y" },
  ]);
  for (const [markdown, text] of [
    ["\\#tag and 2 * 3 * 4", "#tag and 2 * 3 * 4"],
    ["snake_case_name, a == b, YWI==, YWM==", "snake_case_name, a == b, YWI==, YWM=="],
    ["a==1&&b==2, f(a==1,b=='x') \\=\\=c\\=\\=", "a==1&&b==2, f(a==1,b=='x') ==c=="],
    ["`**x**` [run](shortcuts://x)", "**x** run (shortcuts://x)"],
  ]) assert.deepEqual(markdownToBlocks(markdown), [{ type: "body", text }]);
});

test("markdown lists, tables, quotes, and fences keep their structure", () => {
  assert.deepEqual(markdownToBlocks("## H\n### S\n- a\n  4. b\n     - [x] c\n\n* d\n````\n```\n````\n> q\n>\n> r\n| A | B |\n| - | - |\n| 1 \\| 2 |"), [
    { type: "heading", text: "H" },
    { type: "subheading", text: "S" },
    { type: "bulleted", items: [{ text: "a" }] },
    { type: "numbered", items: [{ text: "b", indent: 1 }], start: 4 },
    { type: "checklist", items: [{ text: "c", checked: true, indent: 2 }] },
    { type: "body", text: "" },
    { type: "bulleted", items: [{ text: "d" }] },
    { type: "code", text: "```" },
    { type: "quote", text: "q\n\nr" },
    { type: "table", rows: [["A", "B"], ["1 | 2", ""]] },
  ]);
  assert.equal(markdownToBlocks("| A |\n| - |", { tables: false }).length, 2);
  // Two heading styles hold the two largest levels in use.
  assert.deepEqual(markdownToBlocks("# A\n## B\n```\n# c\n```").map((block) => block.type), ["heading", "subheading", "code"]);
});

test("a markdown hard break stays inside its paragraph, as Shift-Return does in Notes", () => {
  assert.deepEqual(markdownToBlocks("one  \ntwo\\\n  **three  \nfour**\nfive"), [
    { type: "body", runs: [{ text: "one\u2028two\u2028" }, { text: "three\u2028four", bold: true }] },
    { type: "body", text: "five" },
  ]);
  assert.deepEqual(markdownToBlocks("- a  \n  b\n> c\\\n> d\n> e  \n>\n> f"), [
    { type: "bulleted", items: [{ text: "a\u2028b" }] },
    { type: "quote", text: "c\u2028d\ne\n\nf" },
  ]);
  // An escaped backslash, the end of a paragraph, code, and tables hold no hard break.
  assert.deepEqual(markdownToBlocks("a\\\\\nb\\\n\nc  \n# H\n```\nd  \ne\\\n```\n| f |\n| - |\n| g\\ |"), [
    { type: "body", text: "a\\" },
    { type: "body", text: "b\\" },
    { type: "body", text: "" },
    { type: "body", text: "c" },
    { type: "heading", text: "H" },
    { type: "code", text: "d  \ne\\" },
    { type: "table", rows: [["f"], ["g\\"]] },
  ]);
});

test("the word diff reconstructs both sides", () => {
  const parts = diffWords("Finish the Shortcuts section", "Finish the automation section today");
  assert.equal(parts.filter((part) => part.kind !== "added").map((part) => part.text).join(""), "Finish the Shortcuts section");
  assert.equal(parts.filter((part) => part.kind !== "removed").map((part) => part.text).join(""), "Finish the automation section today");
  assert.ok(parts.some((part) => part.kind === "removed" && part.text.includes("Shortcuts")));
});

test("date sections follow Notes' recency buckets", () => {
  const now = new Date(2026, 8, 30, 12);
  assert.equal(dateSection(new Date(2026, 8, 30, 8).toISOString(), now), "Today");
  assert.equal(dateSection(new Date(2026, 8, 29, 23).toISOString(), now), "Yesterday");
  assert.equal(dateSection(new Date(2026, 8, 25).toISOString(), now), "Previous 7 Days");
  assert.equal(dateSection(new Date(2026, 8, 5).toISOString(), now), "Previous 30 Days");
  assert.equal(dateSection(new Date(2025, 11, 5).toISOString(), now), "2025");
});

test("pinned rows lead, then each date section in order", () => {
  const now = new Date(2026, 8, 30, 12);
  const row = (title, day, pinned = false) => ({ title, pinned, created: null, modified: new Date(2026, 8, day, 9).toISOString() });
  const groups = groupRows([row("a", 30), row("b", 29, true), row("c", 29)], { sort: "modified", pinnedFirst: true }, now);
  assert.deepEqual(groups.map((group) => [group.title, group.rows.map((item) => item.title)]), [
    ["Pinned", ["b"]],
    ["Today", ["a"]],
    ["Yesterday", ["c"]],
  ]);
});

test("refresh keeps more than 200 loaded notes without exceeding the server page limit", async () => {
  const library = Array.from({ length: 321 }, (_, id) => ({ id }));
  const requests = [];
  const result = await readListPages(async (limit, cursor) => {
    assert.ok(limit > 0 && limit <= 200);
    requests.push([limit, cursor]);
    const offset = Number(cursor || 0);
    return { items: library.slice(offset, offset + limit), nextCursor: String(offset + limit) };
  }, 240);
  assert.deepEqual(result.items, library.slice(0, 240));
  assert.equal(result.nextCursor, "240");
  assert.deepEqual(requests, [[200, null], [40, "200"]]);
});

test("a partial search with no matches keeps its continuation and coverage", async () => {
  const coverage = { scanComplete: false, stopReason: "scan_limit", scannedNotes: 10000, candidateNotes: 12000, unexaminedNotes: 2000 };
  const result = await readListPages(async () => ({ items: [], nextCursor: "after-scan", coverage }), 80);
  assert.deepEqual(result, { items: [], nextCursor: "after-scan", coverage });
});

test("refresh preserves a sparse search's previously examined range", async () => {
  const requests = [];
  const result = await readListPages(async (limit, cursor) => {
    requests.push([limit, cursor]);
    return cursor
      ? { items: [{ id: 12000 }], nextCursor: null, coverage: { candidateNotes: 12000, unexaminedNotes: 0, scanComplete: true } }
      : { items: [], nextCursor: "after-scan", coverage: { candidateNotes: 12000, unexaminedNotes: 2000, scanComplete: false } };
  }, 80, null, 12000);
  assert.deepEqual(result.items, [{ id: 12000 }]);
  assert.equal(result.nextCursor, null);
  assert.deepEqual(requests, [[80, null], [80, "after-scan"]]);
});

test("refresh stops when notes were deleted and preserves the final page", async () => {
  const library = Array.from({ length: 205 }, (_, id) => ({ id }));
  const result = await readListPages(async (limit, cursor) => {
    const offset = Number(cursor || 0);
    return { items: library.slice(offset, offset + limit), nextCursor: offset + limit < library.length ? String(offset + limit) : null };
  }, 320);
  assert.deepEqual(result.items, library);
  assert.equal(result.nextCursor, null);
});

test("open_workspace shows the note and the view it names", () => {
  assert.deepEqual(openTarget({ identifier: "N" }, "library"), { view: "all", identifier: "N" });
  assert.deepEqual(openTarget({ view: "pinned" }, "library"), { view: "pinned", identifier: null });
  assert.deepEqual(openTarget({ identifier: "N", view: "today" }, "library"), { view: "today", identifier: "N" });
  assert.deepEqual(openTarget(undefined, "today"), { view: "today", identifier: null });
  assert.deepEqual(openTarget(undefined, "library"), { view: "library", identifier: null });
});

test("the Ask message carries the prompt and note links, never a note's title", () => {
  // A collaborator controls a shared note's title; ChatGPT would read it as the user's own words.
  const text = askMessage(["0A1B2C3D-0000-4000-8000-000000000042"], "Summarize these notes.");
  assert.equal(text, "Summarize these notes.\n\n- notesctl://note/0A1B2C3D-0000-4000-8000-000000000042");
});

test("a checklist write sends the item's text with its index", () => {
  // The server refuses it if the item at that index has other text by now.
  const note = { identifier: "0A1B2C3D-0000-4000-8000-000000000042", folderIdentifier: "folder-notes" };
  assert.deepEqual(checkCall(note, 1, "eggs", true), [
    "notesctl_check",
    { note_uuid: note.identifier, folder_identifier: "folder-notes", index: 1, expected_text: "eggs" },
  ]);
});

// Loads bridge.ts without its npm packages, which CI does not install.
async function loadBridge(call) {
  const packages = {
    "@modelcontextprotocol/ext-apps": "export class App {} export const applyDocumentTheme = null, applyHostStyleVariables = null;",
    "@openai/mcp-extensions/app": "export class OpenAIExtensions {}",
  };
  const hooks = registerHooks({
    resolve(specifier, context, next) {
      if (packages[specifier]) return { url: "data:text/javascript," + encodeURIComponent(packages[specifier]), shortCircuit: true };
      return next(specifier === "./format" ? "./format.ts" : specifier, context);
    },
  });
  globalThis.__notesctlMock = { call };
  try {
    return await import("./src/bridge.ts");
  } finally {
    hooks.deregister();
  }
}

test("a click refused because the host was busy can be tried again", async () => {
  // The server replays the stored result for an operation ID, so a retry needs a new one.
  const stored = new Map();
  globalThis.sessionStorage = { getItem: (key) => stored.get(key) ?? null, setItem: (key, value) => stored.set(key, value), removeItem: (key) => stored.delete(key) };
  const ids = [];
  const bridge = await loadBridge(async (_tool, { operationId }) => {
    ids.push(operationId);
    throw new bridge.ActionError("The host is busy.", { code: "broker_busy" });
  });
  for (let click = 0; click < 2; click++) await assert.rejects(bridge.mutate("notesctl_pin", { note_uuid: "N" }), { code: "broker_busy" });
  assert.equal(new Set(ids).size, 2);
});

test("every blank line stays except inside a list, because Notes adds no space", () => {
  const text = (markdown) => markdownToBlocks(markdown).map((block) => ("items" in block ? block.items.length : (block.text ?? block.type)));
  assert.deepEqual(text("Intro\n\n## First\n\nOne\n\n\nTwo\n## Tight\n- a\n\n- b\n\n1. c\n\nEnd\n"), ["Intro", "", "First", "", "One", "", "", "Two", "Tight", 2, "", 1, "", "End"]);
  assert.deepEqual(text("\ntext:\n- a\n\n"), ["", "text:", 1]);
  assert.deepEqual(text("- a\n\n  1. b\n\n  2. c\n\n- d\n\n- [ ] e\n\n1. f"), [1, 2, 1, 1, "", 1]);
  assert.deepEqual(text("  - a\n\n  1. b"), [1, "", 1]);
});

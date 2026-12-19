// A small reading of NotesCTL's Boolean search syntax (docs/commands.md, search).
// The server does the real parsing; this only colors tokens and offers completions.

export type TokenKind = "field" | "facet" | "flag" | "compare" | "operator" | "paren" | "phrase" | "negation" | "word" | "space";
export type Token = { kind: TokenKind; text: string; start: number; end: number; field?: string; value?: string };

export const FIELDS = ["title", "body", "text", "folder", "account", "tag"] as const;
export const FACETS = ["link", "attachment", "checklist", "drawing", "image", "video", "audio", "pdf", "url", "scan", "map", "table"] as const;
export const FLAGS = ["pinned", "locked", "shared", "quicknote"] as const;
export const COMPARES = ["created", "modified", "words"] as const;
const OPERATORS = new Set(["and", "or", "not"]);

export function tokenize(input: string): Token[] {
  const tokens: Token[] = [];
  let index = 0;
  while (index < input.length) {
    const start = index;
    const char = input[index];
    if (/\s/.test(char)) {
      while (index < input.length && /\s/.test(input[index])) index++;
      tokens.push({ kind: "space", text: input.slice(start, index), start, end: index });
      continue;
    }
    if (char === "(" || char === ")") {
      index++;
      tokens.push({ kind: "paren", text: char, start, end: index });
      continue;
    }
    if (char === "-" && index + 1 < input.length && !/\s/.test(input[index + 1])) {
      index++;
      tokens.push({ kind: "negation", text: "-", start, end: index });
      continue;
    }
    if (char === '"') {
      index = closingQuote(input, index);
      tokens.push({ kind: "phrase", text: input.slice(start, index), start, end: index });
      continue;
    }
    // A bare term, possibly field:value where the value may be quoted.
    while (index < input.length && !/[\s()"]/.test(input[index])) index++;
    const colon = input.indexOf(":", start);
    if (colon > start && colon < index && input[index] === '"' && colon === index - 1) index = closingQuote(input, index);
    const text = input.slice(start, index);
    tokens.push(classify(text, start, index));
  }
  return tokens;
}

function closingQuote(input: string, open: number) {
  let index = open + 1;
  while (index < input.length && input[index] !== '"') index += input[index] === "\\" ? 2 : 1;
  return Math.min(input.length, index + 1);
}

function classify(text: string, start: number, end: number): Token {
  const lower = text.toLowerCase();
  if (OPERATORS.has(lower)) return { kind: "operator", text, start, end };
  if ((FLAGS as readonly string[]).includes(lower)) return { kind: "flag", text, start, end };
  const colon = text.indexOf(":");
  if (colon > 0) {
    const field = lower.slice(0, colon);
    const value = unquote(text.slice(colon + 1));
    if (field === "has") return { kind: "facet", text, start, end, field, value };
    if (field === "checklist") return { kind: "facet", text, start, end, field, value };
    if ((COMPARES as readonly string[]).includes(field)) return { kind: "compare", text, start, end, field, value };
    if ((FIELDS as readonly string[]).includes(field)) return { kind: "field", text, start, end, field, value };
  }
  return { kind: "word", text, start, end };
}

// Inside quotes, \" is a quote and \\ a backslash, the only escapes quote()
// writes and notesctl/search_query.py reads; any other backslash is literal.
export function unquote(value: string) {
  return value.startsWith('"') ? value.slice(1, value.endsWith('"') && value.length > 1 ? -1 : undefined).replace(/\\(["\\])/g, "$1") : value;
}

export function quote(value: string) {
  return /[\s()":]/.test(value) || OPERATORS.has(value.toLowerCase()) ? `"${value.replace(/(["\\])/g, "\\$1")}"` : value;
}

// True when the text uses any structured syntax; plain words stay a substring search.
export function isStructured(input: string) {
  return tokenize(input).some((token) => !["word", "space", "phrase"].includes(token.kind));
}

export type Suggestion = { label: string; insert: string; detail?: string; kind: TokenKind };
export type Vocabulary = { tags: { name: string; count: number }[]; folders: { name: string; path: string; noteCount: number }[]; accounts: string[] };

// Completions for the token under the caret. Returns the range the insert replaces.
export function suggest(input: string, caret: number, vocabulary: Vocabulary): { from: number; to: number; items: Suggestion[] } {
  const token = tokenize(input).find((item) => item.kind !== "space" && item.start < caret && caret <= item.end);
  const from = token ? token.start : caret;
  const to = token ? token.end : caret;
  const text = token ? input.slice(token.start, caret) : "";
  const lower = text.toLowerCase();
  const colon = lower.indexOf(":");
  const items: Suggestion[] = [];
  const matches = (value: string, partial: string) => value.toLowerCase().includes(partial.toLowerCase());
  if (colon > 0) {
    const field = lower.slice(0, colon);
    const partial = unquote(text.slice(colon + 1));
    if (field === "tag")
      for (const tag of vocabulary.tags.filter((item) => matches(item.name, partial)).slice(0, 8))
        items.push({ label: "#" + tag.name, insert: "tag:" + quote(tag.name) + " ", detail: String(tag.count), kind: "field" });
    if (field === "folder")
      for (const folder of vocabulary.folders.filter((item) => matches(item.path, partial)).slice(0, 8))
        items.push({ label: folder.path, insert: "folder:" + quote(folder.name) + " ", detail: String(folder.noteCount), kind: "field" });
    if (field === "account")
      for (const account of vocabulary.accounts.filter((item) => matches(item, partial)))
        items.push({ label: account, insert: "account:" + quote(account) + " ", kind: "field" });
    if (field === "has")
      for (const facet of FACETS.filter((item) => item.startsWith(partial.toLowerCase())))
        items.push({ label: "has:" + facet, insert: "has:" + facet + " ", detail: FACET_HINTS[facet], kind: "facet" });
    if (field === "checklist")
      for (const state of ["open", "done"].filter((item) => item.startsWith(partial.toLowerCase())))
        items.push({ label: "checklist:" + state, insert: "checklist:" + state + " ", detail: state === "open" ? "Unchecked items left" : "Every item checked", kind: "facet" });
    if (field === "created" || field === "modified")
      for (const [label, value] of datePresets())
        items.push({ label: `${field}:${value}`, insert: `${field}:${value} `, detail: label, kind: "compare" });
    return { from, to, items };
  }
  if (!text) return { from, to, items };
  for (const key of ["tag:", "folder:", "has:", "checklist:", "title:", "created:", "modified:", "words:>", "account:"])
    if (key.startsWith(lower)) items.push({ label: key, insert: key, detail: KEY_HINTS[key], kind: key === "has:" || key === "checklist:" ? "facet" : key.startsWith("created") || key.startsWith("modified") || key.startsWith("words") ? "compare" : "field" });
  for (const flag of FLAGS) if (flag.startsWith(lower) && flag !== lower) items.push({ label: flag, insert: flag + " ", detail: FLAG_HINTS[flag], kind: "flag" });
  for (const tag of vocabulary.tags.filter((item) => lower.startsWith("#") && matches(item.name, lower.slice(1))).slice(0, 6))
    items.push({ label: "#" + tag.name, insert: "tag:" + quote(tag.name) + " ", detail: String(tag.count), kind: "field" });
  return { from, to, items: items.slice(0, 9) };
}

const FACET_HINTS: Record<string, string> = {
  link: "Web or note links",
  attachment: "Any attachment",
  checklist: "Any checklist",
  drawing: "Sketches and Paper",
  image: "Photos and images",
  video: "Videos",
  audio: "Recordings",
  pdf: "PDFs",
  url: "Link cards",
  scan: "Scanned documents",
  map: "Maps",
  table: "Tables",
};
const KEY_HINTS: Record<string, string> = {
  "tag:": "Notes with a tag",
  "folder:": "Notes in a folder",
  "has:": "Attachments, links, checklists",
  "checklist:": "Open or finished checklists",
  "title:": "Words in the title",
  "created:": "Created on or around a date",
  "modified:": "Edited on or around a date",
  "words:>": "Longer than N words",
  "account:": "Notes in an account",
};
const FLAG_HINTS: Record<string, string> = { pinned: "Pinned notes", locked: "Locked notes", shared: "Shared notes", quicknote: "Quick Notes" };

function datePresets(): [string, string][] {
  const today = new Date();
  const iso = (date: Date) => `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
  const back = (days: number) => iso(new Date(today.getFullYear(), today.getMonth(), today.getDate() - days));
  return [
    ["Today", ">=" + iso(today)],
    ["Last 7 days", ">=" + back(7)],
    ["Last 30 days", ">=" + back(30)],
    ["This year", String(today.getFullYear())],
  ];
}

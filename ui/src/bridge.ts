// Connection to the host app (ChatGPT/Codex) and the NotesCTL MCP server.
import { App, applyDocumentTheme, applyHostStyleVariables } from "@modelcontextprotocol/ext-apps";
import { OpenAIExtensions } from "@openai/mcp-extensions/app";
import { askMessage } from "./format";
import type { Image } from "./types";

type Data = Record<string, any>;

// The dev build (npm run dev) installs a fixture server here instead of a host.
type Mock = { call(name: string, args: Data): Promise<Data> };
const mock = (globalThis as { __notesctlMock?: Mock }).__notesctlMock;
export const hosted = !mock;

export const app = new App({ name: "NotesCTL", version: "1.1.0" }, {}, { autoResize: true });
export const extensions = new OpenAIExtensions(app);

type Listener = (event: { type: "result"; data: Data } | { type: "context"; context: Data } | { type: "error"; message: string }) => void;
const listeners = new Set<Listener>();
let initial: Data | undefined;

export function subscribe(listener: Listener) {
  listeners.add(listener);
  if (initial) listener({ type: "result", data: initial });
  return () => void listeners.delete(listener);
}

function emit(event: Parameters<Listener>[0]) {
  if (event.type === "result") initial = event.data;
  listeners.forEach((listener) => listener(event));
}

// A theme picked in NotesCTL's settings wins over the host's appearance.
let themeOverride: "light" | "dark" | undefined;
export function setTheme(theme: "light" | "dark" | undefined) {
  themeOverride = theme;
  const host = (mock ? undefined : (app.getHostContext() as Data | undefined)?.theme) as "light" | "dark" | undefined;
  const effective = theme || host;
  if (effective) document.documentElement.dataset.theme = effective;
  else delete document.documentElement.dataset.theme;
}

// The host's floating composer reports its height as a bottom safe-area inset.
function applyContext(context: Data | undefined) {
  if (!context) return;
  const bottom = context.safeAreaInsets?.bottom;
  if (typeof bottom === "number") document.documentElement.style.setProperty("--host-bottom", `${bottom}px`);
  if (context.theme && !themeOverride) applyDocumentTheme(context.theme);
  if (context.styles?.variables) applyHostStyleVariables(context.styles.variables);
  emit({ type: "context", context });
}

app.ontoolresult = (result) => emit({ type: "result", data: (result.structuredContent as Data) || {} });
app.onhostcontextchanged = (context) => applyContext(context as Data);

export const ready: Promise<void> = mock
  ? Promise.resolve()
  : app
      .connect()
      .then(() => applyContext(app.getHostContext() as Data))
      .catch((error) => emit({ type: "error", message: String(error) }));

export class ActionError extends Error {
  code?: string;
  data: Data;
  constructor(message: string, data: Data) {
    super(message);
    this.data = data;
    this.code = data.error?.code || data.code;
  }
}

export async function call<T = Data>(name: string, args: Data = {}): Promise<T> {
  if (mock) return (await mock.call(name, args)) as T;
  await ready;
  const response = await app.callServerTool({ name, arguments: args }, { timeout: 180000 });
  let data = (response.structuredContent as Data) || {};
  // notesctl_* tools wrap the CLI's JSON in {tool, exitCode, succeeded, result}.
  const wrapped = "exitCode" in data && "result" in data;
  const inner: Data = wrapped && data.result && typeof data.result === "object" ? data.result : {};
  if (response.isError || (wrapped && !data.succeeded)) {
    const text = (response.content.find((item) => item.type === "text") as { text?: string } | undefined)?.text;
    const source = wrapped ? inner : data;
    const message = source.error?.message || source.message || (wrapped && data.stderr) || text || "NotesCTL couldn't finish that.";
    throw new ActionError(String(message).trim(), { ...source, code: source.error?.code || source.code });
  }
  if (wrapped) data = inner;
  return data as T;
}

export const query = <T = Data>(operation: string, args: Data = {}) => call<T>("workspace_query", { operation, ...args });

// Writes carry a durable operation ID, so a retried click never applies twice.
export async function mutate<T = Data>(tool: string, args: Data): Promise<T> {
  const key = "notesctl-operation:" + JSON.stringify([tool, args]);
  let operationId = "";
  try {
    operationId = sessionStorage.getItem(key) || "";
  } catch {}
  operationId ||= crypto.randomUUID();
  try {
    sessionStorage.setItem(key, operationId);
  } catch {}
  try {
    const result = await call<T>("workspace_mutate", { operationId, tool, arguments: args });
    forget(key);
    return result;
  } catch (error) {
    // The server replays the stored answer for an ID, so start fresh after a refusal that changed nothing.
    if (error instanceof ActionError && ["invalid_argument", "revision_conflict", "conflict", "scope_conflict", "broker_busy", "broker_request_expired"].includes(error.code || "")) forget(key);
    throw error;
  }
}

function forget(key: string) {
  try {
    sessionStorage.removeItem(key);
  } catch {}
}

// Images are fetched in batches of visible identifiers and kept for the session.
const imageCache = new Map<string, Promise<Image | null>>();
let pending: { size: "small" | "large"; identifier: string; resolve: (value: Image | null) => void }[] = [];
let flushTimer: ReturnType<typeof setTimeout> | undefined;

export function image(identifier: string, size: "small" | "large"): Promise<Image | null> {
  const key = size + ":" + identifier;
  let promise = imageCache.get(key);
  if (!promise) {
    promise = new Promise((resolve) => pending.push({ size, identifier, resolve }));
    imageCache.set(key, promise);
    clearTimeout(flushTimer);
    flushTimer = setTimeout(flushImages, 16);
  }
  return promise;
}

function flushImages() {
  const batch = pending;
  pending = [];
  for (const size of ["small", "large"] as const) {
    const group = batch.filter((item) => item.size === size);
    for (let start = 0; start < group.length; start += 24) {
      const slice = group.slice(start, start + 24);
      query<{ items: Record<string, Image> }>("images", { identifiers: slice.map((item) => item.identifier), size })
        .then((response) => slice.forEach((item) => item.resolve(response.items?.[item.identifier] || null)))
        .catch(() => slice.forEach((item) => item.resolve(null)));
    }
  }
}

export type Mentionable = { id: number; identifier: string; title: string; folder?: string | null; resourceUri?: string };

// Selected notes become context chips in the host's composer.
export async function attach(notes: Mentionable[]) {
  if (!extensions.modelContext) throw new Error("This app can't attach notes to a conversation.");
  return extensions.modelContext.update({
    content: notes.map((note) => ({
      type: "text" as const,
      text: `${note.title} (${note.folder || "Notes"}, NotesCTL note ${note.identifier}, notesctl://note/${note.identifier})`,
      _meta: { "openai/title": note.title, "notesctl/identifier": note.identifier },
    })),
    structuredContent: { notes: notes.map(({ id, identifier, title, folder }) => ({ id, identifier, title, folder })) },
  });
}

// A quoted paragraph, with the note it came from, as context for the conversation.
export async function attachText(note: Mentionable, text: string) {
  if (!extensions.modelContext) throw new Error("This app can't attach notes to a conversation.");
  return extensions.modelContext.update({
    content: [
      {
        type: "text" as const,
        text: `From “${note.title}” (notesctl://note/${note.identifier}):\n\n${text}`,
        _meta: { "openai/title": text.length > 60 ? text.slice(0, 57) + "…" : text, "notesctl/identifier": note.identifier },
      },
    ],
    structuredContent: { excerpt: { identifier: note.identifier, title: note.title, text } },
  });
}

// Sends a message the person wrote and approved in the Ask sheet: their prompt and
// the notes' links, nothing they did not see (see askMessage).
export async function discuss(notes: Mentionable[], prompt: string, target: "active" | "new" = "active") {
  if (!extensions.message) throw new Error("This app can't start a conversation from the workspace.");
  await extensions.message.send({
    role: "user",
    content: [{ type: "text", text: askMessage(notes.map((note) => note.identifier), prompt) }],
    _meta: { "openai/message": { target, send: true } },
  });
}

export function openLink(url: string) {
  if (!/^(https?:|applenotes:|mailto:|notesctl:)/i.test(url)) return Promise.reject(new Error("NotesCTL only opens web, mail, and Notes links."));
  if (mock) {
    window.open(url, "_blank");
    return Promise.resolve();
  }
  return app.openLink({ url });
}

export async function copy(text: string) {
  await navigator.clipboard.writeText(text);
}

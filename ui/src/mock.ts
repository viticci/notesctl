// A demo library for `npm run dev`: the workspace running in a plain browser,
// with simulated reviewed writes. Never bundled into the real plugin.
import type { Block, Bootstrap, Folder, NoteDetail, NoteRow, Run } from "./types";

type Data = Record<string, any>;
const now = new Date();
const ago = (days: number, hours = 10, minutes = 12) => {
  const date = new Date(now.getFullYear(), now.getMonth(), now.getDate() - days, hours, minutes);
  return date.toISOString();
};
let seed = 7;
const random = () => ((seed = (seed * 16807) % 2147483647) / 2147483647);
const uuid = (n: number) => `4F1C0D2A-9B3E-4C6F-8A1D-${String(100000000000 + n).slice(-12)}`;

const ACCOUNT = { id: 3, identifier: "B5F02E2B-0000-4000-8000-000000000001", name: "iCloud" };
const folder = (id: number, name: string, parentId: number | null, identifier = uuid(9000 + id), kind: Folder["kind"] = "folder"): Folder => ({
  id,
  identifier,
  name,
  kind,
  folderType: kind === "folder" ? 0 : kind === "trash" ? 1 : 2,
  parentId,
  accountId: ACCOUNT.id,
  account: ACCOUNT.name,
  noteCount: 0,
  path: name,
});
const folders: Folder[] = [
  folder(2, "Notes", null, "DefaultFolder-CloudKit"),
  folder(10, "MacStories", null),
  folder(11, "Reviews", 10),
  folder(12, "Newsletter", 10),
  folder(13, "Podcasts", null),
  folder(14, "AppStories", 13),
  folder(15, "NPC", 13),
  folder(16, "Personal", null),
  folder(17, "Travel", 16),
  folder(18, "Recipes", 16),
  folder(19, "Coding", null, uuid(9019), "smartFolder"),
  folder(20, "Recently Deleted", null, "TrashFolder-CloudKit", "trash"),
];
for (const item of folders) {
  const parent = folders.find((other) => other.id === item.parentId);
  item.path = parent ? `${parent.name}/${item.name}` : item.name;
}
const byName = (name: string) => folders.find((item) => item.name === name)!;

type Seed = { title: string; folder: string; days: number; preview: string; pinned?: boolean; tags?: string[]; checklist?: [number, number]; thumb?: string; hours?: number; created?: number };
const seeds: Seed[] = [
  { title: "Top of Mind", folder: "Notes", days: 0, hours: 9, preview: "Ship the NotesCTL workspace. Record NPC on Thursday. Finish the Shortcuts section.", pinned: true },
  { title: "iOS 27 Review — Outline", folder: "Reviews", days: 0, hours: 8, preview: "Liquid Glass, year two. The new Siri. Apps in the Dock on iPad.", pinned: true, tags: ["ios27", "review"], checklist: [5, 9] },
  { title: "AppStories: Episode Ideas", folder: "AppStories", days: 1, preview: "Our favorite Shortcuts of the year, the state of Mac automation, listener questions.", pinned: true, tags: ["appstories", "ideas"] },
  { title: "Groceries", folder: "Notes", days: 1, hours: 18, preview: "Parmigiano, Guanciale, Rigatoni, Pecorino, Eggs", checklist: [2, 7] },
  { title: "Tokyo in November", folder: "Travel", days: 2, preview: "Day 1: Shibuya and the new Nintendo store. Day 2: Kyoto by Shinkansen.", tags: ["travel"], thumb: "tokyo", checklist: [3, 6] },
  { title: "Home Screen, September", folder: "MacStories", days: 3, preview: "Widgets: Sofa, Things, Weather. Dock: Safari, Messages, Notes, Music.", thumb: "home" },
  { title: "NotesCTL Workspace Feedback", folder: "Notes", days: 3, preview: "Query chips are great. Want saved searches in the sidebar.", tags: ["coding"] },
  { title: "Newsletter: Monthly Log", folder: "Newsletter", days: 4, preview: "Opening story, app picks, a quick Shortcut, and a reader question." },
  { title: "Carbonara, the Right Way", folder: "Recipes", days: 5, preview: "Guanciale, not pancetta. Pecorino Romano. No cream, ever.", tags: ["recipes"], thumb: "pasta" },
  { title: "NPC: Handheld Roundup", folder: "NPC", days: 6, preview: "Switch 2 one year later, the Ally X successor, and Steam Deck 2 rumors.", tags: ["npc"] },
  { title: "Keyboard Maestro Macros", folder: "Notes", days: 8, preview: "Paste as plain text, resize windows, clean up Downloads.", tags: ["coding"] },
  { title: "Shortcuts Ideas", folder: "Notes", days: 9, preview: "Log water from the Action button. Summarize Safari tabs with Apple Intelligence.", tags: ["ideas"] },
  { title: "WWDC Session Notes", folder: "Reviews", days: 12, preview: "What's new in App Intents, SwiftUI, and Foundation Models.", tags: ["ios27"] },
  { title: "Podcast Gear", folder: "Podcasts", days: 15, preview: "Shure SM7dB, Rodecaster Duo, Audio Hijack presets.", thumb: "mic" },
  { title: "Reading List", folder: "Personal", days: 18, preview: "Stolen Focus, The Creative Act, Tomorrow and Tomorrow and Tomorrow.", checklist: [1, 5] },
  { title: "macOS 27 First Impressions", folder: "Reviews", days: 22, preview: "Golden Gate feels like a refinement year, with a few big bets.", tags: ["review"] },
  { title: "AppStories+ Extras", folder: "AppStories", days: 26, preview: "Bonus segment ideas for members.", tags: ["appstories"] },
  { title: "Gift Ideas", folder: "Personal", days: 34, preview: "A good fountain pen for John. Lego Botanicals.", checklist: [0, 4] },
  { title: "MacStories Q4 Plan", folder: "MacStories", days: 40, preview: "Weekly posts, the annual survey, and the Automation April recap.", tags: ["ideas"] },
  { title: "Rome Restaurants", folder: "Travel", days: 52, preview: "Da Enzo, Roscioli, Armando al Pantheon, Pianostrada.", tags: ["travel"] },
  { title: "Swift Snippets", folder: "Notes", days: 63, preview: "AsyncStream helpers, a tiny Observation cache, and SwiftData previews.", tags: ["coding"] },
  { title: "Bread Starter Log", folder: "Recipes", days: 77, preview: "Day 1: 50g flour, 50g water. Day 3: bubbles.", tags: ["recipes"] },
  { title: "iPadOS Windowing Tests", folder: "Reviews", days: 95, preview: "Stage Manager, the new window tiling, and external displays.", tags: ["ios27"] },
  { title: "Summer in Puglia", folder: "Travel", days: 120, preview: "Polignano, Ostuni, and the best orecchiette in Bari Vecchia.", tags: ["travel"], thumb: "sea" },
  { title: "Old Automation Notes", folder: "Notes", days: 190, preview: "Workflow recipes from 2016 that still work." },
  { title: "Year in Review 2025", folder: "MacStories", days: 280, preview: "Favorite apps, games, and gadgets of the year.", tags: ["review"] },
];
const tagCounts = new Map<string, number>();
const rows: NoteRow[] = seeds.map((item, index) => {
  const place = byName(item.folder);
  place.noteCount = (place.noteCount ?? 0) + 1;
  item.tags?.forEach((tag) => tagCounts.set(tag, (tagCounts.get(tag) || 0) + 1));
  return {
    id: 1000 + index,
    identifier: uuid(index + 1),
    title: item.title,
    folder: place.name,
    folderId: place.id,
    folderIdentifier: place.identifier,
    account: ACCOUNT.name,
    accountId: ACCOUNT.id,
    created: ago(item.created ?? item.days + 30 + Math.round(random() * 60)),
    modified: ago(item.days, item.hours ?? 10 + (index % 8), (index * 7) % 60),
    modifiedCheckpoint: "apple:" + index,
    pinned: !!item.pinned,
    hasChecklist: !!item.checklist,
    attachmentCount: item.thumb ? 1 : 0,
    bodyPreview: item.preview,
    tags: item.tags || [],
    thumb: item.thumb ? "IMG-" + item.thumb : null,
    checklist: item.checklist ? { done: item.checklist[0], total: item.checklist[1] } : undefined,
    deepLink: `applenotes://showNote?identifier=${uuid(index + 1)}`,
  };
});
byName("Coding").noteCount = tagCounts.get("coding") || 0;
byName("Recently Deleted").noteCount = 3;

const r = (text: string, extra: Partial<Run> = {}): Run => ({ text, ...extra });
const b = (style: string, text: string | Run[], extra: Partial<Block> = {}): Block => {
  const runs = typeof text === "string" ? [r(text)] : text;
  return { style, text: runs.map((run) => run.text).join(""), runs, indent: 0, ...extra };
};
const tag = (name: string): Run => ({ text: "#" + name, attachmentMarker: true, attachmentUti: "com.apple.notes.inlinetextattachment.hashtag", attachmentIdentifier: "TAG-" + name });
const noteLink = (title: string): Run => {
  const row = rows.find((item) => item.title === title)!;
  return { text: title, link: `applenotes://showNote?identifier=${row.identifier}`, attachmentMarker: true, attachmentUti: "com.apple.notes.inlinetextattachment.link", attachmentIdentifier: "LINK-" + row.id };
};
const attachment = (identifier: string, uti: string): Run => ({ text: "￼", attachmentMarker: true, attachmentIdentifier: identifier, attachmentUti: uti });

const bodies: Record<string, Block[]> = {
  "iOS 27 Review — Outline": [
    b("title", "iOS 27 Review — Outline"),
    b("body", [tag("ios27"), r(" "), tag("review")]),
    b("body", [r("Working title: "), r("The Second Glass Year", { bold: true }), r(". Due "), r("October 14", { highlight: "Orange" }), r(", ahead of the iPhone 18 Pro embargo.")], { lineBreaksBefore: 2 }),
    b("heading", "Themes"),
    b("bulleted", "Liquid Glass, year two: less shine, more contrast"),
    b("bulleted", "The new Siri, and what App Intents finally unlocked"),
    b("bulleted", "iPad apps in the Dock, and the end of the windowing debate", {}),
    b("bulleted", "Why Stage Manager survived", { indent: 1 }),
    b("heading", "Chapters", { lineBreaksBefore: 2 }),
    b("numbered", "Design"),
    b("numbered", "Siri and Apple Intelligence"),
    b("numbered", "Shortcuts and automation"),
    b("numbered", "iPad"),
    b("numbered", "Everything else"),
    b("subheading", "Test devices"),
    b("body", [attachment("TABLE-devices", "com.apple.notes.table")]),
    b("heading", "To do"),
    b("checklist", "Screenshots for Design", { checked: true }),
    b("checklist", "Interview the Shortcuts team", { checked: true }),
    b("checklist", "Test Siri with 20 real requests", { checked: true }),
    b("checklist", "Rewrite the iPad chapter intro", { checked: true }),
    b("checklist", "Benchmark Foundation Models on the M5 iPad", { checked: true }),
    b("checklist", "Accessibility section"),
    b("checklist", "Proofread with John"),
    b("checklist", "Build the hero image"),
    b("checklist", "Schedule the podcast extras"),
    b("subheading", "References"),
    b("body", [attachment("URL-wwdc", "public.url")]),
    b("body", [r("See also "), noteLink("WWDC Session Notes"), r(" and "), noteLink("macOS 27 First Impressions"), r(".")]),
    b("monospaced", "notesctl search -q 'tag:ios27 AND has:checklist' --json"),
  ],
  "Top of Mind": [
    b("title", "Top of Mind"),
    b("dashed", "Ship the NotesCTL workspace"),
    b("dashed", "Record NPC on Thursday"),
    b("dashed", "Finish the Shortcuts section of the review"),
    b("dashed", [r("Reply to the "), r("reader survey", { italic: true }), r(" questions")]),
    b("dashed", "Book the train to Milan"),
    b("body", ""),
    b("body", [r("Parked: ", { bold: true }), r("the Automation April recap, the new Home Screen story.")]),
  ],
  Groceries: [
    b("title", "Groceries"),
    ...["Parmigiano", "Guanciale", "Rigatoni", "Pecorino Romano", "Eggs", "Espresso beans", "Lemons"].map((item, index) => b("checklist", item, { checked: index < 2 })),
  ],
  "Tokyo in November": [
    b("title", "Tokyo in November"),
    b("body", [tag("travel")]),
    b("body", [attachment("IMG-tokyo", "public.jpeg")]),
    b("heading", "Itinerary"),
    b("numbered", "Shibuya, the new Nintendo store, and ramen at Afuri"),
    b("numbered", "Kyoto by Shinkansen: Fushimi Inari at sunrise"),
    b("numbered", "Akihabara and Yodobashi for cameras"),
    b("heading", "Before we go"),
    b("checklist", "Suica on Apple Wallet", { checked: true }),
    b("checklist", "Pocket Wi-Fi", { checked: true }),
    b("checklist", "Book the ryokan", { checked: true }),
    b("checklist", "Yen for the small shops"),
    b("checklist", "Download offline maps"),
    b("checklist", "Train tickets for Kyoto"),
    b("body", [r("Hotel confirmation is in "), r("Mail", { link: "https://www.icloud.com/mail" }), r(".")]),
  ],
  "AppStories: Episode Ideas": [
    b("title", "AppStories: Episode Ideas"),
    b("body", [tag("appstories"), r(" "), tag("ideas")]),
    b("heading", "Next up"),
    b("bulleted", [r("Our favorite Shortcuts of the year "), r("(John has a list)", { color: "#8E8E93" })]),
    b("bulleted", "The state of Mac automation in 2026"),
    b("bulleted", "Listener questions: Notes vs. Obsidian vs. Craft"),
    b("heading", "Pull from"),
    b("body", [noteLink("Shortcuts Ideas")]),
    b("body", [noteLink("Keyboard Maestro Macros")]),
    b("body", [noteLink("Podcast Gear")]),
    b("body", "", {}),
    b("body", [r("Record with "), r("John", { bold: true }), r(" on Tuesday. Show notes go in the shared doc.")], { blockQuote: true }),
  ],
};

const detail = (row: NoteRow): NoteDetail => {
  const blocks = bodies[row.title] || [b("title", row.title), ...(row.tags || []).map((name) => b("body", [tag(name)])), ...row.bodyPreview.split(/(?<=\.)\s+/).map((line) => b("body", line))];
  if (row.thumb && !bodies[row.title]) blocks.splice(1, 0, b("body", [attachment(row.thumb, "public.jpeg")]));
  let index = 0;
  const checklistItems = blocks.flatMap((block, blockIndex) => (block.style === "checklist" ? [{ index: index++, text: block.text, checked: !!block.checked, blockIndex }] : []));
  const outline = blocks.flatMap((block, blockIndex) => (["title", "heading", "subheading"].includes(block.style) ? [{ level: block.style === "title" ? 1 : block.style === "heading" ? 2 : 3, text: block.text, blockIndex }] : []));
  const attachments = blocks.flatMap((block) => (block.runs || []).filter((run) => run.attachmentMarker && !run.attachmentUti?.includes("inlinetextattachment")).map((run) => ({ identifier: run.attachmentIdentifier!, kind: run.attachmentUti === "com.apple.notes.table" ? "table" : run.attachmentUti === "public.url" ? "url" : "image", uti: run.attachmentUti, filename: run.attachmentUti === "public.jpeg" ? "IMG_4821.heic" : null, fileSize: run.attachmentUti === "public.jpeg" ? 2480000 : null, hasPreview: run.attachmentUti !== "com.apple.notes.table" })));
  const links = blocks.flatMap((block) => (block.runs || []).filter((run) => run.link).map((run) => ({ url: run.link!, title: run.text, kind: "inline" })));
  const backlinks = rows.filter((other) => (bodies[other.title] || []).some((block) => (block.runs || []).some((run) => run.link?.includes(row.identifier)))).map(({ id, identifier, title, folder, modified }) => ({ id, identifier, title, folder, modified }));
  const words = blocks.map((block) => block.text).join(" ").split(/\s+/).filter(Boolean).length;
  return {
    ...row,
    blocks,
    attachments,
    links,
    tags: row.tags || [],
    outline,
    backlinks,
    checklistItems,
    wordCount: words,
    charCount: blocks.map((block) => block.text).join("\n").length,
    checklistDone: checklistItems.filter((item) => item.checked).length,
    checklistTotal: checklistItems.length,
    tables: {
      "TABLE-devices": {
        rows: [
          ["Device", "Chip", "Build", "Notes"],
          ["iPhone 17 Pro", "A19 Pro", "27.0.1", "Daily driver"],
          ["iPad Pro 13″", "M5", "27.0", "Windowing tests"],
          ["iPhone Air", "A19 Pro", "27.1 beta 2", "Battery"],
        ],
      },
    },
    linkCards: { "URL-wwdc": { url: "https://developer.apple.com/wwdc26/", title: "WWDC26 — Apple Developer", summary: "Watch the latest videos and sessions from WWDC26.", hasPreview: true } },
  };
};

const activityDays = 371;
const start = new Date(now.getFullYear(), now.getMonth(), now.getDate() - activityDays + 1);
while (start.getDay() !== 1) start.setDate(start.getDate() - 1);
const span = Math.round((new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime() - start.getTime()) / 86400000) + 1;
const wave = (i: number) => Math.max(0, Math.round((Math.sin(i / 9) + 1.2) * random() * 3 - (i % 7 >= 5 ? 1.5 : 0) + (i > span - 40 ? 2 : 0)));
const iso = (date: Date) => `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;

const bootstrap = (): Bootstrap => ({
  accounts: [ACCOUNT],
  folders,
  tags: [...tagCounts.entries()].map(([name, count]) => ({ name, count })).sort((a, b) => a.name.localeCompare(b.name)),
  counts: {
    all: rows.length + 1180,
    pinned: rows.filter((row) => row.pinned).length,
    today: rows.filter((row) => (row.modified || "") >= ago(0, 0, 0)).length,
    week: rows.filter((row) => (row.modified || "") >= ago(7, 0, 0)).length,
    checklists: rows.filter((row) => row.hasChecklist).length,
    attachments: rows.filter((row) => row.attachmentCount).length + 214,
    locked: 2,
    deleted: 3,
    quick: 4,
    shared: 0,
  },
  activity: { start: iso(start), end: iso(now), created: Array.from({ length: span }, (_, i) => wave(i)), modified: Array.from({ length: span }, (_, i) => Math.round(wave(i + 3) * 1.3)) },
  generatedAt: now.toISOString(),
});

const picture = (name: string) => {
  const palette: Record<string, [string, string, string]> = {
    tokyo: ["#1d2b64", "#f8cdda", "東京"],
    home: ["#0f2027", "#2c5364", "⌂"],
    pasta: ["#f6d365", "#fda085", "🍝"],
    mic: ["#434343", "#000000", "🎙"],
    sea: ["#2193b0", "#6dd5ed", "☀︎"],
  };
  const [from, to, label] = palette[name.replace(/^IMG-/, "")] || ["#ddd", "#bbb", ""];
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="960" height="600"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="${from}"/><stop offset="1" stop-color="${to}"/></linearGradient></defs><rect width="960" height="600" fill="url(#g)"/><text x="480" y="340" font-size="140" text-anchor="middle" fill="rgba(255,255,255,.85)" font-family="-apple-system">${label}</text></svg>`;
  return { mimeType: "image/svg+xml", data: btoa(unescape(encodeURIComponent(svg))) };
};

let saved = [
  { id: "s1", name: "Open review work", query: "tag:ios27 AND checklist:open" },
  { id: "s2", name: "Long drafts", query: "folder:Reviews words:>1500" },
];
const store = new Map<string, NoteDetail>();
const get = (identifier: string) => {
  const row = rows.find((item) => item.identifier === identifier);
  if (!row) throw new Error("This note no longer exists.");
  if (!store.has(identifier)) store.set(identifier, detail(row));
  return store.get(identifier)!;
};

function list(args: Data) {
  let items = [...rows];
  const view = args.view;
  if (view === "pinned") items = items.filter((row) => row.pinned);
  if (view === "today") items = items.filter((row) => (row.modified || "") >= ago(0, 0, 0));
  if (view === "week") items = items.filter((row) => (row.modified || "") >= ago(7, 0, 0));
  if (view === "checklists") items = items.filter((row) => row.hasChecklist);
  if (view === "attachments") items = items.filter((row) => row.attachmentCount);
  if (view === "folder") items = items.filter((row) => row.folderId === args.folderId);
  if (view === "smart") items = items.filter((row) => row.tags?.includes("coding"));
  if (view === "tag") items = items.filter((row) => row.tags?.includes(args.tag));
  if (view === "deleted" || view === "locked" || view === "quick" || view === "shared") items = [];
  if (view === "day") items = items.filter((row) => (args.field === "created" ? row.created : row.modified)?.slice(0, 10) === args.day);
  if (view === "search") {
    const text: string = args.query.toLowerCase();
    const tags = [...text.matchAll(/tag:"?([\w-]+)/g)].map((match) => match[1]);
    const words = text.replace(/\w+:("[^"]*"|\S+)/g, "").replace(/\b(and|or|not)\b/g, "").trim();
    items = items.filter((row) => tags.every((name) => row.tags?.includes(name)) && (!text.includes("checklist:open") || (row.checklist && row.checklist.done < row.checklist.total)) && (!words || (row.title + " " + row.bodyPreview).toLowerCase().includes(words)));
  }
  if (args.sort === "title") items.sort((a, b) => a.title.localeCompare(b.title));
  else if (args.sort === "created") items.sort((a, b) => (b.created || "").localeCompare(a.created || ""));
  else items.sort((a, b) => (b.modified || "").localeCompare(a.modified || ""));
  const page = items.slice(0, args.limit || 60);
  return { items: page, nextCursor: null, ...(view === "search" ? { coverage: { candidateNotes: rows.length, scannedNotes: rows.length, unexaminedNotes: 0, returnedNotes: page.length, scanComplete: true, stopReason: "complete" } } : {}) };
}

async function mutate(tool: string, args: Data): Promise<Data> {
  const note = args.note_uuid ? get(args.note_uuid) : null;
  const row = note ? rows.find((item) => item.identifier === note.identifier)! : null;
  const touch = () => {
    if (!row || !note) return;
    row.modified = new Date().toISOString();
    row.modifiedCheckpoint = "apple:" + Date.now();
    note.modified = row.modified;
    note.modifiedCheckpoint = row.modifiedCheckpoint;
  };
  switch (tool) {
    case "notesctl_check":
    case "notesctl_uncheck": {
      const item = note!.checklistItems!.find((entry) => entry.index === args.index)!;
      item.checked = tool === "notesctl_check";
      note!.blocks[item.blockIndex].checked = item.checked;
      touch();
      return { status: "ok" };
    }
    case "notesctl_preview_edit":
    case "notesctl_preview_add_content":
    case "notesctl_preview_trash":
      return { status: "planned", dryRun: true, revisionBefore: "rev-" + Math.random().toString(36).slice(2, 10) };
    case "notesctl_move":
      if (args.dry_run) return { status: "planned", revisionBefore: "rev-move" };
      row!.folder = folders.find((item) => item.identifier === args.folder)?.name || row!.folder;
      note!.folder = row!.folder;
      touch();
      return { status: "moved" };
    case "notesctl_apply_edit": {
      const [operation] = args.operations;
      const block = note!.blocks.find((item) => item.text === operation.selector.text)!;
      block.text = operation.replacement.text;
      block.runs = [r(block.text)];
      touch();
      return { status: "ok" };
    }
    case "notesctl_add_content": {
      for (const block of args.blocks) {
        if ("items" in block) for (const item of block.items) note!.blocks.push(b(block.type, typeof item === "string" ? item : item.text, { checked: item.checked }));
        else if (block.type !== "divider") note!.blocks.push(b(block.type === "code" ? "monospaced" : block.type, block.text));
      }
      store.set(note!.identifier, detail({ ...row!, title: note!.title }));
      store.get(note!.identifier)!.blocks = note!.blocks;
      touch();
      return { status: "ok" };
    }
    case "notesctl_pin":
    case "notesctl_unpin":
      row!.pinned = note!.pinned = tool === "notesctl_pin";
      return { status: "ok" };
    case "notesctl_add_tags":
      note!.tags = [...new Set([...note!.tags, ...args.tags])];
      row!.tags = note!.tags;
      return { status: "ok" };
    case "notesctl_remove_tags":
      note!.tags = note!.tags.filter((name: string) => !args.tags.includes(name));
      row!.tags = note!.tags;
      return { status: "ok" };
    case "notesctl_trash": {
      rows.splice(rows.indexOf(row!), 1);
      return { status: "deleted" };
    }
    case "notesctl_preview_batch":
      return { items: args.notes };
    case "notesctl_apply_batch":
      return { status: "ok" };
    case "notesctl_import_markdown": {
      const identifier = uuid(rows.length + 500);
      const place = folders.find((item) => String(item.id) === args.folder) || folders[0];
      rows.unshift({ ...rows[0], id: 5000 + rows.length, identifier, title: args.title, folder: place.name, folderId: place.id, folderIdentifier: place.identifier, pinned: false, created: new Date().toISOString(), modified: new Date().toISOString(), bodyPreview: args.markdown.slice(0, 120), tags: [], thumb: null, checklist: undefined, hasChecklist: false });
      return { identifier };
    }
    case "notesctl_mkfolder":
      folders.splice(1, 0, folder(100 + folders.length, args.name, null));
      return { status: "ok" };
  }
  throw new Error(`The demo doesn't simulate ${tool}.`);
}

const delay = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

(globalThis as any).__notesctlMock = {
  async call(name: string, args: Data): Promise<Data> {
    await delay(name === "workspace_query" && args.operation === "images" ? 180 : 120);
    if (name === "open_workspace") return { surface: "workspace", settings: {}, templates: [{ name: "editorial", description: "MacStories house style" }, { name: "newsletter", description: "" }], bootstrap: bootstrap() };
    if (name === "saved_searches") return { items: saved };
    if (name === "save_search") return { items: (saved = [...saved, { id: "s" + Date.now(), name: args.name, query: args.query }]) };
    if (name === "delete_search") return { items: (saved = saved.filter((item) => item.id !== args.id)) };
    if (name === "update_settings") return {};
    if (name === "export_notes") return { path: `/Users/you/Downloads/${args.identifiers.length === 1 ? get(args.identifiers[0]).title : "Notes"}.${args.format === "html" ? "html" : "md"}` };
    if (name === "save_attachment") return { filename: "IMG_4821.heic" };
    if (name === "notesctl_transcribe") return { transcripts: [] };
    if (name === "workspace_mutate") return mutate(args.tool, args.arguments);
    if (name !== "workspace_query") throw new Error("Unknown tool " + name);
    switch (args.operation) {
      case "bootstrap":
        return bootstrap();
      case "smartCounts":
        return { items: folders.filter((item) => item.kind === "smartFolder").map((item) => ({ folderId: item.id, count: rows.filter((row) => row.tags?.includes("coding")).length })) };
      case "list":
        return list(args);
      case "detail":
        return get(args.identifier);
      case "images":
        return { items: Object.fromEntries(args.identifiers.filter((id: string) => /^IMG-|^URL-/.test(id)).map((id: string) => [id, picture(id.startsWith("URL-") ? "IMG-home" : id)])) };
      case "mentions": {
        const text = String(args.query).toLowerCase();
        return { items: rows.filter((row) => row.title.toLowerCase().includes(text)).slice(0, 12).map((row) => ({ type: "resource_link", uri: "notesctl://note/" + row.identifier, name: row.title, description: row.folder })) };
      }
    }
    throw new Error("Unknown operation");
  },
};

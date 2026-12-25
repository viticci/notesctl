// NotesCTL workspace: Apple Notes for power users, inside ChatGPT.
import { StrictMode, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import {
  ArrowDownAZ,
  ChevronLeft,
  ChevronRight,
  Command as CommandIcon,
  Download,
  ExternalLink,
  FolderInput,
  FolderPlus,
  Hash,
  LayoutGrid,
  List,
  LayoutList,
  Link as LinkIcon,
  MessageCircleQuestion,
  MessageSquarePlus,
  MoreHorizontal,
  PanelRight,
  PenSquare,
  Pin,
  PinOff,
  RefreshCw,
  Trash2,
} from "lucide-react";
import { ActionError, attach, attachText, call, copy, discuss, hosted, mutate, openLink, query, ready, setTheme, subscribe } from "./bridge";
import { AppendBox, AskSheet, FolderPicker, NewNoteSheet, ParagraphEditor, TagSheet, TemplatePicker, TextSheet } from "./composer";
import { plural } from "./format";
import { Inspector } from "./inspector";
import { Library } from "./library";
import { NoteList } from "./list";
import { openTarget, readListPages } from "./loading";
import { markdownToBlocks } from "./markdown";
import { Palette, type Command } from "./palette";
import { isStructured, type Vocabulary } from "./query";
import { editable, Reader } from "./reader";
import { ReviewSheet, type Review } from "./review";
import { SearchField, type SearchHandle } from "./search";
import { sameView, Sidebar } from "./sidebar";
import type { Attachment, Bootstrap, Folder, NoteDetail, NotePage, NoteRow, SavedSearch, SearchCoverage, Settings, TemplateInfo, View } from "./types";
import { addContentCalls, checkCall, createFolderCall, createNoteCall, editCalls, moveCalls, pinCall, tagCall, trashCalls } from "./writes";
import mark from "./mark.png";
import markSmall from "./mark-small.png";
import "./style.css";

document.documentElement.style.setProperty("--mark", `url(${mark})`);
document.documentElement.style.setProperty("--mark-small", `url(${markSmall})`);

const DEFAULT_SETTINGS: Settings = {
  defaultFolder: "",
  startView: "library",
  listStyle: "list",
  density: "comfortable",
  noteFont: "system",
  showThumbnails: true,
  theme: "system",
  refreshSeconds: 60,
};

type Sheet =
  | { kind: "review"; review: Review }
  | { kind: "new" }
  | { kind: "move"; notes: NoteRow[] }
  | { kind: "export"; notes: NoteRow[] }
  | { kind: "tags"; note: NoteDetail }
  | { kind: "folder"; accountId: number }
  | { kind: "ask"; notes: NoteRow[] }
  | { kind: "palette" }
  | { kind: "save-search"; query: string }
  | { kind: "transcript"; title: string; items: { name: string; text: string }[] };

type Menu = { x: number; y: number; notes: NoteRow[] };

type ListState = { key: string; rows: NoteRow[]; next: string | null; loading: boolean; error: string | null; coverage?: SearchCoverage };

function viewTitle(view: View, data: Bootstrap | null) {
  const folder = (id: number) => data?.folders.find((item) => item.id === id)?.name || "Folder";
  switch (view.kind) {
    case "library":
      return "Library";
    case "all":
      return "All Notes";
    case "pinned":
      return "Pinned";
    case "today":
      return "Edited Today";
    case "week":
      return "This Week";
    case "checklists":
      return "Checklists";
    case "attachments":
      return "Attachments";
    case "deleted":
      return "Recently Deleted";
    case "quick":
      return "Quick Notes";
    case "locked":
      return "Locked";
    case "shared":
      return "Shared";
    case "folder":
    case "smart":
      return folder(view.folderId);
    case "tag":
      return "#" + view.tag;
    case "search":
      return "Search";
    case "day": {
      const [y, m, d] = view.day.split("-").map(Number);
      // The count beside the title says "created" or "edited", so the title stays short.
      const year = y === new Date().getFullYear() ? undefined : "numeric";
      return new Date(y, m - 1, d).toLocaleDateString(undefined, { month: "short", day: "numeric", year });
    }
  }
}

function listRequest(view: View) {
  const { kind, ...rest } = view as View & Record<string, unknown>;
  return { view: kind, ...rest };
}

function message(error: unknown) {
  return error instanceof Error ? error.message : String(error);
}

function App() {
  const [data, setData] = useState<Bootstrap | null>(null);
  const [settings, setSettings] = useState<Settings>(DEFAULT_SETTINGS);
  const [saved, setSaved] = useState<SavedSearch[]>([]);
  const [fatal, setFatal] = useState<string | null>(null);
  const [view, setView] = useState<View>({ kind: "library" });
  const [search, setSearch] = useState("");
  const [sort, setSort] = useState<"modified" | "created" | "title">("modified");
  const [list, setList] = useState<ListState>({ key: "", rows: [], next: null, loading: false, error: null });
  const [library, setLibrary] = useState<{ pinned: NoteRow[] | null; recent: NoteRow[] | null; checklists: NoteRow[] | null }>({ pinned: null, recent: null, checklists: null });
  const [current, setCurrent] = useState<string | null>(null);
  const [details, setDetails] = useState<Map<string, NoteDetail>>(() => new Map());
  const [detailError, setDetailError] = useState<string | null>(null);
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [inspector, setInspector] = useState(false);
  const [sheet, setSheet] = useState<Sheet | null>(null);
  const [menu, setMenu] = useState<Menu | null>(null);
  const [busy, setBusy] = useState(false);
  const [sheetError, setSheetError] = useState<string | null>(null);
  const [editing, setEditing] = useState<number | null>(null);
  const [pendingChecks, setPendingChecks] = useState<Set<number>>(() => new Set());
  const [toast, setToast] = useState<string | null>(null);
  const [templates, setTemplates] = useState<TemplateInfo[]>([]);
  const [focusBlock, setFocusBlock] = useState<number | null>(null);
  const [history, setHistory] = useState<{ stack: string[]; index: number }>({ stack: [], index: -1 });
  const [galleryOpen, setGalleryOpen] = useState(false);
  const [drag, setDrag] = useState<{ notes: NoteRow[]; x: number; y: number; over: number | null } | null>(null);
  const dragged = useRef(false);
  const searchRef = useRef<SearchHandle>(null);
  const anchor = useRef<string | null>(null);
  const listKey = JSON.stringify([view, sort]);
  const activeListKey = useRef(listKey);
  activeListKey.current = listKey;
  const listRequestId = useRef(0);
  const pendingList = useRef<string | null>(null);

  const note = current ? details.get(current) || null : null;
  const row = current ? list.rows.find((item) => item.identifier === current) || null : null;
  const [smartCounts, setSmartCounts] = useState<Map<number, number | null>>(() => new Map());
  // Smart folder counts read note bodies, so they arrive after each bootstrap.
  const folders = useMemo(
    () =>
      (data?.folders || []).map((folder) =>
        folder.kind === "smartFolder" && smartCounts.get(folder.id) != null ? { ...folder, noteCount: smartCounts.get(folder.id)! } : folder,
      ),
    [data, smartCounts],
  );

  const say = useCallback((text: string) => {
    setToast(text);
    setTimeout(() => setToast((value) => (value === text ? null : value)), 3200);
  }, []);

  // --- Loading --------------------------------------------------------------

  const applyOpen = useCallback((payload: Record<string, any>) => {
    if (payload.bootstrap) setData(payload.bootstrap);
    const next = payload.settings ? ({ ...DEFAULT_SETTINGS, ...payload.settings } as Settings) : null;
    if (next) setSettings(next);
    if (Array.isArray(payload.templates)) setTemplates(payload.templates);
    const target = openTarget(payload.open, next?.startView);
    if (target.view) setView({ kind: target.view } as View);
    if (target.identifier) openNote(target.identifier);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    let received = false;
    const stop = subscribe((event) => {
      if (event.type === "result" && event.data.surface === "workspace") {
        received = true;
        applyOpen(event.data);
      } else if (event.type === "error") setFatal(event.message);
    });
    // The host normally delivers open_workspace's result; ask directly if it doesn't.
    const timer = setTimeout(async () => {
      if (received) return;
      try {
        await ready;
        applyOpen(await call("open_workspace", {}));
      } catch (error) {
        setFatal(message(error));
      }
    }, hosted ? 900 : 0);
    call<{ items: SavedSearch[] }>("saved_searches")
      .then((response) => setSaved(response.items || []))
      .catch(() => {});
    return () => {
      stop();
      clearTimeout(timer);
    };
  }, [applyOpen]);

  const refreshBootstrap = useCallback(async () => {
    try {
      setData(await query<Bootstrap>("bootstrap"));
    } catch (error) {
      say(message(error));
    }
  }, [say]);

  useEffect(() => {
    if (!data?.folders.some((folder) => folder.kind === "smartFolder")) return;
    let active = true;
    query<{ items: { folderId: number; count: number | null }[] }>("smartCounts")
      .then((response) => { if (active) setSmartCounts(new Map(response.items.map((item) => [item.folderId, item.count]))); })
      .catch(() => {});
    return () => { active = false; };
  }, [data]);

  const loadList = useCallback(
    async (target: View, append: string | null = null, count = 80, examined = 0) => {
      const key = JSON.stringify([target, sort]);
      const requestKey = JSON.stringify([key, append, count, examined]);
      if (pendingList.current === requestKey) return;
      pendingList.current = requestKey;
      const requestId = ++listRequestId.current;
      setList((state) => ({ ...state, key, loading: true, error: null, ...(append ? {} : state.key === key ? {} : { rows: [], next: null }) }));
      try {
        const response = await readListPages(
          (limit, cursor) => query<NotePage>("list", { ...listRequest(target), sort, limit, ...(cursor ? { cursor } : {}) }),
          count, append, examined,
        );
        if (requestId !== listRequestId.current || activeListKey.current !== key) return;
        setList((state) => (state.key !== key ? state : { key, rows: append ? [...state.rows, ...response.items] : response.items, next: response.nextCursor, loading: false, error: null, coverage: response.coverage }));
        return response.items;
      } catch (error) {
        if (requestId !== listRequestId.current || activeListKey.current !== key) return;
        setList((state) => (state.key !== key ? state : { ...state, loading: false, error: message(error) }));
      } finally {
        if (requestId === listRequestId.current) pendingList.current = null;
      }
    },
    [sort],
  );

  const loadLibrary = useCallback(async () => {
    try {
      const [pinned, recent, checklists] = await Promise.all([
        query<NotePage>("list", { view: "pinned", limit: 12 }),
        query<NotePage>("list", { view: "all", limit: 8 }),
        query<NotePage>("list", { view: "search", query: "checklist:open", limit: 8 }),
      ]);
      setLibrary({ pinned: pinned.items, recent: recent.items, checklists: checklists.items });
      return [...pinned.items, ...recent.items, ...checklists.items];
    } catch (error) {
      say(message(error));
    }
  }, [say]);

  useEffect(() => {
    if (!data) return;
    if (view.kind === "library") {
      loadLibrary();
      return;
    }
    loadList(view);
    // Reload only when the view or sort changes, not on every bootstrap refresh.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [listKey, !!data]);

  const loadDetail = useCallback(
    async (identifier: string, force = false) => {
      if (!force && details.has(identifier)) return details.get(identifier)!;
      setDetailError(null);
      try {
        const detail = await query<NoteDetail>("detail", { identifier });
        setDetails((map) => new Map(map).set(identifier, detail));
        return detail;
      } catch (error) {
        setDetailError(message(error));
        return null;
      }
    },
    [details],
  );

  // Periodic refresh keeps counts, the list, and an open note current.
  useEffect(() => {
    if (!data) return;
    let refreshing = false;
    const tick = async () => {
      if (refreshing || pendingList.current || document.hidden || sheet || editing != null) return;
      refreshing = true;
      try {
        const [, rows] = await Promise.all([
          refreshBootstrap(),
          view.kind === "library" ? loadLibrary() : loadList(view, null, Math.max(80, list.rows.length), list.coverage ? list.coverage.candidateNotes - list.coverage.unexaminedNotes : 0),
        ]);
        const fresh = rows?.find((item) => item.identifier === current);
        const cached = current ? details.get(current) : undefined;
        if (fresh && cached && fresh.modifiedCheckpoint !== cached.modifiedCheckpoint) loadDetail(fresh.identifier, true);
      } finally {
        refreshing = false;
      }
    };
    const timer = setInterval(tick, Math.max(15, settings.refreshSeconds) * 1000);
    return () => clearInterval(timer);
  }, [!!data, view, list.rows.length, list.coverage, current, details, sheet, editing, settings.refreshSeconds, refreshBootstrap, loadDetail, loadLibrary, loadList]);

  // --- Navigation -----------------------------------------------------------

  const openNote = useCallback(
    (identifier: string, record = true) => {
      setCurrent(identifier);
      setEditing(null);
      setFocusBlock(null);
      setGalleryOpen(true);
      if (record)
        setHistory((state) => {
          if (state.stack[state.index] === identifier) return state;
          const stack = [...state.stack.slice(0, state.index + 1), identifier].slice(-100);
          return { stack, index: stack.length - 1 };
        });
      loadDetail(identifier);
    },
    [loadDetail],
  );

  const go = (delta: number) => {
    const index = history.index + delta;
    if (index < 0 || index >= history.stack.length) return;
    setHistory({ ...history, index });
    openNote(history.stack[index], false);
  };

  const select = (next: View) => {
    setView(next);
    setSelected(new Set());
    setGalleryOpen(false);
    setSearch(next.kind === "search" ? next.query : "");
  };

  const onRowClick = (target: NoteRow, event: React.MouseEvent) => {
    if (dragged.current) return;
    if (event.metaKey) {
      setSelected((set) => {
        const next = new Set(set.size ? set : current ? [current] : []);
        next.has(target.identifier) ? next.delete(target.identifier) : next.add(target.identifier);
        return next;
      });
      anchor.current = target.identifier;
      return;
    }
    if (event.shiftKey && anchor.current) {
      const ids = list.rows.map((item) => item.identifier);
      const [a, b] = [ids.indexOf(anchor.current), ids.indexOf(target.identifier)].sort((x, y) => x - y);
      if (a >= 0) {
        setSelected(new Set(ids.slice(a, b + 1)));
        return;
      }
    }
    anchor.current = target.identifier;
    setSelected(new Set());
    openNote(target.identifier);
  };

  const chosen = (): NoteRow[] => {
    if (selected.size) return list.rows.filter((item) => selected.has(item.identifier));
    if (row) return [row];
    if (note) return [note];
    return [];
  };

  // Notes move by dragging rows onto a sidebar folder. Pointer events, not HTML
  // drag and drop: the host's embedded view can drop native drag sessions.
  const startDrag = (target: NoteRow, event: React.PointerEvent) => {
    const origin = { x: event.clientX, y: event.clientY };
    const notes = selected.has(target.identifier) && selected.size > 1 ? list.rows.filter((item) => selected.has(item.identifier)) : [target];
    let active = false;
    const folderAt = (x: number, y: number) => {
      const element = document.elementFromPoint(x, y)?.closest("[data-drop-folder]");
      return element ? Number(element.getAttribute("data-drop-folder")) : null;
    };
    const move = (next: PointerEvent) => {
      if (!active && Math.hypot(next.clientX - origin.x, next.clientY - origin.y) < 6) return;
      active = true;
      dragged.current = true;
      setDrag({ notes, x: next.clientX, y: next.clientY, over: folderAt(next.clientX, next.clientY) });
    };
    const end = (next: PointerEvent) => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", end);
      window.removeEventListener("pointercancel", end);
      setDrag(null);
      if (!active) return;
      // The click that follows a drag must not open the row.
      setTimeout(() => (dragged.current = false), 0);
      const folderId = next.type === "pointerup" ? folderAt(next.clientX, next.clientY) : null;
      const destination = folderId != null ? folders.find((item) => item.id === folderId) : undefined;
      if (destination && notes.some((item) => item.folderIdentifier !== destination.identifier)) reviewMove(notes.filter((item) => item.folderIdentifier !== destination.identifier), destination);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", end);
    window.addEventListener("pointercancel", end);
  };

  // --- Writes ---------------------------------------------------------------

  const afterWrite = useCallback(
    async (identifier?: string) => {
      await Promise.all([refreshBootstrap(), view.kind === "library" ? loadLibrary() : loadList(view, null, Math.max(80, list.rows.length), list.coverage ? list.coverage.candidateNotes - list.coverage.unexaminedNotes : 0), identifier ? loadDetail(identifier, true) : Promise.resolve()]);
    },
    [refreshBootstrap, loadList, loadLibrary, view, loadDetail, list.rows.length, list.coverage],
  );

  const openReview = (review: Review) => {
    setSheetError(null);
    setSheet({ kind: "review", review });
  };

  const apply = async () => {
    if (sheet?.kind !== "review") return;
    setBusy(true);
    setSheetError(null);
    try {
      await sheet.review.run();
      setSheet(null);
    } catch (error) {
      setSheetError(error instanceof ActionError && error.code === "revision_conflict" ? "The note changed after this preview. Nothing was written. Close this and try again." : message(error));
    } finally {
      setBusy(false);
    }
  };

  const toggleCheck = async (index: number, checked: boolean) => {
    if (!note) return;
    const target = note;
    const text = details.get(target.identifier)?.checklistItems?.find((item) => item.index === index)?.text || "";
    const patch = (value: boolean) =>
      setDetails((map) => {
        const detail = map.get(target.identifier);
        if (!detail) return map;
        const items = (detail.checklistItems || []).map((item) => (item.index === index ? { ...item, checked: value } : item));
        const blockIndex = items.find((item) => item.index === index)?.blockIndex;
        const blocks = detail.blocks.map((block, i) => (i === blockIndex ? { ...block, checked: value } : block));
        return new Map(map).set(target.identifier, { ...detail, checklistItems: items, blocks });
      });
    patch(checked);
    setPendingChecks((set) => new Set(set).add(index));
    try {
      await mutate(...checkCall(target, index, text, checked));
      // The list row shows the checklist count and the edit time, so it reloads too.
      await afterWrite(target.identifier);
    } catch (error) {
      patch(!checked);
      say(message(error));
    } finally {
      setPendingChecks((set) => {
        const next = new Set(set);
        next.delete(index);
        return next;
      });
    }
  };

  const reviewEdit = async (blockIndex: number, next: string) => {
    if (!note) return;
    const target = note;
    const block = target.blocks[blockIndex];
    const calls = editCalls(target, blockIndex, next);
    setBusy(true);
    try {
      const preview = await mutate<{ revisionBefore?: string }>(...calls.preview);
      if (!preview.revisionBefore) throw new Error("NotesCTL couldn't guard this edit, so nothing was changed.");
      openReview({
        kind: "edit",
        title: target.title,
        folder: target.folder || "Notes",
        before: block.text,
        after: next,
        revision: preview.revisionBefore,
        run: async () => {
          await mutate(...calls.apply(preview));
          setEditing(null);
          say("Edit applied.");
          await afterWrite(target.identifier);
        },
      });
    } catch (error) {
      say(message(error));
    } finally {
      setBusy(false);
    }
  };

  const reviewAppend = async (markdown: string, position: "append" | "prepend") => {
    if (!note) return;
    const target = note;
    const preserve = !editable(target);
    const blocks = markdownToBlocks(markdown, { tables: !preserve });
    const calls = addContentCalls(target, blocks, position, preserve);
    setBusy(true);
    try {
      const preview = await mutate<{ revisionBefore?: string }>(...calls.preview);
      if (!preview.revisionBefore) throw new Error("NotesCTL couldn't guard this change, so nothing was changed.");
      openReview({
        kind: "append",
        title: target.title,
        folder: target.folder || "Notes",
        blocks,
        position,
        preservesAttachments: preserve,
        revision: preview.revisionBefore,
        run: async () => {
          await mutate(...calls.apply(preview));
          say(position === "append" ? "Added to the note." : "Inserted at the top of the note.");
          await afterWrite(target.identifier);
        },
      });
    } catch (error) {
      say(message(error));
    } finally {
      setBusy(false);
    }
  };

  const reviewTrash = async (notes: NoteRow[]) => {
    if (!notes.length) return;
    const calls = trashCalls(notes);
    setBusy(true);
    try {
      if (notes.length === 1) {
        const [target] = notes;
        const preview = await mutate<{ revisionBefore?: string }>(...calls.preview);
        openReview({
          kind: "trash",
          notes: [{ title: target.title, folder: target.folder || "Notes" }],
          revision: preview.revisionBefore,
          run: async () => {
            await mutate(...calls.apply(preview));
            finishRemoval(notes, "Deleted 1 note.");
          },
        });
      } else {
        const preview = await mutate<{ items: unknown[] }>(...calls.preview);
        openReview({
          kind: "trash",
          notes: notes.map((item) => ({ title: item.title, folder: item.folder || "Notes" })),
          revision: "batch",
          run: async () => {
            await mutate(...calls.apply(preview));
            finishRemoval(notes, `Deleted ${notes.length} notes.`);
          },
        });
      }
    } catch (error) {
      say(message(error));
    } finally {
      setBusy(false);
    }
  };

  const reviewMove = async (notes: NoteRow[], destination: Folder) => {
    setSheet(null);
    const calls = moveCalls(notes, destination);
    setBusy(true);
    try {
      if (notes.length === 1) {
        const [target] = notes;
        const preview = await mutate<{ revisionBefore?: string }>(...calls.preview);
        openReview({
          kind: "move",
          notes: [{ title: target.title, folder: target.folder || "Notes" }],
          destination: destination.name,
          revision: preview.revisionBefore,
          run: async () => {
            await mutate(...calls.apply(preview));
            say(`Moved to ${destination.name}.`);
            await afterWrite(target.identifier);
          },
        });
      } else {
        const preview = await mutate<{ items: unknown[] }>(...calls.preview);
        openReview({
          kind: "move",
          notes: notes.map((item) => ({ title: item.title, folder: item.folder || "Notes" })),
          destination: destination.name,
          revision: "batch",
          run: async () => {
            await mutate(...calls.apply(preview));
            say(`Moved ${notes.length} notes to ${destination.name}.`);
            setSelected(new Set());
            await afterWrite();
          },
        });
      }
    } catch (error) {
      say(message(error));
    } finally {
      setBusy(false);
    }
  };

  const finishRemoval = async (notes: NoteRow[], text: string) => {
    const gone = new Set(notes.map((item) => item.identifier));
    if (current && gone.has(current)) setCurrent(null);
    setSelected(new Set());
    say(text);
    await afterWrite();
  };

  const togglePin = async (target: NoteRow) => {
    try {
      await mutate(...pinCall(target));
      say(target.pinned ? "Unpinned." : "Pinned.");
      await afterWrite(target.identifier);
    } catch (error) {
      say(message(error));
    }
  };

  const changeTag = async (target: NoteDetail, tag: string, add: boolean) => {
    setBusy(true);
    setSheetError(null);
    try {
      await mutate(...tagCall(target, tag, add));
      const detail = await loadDetail(target.identifier, true);
      if (detail) setSheet({ kind: "tags", note: detail });
      refreshBootstrap();
    } catch (error) {
      setSheetError(message(error));
    } finally {
      setBusy(false);
    }
  };

  const createNote = async ({ title, markdown, folder }: { title: string; markdown: string; folder: Folder | undefined }) => {
    setBusy(true);
    setSheetError(null);
    try {
      const created = await mutate<{ identifier?: string; note?: { identifier?: string } }>(...createNoteCall(title, markdown, folder, settings.defaultFolder));
      setSheet(null);
      say("Note created.");
      await afterWrite();
      const identifier = created.identifier || created.note?.identifier;
      if (identifier) openNote(identifier);
    } catch (error) {
      setSheetError(message(error));
    } finally {
      setBusy(false);
    }
  };

  const createFolder = async (accountId: number, name: string) => {
    setBusy(true);
    setSheetError(null);
    try {
      const account = data?.accounts.find((item) => item.id === accountId);
      await mutate(...createFolderCall(account, name));
      setSheet(null);
      say(`Created ${name}.`);
      await refreshBootstrap();
    } catch (error) {
      setSheetError(message(error));
    } finally {
      setBusy(false);
    }
  };

  const exportNotes = async (notes: NoteRow[], format: "markdown" | "html", template?: string) => {
    try {
      const result = await call<{ path: string }>("export_notes", { identifiers: notes.map((item) => item.identifier), format, ...(template ? { template } : {}) });
      say(`Saved ${result.path.split("/").pop()} to Downloads.`);
    } catch (error) {
      say(message(error));
    }
  };

  // With saved templates, a Markdown export first asks which one to use.
  const exportMarkdown = (notes: NoteRow[]) => (templates.length ? setSheet({ kind: "export", notes }) : exportNotes(notes, "markdown"));

  const saveAttachment = async (attachment: Attachment) => {
    try {
      const result = await call<{ filename: string }>("save_attachment", { identifier: attachment.identifier });
      say(`Saved ${result.filename} to Downloads.`);
    } catch (error) {
      say(message(error));
    }
  };

  const attachNotes = async (notes: NoteRow[]) => {
    try {
      await attach(notes);
      say(notes.length === 1 ? "Attached to the conversation." : `Attached ${notes.length} notes to the conversation.`);
    } catch (error) {
      say(message(error));
    }
  };

  const transcribe = async () => {
    if (!note) return;
    try {
      const result = await call<{ transcripts?: { attachment?: { filename?: string }; transcript?: string; message?: string }[] }>("notesctl_transcribe", { note_id: note.identifier });
      const items = (result.transcripts || []).map((item, index) => ({ name: item.attachment?.filename || `Recording ${index + 1}`, text: item.transcript || item.message || "" }));
      setSheet({ kind: "transcript", title: note.title, items });
    } catch (error) {
      say(message(error));
    }
  };

  const saveSearch = async (name: string, text: string) => {
    setBusy(true);
    try {
      const response = await call<{ items: SavedSearch[] }>("save_search", { name, query: text });
      setSaved(response.items || []);
      setSheet(null);
      say(`Saved “${name}”.`);
    } catch (error) {
      setSheetError(message(error));
    } finally {
      setBusy(false);
    }
  };

  const deleteSaved = async (item: SavedSearch) => {
    try {
      const response = await call<{ items: SavedSearch[] }>("delete_search", { id: item.id });
      setSaved(response.items || []);
      say(`Removed “${item.name}”.`);
    } catch (error) {
      say(message(error));
    }
  };

  const updateSetting = async (patch: Partial<Settings>) => {
    setSettings((value) => ({ ...value, ...patch }));
    try {
      await call("update_settings", { set: patch });
    } catch {}
  };

  // --- Keyboard -------------------------------------------------------------

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const typing = event.target instanceof HTMLElement && /^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName);
      const command = event.metaKey || event.ctrlKey;
      if (sheet) return;
      // ChatGPT claims most ⌘ shortcuts (⌘K, ⌘P, ⌘F, ⌘N, ⌘1–9, ⌘[, ⌘]) before the
      // workspace sees them, so / is the key it advertises; the ⌘ keys still work in
      // a browser.
      if ((event.key === "/" && !typing && !command && !event.altKey) || (command && event.key.toLowerCase() === "k"))
        return event.preventDefault(), setSheet({ kind: "palette" });
      if (command && event.key.toLowerCase() === "f") return event.preventDefault(), searchRef.current?.focus();
      if (command && event.shiftKey && event.key.toLowerCase() === "n") return event.preventDefault(), data?.accounts[0] && setSheet({ kind: "folder", accountId: data.accounts[0].id });
      if (command && event.key.toLowerCase() === "n") return event.preventDefault(), setSheet({ kind: "new" });
      if (command && event.key.toLowerCase() === "i") return event.preventDefault(), setInspector((value) => !value);
      if (command && event.key === "[") return event.preventDefault(), go(-1);
      if (command && event.key === "]") return event.preventDefault(), go(1);
      if (command && event.key === "1") return event.preventDefault(), updateSetting({ listStyle: "list" });
      if (command && event.key === "2") return event.preventDefault(), updateSetting({ listStyle: "gallery" });
      if (typing) return;
      if (command && event.key === "Backspace") return event.preventDefault(), reviewTrash(chosen());
      if (event.key === "Escape") {
        if (menu) setMenu(null);
        else if (selected.size) setSelected(new Set());
        else if (editing != null) setEditing(null);
        return;
      }
      if ((event.key === "ArrowDown" || event.key === "ArrowUp") && list.rows.length && view.kind !== "library") {
        event.preventDefault();
        const index = list.rows.findIndex((item) => item.identifier === current);
        const next = list.rows[Math.max(0, Math.min(list.rows.length - 1, index + (event.key === "ArrowDown" ? 1 : -1)))];
        if (next) {
          openNote(next.identifier);
          document.querySelector(`[data-note="${next.identifier}"]`)?.scrollIntoView({ block: "nearest" });
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  useEffect(() => {
    const close = () => setMenu(null);
    window.addEventListener("click", close);
    return () => window.removeEventListener("click", close);
  }, []);

  // --- Derived --------------------------------------------------------------

  const vocabulary: Vocabulary = useMemo(
    () => ({
      tags: data?.tags || [],
      folders: folders.filter((folder) => folder.kind === "folder").map((folder) => ({ name: folder.name, path: folder.path, noteCount: folder.noteCount ?? 0 })),
      accounts: (data?.accounts || []).map((account) => account.name),
    }),
    [data, folders],
  );

  const commands: Command[] = [
    { id: "new", title: "New note", icon: <PenSquare size={14} />, run: () => setSheet({ kind: "new" }) },
    { id: "folder", title: "New folder", icon: <FolderPlus size={14} />, run: () => data?.accounts[0] && setSheet({ kind: "folder", accountId: data.accounts[0].id }) },
    { id: "library", title: "Show Library", icon: <LayoutGrid size={14} />, run: () => select({ kind: "library" }) },
    { id: "all", title: "Show All Notes", icon: <LayoutList size={14} />, run: () => select({ kind: "all" }) },
    { id: "inspector", title: inspector ? "Hide inspector" : "Show inspector", hint: "⌘I", icon: <PanelRight size={14} />, run: () => setInspector((value) => !value) },
    { id: "style", title: settings.listStyle === "list" ? "View as gallery" : "View as list", icon: <LayoutGrid size={14} />, run: () => updateSetting({ listStyle: settings.listStyle === "list" ? "gallery" : "list" }) },
    { id: "refresh", title: "Refresh", icon: <RefreshCw size={14} />, run: () => afterWrite(current || undefined) },
    ...(note
      ? [
          { id: "attach", title: "Attach note to conversation", icon: <MessageSquarePlus size={14} />, run: () => attachNotes([note]) },
          { id: "ask", title: "Ask ChatGPT about this note…", icon: <MessageCircleQuestion size={14} />, run: () => setSheet({ kind: "ask", notes: [note] }) },
          { id: "md", title: templates.length ? "Export as Markdown…" : "Export as Markdown", icon: <Download size={14} />, run: () => exportMarkdown([note]) },
          { id: "open", title: "Open in Notes", icon: <ExternalLink size={14} />, run: () => note.deepLink && openLink(note.deepLink) },
        ]
      : []),
  ];

  // --- Render ---------------------------------------------------------------

  const theme = settings.theme === "system" ? undefined : settings.theme;
  useEffect(() => setTheme(theme), [theme]);

  if (fatal && !data) return <Unavailable text={fatal} />;
  if (!data) return <Loading />;

  const isLibrary = view.kind === "library";
  const gallery = settings.listStyle === "gallery" && !isLibrary;
  const showFolder = !["folder", "deleted"].includes(view.kind);
  const title = viewTitle(view, data);
  // Totals the sidebar already knows, so a paged list can say "166 notes", not "80+".
  const knownTotal: number | null =
    view.kind === "folder" || view.kind === "smart"
      ? folders.find((folder) => folder.id === view.folderId)?.noteCount ?? null
      : view.kind in data.counts
        ? (data.counts as Record<string, number>)[view.kind]
        : null;
  const count = list.rows.length;
  const readerPane = (
    <main className="reader">
      <div className="reader-bar">
        {gallery ? (
          <button className="icon-button" title="Back to gallery" onClick={() => setGalleryOpen(false)}>
            <LayoutGrid size={15} />
          </button>
        ) : (
          <button className="icon-button narrow-only" title="Back to list" onClick={() => setGalleryOpen(false)}>
            <List size={15} />
          </button>
        )}
        <button className="icon-button" title="Back" disabled={history.index <= 0} onClick={() => go(-1)}>
          <ChevronLeft size={16} />
        </button>
        <button className="icon-button" title="Forward" disabled={history.index >= history.stack.length - 1} onClick={() => go(1)}>
          <ChevronRight size={16} />
        </button>
        <span className="spacer" />
        {note && (
          <>
            <button className="icon-button" title={note.pinned ? "Unpin" : "Pin"} onClick={() => togglePin(note)}>
              {note.pinned ? <PinOff size={15} /> : <Pin size={15} />}
            </button>
            {!note.isLocked && (
              <button className="icon-button" title="Tags" onClick={() => setSheet({ kind: "tags", note })}>
                <Hash size={15} />
              </button>
            )}
            <button className="icon-button" title="Move to folder" onClick={() => setSheet({ kind: "move", notes: [note] })}>
              <FolderInput size={15} />
            </button>
            <button className="icon-button" title="Attach to conversation" onClick={() => attachNotes([note])}>
              <MessageSquarePlus size={15} />
            </button>
            <button className="icon-button" title="Ask ChatGPT about this note" onClick={() => setSheet({ kind: "ask", notes: [note] })}>
              <MessageCircleQuestion size={15} />
            </button>
            <button
              className="icon-button"
              title="More"
              onClick={(event) => {
                event.stopPropagation();
                const box = (event.currentTarget as HTMLElement).getBoundingClientRect();
                setMenu({ x: box.right - 220, y: box.bottom + 6, notes: [note] });
              }}
            >
              <MoreHorizontal size={16} />
            </button>
          </>
        )}
        <button className={`icon-button ${inspector ? "on" : ""}`} title="Inspector (⌘I)" onClick={() => setInspector((value) => !value)}>
          <PanelRight size={15} />
        </button>
      </div>
      <div className="reader-scroll">
        {note ? (
          <>
            <Reader
              note={note}
              font={settings.noteFont}
              pending={pendingChecks}
              editingBlock={editing}
              focusBlock={focusBlock}
              editor={editing != null && note.blocks[editing] ? <ParagraphEditor key={editing} text={note.blocks[editing].text} busy={busy} onCancel={() => setEditing(null)} onReview={(next) => reviewEdit(editing, next)} /> : null}
              actions={{
                openNote: (identifier) => openNote(identifier),
                openTag: (tag) => select({ kind: "tag", tag }),
                toggleCheck,
                editBlock: setEditing,
                attachBlock: (index) =>
                  attachText(note, note.blocks[index].text)
                    .then(() => say("Attached the paragraph to the conversation."))
                    .catch((error) => say(message(error))),
                copyBlock: (index) => copy(note.blocks[index].text).then(() => say("Copied.")),
                saveAttachment,
                transcribe,
              }}
            />
            {!note.isLocked && view.kind !== "deleted" && <AppendBox key={note.identifier} busy={busy} tables={editable(note)} onReview={reviewAppend} />}
          </>
        ) : current && !detailError ? (
          <div className="page skeleton" aria-busy>
            <span />
            <span />
            <span />
          </div>
        ) : detailError ? (
          <Empty title="This note couldn't be opened" text={detailError} />
        ) : (
          <Empty title={count ? "Pick a note" : "No note selected"} text={count ? "Choose a note from the list." : "Notes you write or move here will show up in the list."} />
        )}
      </div>
    </main>
  );

  return (
    <div className={`workspace density-${settings.density} ${inspector && note ? "with-inspector" : ""} ${isLibrary ? "is-library" : ""} ${gallery ? "is-gallery" : ""} ${gallery && galleryOpen && note ? "gallery-open" : ""} ${galleryOpen && note ? "reading" : ""}`}>
      <Sidebar
        data={{ ...data, folders }}
        view={view}
        saved={saved}
        onSelect={select}
        onPalette={() => setSheet({ kind: "palette" })}
        onNewFolder={(accountId) => setSheet({ kind: "folder", accountId })}
        onDeleteSaved={deleteSaved}
      />

      {isLibrary ? (
        <div className="library-pane">
          <div className="library-bar">
            <SearchField
              ref={searchRef}
              value={search}
              vocabulary={vocabulary}
              placeholder="Search, or try tag: folder: has:"
              canSave={false}
              onChange={setSearch}
              onSubmit={(text) => text.trim() && select({ kind: "search", query: text.trim() })}
              onSave={() => {}}
              onClear={() => setSearch("")}
            />
            <button className="button primary" onClick={() => setSheet({ kind: "new" })}>
              <PenSquare size={14} /> New Note
            </button>
          </div>
          <Library data={data} pinned={library.pinned} recent={library.recent} checklists={library.checklists} onOpen={(item) => (select({ kind: "all" }), openNote(item.identifier))} onSelect={select} />
        </div>
      ) : (
        <>
          <section className="list-pane" aria-label={title}>
            <header className="list-head">
              <div className="list-title">
                <h1>{title}</h1>
                <span className="list-count">
                  {list.loading && !count ? "" : list.next ? (knownTotal != null ? plural(knownTotal, "note") : `${count.toLocaleString()}+`) : plural(count, "note")}
                  {view.kind === "day" && !(list.loading && !count) ? (view.field === "created" ? " created" : " edited") : ""}
                </span>
              </div>
              <div className="list-tools">
                <button className="icon-button compact-only" title="Go to (/)" onClick={() => setSheet({ kind: "palette" })}>
                  <CommandIcon size={15} />
                </button>
                <button className="icon-button" title={settings.listStyle === "list" ? "View as gallery" : "View as list"} onClick={() => updateSetting({ listStyle: settings.listStyle === "list" ? "gallery" : "list" })}>
                  {settings.listStyle === "list" ? <LayoutGrid size={15} /> : <LayoutList size={15} />}
                </button>
                <label className="icon-button select" title="Sort">
                  <ArrowDownAZ size={15} />
                  <select value={sort} onChange={(event) => setSort(event.target.value as typeof sort)} aria-label="Sort notes">
                    <option value="modified">Date Edited</option>
                    <option value="created">Date Created</option>
                    <option value="title">Title</option>
                  </select>
                </label>
                <button className="icon-button" title="New note" onClick={() => setSheet({ kind: "new" })}>
                  <PenSquare size={15} />
                </button>
              </div>
              <SearchField
                ref={searchRef}
                value={search}
                vocabulary={vocabulary}
                placeholder="Search, or try tag: folder: has:"
                canSave={view.kind === "search" && search.trim() === view.query && !saved.some((item) => item.query === view.query)}
                onChange={setSearch}
                onSubmit={(text) => (text.trim() ? select({ kind: "search", query: text.trim() }) : select({ kind: "all" }))}
                onSave={() => setSheet({ kind: "save-search", query: search.trim() })}
                onClear={() => (view.kind === "search" ? select({ kind: "all" }) : setSearch(""))}
              />
              {list.coverage?.scanComplete === false && (
                <p className="coverage">More notes remain to be searched. Scroll to continue or narrow the search.</p>
              )}
              {selected.size > 1 && (
                <div className="selection-bar">
                  <span>{selected.size} selected</span>
                  <button className="button small" onClick={() => attachNotes(chosen())}>
                    Attach
                  </button>
                  <button className="button small" onClick={() => setSheet({ kind: "move", notes: chosen() })}>
                    Move
                  </button>
                  <button className="button small danger-text" onClick={() => reviewTrash(chosen())}>
                    Delete
                  </button>
                </div>
              )}
            </header>
            <div
              className="list-scroll"
              onScroll={(event) => {
                const target = event.currentTarget;
                if (list.next && !list.loading && target.scrollTop + target.clientHeight > target.scrollHeight - 600) loadList(view, list.next);
              }}
            >
              {list.error ? (
                <Empty title="These notes couldn't be loaded" text={list.error} action={<button className="button" onClick={() => loadList(view)}>Try again</button>} />
              ) : !count && !list.loading ? (
                <Empty title={list.next ? "No matches yet" : view.kind === "search" ? "No matches" : "No notes here"} text={list.next ? "Continue searching the remaining notes." : view.kind === "search" ? (isStructured(view.query) ? "Try removing a filter." : "Try fewer words, or a tag: or folder: filter.") : "Notes you add here will show up in this list."} />
              ) : (
                <NoteList
                  rows={list.rows}
                  selected={selected}
                  current={current}
                  sort={sort}
                  pinnedFirst={!["pinned", "deleted"].includes(view.kind) && sort !== "title"}
                  showFolder={showFolder}
                  showThumbnails={settings.showThumbnails}
                  style={settings.listStyle}
                  onOpen={onRowClick}
                  onDragStart={startDrag}
                  onContext={(item, event) => {
                    const notes = selected.has(item.identifier) && selected.size > 1 ? chosen() : [item];
                    setMenu({ x: event.clientX, y: event.clientY, notes });
                  }}
                />
              )}
              {list.loading && <div className="list-loading" aria-busy />}
              {list.next && !list.loading && !list.error && (
                <div className="list-loading"><button className="button" onClick={() => loadList(view, list.next)}>Load more</button></div>
              )}
            </div>
          </section>
          {readerPane}
        </>
      )}

      {inspector && note && !isLibrary && (
        <Inspector
          note={note}
          onClose={() => setInspector(false)}
          onJump={(index) => setFocusBlock(index)}
          onOpenNote={(identifier) => openNote(identifier)}
          onSaveAttachment={saveAttachment}
          onToast={say}
        />
      )}

      {menu && (
        <ContextMenu
          menu={menu}
          onClose={() => setMenu(null)}
          onPin={() => togglePin(menu.notes[0])}
          onMove={() => setSheet({ kind: "move", notes: menu.notes })}
          onTags={() => {
            const target = details.get(menu.notes[0].identifier);
            if (target) setSheet({ kind: "tags", note: target });
            else loadDetail(menu.notes[0].identifier).then((detail) => detail && setSheet({ kind: "tags", note: detail }));
          }}
          onAttach={() => attachNotes(menu.notes)}
          onAsk={() => setSheet({ kind: "ask", notes: menu.notes })}
          chooseTemplate={templates.length > 0}
          onExport={(format) => (format === "markdown" ? exportMarkdown(menu.notes) : exportNotes(menu.notes, format))}
          onCopyLink={() => menu.notes[0].deepLink && copy(menu.notes[0].deepLink).then(() => say("Copied the Notes link."))}
          onOpenInNotes={() => menu.notes[0].deepLink && openLink(menu.notes[0].deepLink)}
          onDelete={() => reviewTrash(menu.notes)}
        />
      )}

      {sheet?.kind === "review" && <ReviewSheet review={sheet.review} busy={busy} error={sheetError} onCancel={() => setSheet(null)} onApply={apply} />}
      {sheet?.kind === "new" && (
        <NewNoteSheet
          folders={folders}
          defaultFolder={folders.find((folder) => folder.identifier === settings.defaultFolder) || (view.kind === "folder" ? folders.find((folder) => folder.id === view.folderId) : undefined)}
          busy={busy}
          error={sheetError}
          onCancel={() => (setSheet(null), setSheetError(null))}
          onCreate={createNote}
        />
      )}
      {sheet?.kind === "move" && <FolderPicker folders={folders} exclude={sheet.notes.length === 1 ? sheet.notes[0].folderIdentifier : null} title={sheet.notes.length === 1 ? `Move “${sheet.notes[0].title}”` : `Move ${sheet.notes.length} notes`} onCancel={() => setSheet(null)} onChoose={(folder) => reviewMove(sheet.notes, folder)} />}
      {sheet?.kind === "export" && <TemplatePicker templates={templates} title={sheet.notes.length === 1 ? `Export “${sheet.notes[0].title}”` : `Export ${sheet.notes.length} notes`} onCancel={() => setSheet(null)} onChoose={(name) => (setSheet(null), exportNotes(sheet.notes, "markdown", name || undefined))} />}
      {sheet?.kind === "tags" && (
        <TagSheet
          tags={sheet.note.tags}
          known={(data.tags || []).map((tag) => tag.name)}
          busy={busy}
          error={sheetError}
          onCancel={() => (setSheet(null), setSheetError(null))}
          onAdd={(tag) => changeTag(sheet.note, tag, true)}
          onRemove={(tag) => changeTag(sheet.note, tag, false)}
        />
      )}
      {sheet?.kind === "folder" && (
        <TextSheet
          title="New folder"
          label={`Name, in ${data.accounts.find((account) => account.id === sheet.accountId)?.name || "Notes"}`}
          placeholder="Folder name"
          action="Create folder"
          busy={busy}
          error={sheetError}
          onCancel={() => (setSheet(null), setSheetError(null))}
          onSubmit={(name) => createFolder(sheet.accountId, name)}
        />
      )}
      {sheet?.kind === "save-search" && (
        <TextSheet title="Save search" label={sheet.query} placeholder="Name this search" action="Save search" busy={busy} error={sheetError} onCancel={() => setSheet(null)} onSubmit={(name) => saveSearch(name, sheet.query)} />
      )}
      {sheet?.kind === "ask" && (
        <AskSheet
          count={sheet.notes.length}
          onCancel={() => setSheet(null)}
          onSend={(prompt, target) => {
            const notes = sheet.notes;
            setSheet(null);
            discuss(notes, prompt, target).catch((error) => say(message(error)));
          }}
        />
      )}
      {sheet?.kind === "transcript" && <TranscriptSheet title={sheet.title} items={sheet.items} onClose={() => setSheet(null)} />}
      {sheet?.kind === "palette" && (
        <Palette
          commands={commands}
          folders={folders}
          tags={data.tags}
          onOpenNote={(identifier) => {
            if (view.kind === "library") select({ kind: "all" });
            openNote(identifier);
          }}
          onFolder={(folder) => select(folder.kind === "smartFolder" ? { kind: "smart", folderId: folder.id } : { kind: "folder", folderId: folder.id })}
          onTag={(tag) => select({ kind: "tag", tag })}
          onSearch={(text) => select({ kind: "search", query: text })}
          onClose={() => setSheet(null)}
        />
      )}
      {drag && (
        <div className="drag-ghost" style={{ left: drag.x + 14, top: drag.y + 10 }} aria-hidden>
          {drag.notes.length === 1 ? drag.notes[0].title : `${drag.notes.length} notes`}
        </div>
      )}
      {drag?.over != null && <style>{`[data-drop-folder="${drag.over}"]{background:var(--gold-soft);box-shadow:inset 0 0 0 1.5px var(--gold)}`}</style>}
      {toast && (
        <div className="toast" role="status">
          {toast}
        </div>
      )}
    </div>
  );
}

function ContextMenu({ menu, onClose, ...actions }: {
  menu: Menu;
  onClose(): void;
  onPin(): void;
  onMove(): void;
  onTags(): void;
  onAttach(): void;
  onAsk(): void;
  chooseTemplate: boolean;
  onExport(format: "markdown" | "html"): void;
  onCopyLink(): void;
  onOpenInNotes(): void;
  onDelete(): void;
}) {
  const single = menu.notes.length === 1;
  const x = Math.min(menu.x, window.innerWidth - 232);
  const y = Math.min(menu.y, window.innerHeight - 340);
  const item = (label: string, icon: ReactNode, run: () => void, className = "") => (
    <button role="menuitem" className={`menu-item ${className}`} onClick={() => (onClose(), run())}>
      {icon}
      {label}
    </button>
  );
  // The menu shifts up to fit near the bottom edge, so it can open under the
  // pointer: only a chosen item closes it, never the button release that opened it.
  return (
    <div className="menu" role="menu" style={{ left: x, top: y }} onClick={(event) => event.stopPropagation()}>
      {single && item("Open in Notes", <ExternalLink size={14} />, actions.onOpenInNotes)}
      {single && item(menu.notes[0].pinned ? "Unpin" : "Pin", menu.notes[0].pinned ? <PinOff size={14} /> : <Pin size={14} />, actions.onPin)}
      {single && !menu.notes[0].isLocked && item("Tags…", <Hash size={14} />, actions.onTags)}
      {item(single ? "Move to…" : `Move ${menu.notes.length} notes to…`, <FolderInput size={14} />, actions.onMove)}
      <hr />
      {item(single ? "Attach to conversation" : `Attach ${menu.notes.length} notes`, <MessageSquarePlus size={14} />, actions.onAttach)}
      {item("Ask ChatGPT…", <MessageCircleQuestion size={14} />, actions.onAsk)}
      <hr />
      {item(actions.chooseTemplate ? "Export as Markdown…" : "Export as Markdown", <Download size={14} />, () => actions.onExport("markdown"))}
      {item("Export as HTML", <Download size={14} />, () => actions.onExport("html"))}
      {single && item("Copy Notes link", <LinkIcon size={14} />, actions.onCopyLink)}
      <hr />
      {item(single ? "Delete" : `Delete ${menu.notes.length} notes`, <Trash2 size={14} />, actions.onDelete, "danger-text")}
    </div>
  );
}

function TranscriptSheet({ title, items, onClose }: { title: string; items: { name: string; text: string }[]; onClose(): void }) {
  return (
    <div className="scrim" onMouseDown={(event) => event.target === event.currentTarget && onClose()}>
      <div className="sheet wide" role="dialog" aria-label="Transcript">
        <header className="sheet-head">
          <h2>Recordings in {title}</h2>
        </header>
        <div className="sheet-body transcript">
          {items.length ? (
            items.map((item, index) => (
              <section key={index}>
                <h3>{item.name}</h3>
                <p>{item.text || "No transcript yet."}</p>
              </section>
            ))
          ) : (
            <p className="empty-small">This note has no recordings.</p>
          )}
        </div>
        <footer className="sheet-foot">
          <div className="sheet-actions">
            <button className="button" onClick={() => copy(items.map((item) => item.text).join("\n\n"))}>
              Copy text
            </button>
            <button className="button primary" onClick={onClose}>
              Done
            </button>
          </div>
        </footer>
      </div>
    </div>
  );
}

function Empty({ title, text, action }: { title: string; text: string; action?: ReactNode }) {
  return (
    <div className="empty">
      <h2>{title}</h2>
      <p>{text}</p>
      {action}
    </div>
  );
}

function Loading() {
  return (
    <div className="boot" aria-busy>
      <span className="brand-mark large" aria-hidden />
      <p>Opening your notes…</p>
    </div>
  );
}

function Unavailable({ text }: { text: string }) {
  return (
    <div className="boot">
      <span className="brand-mark large" aria-hidden />
      <h1>NotesCTL isn't ready</h1>
      <p>{text}</p>
      <p className="hint">
        Run <code>notesctl doctor</code> in Terminal, or open Install NotesCTL again to finish setup.
      </p>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>,
);

// The note page: Apple Notes typography, inline attachments, checklists, and
// paragraph-level actions for reviewed edits.
import { Fragment, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { AudioLines, Check, Copy, Download, FileText, Link2, Lock, MessageSquarePlus, Paperclip, PenLine, Table2 } from "lucide-react";
import { image, openLink } from "./bridge";
import { fileSize, longDate } from "./format";
import type { Attachment, Block, NoteDetail, Run } from "./types";

const HASHTAG = "com.apple.notes.inlinetextattachment.hashtag";
const MENTION = "com.apple.notes.inlinetextattachment.mention";
const INLINE_LINK = "com.apple.notes.inlinetextattachment.link";
const INLINE = new Set([HASHTAG, MENTION, INLINE_LINK, "com.apple.notes.inlinetextattachment"]);

export type ReaderActions = {
  openNote(identifier: string): void;
  openTag(tag: string): void;
  toggleCheck(index: number, checked: boolean): void;
  editBlock(blockIndex: number): void;
  attachBlock(blockIndex: number): void;
  copyBlock(blockIndex: number): void;
  saveAttachment(attachment: Attachment): void;
  transcribe(): void;
};

// Notes writes a note link as applenotes://showNote?identifier=<UUID> or, from
// its link editor on macOS 27, as applenotes:note/<uuid>?ownerIdentifier=<owner>.
export function noteIdentifierFromLink(url: string): string | null {
  const match =
    /^applenotes:\/\/showNote\?identifier=([0-9A-Fa-f-]{36})/.exec(url) ||
    /^applenotes:(?:\/\/)?note\/([0-9A-Fa-f-]{36})/.exec(url) ||
    /^notesctl:\/\/note\/([0-9A-Fa-f-]{36})/.exec(url);
  return match ? match[1].toUpperCase() : null;
}

// Whether NotesCTL can guard a paragraph edit: payload attachments (images,
// files, tables, drawings, link cards) block it; inline tags and links don't.
export function editable(note: NoteDetail) {
  if (note.isLocked || note.isSystemPaper) return false;
  return note.blocks.every((block) => (block.runs || []).every((run) => !run.attachmentMarker || INLINE.has(run.attachmentUti || "")));
}

type Props = {
  note: NoteDetail;
  font: "system" | "serif" | "mono";
  pending: Set<number>;
  editingBlock: number | null;
  editor: ReactNode;
  actions: ReaderActions;
  focusBlock: number | null;
};

export function Reader({ note, font, pending, editingBlock, editor, actions, focusBlock }: Props) {
  const attachments = useMemo(() => indexAttachments(note.attachments), [note.attachments]);
  const numbers = useMemo(() => listNumbers(note.blocks), [note.blocks]);
  const checklist = useMemo(() => new Map((note.checklistItems || []).map((item) => [item.blockIndex, item])), [note.checklistItems]);
  const canEdit = editable(note);
  const root = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (focusBlock == null) return;
    root.current?.querySelector(`[data-block="${focusBlock}"]`)?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, [focusBlock]);

  if (note.isLocked)
    return (
      <article className={`page font-${font}`}>
        <p className="stamp">{longDate(note.modified)}</p>
        <h1 className="block title">{note.title}</h1>
        <div className="locked">
          <Lock size={22} />
          <p>This note is locked. NotesCTL can see its title and dates, but not what's inside.</p>
          {note.deepLink && (
            <button className="button" onClick={() => openLink(note.deepLink!).catch(() => {})}>
              Open in Notes
            </button>
          )}
        </div>
      </article>
    );

  // The title block renders as the page title; Notes stores it as block 0.
  const titleIndex = note.blocks.findIndex((block) => block.style === "title");
  return (
    <article className={`page font-${font}`} ref={root}>
      <p className="stamp">{longDate(note.modified)}</p>
      {titleIndex < 0 && <h1 className="block title">{note.title}</h1>}
      {note.blocks.map((block, index) => {
        // Notes stores an empty line as an extra line break before the next paragraph.
        const lines = index > 0 ? Math.max(0, (block.lineBreaksBefore ?? 1) - 1) : 0;
        return (
          <Fragment key={index}>
            {lines > 0 && <div className="block-gap" aria-hidden style={{ "--lines": lines } as React.CSSProperties} />}
            {renderBlock(block, index)}
          </Fragment>
        );
      })}
    </article>
  );

  function renderBlock(block: Block, index: number) {
    if (editingBlock === index) return <div data-block={index}>{editor}</div>;
    const item = checklist.get(index);
    const blank = !block.text.trim() && !(block.runs || []).some((run) => run.attachmentMarker);
    if (blank) return <div className="block blank" data-block={index} />;
    return (
      <div
        data-block={index}
        className={blockClass(block, item?.checked ?? block.checked)}
        style={{ "--indent": block.indent || 0, textAlign: align(block.alignment) } as React.CSSProperties}
        data-number={numbers.get(index)}
      >
        {block.style === "checklist" && (
          <button
            className={`check ${(item?.checked ?? block.checked) ? "on" : ""} ${item && pending.has(item.index) ? "busy" : ""}`}
            aria-label={(item?.checked ?? block.checked) ? "Uncheck" : "Check"}
            disabled={!item}
            onClick={() => item && actions.toggleCheck(item.index, !item.checked)}
          >
            <Check size={11} strokeWidth={3.2} />
          </button>
        )}
        <span className="text">{renderRuns(block, attachments, note, actions)}</span>
        {block.style !== "title" && (
          <span className="gutter" aria-hidden={false}>
            {canEdit && (
              <button title="Edit paragraph" onClick={() => actions.editBlock(index)}>
                <PenLine size={13} />
              </button>
            )}
            <button title="Attach paragraph to the conversation" onClick={() => actions.attachBlock(index)}>
              <MessageSquarePlus size={13} />
            </button>
            <button title="Copy paragraph" onClick={() => actions.copyBlock(index)}>
              <Copy size={13} />
            </button>
          </span>
        )}
      </div>
    );
  }
}

function align(value?: string) {
  return value === "center" || value === "right" || value === "justified" ? (value === "justified" ? "justify" : value) : undefined;
}

function blockClass(block: Block, checked?: boolean) {
  const classes = ["block", block.style];
  if (block.blockQuote) classes.push("quote");
  if (checked) classes.push("done");
  return classes.join(" ");
}

// Numbered lists count consecutive numbered blocks at the same indent, from the
// first one's own start number. Another list style at the same depth restarts the
// count; plain paragraphs and empty lines end the list.
export function listNumbers(blocks: Block[]) {
  const numbers = new Map<number, number>();
  let counters: number[] = [];
  blocks.forEach((block, index) => {
    const indent = block.indent || 0;
    if ((block.lineBreaksBefore ?? 1) > 1) counters = [];
    if (block.style === "numbered") {
      counters = counters.slice(0, indent + 1);
      counters[indent] = counters[indent] ? counters[indent] + 1 : block.listStart || 1;
      numbers.set(index, counters[indent]);
    } else if (["bulleted", "dashed", "checklist"].includes(block.style)) {
      counters = counters.slice(0, indent);
    } else {
      counters = [];
    }
  });
  return numbers;
}

function indexAttachments(list: Attachment[]) {
  const map = new Map<string, Attachment>();
  const walk = (items: Attachment[]) =>
    items.forEach((item) => {
      map.set(item.identifier, item);
      if (item.children) walk(item.children);
    });
  walk(list);
  return map;
}

function renderRuns(block: Block, attachments: Map<string, Attachment>, note: NoteDetail, actions: ReaderActions): ReactNode[] {
  const runs = block.runs && block.runs.length ? block.runs : [{ text: block.text }];
  return runs.map((run, index) => {
    if (run.attachmentMarker && run.attachmentIdentifier) {
      const uti = run.attachmentUti || "";
      if (uti === HASHTAG) {
        const tag = run.text.replace(/^#/, "");
        return (
          <button key={index} className="hashtag" onClick={() => actions.openTag(tag)}>
            {run.text}
          </button>
        );
      }
      if (uti === MENTION) return <span key={index} className="mention">{run.text}</span>;
      if (INLINE.has(uti)) {
        const target = run.link ? noteIdentifierFromLink(run.link) : null;
        return (
          <button key={index} className="note-link" onClick={() => (target ? actions.openNote(target) : run.link && openLink(run.link))}>
            {run.text}
          </button>
        );
      }
      const attachment = attachments.get(run.attachmentIdentifier) || { identifier: run.attachmentIdentifier, kind: kindFromUti(uti), uti };
      return <AttachmentView key={index} attachment={attachment} note={note} actions={actions} />;
    }
    return <RunText key={index} run={run} actions={actions} />;
  });
}

/** One run of formatted text. Without `actions`, as in a preview, its link only looks like one. */
export function RunText({ run, actions }: { run: Run; actions?: ReaderActions }) {
  let node: ReactNode = run.text;
  if (run.monospaced) node = <code>{node}</code>;
  if (run.bold) node = <strong>{node}</strong>;
  if (run.italic) node = <em>{node}</em>;
  if (run.underlined) node = <u>{node}</u>;
  if (run.strikethrough) node = <s>{node}</s>;
  if (run.superscript) node = run.superscript < 0 ? <sub>{node}</sub> : <sup>{node}</sup>;
  const style: React.CSSProperties = {};
  if (run.color) style.color = run.color;
  if (run.highlight) return <mark className={`hl-${run.highlight.toLowerCase()}`} style={style}>{link(run, node, actions)}</mark>;
  return run.color ? <span style={style}>{link(run, node, actions)}</span> : <>{link(run, node, actions)}</>;
}

function link(run: Run, node: ReactNode, actions?: ReaderActions) {
  if (!run.link) return node;
  if (!actions) return <a>{node}</a>;
  const target = noteIdentifierFromLink(run.link);
  return (
    <a
      href={run.link}
      onClick={(event) => {
        event.preventDefault();
        if (target) actions.openNote(target);
        else openLink(run.link!).catch(() => {});
      }}
      className={target ? "note-link" : undefined}
    >
      {node}
    </a>
  );
}

export function kindFromUti(uti: string) {
  if (/image|jpeg|png|heic|gif|tiff/.test(uti)) return "image";
  if (/pdf/.test(uti)) return "pdf";
  if (/table/.test(uti)) return "table";
  if (/drawing|paper|sketch/.test(uti)) return "drawing";
  if (/url/.test(uti)) return "url";
  if (/audio|m4a|mpeg-4-audio/.test(uti)) return "audio";
  if (/movie|video/.test(uti)) return "video";
  if (/scan/.test(uti)) return "scan";
  return "other";
}

function AttachmentView({ attachment, note, actions }: { attachment: Attachment; note: NoteDetail; actions: ReaderActions }) {
  const kind = attachment.kind;
  if (kind === "table") {
    const table = note.tables?.[attachment.identifier];
    return table ? <NoteTable rows={table.rows} /> : <FileCard attachment={attachment} icon={<Table2 size={18} />} label="Table" actions={actions} />;
  }
  if (kind === "url") {
    const card = note.linkCards?.[attachment.identifier];
    return <LinkCard attachment={attachment} card={card} />;
  }
  if (kind === "gallery" && attachment.children?.length)
    return (
      <span className="scan-gallery">
        {attachment.children.map((child) => (
          <Picture key={child.identifier} identifier={child.identifier} alt="Scanned page" />
        ))}
      </span>
    );
  if (["image", "scan", "drawing", "video"].includes(kind) || (kind === "pdf" && attachment.hasPreview))
    return (
      <span className={`figure ${kind}`}>
        <Picture identifier={attachment.identifier} alt={attachment.filename || kind} />
        {kind === "pdf" && <FileCard attachment={attachment} icon={<FileText size={18} />} label="PDF" actions={actions} />}
      </span>
    );
  if (kind === "audio")
    return (
      <span className="file-card audio">
        <AudioLines size={18} />
        <span className="file-name">{attachment.filename || "Recording"}</span>
        <span className="file-meta">{fileSize(attachment.fileSize)}</span>
        <button onClick={actions.transcribe}>Transcript</button>
        <button onClick={() => actions.saveAttachment(attachment)} title="Save to Downloads">
          <Download size={14} />
        </button>
      </span>
    );
  return <FileCard attachment={attachment} icon={kind === "pdf" ? <FileText size={18} /> : <Paperclip size={18} />} label={kind === "pdf" ? "PDF" : "File"} actions={actions} />;
}

function FileCard({ attachment, icon, label, actions }: { attachment: Attachment; icon: ReactNode; label: string; actions: ReaderActions }) {
  return (
    <span className="file-card">
      {icon}
      <span className="file-name">{attachment.filename || label}</span>
      <span className="file-meta">{fileSize(attachment.fileSize)}</span>
      <button onClick={() => actions.saveAttachment(attachment)} title="Save to Downloads">
        <Download size={14} />
      </button>
    </span>
  );
}

function LinkCard({ attachment, card }: { attachment: Attachment; card?: { url: string; title?: string; summary?: string; hasPreview?: boolean } }) {
  const url = card?.url || "";
  let host = "";
  try {
    host = url ? new URL(url).hostname.replace(/^www\./, "") : "";
  } catch {}
  return (
    <a
      className="link-card"
      href={url || undefined}
      onClick={(event) => {
        event.preventDefault();
        if (url) openLink(url).catch(() => {});
      }}
    >
      {card?.hasPreview && <Picture identifier={attachment.identifier} alt="" />}
      <span className="link-text">
        <span className="link-title">{card?.title || host || "Link"}</span>
        {card?.summary && <span className="link-summary">{card.summary}</span>}
        <span className="link-host">
          <Link2 size={11} /> {host}
        </span>
      </span>
    </a>
  );
}

export function NoteTable({ rows }: { rows: string[][] }) {
  if (!rows.length) return null;
  return (
    <span className="table-wrap">
      <table>
        <tbody>
          {rows.map((row, r) => (
            <tr key={r}>
              {row.map((cell, c) => (r === 0 ? <th key={c}>{cell}</th> : <td key={c}>{cell}</td>))}
            </tr>
          ))}
        </tbody>
      </table>
    </span>
  );
}

// Loads a Notes preview when it scrolls into view.
export function Picture({ identifier, alt, size = "large", className }: { identifier: string; alt: string; size?: "small" | "large"; className?: string }) {
  const [src, setSrc] = useState<string | null>(null);
  const [missing, setMissing] = useState(false);
  const ref = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    let live = true;
    const node = ref.current;
    if (!node) return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (!entries.some((entry) => entry.isIntersecting)) return;
        observer.disconnect();
        image(identifier, size).then((value) => {
          if (!live) return;
          if (value) setSrc(`data:${value.mimeType};base64,${value.data}`);
          else setMissing(true);
        });
      },
      { rootMargin: "400px" },
    );
    observer.observe(node);
    return () => {
      live = false;
      observer.disconnect();
    };
  }, [identifier, size]);
  return (
    <span ref={ref} className={`picture ${src ? "loaded" : ""} ${missing ? "missing" : ""} ${className || ""}`}>
      {src ? <img src={src} alt={alt} draggable={false} /> : missing ? <span className="picture-missing">Not downloaded on this Mac</span> : null}
    </span>
  );
}

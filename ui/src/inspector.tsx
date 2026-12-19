// The inspector beside a note: its outline, facts, connections, and files.
import { useState } from "react";
import { ArrowUpRight, Copy, Download, FileText, Link2, Paperclip, X } from "lucide-react";
import { copy, openLink } from "./bridge";
import { fileSize, mediumDate, plural } from "./format";
import { noteIdentifierFromLink } from "./reader";
import type { Attachment, NoteDetail } from "./types";

type Tab = "outline" | "info" | "links" | "files";

type Props = {
  note: NoteDetail;
  onClose(): void;
  onJump(blockIndex: number): void;
  onOpenNote(identifier: string): void;
  onSaveAttachment(attachment: Attachment): void;
  onToast(message: string): void;
};

export function Inspector({ note, onClose, onJump, onOpenNote, onSaveAttachment, onToast }: Props) {
  const [tab, setTab] = useState<Tab>(note.outline.length > 2 ? "outline" : "info");
  const links = note.links.filter((link) => link.kind !== "hashtag");
  const files = flatten(note.attachments).filter((item) => !["hashtag", "mention", "gallery"].includes(item.kind));
  const tabs: [Tab, string, number?][] = [
    ["outline", "Outline", note.outline.length],
    ["info", "Info"],
    ["links", "Links", links.length + note.backlinks.length],
    ["files", "Files", files.length],
  ];
  return (
    <aside className="inspector" aria-label="Note details">
      <header className="inspector-head">
        <div className="segmented" role="tablist">
          {tabs.map(([id, label, count]) => (
            <button key={id} role="tab" aria-selected={tab === id} className={tab === id ? "on" : ""} onClick={() => setTab(id)}>
              {label}
              {count ? <span className="seg-count">{count}</span> : null}
            </button>
          ))}
        </div>
        <button className="icon-button small" title="Close (⌘I)" onClick={onClose}>
          <X size={14} />
        </button>
      </header>
      <div className="inspector-body">
        {tab === "outline" &&
          (note.outline.length ? (
            <ol className="outline">
              {note.outline.map((item) => (
                <li key={item.blockIndex} style={{ paddingLeft: (item.level - 1) * 12 }}>
                  <button onClick={() => onJump(item.blockIndex)} className={`outline-${item.level}`}>
                    {item.text}
                  </button>
                </li>
              ))}
            </ol>
          ) : (
            <p className="empty-small">Headings in this note will show up here.</p>
          ))}

        {tab === "info" && (
          <dl className="facts">
            <Fact label="Folder" value={note.folder || "Notes"} />
            <Fact label="Account" value={note.account} />
            <Fact label="Created" value={mediumDate(note.created)} />
            <Fact label="Edited" value={mediumDate(note.modified)} />
            {note.wordCount != null && <Fact label="Length" value={`${plural(note.wordCount, "word")}, ${plural(note.charCount || 0, "character")}`} />}
            {!!note.checklistTotal && <Fact label="Checklist" value={`${note.checklistDone} of ${note.checklistTotal} done`} progress={(note.checklistDone || 0) / note.checklistTotal} />}
            {note.tags.length > 0 && <Fact label="Tags" value={note.tags.map((tag) => "#" + tag).join(" ")} />}
            <Fact label="Pinned" value={note.pinned ? "Yes" : "No"} />
            {note.isShared && <Fact label="Shared" value="Yes" />}
            <div className="fact">
              <dt>Identifier</dt>
              <dd>
                <button
                  className="copyable"
                  onClick={() => copy(note.identifier).then(() => onToast("Copied the note's identifier."))}
                  title="Copy"
                >
                  {note.identifier.slice(0, 8)}… <Copy size={11} />
                </button>
              </dd>
            </div>
          </dl>
        )}

        {tab === "links" && (
          <>
            <h4 className="inspector-title">Mentioned in</h4>
            {note.backlinks.length ? (
              <ul className="link-list">
                {note.backlinks.map((item) => (
                  <li key={item.identifier}>
                    <button onClick={() => onOpenNote(item.identifier)}>
                      <FileText size={13} className="gold" />
                      <span className="link-list-title">{item.title}</span>
                      <span className="link-list-meta">{item.folder}</span>
                    </button>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="empty-small">No other note links here yet.</p>
            )}
            <h4 className="inspector-title">Links in this note</h4>
            {links.length ? (
              <ul className="link-list">
                {links.map((link, index) => {
                  const target = noteIdentifierFromLink(link.url);
                  return (
                    <li key={link.url + index}>
                      <button onClick={() => (target ? onOpenNote(target) : openLink(link.url).catch(() => {}))}>
                        {target ? <FileText size={13} className="gold" /> : <Link2 size={13} />}
                        <span className="link-list-title">{link.title && link.title !== link.url ? link.title : hostOf(link.url)}</span>
                        {!target && <ArrowUpRight size={12} className="link-list-meta" />}
                      </button>
                    </li>
                  );
                })}
              </ul>
            ) : (
              <p className="empty-small">This note has no links.</p>
            )}
          </>
        )}

        {tab === "files" &&
          (files.length ? (
            <ul className="file-list">
              {files.map((file) => (
                <li key={file.identifier}>
                  <Paperclip size={13} />
                  <span className="link-list-title">{file.filename || label(file.kind)}</span>
                  <span className="link-list-meta">{fileSize(file.fileSize)}</span>
                  <button className="icon-button small" title="Save to Downloads" onClick={() => onSaveAttachment(file)}>
                    <Download size={13} />
                  </button>
                </li>
              ))}
            </ul>
          ) : (
            <p className="empty-small">No attachments.</p>
          ))}
      </div>
    </aside>
  );
}

function Fact({ label, value, progress }: { label: string; value: string; progress?: number }) {
  return (
    <div className="fact">
      <dt>{label}</dt>
      <dd>
        {value}
        {progress != null && (
          <span className="meter" aria-hidden>
            <span style={{ width: `${Math.round(progress * 100)}%` }} />
          </span>
        )}
      </dd>
    </div>
  );
}

function flatten(items: Attachment[]): Attachment[] {
  return items.flatMap((item) => [item, ...flatten(item.children || [])]);
}

function label(kind: string) {
  return { image: "Image", pdf: "PDF", drawing: "Drawing", table: "Table", url: "Link", audio: "Recording", video: "Video", scan: "Scan" }[kind] || "Attachment";
}

function hostOf(url: string) {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

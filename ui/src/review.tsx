// Every change to an existing note is reviewed here first. NotesCTL has already
// planned it against the note's current revision; Apply writes that exact plan,
// and fails safely if the note changed in the meantime.
import { useEffect, useRef, type ReactNode } from "react";
import { ShieldCheck } from "lucide-react";
import { diffWords, runsOf, type ComposeBlock, type ComposeItem } from "./markdown";
import { listNumbers, RunText } from "./reader";
import type { Block } from "./types";

export type Review =
  | { kind: "edit"; title: string; folder: string; before: string; after: string; revision: string; run(): Promise<void> }
  | { kind: "append"; title: string; folder: string; blocks: ComposeBlock[]; position: "append" | "prepend"; revision: string; preservesAttachments: boolean; run(): Promise<void> }
  | { kind: "trash"; notes: { title: string; folder: string }[]; revision?: string; run(): Promise<void> }
  | { kind: "move"; notes: { title: string; folder: string }[]; destination: string; revision?: string; run(): Promise<void> };

type Props = { review: Review; busy: boolean; error: string | null; onCancel(): void; onApply(): void };

export function ReviewSheet({ review, busy, error, onCancel, onApply }: Props) {
  const apply = useRef<HTMLButtonElement>(null);
  useEffect(() => apply.current?.focus(), []);
  const { heading, body, action, destructive } = describe(review);
  return (
    <Sheet onClose={busy ? () => {} : onCancel} label={heading}>
      <header className="sheet-head">
        <h2>{heading}</h2>
      </header>
      <div className="sheet-body">{body}</div>
      <footer className="sheet-foot">
        <p className="guard">
          <ShieldCheck size={14} />
          {"revision" in review && review.revision ? "NotesCTL checks the note hasn't changed since this preview." : "Nothing changes until you confirm."}
        </p>
        {error && <p className="sheet-error">{error}</p>}
        <div className="sheet-actions">
          <button className="button" onClick={onCancel} disabled={busy}>
            Cancel
          </button>
          <button ref={apply} className={`button ${destructive ? "danger" : "primary"}`} onClick={onApply} disabled={busy}>
            {busy ? "Applying…" : action}
          </button>
        </div>
      </footer>
    </Sheet>
  );
}

function describe(review: Review): { heading: string; body: ReactNode; action: string; destructive?: boolean } {
  switch (review.kind) {
    case "edit":
      return {
        heading: "Review edit",
        action: "Apply edit",
        body: (
          <>
            <Target title={review.title} folder={review.folder} />
            <p className="diff">
              {diffWords(review.before, review.after).map((part, index) => {
                if (part.kind === "same") return <span key={index}>{part.text}</span>;
                // Keep surrounding spaces outside the highlight.
                const [, lead, core, trail] = /^(\s*)([\s\S]*?)(\s*)$/.exec(part.text)!;
                return (
                  <span key={index}>
                    {lead}
                    {part.kind === "added" ? <ins>{core}</ins> : <del>{core}</del>}
                    {trail}
                  </span>
                );
              })}
              {!review.after && <em className="diff-note">This paragraph will be removed.</em>}
            </p>
          </>
        ),
      };
    case "append":
      return {
        heading: review.position === "append" ? "Review addition" : "Review insertion",
        action: review.position === "append" ? "Add to note" : "Insert at top",
        body: (
          <>
            <Target title={review.title} folder={review.folder} />
            <div className="block-preview">
              <BlocksPreview blocks={review.blocks} />
            </div>
            {review.preservesAttachments && <p className="sheet-note">Images, files, and tables already in the note are checked before and after the change.</p>}
          </>
        ),
      };
    case "trash":
      return {
        heading: review.notes.length === 1 ? "Delete note?" : `Delete ${review.notes.length} notes?`,
        action: "Delete",
        destructive: true,
        body: (
          <>
            <NoteList notes={review.notes} />
            <p className="sheet-note">Deleted notes move to Recently Deleted, where Notes keeps them for 30 days.</p>
          </>
        ),
      };
    case "move":
      return {
        heading: review.notes.length === 1 ? `Move to ${review.destination}?` : `Move ${review.notes.length} notes to ${review.destination}?`,
        action: "Move",
        body: <NoteList notes={review.notes} />,
      };
  }
}

function Target({ title, folder }: { title: string; folder: string }) {
  return (
    <p className="target">
      <strong>{title}</strong> in {folder}
    </p>
  );
}

function NoteList({ notes }: { notes: { title: string; folder: string }[] }) {
  return (
    <ul className="review-notes">
      {notes.slice(0, 12).map((note, index) => (
        <li key={index}>
          <strong>{note.title}</strong> <span>{note.folder}</span>
        </li>
      ))}
      {notes.length > 12 && <li className="more">and {notes.length - 12} more</li>}
    </ul>
  );
}

export function BlocksPreview({ blocks }: { blocks: ComposeBlock[] }) {
  const numbers = previewNumbers(blocks);
  return (
    <>
      {blocks.map((block, index) => {
        if (block.type === "divider") return <hr key={index} />;
        if (block.type === "table")
          return (
            <div key={index} className="table-wrap">
              <table>
                <tbody>
                  {block.rows.map((row, r) => (
                    <tr key={r}>
                      {row.map((cell, c) => (
                        <td key={c}>{cell}</td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          );
        if ("items" in block)
          return block.items.map((item, i) => (
            <div
              key={`${index}-${i}`}
              className={`block ${block.type} ${item.checked ? "done" : ""}`}
              style={{ "--indent": item.indent || 0 } as React.CSSProperties}
              data-number={numbers.get(item)}
            >
              {block.type === "checklist" && <span className={`check ${item.checked ? "on" : ""}`} aria-hidden />}
              <RichText rich={item} />
            </div>
          ));
        return (
          <div key={index} className={`block ${block.type === "quote" ? "body quote" : block.type === "code" ? "monospaced" : block.type}`}>
            <RichText rich={block} />
          </div>
        );
      })}
    </>
  );
}

function RichText({ rich }: { rich: Parameters<typeof runsOf>[0] }) {
  return (
    <span className="text">
      {runsOf(rich).map((run, index) => (
        // Chrome draws U+2028, Notes' soft line break, as a space.
        <RunText key={index} run={{ ...run, text: run.text.replace(/\u2028/g, "\n"), underlined: run.underline }} />
      ))}
    </span>
  );
}

// The numbers Notes will show, counted by the reader's own rules.
function previewNumbers(blocks: ComposeBlock[]) {
  const rows = blocks.flatMap((block): { item?: ComposeItem; block: Block }[] =>
    "items" in block
      ? block.items.map((item, i) => ({ item, block: { style: block.type, text: "", indent: item.indent, listStart: i === 0 && "start" in block ? block.start : undefined } }))
      : [{ block: { style: "body", text: "" } }],
  );
  const numbers = listNumbers(rows.map((row) => row.block));
  return new Map(rows.map((row, index) => [row.item, numbers.get(index)]));
}

export function Sheet({ children, onClose, label, wide }: { children: ReactNode; onClose(): void; label: string; wide?: boolean }) {
  return (
    <div
      className="scrim"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          event.stopPropagation();
          onClose();
        }
      }}
    >
      <div className={`sheet ${wide ? "wide" : ""}`} role="dialog" aria-modal aria-label={label}>
        {children}
      </div>
    </div>
  );
}

// Writing surfaces: new notes, additions to a note, paragraph edits, and the
// small sheets for folders, tags, and conversations.
import { useMemo, useState } from "react";
import { FileText, Folder as FolderIcon, Hash, X } from "lucide-react";
import { markdownToBlocks } from "./markdown";
import { BlocksPreview, Sheet } from "./review";
import { folderOrder } from "./sidebar";
import type { Folder, TemplateInfo } from "./types";

export function NewNoteSheet({ folders, defaultFolder, busy, error, onCancel, onCreate }: {
  folders: Folder[];
  defaultFolder: Folder | undefined;
  busy: boolean;
  error: string | null;
  onCancel(): void;
  onCreate(values: { title: string; markdown: string; folder: Folder | undefined }): void;
}) {
  const [title, setTitle] = useState("");
  const [markdown, setMarkdown] = useState("");
  const [folderId, setFolderId] = useState<number | undefined>(defaultFolder?.id);
  const real = folderOrder(folders);
  const folder = real.find((item) => item.id === folderId);
  const submit = () => title.trim() && onCreate({ title: title.trim(), markdown, folder });
  return (
    <Sheet onClose={busy ? () => {} : onCancel} label="New note" wide>
      <div className="composer" onKeyDown={(event) => event.key === "Enter" && event.metaKey && submit()}>
        <input className="composer-title" autoFocus placeholder="Title" value={title} onChange={(event) => setTitle(event.target.value)} />
        <textarea
          className="composer-body"
          placeholder={"Write in Markdown. # headings, - lists, and - [ ] checklists become native Notes formatting."}
          value={markdown}
          onChange={(event) => setMarkdown(event.target.value)}
        />
        <footer className="sheet-foot">
          <label className="folder-picker">
            <FolderIcon size={14} className="gold" />
            <select value={folderId ?? ""} onChange={(event) => setFolderId(event.target.value ? Number(event.target.value) : undefined)}>
              <option value="">Default folder</option>
              {real.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.path}
                  {accountsDiffer(real) ? ` (${item.account})` : ""}
                </option>
              ))}
            </select>
          </label>
          {error && <p className="sheet-error">{error}</p>}
          <div className="sheet-actions">
            <button className="button" onClick={onCancel} disabled={busy}>
              Cancel
            </button>
            <button className="button primary" disabled={busy || !title.trim()} onClick={submit}>
              {busy ? "Creating…" : "Create note"}
            </button>
          </div>
        </footer>
      </div>
    </Sheet>
  );
}

function accountsDiffer(folders: Folder[]) {
  return new Set(folders.map((folder) => folder.accountId)).size > 1;
}

// The field at the bottom of a note. ⌘Return reviews the addition.
export function AppendBox({ busy, tables, onReview }: { busy: boolean; tables: boolean; onReview(markdown: string, position: "append" | "prepend"): void }) {
  const [markdown, setMarkdown] = useState("");
  const [open, setOpen] = useState(false);
  const blocks = useMemo(() => markdownToBlocks(markdown, { tables }), [markdown, tables]);
  if (!open)
    return (
      <button className="append-toggle" onClick={() => setOpen(true)}>
        Add to this note…
      </button>
    );
  return (
    <div className="append" onKeyDown={(event) => event.key === "Enter" && event.metaKey && blocks.length && onReview(markdown, "append")}>
      <textarea autoFocus value={markdown} placeholder="Write in Markdown" onChange={(event) => setMarkdown(event.target.value)} rows={4} />
      {blocks.length > 0 && (
        <div className="append-preview" aria-label="Preview">
          <BlocksPreview blocks={blocks} />
        </div>
      )}
      <div className="append-actions">
        <button className="button" onClick={() => (setOpen(false), setMarkdown(""))}>
          Cancel
        </button>
        <button className="button" disabled={busy || !blocks.length} onClick={() => onReview(markdown, "prepend")}>
          Insert at top
        </button>
        <button className="button primary" disabled={busy || !blocks.length} onClick={() => onReview(markdown, "append")}>
          Review addition
        </button>
      </div>
    </div>
  );
}

export function ParagraphEditor({ text, busy, onCancel, onReview }: { text: string; busy: boolean; onCancel(): void; onReview(next: string): void }) {
  const [value, setValue] = useState(text);
  return (
    <div
      className="paragraph-editor"
      onKeyDown={(event) => {
        if (event.key === "Escape") onCancel();
        if (event.key === "Enter" && event.metaKey && value !== text) onReview(value);
      }}
    >
      <textarea autoFocus value={value} onChange={(event) => setValue(text.includes("\n") ? event.target.value : event.target.value.replace(/\n/g, " "))} rows={Math.min(8, Math.max(2, Math.ceil(value.length / 70)))} />
      <div className="append-actions">
        <button className="button link-danger" disabled={busy} onClick={() => onReview("")}>
          Remove paragraph
        </button>
        <span className="spacer" />
        <button className="button" onClick={onCancel}>
          Cancel
        </button>
        <button className="button primary" disabled={busy || value === text} onClick={() => onReview(value)}>
          {busy ? "Checking…" : "Review edit"}
        </button>
      </div>
    </div>
  );
}

export function FolderPicker({ folders, exclude, title, onCancel, onChoose }: { folders: Folder[]; exclude?: string | null; title: string; onCancel(): void; onChoose(folder: Folder): void }) {
  const [filter, setFilter] = useState("");
  const options = folderOrder(folders).filter((folder) => folder.identifier !== exclude && folder.path.toLowerCase().includes(filter.toLowerCase()));
  return (
    <Sheet onClose={onCancel} label={title}>
      <header className="sheet-head">
        <h2>{title}</h2>
      </header>
      <div className="sheet-body">
        <input className="field" autoFocus placeholder="Filter folders" value={filter} onChange={(event) => setFilter(event.target.value)} />
        <ul className="folder-options">
          {options.map((folder) => (
            <li key={folder.id}>
              <button onClick={() => onChoose(folder)}>
                <FolderIcon size={14} className="gold" />
                <span>{folder.path}</span>
                <span className="folder-account">{folder.account}</span>
              </button>
            </li>
          ))}
        </ul>
      </div>
    </Sheet>
  );
}

/** Picks a Markdown export template. Standard Markdown (an empty name) is NotesCTL's own export. */
export function TemplatePicker({ templates, title, onCancel, onChoose }: { templates: TemplateInfo[]; title: string; onCancel(): void; onChoose(name: string): void }) {
  const options = [{ name: "", label: "Standard Markdown", description: "" }, ...templates.map((item) => ({ ...item, label: item.name }))];
  return (
    <Sheet onClose={onCancel} label={title}>
      <header className="sheet-head">
        <h2>{title}</h2>
      </header>
      <div className="sheet-body">
        <p className="sheet-note">Choose a template. The file goes to Downloads.</p>
        <ul className="folder-options">
          {options.map((option) => (
            <li key={option.name || "standard"}>
              <button onClick={() => onChoose(option.name)}>
                <FileText size={14} className="gold" />
                <span>{option.label}</span>
                {option.description && <span className="folder-account">{option.description}</span>}
              </button>
            </li>
          ))}
        </ul>
      </div>
    </Sheet>
  );
}

export function TagSheet({ tags, known, busy, error, onCancel, onAdd, onRemove }: {
  tags: string[];
  known: string[];
  busy: boolean;
  error: string | null;
  onCancel(): void;
  onAdd(tag: string): void;
  onRemove(tag: string): void;
}) {
  const [value, setValue] = useState("");
  const clean = value.trim().replace(/^#/, "").replace(/\s+/g, "");
  const matches = known.filter((tag) => clean && tag.toLowerCase().startsWith(clean.toLowerCase()) && !tags.includes(tag)).slice(0, 6);
  return (
    <Sheet onClose={busy ? () => {} : onCancel} label="Tags">
      <header className="sheet-head">
        <h2>Tags</h2>
      </header>
      <div className="sheet-body">
        <div className="tag-cloud">
          {tags.map((tag) => (
            <span key={tag} className="tag-chip removable">
              #{tag}
              <button disabled={busy} title={`Remove #${tag}`} onClick={() => onRemove(tag)}>
                <X size={11} />
              </button>
            </span>
          ))}
          {!tags.length && <p className="empty-small">No tags yet.</p>}
        </div>
        <form
          className="tag-add"
          onSubmit={(event) => {
            event.preventDefault();
            if (clean) onAdd(clean), setValue("");
          }}
        >
          <Hash size={14} />
          <input autoFocus className="field" placeholder="Add a tag" value={value} onChange={(event) => setValue(event.target.value)} disabled={busy} />
        </form>
        {matches.length > 0 && (
          <div className="tag-cloud">
            {matches.map((tag) => (
              <button key={tag} className="tag-chip" onClick={() => onAdd(tag)} disabled={busy}>
                #{tag}
              </button>
            ))}
          </div>
        )}
        {error && <p className="sheet-error">{error}</p>}
      </div>
      <footer className="sheet-foot">
        <p className="guard">Tags are added as native Notes tags at the end of the note.</p>
        <div className="sheet-actions">
          <button className="button" onClick={onCancel} disabled={busy}>
            Done
          </button>
        </div>
      </footer>
    </Sheet>
  );
}

export function TextSheet({ title, label, placeholder, action, busy, error, onCancel, onSubmit }: {
  title: string;
  label: string;
  placeholder: string;
  action: string;
  busy: boolean;
  error: string | null;
  onCancel(): void;
  onSubmit(value: string): void;
}) {
  const [value, setValue] = useState("");
  return (
    <Sheet onClose={busy ? () => {} : onCancel} label={title}>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (value.trim()) onSubmit(value.trim());
        }}
      >
        <header className="sheet-head">
          <h2>{title}</h2>
        </header>
        <div className="sheet-body">
          <label className="field-label">
            {label}
            <input className="field" autoFocus placeholder={placeholder} value={value} onChange={(event) => setValue(event.target.value)} />
          </label>
          {error && <p className="sheet-error">{error}</p>}
        </div>
        <footer className="sheet-foot">
          <div className="sheet-actions">
            <button type="button" className="button" onClick={onCancel} disabled={busy}>
              Cancel
            </button>
            <button type="submit" className="button primary" disabled={busy || !value.trim()}>
              {busy ? "Working…" : action}
            </button>
          </div>
        </footer>
      </form>
    </Sheet>
  );
}

const PROMPTS = [
  ["Summarize", "Summarize these notes. Keep it short and keep my wording where it matters."],
  ["Action items", "Pull every action item out of these notes as a checklist, with the note each one came from."],
  ["Connect", "What connects these notes? Point out overlaps, contradictions, and anything I should merge."],
  ["Continue", "Continue this note in my voice. Draft the next section, then tell me where it should go."],
] as const;

export function AskSheet({ count, onCancel, onSend }: { count: number; onCancel(): void; onSend(prompt: string, target: "active" | "new"): void }) {
  const [prompt, setPrompt] = useState<string>(PROMPTS[0][1]);
  const [target, setTarget] = useState<"active" | "new">("active");
  return (
    <Sheet onClose={onCancel} label="Ask ChatGPT" wide>
      <header className="sheet-head">
        <h2>Ask ChatGPT about {count === 1 ? "this note" : `${count} notes`}</h2>
      </header>
      <div className="sheet-body">
        <div className="segmented">
          {PROMPTS.map(([label, text]) => (
            <button key={label} className={prompt === text ? "on" : ""} onClick={() => setPrompt(text)}>
              {label}
            </button>
          ))}
        </div>
        <textarea className="field ask" rows={4} value={prompt} onChange={(event) => setPrompt(event.target.value)} />
        <div className="segmented small">
          <button className={target === "active" ? "on" : ""} onClick={() => setTarget("active")}>
            This conversation
          </button>
          <button className={target === "new" ? "on" : ""} onClick={() => setTarget("new")}>
            New conversation
          </button>
        </div>
      </div>
      <footer className="sheet-foot">
        <p className="guard">The notes go along as links ChatGPT can read.</p>
        <div className="sheet-actions">
          <button className="button" onClick={onCancel}>
            Cancel
          </button>
          <button className="button primary" disabled={!prompt.trim()} onClick={() => onSend(prompt.trim(), target)}>
            Send
          </button>
        </div>
      </footer>
    </Sheet>
  );
}

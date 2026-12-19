// Sidebar: library shortcuts, accounts and folder trees, smart folders, saved
// searches, and the tag browser Notes keeps at the bottom.
import { useMemo, useState } from "react";
import {
  CalendarDays,
  ChevronRight,
  CircleCheck,
  Clock,
  Command,
  Folder as FolderIcon,
  FolderCog,
  LayoutGrid,
  Lock,
  Paperclip,
  Pin,
  Plus,
  Search,
  StickyNote,
  Trash2,
  Users,
  X,
  Zap,
} from "lucide-react";
import type { Bootstrap, Folder, SavedSearch, View } from "./types";

type Props = {
  data: Bootstrap;
  view: View;
  saved: SavedSearch[];
  onSelect(view: View): void;
  onPalette(): void;
  onNewFolder(accountId: number): void;
  onDeleteSaved(search: SavedSearch): void;
};

export function sameView(a: View, b: View) {
  return JSON.stringify(a) === JSON.stringify(b);
}

export function Sidebar({ data, view, saved, onSelect, onPalette, onNewFolder, onDeleteSaved }: Props) {
  const [collapsed, setCollapsed] = useState<Set<number>>(() => new Set());
  const trees = useMemo(() => buildTrees(data.folders), [data.folders]);
  const smart = data.folders.filter((folder) => folder.kind === "smartFolder");
  const counts = data.counts;
  const row = (target: View, icon: React.ReactNode, label: string, count?: number) => (
    <button className={`side-row ${sameView(view, target) ? "active" : ""}`} onClick={() => onSelect(target)}>
      {icon}
      <span className="side-label">{label}</span>
      {count != null && count > 0 && <span className="side-count">{count.toLocaleString()}</span>}
    </button>
  );
  const toggle = (id: number) =>
    setCollapsed((current) => {
      const next = new Set(current);
      next.has(id) ? next.delete(id) : next.add(id);
      return next;
    });

  return (
    <nav className="sidebar" aria-label="Notes">
      <header className="side-head">
        <span className="brand">
          <span className="brand-mark" aria-hidden />
          NotesCTL
        </span>
        <button className="icon-button" title="Go to anything (/)" onClick={onPalette}>
          <Command size={14} />
        </button>
      </header>
      <div className="side-scroll">
        <div className="side-group">
          {row({ kind: "library" }, <LayoutGrid size={15} />, "Library")}
          {row({ kind: "all" }, <StickyNote size={15} />, "All Notes", counts.all)}
          {row({ kind: "pinned" }, <Pin size={15} />, "Pinned", counts.pinned)}
          {row({ kind: "today" }, <Clock size={15} />, "Edited Today", counts.today)}
          {row({ kind: "week" }, <CalendarDays size={15} />, "This Week", counts.week)}
          {row({ kind: "checklists" }, <CircleCheck size={15} />, "Checklists", counts.checklists)}
          {row({ kind: "attachments" }, <Paperclip size={15} />, "Attachments", counts.attachments)}
          {counts.quick > 0 && row({ kind: "quick" }, <Zap size={15} />, "Quick Notes", counts.quick)}
          {counts.shared > 0 && row({ kind: "shared" }, <Users size={15} />, "Shared", counts.shared)}
        </div>

        {trees.map(({ account, roots, trash }) => (
          <section className="side-group" key={account.id}>
            <h2 className="side-title">
              {account.name}
              <button className="icon-button small" title={`New folder in ${account.name}`} onClick={() => onNewFolder(account.id)}>
                <Plus size={13} />
              </button>
            </h2>
            {roots.map((node) => (
              <FolderRows key={node.folder.id} node={node} depth={0} view={view} collapsed={collapsed} onToggle={toggle} onSelect={onSelect} />
            ))}
            {trash && (trash.noteCount ?? 0) > 0 && row({ kind: "deleted" }, <Trash2 size={15} />, "Recently Deleted", trash.noteCount ?? 0)}
          </section>
        ))}

        {smart.length > 0 && (
          <section className="side-group">
            <h2 className="side-title">Smart Folders</h2>
            {smart.map((folder) => (
              <button key={folder.id} className={`side-row ${sameView(view, { kind: "smart", folderId: folder.id }) ? "active" : ""}`} onClick={() => onSelect({ kind: "smart", folderId: folder.id })}>
                <FolderCog size={15} className="gold" />
                <span className="side-label">{folder.name}</span>
                {(folder.noteCount ?? 0) > 0 && <span className="side-count">{folder.noteCount!.toLocaleString()}</span>}
              </button>
            ))}
          </section>
        )}

        {saved.length > 0 && (
          <section className="side-group">
            <h2 className="side-title">Saved Searches</h2>
            {saved.map((search) => (
              <div key={search.id} className="saved-row">
                <button
                  className={`side-row ${sameView(view, { kind: "search", query: search.query }) ? "active" : ""}`}
                  onClick={() => onSelect({ kind: "search", query: search.query })}
                  title={search.query}
                >
                  <Search size={15} />
                  <span className="side-label">{search.name}</span>
                </button>
                <button className="icon-button small saved-remove" title={`Remove “${search.name}”`} onClick={() => onDeleteSaved(search)}>
                  <X size={12} />
                </button>
              </div>
            ))}
          </section>
        )}

        {counts.locked > 0 && (
          <div className="side-group">{row({ kind: "locked" }, <Lock size={15} />, "Locked", counts.locked)}</div>
        )}

        {data.tags.length > 0 && (
          <section className="side-group tags">
            <h2 className="side-title">Tags</h2>
            <div className="tag-cloud">
              {data.tags.map((tag) => (
                <button key={tag.name} className={`tag-chip ${sameView(view, { kind: "tag", tag: tag.name }) ? "active" : ""}`} onClick={() => onSelect({ kind: "tag", tag: tag.name })}>
                  #{tag.name}
                </button>
              ))}
            </div>
          </section>
        )}
      </div>
    </nav>
  );
}

type Node = { folder: Folder; children: Node[] };

// Folders become one tree per account; smart folders and the trash sit apart.
export function buildTrees(folders: Folder[]) {
  const accounts = new Map<number, { account: { id: number; name: string }; roots: Node[]; trash?: Folder }>();
  const nodes = new Map<number, Node>();
  for (const folder of folders) if (folder.kind === "folder") nodes.set(folder.id, { folder, children: [] });
  for (const folder of folders) {
    let entry = accounts.get(folder.accountId);
    if (!entry) accounts.set(folder.accountId, (entry = { account: { id: folder.accountId, name: folder.account || "Notes" }, roots: [] }));
    if (folder.kind === "trash") entry.trash = folder;
    if (folder.kind !== "folder") continue;
    const node = nodes.get(folder.id)!;
    const parent = folder.parentId != null ? nodes.get(folder.parentId) : undefined;
    if (parent && parent !== node) parent.children.push(node);
    else entry.roots.push(node);
  }
  const order = (list: Node[]) => {
    // Notes' order: the default "Notes" folder, your folders, folders shared
    // with you, then names that start with an emoji or symbol.
    const rank = (folder: Folder) => (isDefault(folder) ? 0 : /^[\p{L}\p{N}]/u.test(folder.name) ? (folder.isShared ? 2 : 1) : 3);
    list.sort((a, b) => rank(a.folder) - rank(b.folder) || a.folder.name.localeCompare(b.folder.name, undefined, { numeric: true }));
    list.forEach((node) => order(node.children));
  };
  for (const entry of accounts.values()) order(entry.roots);
  return [...accounts.values()];
}

// Folders in sidebar order, parents before children, for the folder pickers.
export function folderOrder(folders: Folder[]): Folder[] {
  const ordered: Folder[] = [];
  const walk = (list: Node[]) => list.forEach((node) => (ordered.push(node.folder), walk(node.children)));
  for (const entry of buildTrees(folders)) walk(entry.roots);
  return ordered;
}

function isDefault(folder: Folder) {
  return folder.identifier.startsWith("DefaultFolder");
}

function FolderRows({ node, depth, view, collapsed, onToggle, onSelect }: { node: Node; depth: number; view: View; collapsed: Set<number>; onToggle(id: number): void; onSelect(view: View): void }) {
  const target: View = { kind: "folder", folderId: node.folder.id };
  const open = !collapsed.has(node.folder.id);
  return (
    <>
      <button className={`side-row folder ${sameView(view, target) ? "active" : ""}`} data-drop-folder={node.folder.id} style={{ paddingLeft: 10 + depth * 14 }} onClick={() => onSelect(target)}>
        {node.children.length > 0 ? (
          <span
            className={`disclosure ${open ? "open" : ""}`}
            role="button"
            aria-label={open ? "Collapse" : "Expand"}
            onClick={(event) => {
              event.stopPropagation();
              onToggle(node.folder.id);
            }}
          >
            <ChevronRight size={12} />
          </span>
        ) : (
          <span className="disclosure" />
        )}
        <FolderIcon size={15} className="gold" />
        <span className="side-label">{node.folder.name}</span>
        {node.folder.isShared && (
          <span className="side-shared" title="Shared via iCloud" aria-label="Shared via iCloud">
            <Users size={12} />
          </span>
        )}
        {(node.folder.noteCount ?? 0) > 0 && <span className="side-count">{node.folder.noteCount!.toLocaleString()}</span>}
      </button>
      {open && node.children.map((child) => <FolderRows key={child.folder.id} node={child} depth={depth + 1} view={view} collapsed={collapsed} onToggle={onToggle} onSelect={onSelect} />)}
    </>
  );
}

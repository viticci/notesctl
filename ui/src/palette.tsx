// "/" (⌘K in a browser): jump to any note, folder, or tag, run a command, or search.
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { FileText, Folder as FolderIcon, Hash, Search } from "lucide-react";
import { query } from "./bridge";
import { Sheet } from "./review";
import type { Folder, Tag } from "./types";

export type Command = { id: string; title: string; hint?: string; icon: ReactNode; run(): void };

type Props = {
  commands: Command[];
  folders: Folder[];
  tags: Tag[];
  onOpenNote(identifier: string): void;
  onFolder(folder: Folder): void;
  onTag(tag: string): void;
  onSearch(text: string): void;
  onClose(): void;
};

type Item = { key: string; title: string; detail?: string; icon: ReactNode; run(): void };

export function Palette({ commands, folders, tags, onOpenNote, onFolder, onTag, onSearch, onClose }: Props) {
  const [text, setText] = useState("");
  const [active, setActive] = useState(0);
  const [notes, setNotes] = useState<{ uri: string; name: string; description?: string }[]>([]);
  const list = useRef<HTMLUListElement>(null);

  useEffect(() => {
    const value = text.trim();
    if (!value) return setNotes([]);
    let live = true;
    const timer = setTimeout(() => {
      query<{ items: { uri: string; name: string; description?: string }[] }>("mentions", { query: value })
        .then((response) => live && setNotes(response.items.filter((item) => item.uri.startsWith("notesctl://note/"))))
        .catch(() => live && setNotes([]));
    }, 140);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [text]);

  const items = useMemo<Item[]>(() => {
    const needle = text.trim().toLowerCase();
    const has = (value: string) => !needle || value.toLowerCase().includes(needle);
    const result: Item[] = [];
    for (const note of notes.slice(0, 8))
      result.push({ key: note.uri, title: note.name, detail: note.description, icon: <FileText size={14} className="gold" />, run: () => onOpenNote(note.uri.slice("notesctl://note/".length)) });
    for (const command of commands.filter((item) => has(item.title)).slice(0, needle ? 6 : 12))
      result.push({ key: "command:" + command.id, title: command.title, detail: command.hint, icon: command.icon, run: command.run });
    if (needle) {
      for (const folder of folders.filter((item) => item.kind !== "trash" && has(item.name)).slice(0, 5))
        result.push({ key: "folder:" + folder.id, title: folder.name, detail: folder.path !== folder.name ? folder.path : folder.account, icon: <FolderIcon size={14} className="gold" />, run: () => onFolder(folder) });
      for (const tag of tags.filter((item) => has(item.name)).slice(0, 5))
        result.push({ key: "tag:" + tag.name, title: "#" + tag.name, detail: `${tag.count}`, icon: <Hash size={14} className="gold" />, run: () => onTag(tag.name) });
      result.push({ key: "search", title: `Search notes for “${text.trim()}”`, icon: <Search size={14} />, run: () => onSearch(text.trim()) });
    }
    return result;
  }, [text, notes, commands, folders, tags, onOpenNote, onFolder, onTag, onSearch]);

  useEffect(() => setActive(0), [text]);
  useEffect(() => {
    list.current?.querySelector(".palette-item.active")?.scrollIntoView({ block: "nearest" });
  }, [active]);

  const choose = (item?: Item) => {
    if (!item) return;
    onClose();
    item.run();
  };

  return (
    <Sheet onClose={onClose} label="Go to anything">
      <div className="palette">
        <div className="palette-input">
          <Search size={15} />
          <input
            autoFocus
            value={text}
            placeholder="Find a note, folder, tag, or command"
            onChange={(event) => setText(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "ArrowDown" || event.key === "ArrowUp") {
                event.preventDefault();
                setActive((index) => (index + (event.key === "ArrowDown" ? 1 : -1) + items.length) % Math.max(1, items.length));
              } else if (event.key === "Enter") {
                event.preventDefault();
                choose(items[active]);
              }
            }}
          />
        </div>
        <ul className="palette-list" ref={list} role="listbox">
          {items.map((item, index) => (
            <li
              key={item.key}
              role="option"
              aria-selected={index === active}
              className={`palette-item ${index === active ? "active" : ""}`}
              onMouseEnter={() => setActive(index)}
              onClick={() => choose(item)}
            >
              {item.icon}
              <span className="palette-title">{item.title}</span>
              {item.detail && <span className="palette-detail">{item.detail}</span>}
            </li>
          ))}
          {!items.length && <li className="palette-empty">No matches. Try a note title or a folder name.</li>}
        </ul>
      </div>
    </Sheet>
  );
}

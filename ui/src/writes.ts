// Every notesctl_* call the workspace sends through workspace_mutate, built in
// one place. Each builder returns [tool, arguments] for `mutate(...call)`.
// tests/mcp/test_write_tools.py runs each one through the real MCP server, so
// an argument that drifts from the tool schemas in notesctl/mcp/catalog.py
// fails a test instead of a click.
import type { Account, Block, Folder, NoteRow } from "./types";

export type Call = [tool: string, args: Record<string, unknown>];
type Preview = Record<string, any>;
// A reviewed change: the preview call, and the apply call built from the preview's result.
export type Reviewed = { preview: Call; apply: (preview: Preview) => Call };

/** The note and folder arguments every guarded single-note write takes. */
export const guard = (target: NoteRow) => ({ note_uuid: target.identifier, folder_identifier: target.folderIdentifier || "" });

// notesctl_preview_batch names each note by identifier and folderIdentifier.
const batchNote = (target: NoteRow) => ({ identifier: target.identifier, folderIdentifier: target.folderIdentifier || "" });

/** Checks or unchecks one item. Its text goes with the index, so the write is refused if the item moved. */
export const checkCall = (target: NoteRow, index: number, text: string, checked: boolean): Call => [
  checked ? "notesctl_check" : "notesctl_uncheck",
  { ...guard(target), index, ...(text ? { expected_text: text } : {}) },
];

export const pinCall = (target: NoteRow): Call => [target.pinned ? "notesctl_unpin" : "notesctl_pin", guard(target)];

export const tagCall = (target: NoteRow, tag: string, add: boolean): Call => [add ? "notesctl_add_tags" : "notesctl_remove_tags", { ...guard(target), tags: [tag] }];

// A line break inside a paragraph (Shift-Return) reads as "\n"; Notes stores it as U+2028.
const stored = (text: string) => text.replace(/\n/g, "\u2028");

/** Replaces the text of one paragraph. Among identical paragraphs, expectedCount counts them all and selector.occurrence picks one. */
export function editCalls(target: NoteRow & { blocks: Block[] }, blockIndex: number, next: string): Reviewed {
  const block = target.blocks[blockIndex];
  const scope = block.style === "title" ? "title" : "body";
  const matches = (item: Block) => item.text === block.text && (item.style === "title") === (scope === "title");
  const count = target.blocks.filter(matches).length;
  const occurrence = target.blocks.slice(0, blockIndex).filter(matches).length + 1;
  const selector: Record<string, unknown> = { kind: "text", text: stored(block.text), scope, match: "equals" };
  if (count > 1) selector.occurrence = occurrence;
  const args = { ...guard(target), operations: [{ op: "replace", selector, replacement: next ? { text: stored(next) } : { blocks: [] }, expectedCount: count }] };
  return { preview: ["notesctl_preview_edit", args], apply: (preview) => ["notesctl_apply_edit", { ...args, revision_before: preview.revisionBefore }] };
}

/** Appends or prepends blocks. preserve freezes the note's attachments; the preview's revisionBefore carries that to the apply. */
export function addContentCalls(target: NoteRow, blocks: unknown[], position: "append" | "prepend", preserve: boolean): Reviewed {
  const args = { ...guard(target), position, blocks };
  return {
    preview: ["notesctl_preview_add_content", { ...args, ...(preserve ? { preserve_attachments: true } : {}) }],
    apply: (preview) => ["notesctl_add_content", { ...args, revision_before: preview.revisionBefore }],
  };
}

/** Moves one note, or several as a batch, to Recently Deleted. */
export function trashCalls(notes: NoteRow[]): Reviewed {
  if (notes.length === 1) {
    const [target] = notes;
    return { preview: ["notesctl_preview_trash", guard(target)], apply: (preview) => ["notesctl_trash", { ...guard(target), revision_before: preview.revisionBefore }] };
  }
  return {
    preview: ["notesctl_preview_batch", { operation: "trash", notes: notes.map(batchNote) }],
    apply: (preview) => ["notesctl_apply_batch", { operation: "trash", items: preview.items }],
  };
}

/** Moves one note, or several as a batch, to another folder. */
export function moveCalls(notes: NoteRow[], destination: Folder): Reviewed {
  if (notes.length === 1) {
    const [target] = notes;
    const args = { note_id: target.identifier, folder: destination.identifier, folder_identifier: target.folderIdentifier || "", private: true };
    return { preview: ["notesctl_move", { ...args, dry_run: true }], apply: (preview) => ["notesctl_move", { ...args, revision_before: preview.revisionBefore }] };
  }
  return {
    preview: ["notesctl_preview_batch", { operation: "move", notes: notes.map(batchNote), folder: destination.identifier }],
    apply: (preview) => ["notesctl_apply_batch", { operation: "move", items: preview.items, folder: destination.identifier }],
  };
}

/** Creates a note from Markdown in a folder, or in the default folder setting. */
export function createNoteCall(title: string, markdown: string, folder: Folder | undefined, defaultFolder: string): Call {
  return [
    "notesctl_import_markdown",
    {
      title,
      markdown: markdown.trim() ? markdown : "",
      private: true,
      ...(folder ? { folder: folder.identifier } : defaultFolder ? { folder: defaultFolder } : {}),
    },
  ];
}

/** Creates a top-level folder in an account. The private path resolves the account's exact identifier. */
export const createFolderCall = (account: Account | undefined, name: string): Call => ["notesctl_mkfolder", { name, private: true, ...(account ? { account: account.identifier } : {}) }];

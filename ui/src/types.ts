// Shapes returned by the plugin's workspace_query operations (notesctl/workspace.py).

export type Account = { id: number; identifier: string; name: string };

export type Folder = {
  id: number;
  identifier: string;
  name: string;
  kind: "folder" | "smartFolder" | "trash";
  folderType: number;
  parentId: number | null;
  accountId: number;
  account: string;
  noteCount: number | null;
  path: string;
  isShared?: boolean;
  match?: "all" | "any";
  filters?: { type: string; value?: unknown; name?: string }[];
};

export type Tag = { name: string; count: number };

export type Counts = {
  all: number;
  pinned: number;
  today: number;
  week: number;
  checklists: number;
  attachments: number;
  locked: number;
  deleted: number;
  quick: number;
  shared: number;
};

export type Activity = { start: string; end: string; created: number[]; modified: number[] };

export type Bootstrap = {
  accounts: Account[];
  folders: Folder[];
  tags: Tag[];
  counts: Counts;
  activity: Activity;
  generatedAt: string;
};

export type NoteRow = {
  id: number;
  identifier: string;
  title: string;
  folder: string | null;
  folderId: number | null;
  folderIdentifier: string | null;
  account: string;
  accountId: number;
  created: string | null;
  modified: string | null;
  modifiedCheckpoint?: string | null;
  pinned: boolean;
  hasChecklist: boolean;
  attachmentCount: number;
  bodyPreview: string;
  isLocked?: boolean;
  isShared?: boolean;
  deepLink?: string;
  tags?: string[];
  thumb?: string | null;
  checklist?: { done: number; total: number };
};

export type View =
  | { kind: "library" }
  | { kind: "all" | "pinned" | "today" | "week" | "checklists" | "attachments" | "deleted" | "quick" | "locked" | "shared" }
  | { kind: "folder"; folderId: number }
  | { kind: "smart"; folderId: number }
  | { kind: "tag"; tag: string }
  | { kind: "search"; query: string }
  | { kind: "day"; day: string; field: "created" | "modified" };

export type SearchCoverage = {
  candidateNotes: number;
  scannedNotes: number;
  unexaminedNotes: number;
  returnedNotes: number;
  scanComplete: boolean;
  stopReason: "complete" | "result_limit" | "scan_limit";
};

export type NotePage = { items: NoteRow[]; nextCursor: string | null; coverage?: SearchCoverage };

export type Run = {
  text: string;
  bold?: boolean;
  italic?: boolean;
  underlined?: boolean;
  strikethrough?: boolean;
  link?: string;
  color?: string;
  highlight?: string;
  monospaced?: boolean;
  superscript?: number; // 1 raised, -1 lowered
  attachmentMarker?: boolean;
  attachmentIdentifier?: string;
  attachmentUti?: string;
  hashtag?: string;
};

export type Block = {
  style: string;
  text: string;
  runs?: Run[];
  indent?: number;
  alignment?: string;
  blockQuote?: boolean;
  checked?: boolean;
  lineBreaksBefore?: number;
  listStart?: number;
  checklistIndex?: number;
};

export type Attachment = {
  identifier: string;
  kind: string;
  uti?: string;
  filename?: string | null;
  fileSize?: number | null;
  hasPreview?: boolean;
  children?: Attachment[];
};

export type NoteDetail = NoteRow & {
  blocks: Block[];
  markdown?: string;
  wordCount?: number | null;
  charCount?: number | null;
  checklistDone?: number;
  checklistTotal?: number;
  attachments: Attachment[];
  links: { url: string; title?: string; kind: string }[];
  tags: string[];
  outline: { level: number; text: string; blockIndex: number }[];
  tables?: Record<string, { rows: string[][] }>;
  linkCards?: Record<string, { url: string; title?: string; summary?: string; hasPreview?: boolean }>;
  backlinks: { id: number; identifier: string; title: string; folder: string | null; modified: string | null }[];
  checklistItems?: { index: number; text: string; checked: boolean; blockIndex: number }[];
  isSystemPaper?: boolean;
};

export type Settings = {
  defaultFolder: string;
  startView: "library" | "all" | "pinned" | "today";
  listStyle: "list" | "gallery";
  density: "comfortable" | "compact";
  noteFont: "system" | "serif" | "mono";
  showThumbnails: boolean;
  theme: "system" | "light" | "dark";
  refreshSeconds: number;
};

export type SavedSearch = { id: string; name: string; query: string };

/** A saved Markdown export template, as listed when the workspace opens. */
export type TemplateInfo = { name: string; description: string };

export type Image = { mimeType: string; data: string; width?: number; height?: number };

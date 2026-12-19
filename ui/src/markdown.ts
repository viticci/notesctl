// Turns the small Markdown people type into NotesCTL compose blocks, so appends
// and new notes arrive as real Notes headings, lists, and checklists.

export type ComposeBlock =
  | { type: "title" | "heading" | "subheading" | "body" | "quote" | "code"; text: string }
  | { type: "bulleted" | "dashed" | "numbered"; items: string[] }
  | { type: "checklist"; items: { text: string; checked: boolean }[] }
  | { type: "divider" };

export function markdownToBlocks(markdown: string): ComposeBlock[] {
  const blocks: ComposeBlock[] = [];
  const lines = markdown.replace(/\r\n?/g, "\n").split("\n");
  const last = () => blocks[blocks.length - 1];
  for (let index = 0; index < lines.length; index++) {
    const line = lines[index];
    if (/^\s*```/.test(line)) {
      const code: string[] = [];
      while (++index < lines.length && !/^\s*```/.test(lines[index])) code.push(lines[index]);
      blocks.push({ type: "code", text: code.join("\n") });
      continue;
    }
    if (!line.trim()) continue;
    let match: RegExpExecArray | null;
    if ((match = /^\s*#\s+(.*)$/.exec(line))) blocks.push({ type: "heading", text: match[1].trim() });
    else if ((match = /^\s*#{2,6}\s+(.*)$/.exec(line))) blocks.push({ type: "subheading", text: match[1].trim() });
    else if (/^\s*(-{3,}|\*{3,}|_{3,})\s*$/.test(line)) blocks.push({ type: "divider" });
    else if ((match = /^\s*[-*+]\s+\[([ xX])\]\s+(.*)$/.exec(line))) {
      const item = { text: match[2].trim(), checked: match[1] !== " " };
      const previous = last();
      if (previous?.type === "checklist") previous.items.push(item);
      else blocks.push({ type: "checklist", items: [item] });
    } else if ((match = /^\s*[-*+]\s+(.*)$/.exec(line))) push(blocks, "bulleted", match[1].trim());
    else if ((match = /^\s*\d+[.)]\s+(.*)$/.exec(line))) push(blocks, "numbered", match[1].trim());
    else if ((match = /^\s*>\s?(.*)$/.exec(line))) blocks.push({ type: "quote", text: match[1] });
    else blocks.push({ type: "body", text: line.replace(/\s+$/, "") });
  }
  return blocks;
}

function push(blocks: ComposeBlock[], type: "bulleted" | "numbered", text: string) {
  const previous = blocks[blocks.length - 1];
  if (previous && previous.type === type) previous.items.push(text);
  else blocks.push({ type, items: [text] });
}

// Word-level diff for the review sheet (longest common subsequence).
export type DiffPart = { kind: "same" | "added" | "removed"; text: string };

export function diffWords(before: string, after: string): DiffPart[] {
  const a = before.split(/(\s+)/).filter(Boolean);
  const b = after.split(/(\s+)/).filter(Boolean);
  // Keep the table small: very long paragraphs fall back to a whole replacement.
  if (a.length * b.length > 250000) return [{ kind: "removed", text: before }, { kind: "added", text: after }];
  const table = Array.from({ length: a.length + 1 }, () => new Uint32Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i--) for (let j = b.length - 1; j >= 0; j--) table[i][j] = a[i] === b[j] ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1]);
  const parts: DiffPart[] = [];
  const add = (kind: DiffPart["kind"], text: string) => {
    const previous = parts[parts.length - 1];
    if (previous && previous.kind === kind) previous.text += text;
    else parts.push({ kind, text });
  };
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) {
      add("same", a[i]);
      i++;
      j++;
    } else if (table[i + 1][j] >= table[i][j + 1]) add("removed", a[i++]);
    else add("added", b[j++]);
  }
  while (i < a.length) add("removed", a[i++]);
  while (j < b.length) add("added", b[j++]);
  return parts;
}

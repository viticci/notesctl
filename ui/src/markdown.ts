// Turns the Markdown people type into NotesCTL compose blocks, so additions to a
// note arrive as real Notes headings, lists, tables, and links. Notes adds no
// space around paragraphs, so every blank line stays, except inside a list.

export type ComposeRun = {
  text: string;
  bold?: true;
  italic?: true;
  underline?: true;
  strikethrough?: true;
  highlight?: "Purple";
  superscript?: 1 | -1;
  link?: string;
};
type Rich = { text: string } | { runs: ComposeRun[] };
export type ComposeItem = { indent?: number; checked?: boolean } & Rich;
export type ComposeBlock =
  | ({ type: "title" | "heading" | "subheading" | "body" | "quote" } & Rich)
  | { type: "code"; text: string }
  | { type: "bulleted" | "dashed" | "checklist"; items: ComposeItem[] }
  | { type: "numbered"; items: ComposeItem[]; start?: number }
  | { type: "table"; rows: string[][] }
  | { type: "divider" };

/** The runs of a block or list item, whichever way it holds its text. */
export const runsOf = (rich: Rich): ComposeRun[] => ("runs" in rich ? rich.runs : [rich]);

const FENCE = /^(\s*)(`{3,}(?=[^`]*$)|~{3,})/;
const ITEM = /^(\s*)(?:([-*+])|(\d{1,9})([.)]))\s+(.*)$/;
const TABLE_RULE = /^:?-+:?$/;
const HEADING = /^\s*(#{1,6})\s+(.*?)(?:\s+#+)?\s*$/;
const DIVIDER = /^\s*([-*_])(\s*\1){2,}\s*$/;
const MAX_INDENT = 16;
// Notes stores a line break inside a paragraph (Shift-Return) as U+2028.
const SOFT_BREAK = "\u2028";

/** `tables: false` leaves tables as text, for a note whose attachments may not change. */
export function markdownToBlocks(markdown: string, { tables = true } = {}): ComposeBlock[] {
  const blocks: ComposeBlock[] = [];
  const lines = markdown.replace(/\r\n?/g, "\n").split("\n");
  let start = 0; // the line the next block starts on
  const add = (block: ComposeBlock) => {
    for (let above = start - 1; above >= 0 && !lines[above].trim(); above--) blocks.push({ type: "body", text: "" });
    blocks.push(block);
    lists = [];
  };
  // The lists now open, outermost first. A list goes on after a blank line, until
  // other text or, as in CommonMark, another marker.
  let lists: { indent: number; marker: string }[] = [];
  const headings: { block: ComposeBlock; level: number }[] = [];
  const addItem = (type: "bulleted" | "numbered" | "checklist", item: ComposeItem, indent: number, marker: string, number: number) => {
    while (lists.length > 1 && indent < lists[lists.length - 1].indent) lists.pop();
    const sibling = lists.length > 0 && indent < lists[lists.length - 1].indent + 2;
    const goesOn = sibling && lists[lists.length - 1].marker === marker;
    if (sibling && !goesOn) lists.pop();
    const open = goesOn ? lists : [...lists, { indent, marker }];
    const level = Math.min(open.length - 1, MAX_INDENT);
    if (level) item.indent = level;
    const previous = blocks[blocks.length - 1];
    const startsAt = !goesOn && type === "numbered" && number > 1 ? { start: number } : {};
    if (open.length > 1 || goesOn) {
      if (previous?.type === type && !("start" in startsAt)) previous.items.push(item);
      else blocks.push({ type, items: [item], ...startsAt });
    } else add({ type, items: [item], ...startsAt });
    lists = open;
  };
  const startsTable = (at: number) => tables && lines[at].includes("|") && isTableRule(lines[at + 1], cells(lines[at]).length);
  const isText = (at: number) => {
    const line = lines[at];
    return !!line?.trim() && ![FENCE, HEADING, DIVIDER, ITEM, /^\s*>/].some((block) => block.test(line)) && !startsTable(at);
  };
  let index = 0;
  // The text of a paragraph or list item, with the lines a hard break joins to it.
  const continued = (text: string) => {
    for (;;) {
      const before = beforeHardBreak(text);
      if (before === null || !isText(index + 1)) return text;
      text = before + SOFT_BREAK + lines[++index].trimStart();
    }
  };
  for (; index < lines.length; index++) {
    const line = lines[index];
    start = index;
    const fence = FENCE.exec(line);
    if (fence) {
      const code: string[] = [];
      const closing = new RegExp(`^\\s*${fence[2][0]}{${fence[2].length},}\\s*$`);
      const margin = new RegExp(`^\\s{0,${fence[1].length}}`);
      while (++index < lines.length && !closing.test(lines[index])) code.push(lines[index].replace(margin, ""));
      add({ type: "code", text: code.join("\n") });
      continue;
    }
    if (!line.trim()) continue;
    let match: RegExpExecArray | null;
    if ((match = HEADING.exec(line))) {
      const block: ComposeBlock = { type: "heading", ...inline(match[2]) };
      headings.push({ block, level: match[1].length });
      add(block);
    } else if (DIVIDER.test(line)) add({ type: "divider" });
    else if ((match = ITEM.exec(line))) {
      const indent = match[1].replace(/\t/g, "    ").length;
      const task = match[2] ? /^\[([ xX])\]\s+(.*)$/.exec(match[5]) : null;
      // compose takes no line break inside a checklist item.
      if (task) addItem("checklist", { ...inline(task[2].trim()), checked: task[1] !== " " }, indent, match[2], 1);
      else addItem(match[2] ? "bulleted" : "numbered", inline(continued(match[5]).trim()), indent, match[2] || match[4], Number(match[3] || 1));
    } else if (startsTable(index)) {
      const rows = [cells(line)];
      index += 1;
      while (lines[index + 1]?.includes("|")) rows.push(cells(lines[++index]));
      const width = Math.max(...rows.map((row) => row.length));
      add({ type: "table", rows: rows.map((row) => Array.from({ length: width }, (_, column) => plain(row[column] || ""))) });
    } else if (/^\s*>/.test(line)) {
      // Quoted lines in a row are one quote, with its empty lines inside it.
      const quoted = [line];
      while (/^\s*>/.test(lines[index + 1] || "")) quoted.push(lines[++index]);
      const rows = quoted.map((row) => row.replace(/^\s*>\s?/, ""));
      const text = rows.map((row, at) => {
        const before = row.trim() && rows[at + 1]?.trim() ? beforeHardBreak(row) : null;
        return before === null ? row.trimEnd() + (at < rows.length - 1 ? "\n" : "") : before + SOFT_BREAK;
      });
      add({ type: "quote", ...inline(text.join("")) });
    } else add({ type: "body", ...inline(continued(line).trimEnd()) });
  }
  // Below its title a note has two heading styles. As in Markdown export, "##" is
  // the larger one, unless the text also uses "#".
  const largest = headings.some(({ level }) => level === 1) ? 1 : 2;
  for (const { block, level } of headings) if (level > largest) block.type = "subheading";
  return blocks;
}

// The text before a CommonMark hard break that ends `line` (two or more spaces,
// or a backslash that is not escaped), or null when there is none.
function beforeHardBreak(line: string): string | null {
  if (line.endsWith("  ")) return line.trimEnd();
  let end = line.length;
  while (line[end - 1] === "\\") end--;
  return (line.length - end) % 2 ? line.slice(0, -1).trimEnd() : null;
}

function cells(line: string) {
  const row = line.trim().replace(/^\|/, "").replace(/(?<!\\)\|$/, "");
  return row.split(/(?<!\\)\|/).map((cell) => cell.trim().replace(/\\\|/g, "|"));
}

function isTableRule(line: string | undefined, columns: number) {
  const rule = line === undefined ? [] : cells(line);
  return rule.length === columns && rule.every((cell) => TABLE_RULE.test(cell));
}

// A table cell takes plain text, so a link keeps its address in parentheses.
const plain = (markdown: string) =>
  runsOf(inline(markdown))
    .map((run) => (run.link && run.link !== run.text ? `${run.text} (${run.link})` : run.text))
    .join("");

// ── Formatting inside a line ─────────────────────────────────────────────────

type Format = Omit<ComposeRun, "text">;
type Piece = { text: string; format: Format; mark?: { kind: string; count: number; opens: boolean; closes: boolean; inWord?: boolean } };

// Whichever starts first wins: an escape, code, a link or image, an address in
// angle brackets, or a mark. The marks after "~~" are the ones Markdown export
// writes for formats Markdown has no syntax for.
const TOKEN =
  /\\([!-/:-@[-`{-~])|(?<!`)(`+)(?!`)([^]*?[^`])\2(?!`)|!?\[((?:\\.|[^[\]\\])+)\]\(((?:[^()\s]|\([^()\s]*\))+)(?:\s+"[^"]*")?\)|<(\w[\w+.-]*:[^\s<>]+)>|(\*+|_+|~+|=+)|<(\/?)(u|sup|sub|mark)>/g;
const LINKABLE = /^(?:https?:\/\/[^/\s]|(?:mailto|tel|applenotes|notes|mobilenotes|notesctl|message|x-apple-reminderkit):)\S*$/i;
const VALUE_START = /["'\-([{$@“‘]/; // in code, what "==" may stand before
const PUNCTUATION = /[\p{P}$+<=>^`|~]/u;
const TAGS: Record<string, Format> = { u: { underline: true }, sup: { superscript: 1 }, sub: { superscript: -1 }, mark: { highlight: "Purple" } };

function inline(markdown: string): Rich {
  const runs: ComposeRun[] = [];
  for (const { text, format } of formatted(markdown)) {
    if (!text) continue;
    const last = runs[runs.length - 1];
    const run = { text, ...format };
    if (last && JSON.stringify({ ...last, text: "" }) === JSON.stringify({ ...run, text: "" })) last.text += text;
    else runs.push(run);
  }
  if (runs.length > 1 || (runs[0] && Object.keys(runs[0]).length > 1)) return { runs };
  return { text: runs[0]?.text ?? "" };
}

function formatted(source: string): Piece[] {
  const pieces: Piece[] = [];
  const say = (text: string) => text && pieces.push({ text, format: {} });
  let from = 0;
  for (const match of source.matchAll(TOKEN)) {
    const [token, escaped, , code, label, url, address, marks, slash, tag] = match;
    say(source.slice(from, match.index));
    from = match.index + token.length;
    if (escaped) say(escaped);
    // Notes has no code style inside a paragraph, so code becomes its text.
    else if (code !== undefined) say((/^ .*[^ ].* $/s.test(code) ? code.slice(1, -1) : code).replaceAll(SOFT_BREAK, " "));
    else if (label !== undefined) {
      // An address a note may not link to stays visible as text.
      const target = LINKABLE.test(url) ? { link: url } : null;
      for (const piece of formatted(label)) pieces.push({ text: piece.text, format: { ...piece.format, ...target } });
      if (!target) say(` (${url})`);
    } else if (address) {
      if (LINKABLE.test(address)) pieces.push({ text: address, format: { link: address } });
      else say(token);
    } else if (tag) pieces.push({ text: token, format: {}, mark: { kind: tag, count: 1, opens: !slash, closes: !!slash } });
    else if (/[~=]/.test(marks) && marks.length !== 2) say(token);
    else {
      const before = source[match.index - 1] ?? " ";
      const after = source[from] ?? " ";
      // Another mark right inside "==" counts as part of the word: "==**a**==b".
      const inside = (side: string) => !PUNCTUATION.test(side) || (marks === "==" && /[*_~<>]/.test(side));
      const left = /\S/.test(after) && (inside(after) || /\s/.test(before) || PUNCTUATION.test(before));
      const right = /\S/.test(before) && (inside(before) || /\s/.test(after) || PUNCTUATION.test(after));
      const word = marks[0] === "_"; // snake_case is not emphasis
      const opens = left && (!word || !right || PUNCTUATION.test(before));
      const closes = right && (!word || !left || PUNCTUATION.test(after));
      const isLetter = (side: string) => !/\s/.test(side) && !PUNCTUATION.test(side);
      const inWord = isLetter(before) && (isLetter(after) || VALUE_START.test(after));
      pieces.push({ text: marks, format: {}, mark: { kind: marks[0], count: marks.length, opens, closes, inWord } });
    }
  }
  say(source.slice(from));
  pairMarks(pieces);
  return pieces;
}

// CommonMark's emphasis rule: each closing mark takes the nearest opening one,
// and marks between the two stay text.
function pairMarks(pieces: Piece[]) {
  pieces.forEach(({ mark: closer }, end) => {
    while (closer?.closes && closer.count) {
      let start = end - 1;
      while (start >= 0 && !pairs(pieces[start].mark, closer)) start--;
      if (start < 0) return;
      // Code such as "a==1&&b==2" is text: two "==" inside words pair only around
      // part of a word, with no space or operator between them. Export writes <mark>
      // for a highlight like that.
      const between = pieces.slice(start + 1, end).map((piece) => piece.text).join("");
      if (closer.kind === "=" && closer.inWord && pieces[start].mark!.inWord && /[\s&|,;?()]/.test(between)) return;
      const opener = pieces[start].mark!;
      const emphasis = closer.kind === "*" || closer.kind === "_";
      const used = emphasis ? Math.min(2, opener.count, closer.count) : closer.count;
      const format: Format = TAGS[closer.kind] || (emphasis ? (used === 2 ? { bold: true } : { italic: true }) : closer.kind === "~" ? { strikethrough: true } : { highlight: "Purple" });
      for (const piece of pieces.slice(start + 1, end)) {
        piece.format = { ...piece.format, ...format };
        if (piece.mark) piece.mark.opens = piece.mark.closes = false;
      }
      for (const index of [start, end]) {
        const piece = pieces[index];
        piece.mark!.count -= used;
        piece.text = piece.text.slice(0, TAGS[closer.kind] ? 0 : piece.mark!.count);
      }
    }
  });
}

function pairs(opener: Piece["mark"], closer: NonNullable<Piece["mark"]>) {
  if (!opener?.opens || !opener.count || opener.kind !== closer.kind) return false;
  if (!/[*_]/.test(closer.kind)) return true;
  // "a*b**c*": a mark that could do either job pairs only when the lengths fit.
  const either = opener.closes || closer.opens;
  return !either || (opener.count + closer.count) % 3 !== 0 || (opener.count % 3 === 0 && closer.count % 3 === 0);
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

// Dates the way Apple Notes shows them: sections by recency, short times today.
// Also the text of the Ask message the workspace sends.

const DAY = 86400000;

export function startOfDay(date: Date) {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate());
}

export function dateSection(value: string | null | undefined, now = new Date()): string {
  if (!value) return "Undated";
  const date = new Date(value);
  const days = Math.round((startOfDay(now).getTime() - startOfDay(date).getTime()) / DAY);
  if (days <= 0) return "Today";
  if (days === 1) return "Yesterday";
  if (days < 7) return "Previous 7 Days";
  if (days < 30) return "Previous 30 Days";
  if (date.getFullYear() === now.getFullYear()) return date.toLocaleDateString(undefined, { month: "long" });
  return String(date.getFullYear());
}

// Groups rows in order; pinned rows lead when the view shows them.
export function groupRows<T extends { modified: string | null; created: string | null; pinned: boolean }>(
  rows: T[],
  options: { sort: "modified" | "created" | "title"; pinnedFirst: boolean },
  now = new Date(),
): { title: string; rows: T[] }[] {
  const groups: { title: string; rows: T[] }[] = [];
  const push = (title: string, row: T) => {
    const last = groups[groups.length - 1];
    if (last && last.title === title) last.rows.push(row);
    else groups.push({ title, rows: [row] });
  };
  if (options.pinnedFirst) for (const row of rows) if (row.pinned) push("Pinned", row);
  for (const row of rows) {
    if (options.pinnedFirst && row.pinned) continue;
    if (options.sort === "title") push("Notes", row);
    else push(dateSection(options.sort === "created" ? row.created : row.modified, now), row);
  }
  return groups;
}

export function shortDate(value: string | null | undefined, now = new Date()): string {
  if (!value) return "";
  const date = new Date(value);
  const days = Math.round((startOfDay(now).getTime() - startOfDay(date).getTime()) / DAY);
  if (days <= 0) return date.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  if (days === 1) return "Yesterday";
  if (days < 7) return date.toLocaleDateString(undefined, { weekday: "long" });
  return date.toLocaleDateString(undefined, { day: "numeric", month: "numeric", year: "2-digit" });
}

// "September 30, 2026 at 8:12 PM", the stamp Notes shows above a note.
export function longDate(value: string | null | undefined): string {
  if (!value) return "";
  const date = new Date(value);
  return `${date.toLocaleDateString(undefined, { month: "long", day: "numeric", year: "numeric" })} at ${date.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" })}`;
}

export function plural(count: number, word: string, many = word + "s") {
  return `${count.toLocaleString()} ${count === 1 ? word : many}`;
}

export function fileSize(bytes: number | null | undefined) {
  if (!bytes) return "";
  const units = ["bytes", "KB", "MB", "GB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1000 && unit < units.length - 1) {
    value /= 1000;
    unit++;
  }
  return `${unit ? value.toFixed(value < 10 ? 1 : 0) : value} ${units[unit]}`;
}

export function isoDay(date: Date) {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
}

// "Sep 4, 2026, 11:58 PM", for narrow columns.
export function mediumDate(value: string | null | undefined): string {
  if (!value) return "";
  return new Date(value).toLocaleString(undefined, { month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" });
}

/**
 * The Ask sheet's message: the person's prompt, then one notesctl:// link per note.
 * Titles stay out: ChatGPT reads this as the person's own words, and a shared
 * note's title is written by someone else and may be longer than the list shows.
 */
export function askMessage(identifiers: string[], prompt: string): string {
  return `${prompt}\n\n${identifiers.map((identifier) => `- notesctl://note/${identifier}`).join("\n")}`;
}

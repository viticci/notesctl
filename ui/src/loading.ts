import type { NotePage } from "./types.ts";

// Refresh the loaded range using the server's bounded pages. Keep its final
// cursor, including when a search reaches its scan budget before finding rows.
// A refresh also revisits the previously examined range of a sparse search.
export async function readListPages(
  read: (limit: number, cursor: string | null) => Promise<NotePage>,
  count: number,
  cursor: string | null = null,
  examined = 0,
): Promise<NotePage> {
  const result: NotePage = { items: [], nextCursor: cursor };
  let reached = 0;
  do {
    const remaining = count - result.items.length;
    const page = await read(Math.min(200, remaining > 0 ? remaining : 80), result.nextCursor);
    result.items.push(...page.items);
    result.nextCursor = page.nextCursor;
    result.coverage = page.coverage;
    reached = page.coverage ? page.coverage.candidateNotes - page.coverage.unexaminedNotes : 0;
    if ((!page.items.length && reached >= examined) || page.nextCursor === cursor) break;
    cursor = page.nextCursor;
  } while (result.nextCursor && (result.items.length < count || reached < examined));
  return result;
}

// The view and note an open_workspace result asks for. A note shows only next
// to a note list, so a note opened over the Library start view opens in All Notes.
export function openTarget(open: { identifier?: string; view?: string } | undefined, startView: string | undefined) {
  const identifier = open?.identifier || null;
  let view = open?.view || startView || null;
  if (identifier && (!view || view === "library")) view = "all";
  return { view, identifier };
}

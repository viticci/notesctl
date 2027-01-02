# Commands

This is the command reference for NotesCTL, a command-line tool that reads and
writes Apple Notes on macOS. Examples use `notesctl`. The installed aliases
`notes` and `nctl` run the same CLI. A Mac upgraded from a version before 1.2.0
also keeps `notectl` and `applenotes`.

`notesctl help` lists the commands. `notesctl help <command>` (or
`notesctl <command> --help`) shows one command's flags, a few notes, and
examples; `notesctl help <command> --json` returns that text as JSON. This page holds what help
leaves out: receipt fields, limits, and what each guard proves.

## Find a command

| To | Commands | Section |
| --- | --- | --- |
| List accounts, folders, and notes | `accounts`, `folders`, `folder-tree`, `smart-folders`, `notes`, `recent`, `pinned`, `quick-notes`, `trash`, `locked`, `tags`, `stats` | [Folders and note lists](#folders-and-note-lists) |
| Sync changes into another system | `notes --changed-after`, `notes --since` | [Incremental reads](#incremental-reads) |
| Search | `search` | [Search](#search) |
| Read one note | `show`, `open` | [`show`](#show) |
| Read attachments and their files | `attachments`, `fetch-attachment` | [Attachments](#attachments) |
| List links | `links` | [Links](#links) |
| Decode tables and drawings | `table`, `drawing`, `paper` | [Tables, drawings, and Paper](#tables-drawings-and-paper) |
| Transcribe audio | `transcribe` | [`transcribe`](#transcribe) |
| Export notes | `export`, `template` | [Export](#export), [Markdown export templates](#markdown-export-templates) |
| Set up and check NotesCTL | `onboard`, `doctor`, `capabilities`, `permissions`, `config`, `mcp`, `help` | [Setup](#setup) |
| Complete commands with Tab | `completion` | [Tab completion](#tab-completion) |
| Read or change what Notes.app shows | `selection`, `default-location`, `reveal` | [Native automation commands](#native-automation-commands) |
| Check whether a note or a write reached iCloud | `sync-status` | [Sync status for one note](#sync-status-for-one-note) |
| Write through Notes.app | `create`, `append`, `prepend`, `import-markdown`, `move`, `delete`, `mkfolder` | [Write (public)](#write-public-via-notesctl-bridge) |
| Wake or start a sync | `sync-nudge`, `sync-push` | [Sync commands](#sync-commands) |
| Write a structured note | `compose` | [Compose](#compose), [Guarded writes](#guarded-writes) |
| Change text inside a note | `edit` | [Generalized in-place editing](#generalized-in-place-editing) |
| Pin, move, or delete by UUID | `pin`, `unpin`, `move`, `delete`, `batch` | [Notes and folders](#notes-and-folders), [Guarded writes](#guarded-writes) |
| Checklists, tags, highlights | `checklist`, `check`, `uncheck`, `add-tag`, `remove-tag`, `highlight` | [Checklists](#checklists), [Tags](#tags) |
| Add a link, file, or table | `link`, `attach`, `add-table` | [Links, attachments, tables, highlights](#links-attachments-tables-highlights) |
| Link to a paragraph or section | `paragraph-link`, `link-section`, `url-handler` | [Section links and paragraph links](#section-links-and-paragraph-links) |
| Manage folders | `mkfolder --parent`, `rename`, `rmfolder`, `smart-folder` | [Smart folders and folder removal](#smart-folders-and-folder-removal) |
| Create a Paper drawing | `paper --from-svg`, `paper --drawing-json` | [Paper authoring](#paper-authoring) |

## Before you write

NotesCTL writes in two ways, and each takes a different kind of note ID:

- A **public write** scripts Notes.app. It names a note by its Notes
  Automation ID, the `automationId` that public `create`, `import-markdown`
  (for a new note), and `selection` return.
- A **deep write** goes through `notesctl-private`, the compiled helper that
  calls Apple's private NotesShared framework. It names a note by its Notes
  UUID, the `identifier` in every read row. Most deep writes need the global
  `--private` flag.

The [identifier acceptance matrix](#identifier-acceptance-matrix) lists every
ID type and where it is accepted.

Writes to existing notes are reviewed. `append`, `prepend`,
`import-markdown` (append), `move`, `delete`, `compose` (append and prepend),
and `edit` take `--dry-run` first, then the same command with
`--if-revision <revisionBefore>`. The revision is an opaque token for the
note's state; the apply writes only if the note has not changed. Running one
of these commands with neither flag returns `revision_required`. `--unguarded`
skips the review and cannot be combined with the other two; it never disables
a native restriction. Creating notes and the narrower deep writes have their
own contracts, described below.

Also:

- Check [readiness](#doctor) with `notesctl doctor --json` first. Before
  a deep write, also run `notesctl capabilities --json`.
- Public `append`, `prepend`, and `import-markdown --append-to` rebuild the
  whole note. They [refuse a note](#what-public-append-refuses) that would lose
  something. Deep structured edits rewrite the parts they touch, so try new
  workflows on a disposable note and check the result in Notes.
- A timeout is indeterminate: the write may still land. Inspect the target
  before you retry.

NotesCTL is tested on macOS Tahoe 26.2 and macOS Golden Gate 27.0, and needs
macOS 26 or later. On Tahoe you get core reads, deep writes that pass the live
capability probe, classic PencilKit decoding, native tags and smart folders
(after their own live private-API probes), paragraph URLs and UUID healing,
offline transcription, Paper raster fallback reads, and local SVG analysis.
Native section-link chips, PaperKit vector decoding, and Paper authoring need
Golden Gate and their helpers.

## Global flags

The output and private flags work before or after the subcommand.

- `--json` or `--format json`: JSON output.
- `--format {plain,table,json}`: output format (default `plain`).
- `--no-color`: no ANSI color.
- `--private`: take the deep-write route through `notesctl-private`.
  Required for `edit`, `batch`, `pin` and `unpin`, `rename`, `checklist`,
  `check` and `uncheck`, `link`, `attach`, `add-table`, `add-tag` and
  `remove-tag`, `highlight`, `link-section`, Paper authoring, `rmfolder`, and
  `smart-folder`. It turns
  `create`, `import-markdown`, `move`, `delete`, and `mkfolder` into deep
  writes. `compose`, paragraph-link commands, and `transcribe --stored` pick
  the deep route on their own. `append` and `prepend` reject the flag.
- `--if-folder-identifier <IDENTIFIER>`: for a private mutation of exactly one
  existing note, require that note's current folder identifier (from
  `folders --json`) at the moment of the native write. A moved or inactive
  note returns `revision_conflict` and nothing changes.
- `--scope-guard '<JSON-object>'`: for a deep write, require several notes and
  folders to be where you expect. The object has `notes` (each
  `{"identifier": "<note-uuid>", "expectedFolderIdentifier": "<folder-identifier>"}`),
  `folders` (destination and current folders), and
  `forbiddenFolderIdentifiers` (folder trees the write must stay out of). The
  helper checks all of it in one transaction with the write; a violation
  returns `scope_conflict`. To guard a destination, pass its exact identifier,
  not a display name or an omitted default. Use this or
  `--if-folder-identifier`, not both. See
  [Native scope guard](private-helper.md#native-scope-guard).
- Folder identifiers come from `folders --json`. Most are UUIDs, but stable
  values such as `DefaultFolder-CloudKit` are valid too.
- `--version`: print the version and exit. Put it before any subcommand.

## JSON contract

`--json` is the automation mode and overrides `--format`. Success payloads are
command-specific and documented below. Validation and execution errors share
one envelope:

```json
{
  "status": "error",
  "code": "machine_readable_code",
  "message": "Human-readable detail"
}
```

These errors exit 1, except `usage_error`, `unknown_command`, and
`command_required`, which exit 2. Diagnostic, status, and aggregate commands can instead
exit 1 with command-specific JSON; read their documented `status`,
`available`, and `code` fields rather than expecting the generic envelope.

| Code | When |
| --- | --- |
| `usage_error` | A bad argument (exit 2) |
| `unknown_command` | Unknown command, nested action, or `help` topic; includes a `suggestions` array |
| `command_required` | `notesctl --json` with no command |
| `service_unavailable` | A background service cannot be published, reached, or read |
| `unknown_preference`, `invalid_preference` | Bad `config` name or value |
| `revision_required` | A write to an existing note had neither `--dry-run`, `--if-revision`, nor `--unguarded` |
| `revision_conflict` | The note changed or moved after the dry run; nothing was written |
| `output_exists` | An output file or template asset already exists; nothing was replaced |
| `broker_busy`, `broker_request_expired` | The Capability Host refused the request before running it; retrying is safe |
| `broker_command_timeout` | The command timed out inside the Capability Host; a write is indeterminate |
| `broker_output_too_large` | The result is too large to send back; see [Files and the Capability Host](#files-and-the-capability-host) |
| `read_broker_unavailable`, `broker_launch_failed` | The Capability Host could not be reached or started, or it stopped; run `notesctl doctor`, and inspect the target first if this was a write |

Some errors add fields such as `details`, `indeterminate`, `committed`, or an
object identifier. They belong to the same error; `committed: true` means the
write did happen.

Compatibility rules:

- Ignore unknown object keys and unknown warning fields.
- A missing key means the field was not requested or is not part of that row.
  JSON `null` means the field belongs to the row but has no value.
- Existing key types and meanings do not change. New keys, warning codes, enum
  values, and nullable fields can appear without a protocol change.
- Timestamps are ISO 8601 with a timezone offset. Each note row also carries
  `modifiedCheckpoint`, an opaque `apple:<hex-float>` token that preserves the
  exact stored date. Pass it back unchanged to `--since` for an exact boundary.
  `modified` is for display. `--changed-after` rows carry a separate
  `changeCursor` for paging.
- JSON goes to stdout. Most commands put diagnostics in the payload under
  `--json`; plain JSON search is the exception (see `search` below).

User-supplied JSON (compose, edit, templates, Paper, tables, smart folders, and
saved local registries) may nest at most 64 object or array levels. The shared
loader also rejects `NaN`, `Infinity`, and `-Infinity`. Both failures use the
command's normal error envelope.

## Files and the Capability Host

The Capability Host is the signed app in `~/Applications` that holds
NotesCTL's macOS permissions. Protected commands run inside it, and the
`notesctl` you call (the caller) hands it files instead of paths. The rules
below apply to every command that reads or writes a file.

**Input files** (`--file`, `--blocks-file`, `--template-file`, Paper sources,
and attachment files):

- The file must be a regular file, not a symlink, a directory, or a FIFO.
  JSON, Markdown, and SVG inputs are UTF-8 and at most 1,048,576 bytes (1
  MiB). Template JSON is at most 256 KiB.
- The caller resolves a relative path against its own working directory,
  opens the file, and passes the host an open file descriptor. The host never
  receives the path, the working directory, or the pasteboard.
- For `--from-pasteboard` and compose pasteboard blocks, the caller copies the
  general pasteboard once per command (at most 8 MiB of byte data), even when
  several blocks ask for it. `edit` rejects pasteboard replacements.
- The caller resolves and validates a named template itself and sends its
  content. The host never reads the template folder.
- `paper --analyze-svg` never leaves the caller. For `paper --from-svg`, the
  host re-analyzes the file and sends only the normalized drawing to
  `notesctl-private`, which sees neither the SVG nor a path.

**Output files** (`export --output`, `paper --png`, `attachments
--export-dir`, and `--assets-dir`), when the Capability Host runs the command,
as it does in a normal install:

- An output file is create-only. If the path exists, the command fails with
  `output_exists` and the old file stays as it was: pick a new path or remove
  the file first.
- The caller creates the file and makes it visible only after the host
  succeeds. A folder is passed the same way, and the host writes only
  validated relative names inside it. For template and HTML assets, the
  caller opens the deepest asset folder that already exists; below it the host
  only creates new folders and never enters an existing one, so a template
  can't steer it into a folder macOS protects from the caller.
- An empty path, such as `--output=`, is refused.
- Asset copies never replace a file. HTML assets and exported attachments get
  `-2`, `-3`, and so on when a name is taken; template assets have fixed names
  and fail with `output_exists`.
- A failure never deletes a file or folder you can see, so it can leave new
  files behind for you to remove.

When the caller does the work itself (`NOTESCTL_CAPABILITY_HOST=direct`, or
another database), `export --output` and `paper --png` overwrite an existing
file. `attachments --export-dir` never replaces one on either route.

**Large results.** A result too large to send back fails with
`broker_output_too_large`. Ask for less with `--limit`, `--folder`, or one
note, or write to a file with `--output` when the command has it.

**Another database.** With `NOTESCTL_STORE_PATH` or `NOTESCTL_STORE_DIR` set,
the caller does the work itself with its own permissions, and a deep write
stays inside that database instead of going to the live Notes library.

## Read

```bash
notesctl folders --json
notesctl notes --folder Notes --limit 25 --json
notesctl notes --changed-after start --limit 100 --json
notesctl show <note-id-or-uuid> --json
notesctl show 123 --markdown
notesctl search "text" --folder Notes --json
notesctl search --query 'folder:"Work" AND (tag:release OR pinned) AND NOT locked' --json
notesctl attachments --note-id 123 --first-image --json
notesctl links --note-id 123 --json
notesctl table 123 --json
notesctl paper 123 --svg
notesctl transcribe 123 --locale en-US --json
notesctl export --note 123 --template standard-markdown --output note.md --json
```

Read commands never change Notes. `attachments --export-dir`, `paper --png`,
and `export --output` write local files, and `open --launch` opens Notes.app.

### Folders and note lists

- `accounts` lists Notes accounts, `tags` the hashtags Notes detected,
  `pinned` the pinned notes, and `stats` the library's totals.
- `folder-tree` (or `folders --tree`) shows folders as a nested hierarchy with
  paths and note counts.
- `folders --json` rows carry numeric row keys (`id`, `accountId`, `parentId`)
  and stable identifiers (`identifier`, `accountIdentifier`, and
  `parentIdentifier`, which is null at an account root). Guards such as
  `rmfolder` and smart-folder guards take the stable values; the numeric keys
  never match them. `folders --include-deleted` returns every folder row: it
  adds folders marked for deletion, folders still waiting for their first
  iCloud download, and folders Notes keeps hidden.
- `folders` lists the folders Notes shows. It leaves out folders still waiting
  for their first iCloud download and folders Notes keeps hidden, and
  `noteCount` counts what Notes counts: notes that other Apple apps keep in
  Notes are always left out, and Quick Notes are left out except in Recently
  Deleted. `isShared` is true for a folder shared through iCloud and for every
  folder inside one.
- `smart-folders` (and `folders --json`) include each smart folder's decoded
  query as `match` (`all`, `any`, or `none`) and `filters`.
- `recent` is an alias of `notes`: same options, same rows.
- `notes`, `recent`, and `export` take `--folder` as a folder name, identifier,
  or numeric folder ID. `export --note` selects one note by numeric ID or UUID and cannot
  be combined with `--folder`.
- Notes with no folder are invisible in Notes.app, so `notes`, `recent`,
  `pinned`, `quick-notes`, and both search modes leave them out.
  `notes --include-deleted`, `locked`, and `show` by ID still reach them.
- Normal listings and search also leave out Recently Deleted and tombstoned
  notes; `notes --include-deleted` includes them.
- `quick-notes` lists Quick Notes, `trash` lists Recently Deleted, and `locked`
  lists password-protected notes with metadata only, because their content is
  encrypted. No command reads a locked note's body or attachment files. Over
  MCP, `locked` leaves out password hints.

### Incremental reads

`--since` returns notes modified strictly after a boundary. It takes an ISO
8601 date or datetime (`2026-08-01`, `2026-08-01T09:30:00`) or a
`modifiedCheckpoint` token. Values without an offset are local time. For
automation, keep the `apple:<hex-float>` token exactly; do not rebuild a
boundary from `modified`. Results are newest first and limited, so the token
is not a page cursor: when `count == limit`, repeat from the same checkpoint
with a larger limit, and advance to the newest checkpoint only after
`count < limit`.

`--changed-after` pages through changes instead:

- Pass `start`, then the `changeCursor` of each page's last row. Rows come
  oldest first, ordered by exact modification time and then `id`, and each
  carries `changeCursor` (`notesctl-changes-v1:<hex-float>:<id>`).
- The bound is exclusive, so notes that share a timestamp are neither skipped
  nor repeated in an unchanged store, at any `--limit`. An empty page means you
  are caught up.
- It also accepts a `modifiedCheckpoint` or ISO 8601 value, which excludes every
  note at exactly that time. It cannot be combined with `--since`. A malformed
  cursor is an error.
- `--folder` filters rows, but the cursor is a position in the whole library:
  a note moved into the folder appears only if it was modified after the
  cursor.
- Recently Deleted and tombstoned notes appear only with `--include-deleted`. A
  purged note never appears, so reconcile deletions by comparing identifiers.
- A device that was offline can later sync a change dated before the cursor.
  The cursor is a position in this Mac's store, not proof that iCloud finished
  syncing.

### Search

Two modes; use one or the other.

- **Text:** `search "text"` does a case-insensitive substring match over
  decoded titles and bodies. `--folder` limits it to a folder name, identifier,
  or numeric ID. Each match reports `matchedIn` (`title`, `body`, or both).
- **Boolean:** `search --query` (or `-q`) takes an expression:

| Syntax | Matches |
| --- | --- |
| `title:`, `body:`, `text:`, `folder:`, `account:`, `tag:` | Field values; `folder:` and `account:` take a name or an exact identifier |
| `has:link`, `has:attachment`, `has:checklist`, `has:drawing` | Notes with that content |
| `has:image`, `has:video`, `has:audio`, `has:pdf`, `has:url`, `has:scan`, `has:map`, `has:table` | One attachment kind (see `show` for how kinds are classified) |
| `checklist:done` / `checklist:open` | Every item checked / at least one item open |
| `pinned`, `locked`, `shared`, `quicknote` | Boolean note state |
| `words:>250` | Word-count comparison |
| `created:` / `modified:` with `>`, `>=`, `<`, `<=`, `=` | Date comparison; a bare year or month covers the whole period (`created:2025-03` is any day in March 2025; `created:>2025` starts on 2026-01-01) |
| `AND` (or a space), `OR`, `NOT` or `-`, parentheses | Logic; the operator words are case-insensitive |
| `"quoted phrase"` | Literal text, even if it looks like a field or facet (`"shared"`, `"and"`). Inside quotes, `\"` is a quote and `\\` a backslash |

Expressions are limited to 256 tokens and 64 levels of parentheses.
Attachment-kind and `has:drawing` facets include gallery children, although a
gallery counts as one top-level attachment, and they read attachment types
without looking for files. Boolean results do not carry `matchedIn`.

Coverage: both modes scan up to 5,000 active local notes by default, after
folder filtering. `--scan-limit N` sets the cap and `--all` raises it to 10,000.
A result limit can stop the scan early. `--report` returns the matches with
exact scan coverage and local sync observations. Without `--report`, JSON
search stays a plain array, and incomplete-coverage and sync warnings go to
stderr.

### Word counts

`notes`, `recent`, `pinned`, `quick-notes`, and `search` accept
`--word-counts`.

- Every list and search row carries `bodyPreview` and `textDecoded`. Without the
  flag, list and Boolean-search rows use Notes' stored snippet and have no
  count keys.
- With the flag, NotesCTL decodes each returned note and adds `wordCount` and
  `charCount`. Text search already decodes its candidates, so there the flag
  only controls whether the two keys appear.
- `wordCount` and `words:` use one counter: each run of non-space characters is
  a word, except that Chinese, Japanese, Thai, Lao, Khmer, and Myanmar text,
  which does not put spaces between words, is split by macOS's tokenizer
  (`今日はいい天気ですね。` is 6 words).
- A known empty body counts `0`. A locked or cloud-incomplete body is `null`,
  and `words:=0` matches only the known-empty case.
- Boolean predicates that need body text, checklist state, or word counts
  decode candidates as needed; only matching rows get the extra output.

### `show`

`show` returns one active note's decoded body text, structured `blocks`,
`links`, `tags`, and attachments, plus `deepLink`, `isShared`, `isLocked`,
`lastViewed`, `wordCount`, `charCount`, `attachmentCount`, `checklistTotal`,
`checklistDone`, `hasDrawing`, and `firstImage`.

- `lastViewed` is `null` when the database value is null, is Notes' "never
  viewed" marker, or is malformed.
- `attachmentCount` counts active top-level attachments; gallery children stay
  nested and do not add to it.
- `checklistTotal` and `checklistDone` count decoded checklist items.
- `hasDrawing` is true for classic drawings and PaperKit drawings
  (`com.apple.paper`). PaperKit scans and PDFs are documents, not drawings.
- Each attachment has a `kind` classified from its UTI: `image`, `video`,
  `audio`, `pdf`, `scan`, `drawing`, `table`, `map`, `url`, or `other`. iPhone
  videos (`com.apple.quicktime-movie`) are `video`. GIF, TIFF, HEIF, WebP, and
  BMP are `image`. MP3 is `audio`. PaperKit scans and PDFs are `scan` and
  `pdf`. The same kinds drive `has:` search facets, `firstImage`, and
  `transcribe`.
- Each entry in `links` has `url`, `title`, and `kind` (`inline`, `card`,
  `note`, or `section`). `card` links add `attachmentId` and `previewPath` (the
  thumbnail Notes rendered, or `null`). Note and section links add
  `targetNote`; section links also add `paragraphId` and `section`.
- A note or section link chip is an attachment glyph in the body, not text.
  In `blocks` its run reads as Notes shows it: `text` is the linked note's
  current title (the heading text for a section link) and `link` is the
  chip's address. The JSON `body` shows the glyph as `[attachment]`.
- Plain `show` prints each tag, mention, and note link as its text (`#travel`,
  `@Name`, the linked note's current title). An image, table, drawing, or
  other attachment prints as `[attachment]`.
- `tags` holds the note's tag pills. Plain text that looks like a tag, such
  as `#42` in a sentence, is not a tag in Notes and is not one here.
- `show --markdown` prints Markdown instead of plain text. `show --wrap N`
  wraps plain or Markdown output at `N` columns (`0` turns wrapping off).
- `show --json` always prints the whole note. Over MCP, `notesctl_show`
  shortens a long note or returns it in pages; see [Long notes](mcp.md#long-notes).

Markdown output (`show --markdown` and Markdown export) keeps code literal:
text inside a code fence gets no link or bold markup, even where Notes
auto-linked a URL. A paragraph, heading, or code fence outside a list keeps at
most one indentation level (two spaces), so Markdown never reads it as an
indented code block. List nesting is unchanged. A line break inside a paragraph
or list item (Shift-Return in Notes) is a Markdown hard break: two spaces, then
a newline. In a title or heading it is a space. `import-markdown` reads the
hard break back as the same [line break](#line-breaks).

Blank lines in the note stay, also in an export with a template, and a line of
spaces counts as one. Where Markdown needs a blank line that the note doesn't
have, such as between two paragraphs, export adds it. The added line can't be
told from a real one, so importing the file again keeps it.

What the note holds and Markdown has no plain way to say is written like this:

| In the note | In Markdown |
| --- | --- |
| Underline, superscript, subscript, highlight | `<u>`, `<sup>`, `<sub>`, and `==text==`, or `<mark>text</mark>` inside a word where `==` could be code. The highlight's color is lost |
| A numbered list that starts at 4 | `4.`, `5.`, and so on |
| Two lists of one kind with a blank line between them | The second list uses `*` or `1)`, because Markdown joins lists with the same marker |
| A divider, or a line that holds only `⸻` | `---` |
| A table | A Markdown table (`show --markdown`, and export without a template). Formatting and links inside cells are lost |

Formatting that starts or ends inside a word moves past punctuation at its edge
(`**Note**:text`), because Markdown would not read it otherwise. Text color and
the difference between dashed and bulleted lists are lost.

In `show --json` and JSON export, a numbered block whose list starts above 1 has
`listStart`, and a quoted block has `quoteContinues: true` when the blank lines
above it are inside the same quote.

### Attachments

- Attachment rows have three path fields: `paths` (every file NotesCTL found on
  disk), `assetPaths` (the attachment's own files), and `previewPath` (the
  `Previews/` thumbnail Notes rendered, or `null`). A rich link card usually
  has a `previewPath` and no `assetPaths`. A preview entry is named
  `<attachment-identifier>-<n>-<W>x<H>-<n>` with no extension and is usually a
  directory holding `<n>_<uuid>/Preview.png` (older entries are flat files).
  `previewPath` always points at the image file, never the directory. With
  several renditions, `previewPath` is the largest and `paths` lists them all.
- `attachments --note-id` takes a numeric ID or UUID and limits the list to
  that note.
- `attachments --note-id <id> --first-image` returns only the note's lead
  visual as `{attachmentId,identifier,path,previewPath,uti,kind}`, or `null`
  when there is none. The first image in body order wins even if its file has
  not downloaded. `path` is the original file, or Notes' preview when the
  original is not on this Mac, or `null` when there is neither. Only a note
  with no image falls back to its first scan or drawing. Gallery children count
  at the gallery's position. If body order cannot be decoded, creation order is
  used. With `--export-dir`, the file at `path` is copied, and nothing is
  copied when it is `null`; check `exportedKind` (`"asset"`, `"preview"`, or
  `null`) and never treat a preview as the original.
- `attachments --export-dir <dir>` copies each attachment's file into `<dir>`
  and adds `exportedTo` (or `null` when there is no file). File names are
  cleaned: leading dots, dashes, and spaces are removed, and control
  characters, text-direction characters, and `\` become `_`, so an attachment
  can't arrive as `.zshenv`. A row that can't be copied gets `exportError`;
  the rest are still exported and the command exits 1. A gallery has no
  file of its own; its image rows (with `parentAttachmentId`) follow it and are
  copied too. An attachment's own file always wins over its thumbnail. The
  folder must not be a symlink, and an existing file is never replaced; see
  [Files and the Capability Host](#files-and-the-capability-host).
- `fetch-attachment <note> <attachment-uuid>` returns one downloaded original
  as base64 `data` with its byte count and SHA-256. The default limit is 8 MiB
  and `--max-bytes` raises it to at most 25 MiB. It never returns a preview.
  See [Native automation workflows](automation-workflows.md).

### Links

`links` lists inline, card, note, and section links in one note
(`--note-id`, numeric ID or UUID), an account (`--account`, exact display name
or identifier), or a folder (`--folder`). `--note-id` cannot be combined with
`--account`, `--folder`, or `--include-inline`. Account and folder rows carry
`kind` plus the source note, folder, and account; they list link cards and
note and section links. `--include-inline` also scans decoded bodies for
linked text (`kind: inline`), which is slower: every note in the account or
folder, or the 500 most recently modified notes when neither is given.

A note link's `url` is the address stored in the note. Notes writes it in two
forms, and `targetNote` is the linked note's UUID for both:
`applenotes://showNote?identifier=<UUID>`, and
`applenotes:note/<uuid>?ownerIdentifier=<owner>` from the link editor on
macOS 27.

`open <id>` prints the note's `applenotes://` link; `--launch` opens it in
Notes.app.

### Tables, drawings, and Paper

`table`, `drawing`, and `paper` report a note's attachments in body order (the
order they appear in the note), with any attachment that has no place in the
body after them in creation order. All three accept a numeric ID or UUID.

- `table <id>` decodes table attachments to Markdown (plain output) or JSON.
- `drawing <id>` decodes classic `com.apple.drawing.2` PencilKit strokes to
  JSON or SVG on Tahoe and Golden Gate.
- `paper <id>` decodes `com.apple.paper` bundles. Tahoe guarantees raster
  fallback metadata. If a bundle also holds compatible embedded PKDrawing data,
  NotesCTL may return those strokes with `vectorDecode: "strokes-only"`,
  `decodePath: "legacy-pkdrawing-reference"`, and `bestEffort: true`. That
  per-attachment recovery does not make `paperVectorDecode.available` true and
  is not full System Paper decoding. On Golden Gate, when
  `paperVectorDecode.available` is true, NotesCTL adds authoritative PKStroke
  ink, color, and width data, typed ShapeMarkup when PaperKit exposes it, and
  exact painted fallback-PDF rectangles and paths. It never invents geometry
  from opaque CRDT bytes.
- SVG output (`drawing --svg`, `paper --svg`) gives each drawing a `width`,
  `height`, and `viewBox` that cover it, and stacks several drawings top to
  bottom in one SVG document. Paper SVG colors are `rgba(R,G,B,A)` with `R`,
  `G`, `B` in 0–255 and `A` in 0–1, with no separate `stroke-opacity`, so the
  file renders true to color and round-trips through `paper --from-svg`
  without applying alpha twice.
- `paper --png PATH` needs exactly one Paper attachment. It writes the
  decoder's rendered PNG, or copies Notes' fallback image only when no render
  exists. Invalid, oversized, or unsafe PNG data fails instead of falling back.
- `paper --analyze-svg FILE` is pure local Python on Tahoe and Golden Gate. It
  opens no Notes store, calls no helper, and changes nothing. It is the only
  Paper mode without a note ID, and it cannot be combined with a note ID,
  `--private`, `--svg`, `--png`, `--from-svg`, `--drawing-json`,
  `--scope-guard`, `--if-folder-identifier`, `--if-svg-analysis`, or
  `--allow-svg-loss`.
- Paper creation is a deep write; see [Paper authoring](#paper-authoring).
  `--from-svg` and `--drawing-json` are mutually exclusive and cannot be mixed
  with `--svg` or `--png`. [SVG to Paper](svg-to-paper.md) covers the digest,
  loss, limit, and fidelity contracts.

### `transcribe`

`transcribe <id>` transcribes every audio attachment in the note, which covers
voice recordings and audio files such as MP3. By default it runs offline and
on-device through `notesctl-transcribe`, which needs macOS 26 or later;
`--locale` sets the language, and the first use of a language may download
Apple's speech model. JSON status is `ok` (exit 0) only when every attachment succeeds; `partial` and
`error` exit 1. Each attachment gets its own result object, including missing
files, launch failures, timeouts, bad helper output, and helper errors.

`--stored` instead reads the transcript Notes already made, through the private
helper, without a global `--private`.

In a normal install, the Capability Host holds both the Full Disk Access needed
to find the audio and the Speech Recognition grant. Direct mode needs both on
the calling process. See [notesctl-transcribe](transcribe-helper.md).

### Export

- The default export is JSON: `{format,count,notes}`.
- `--export-format markdown` prints Markdown; with `--json` it is wrapped as
  `{format,count,markdown}`. With `--output`, the file is written and `--json`
  returns `{format,count,output}`.
- `--no-header` leaves out the ID, folder, and date lines that Markdown export
  puts under each title. Use it for a file you mean to import again; otherwise
  those lines become text in the new note.
- A folder Markdown or HTML export is one document holding several notes. Its
  `---` or template separators are presentation, not note boundaries:
  `import-markdown` imports the whole file as one note.
- HTML keeps decoded tables as `<table>` elements and places attachment
  markers, link cards, and generated drawing SVGs in body order. A drawing
  falls back to its Notes preview when vector rendering is unavailable. An
  attachment with no usable file gets a visible "unavailable" marker, never a
  bare `[attachment]` or a source path. Attachments without a known body
  position are appended in creation order.
- Embedded HTML is one standalone file with each available asset up to 10 MiB
  inlined as a data URL. `--no-embed-assets` (HTML with `--output` only) copies
  assets into `<output-stem>.assets` and uses relative URLs; `--assets-dir`
  changes that directory. No `file:` URL, Notes-library path, or capability
  path is ever written. The page carries a content security policy that
  blocks scripts, only a real PDF is shown in a frame, and other embedded
  files download instead of opening.
- In a normal install, `--output` and the asset folder are create-only and
  never replace a file; see
  [Files and the Capability Host](#files-and-the-capability-host). Export is
  not a Notes backup.
- A JSON export too large to return fails with `broker_output_too_large`.
  Export less with `--limit` or `--note`, or write Markdown or HTML to
  `--output`.
- `--template NAME` uses a saved Markdown template and `--template-file PATH`
  (or `-` for stdin) uses portable template JSON. They are mutually exclusive
  and imply Markdown. Templates cannot use JSON or HTML output or
  `--no-embed-assets`; `--json` still works. `--assets-dir` sets the template
  asset directory: `<output-stem>.assets` by default, and required when
  templated Markdown goes to standard output and generated drawings must be
  saved. With `--output --json`, the result has absolute `output`, `assets`,
  `warnings`, `count`, and `template` but no inline `markdown`; without an
  output file, JSON includes `markdown`. Plain mode prints non-fatal warnings
  to stderr.

## Markdown export templates

```bash
notesctl template list --json
notesctl template show standard-markdown --json
notesctl template validate --file template.json --json
notesctl template save editorial --file template.json --force --json
notesctl template delete editorial --json
notesctl template editor --template editorial
notesctl template editor --tailnet --tailnet-port 9500
notesctl template editor --service-url --json
```

- `standard-markdown` is built in. You can show, validate, export with, or edit
  it, but not save over or delete it. `template list` shows only saved
  templates.
- Saved templates live in `~/Library/Application Support/NotesCTL/templates`
  (`NOTESCTL_TEMPLATE_DIR` overrides). Names must match
  `[a-z0-9][a-z0-9_-]{0,63}`, a template is at most 256 KiB, and saving over an
  existing name needs `--force`.
- `template validate` takes a saved name or `--file` (a path, `-`, or piped
  JSON), not both. Validation and export arguments are checked before the
  Notes database opens.
- `template show` prints the portable stored JSON. A partial template extends
  `standard-markdown`; it is expanded only to validate, preview, and render.
- `template editor` runs a temporary visual editor on `127.0.0.1`, opens a
  browser, and stops after 1,800 idle seconds. `--port 0` picks a free port,
  `--no-open` prints the URL instead, and `--idle-timeout 0` never stops. The
  editor previews a built-in sample and writes only the template library; it
  never opens or changes Notes.
- `--tailnet` also publishes that run to your tailnet over HTTPS and removes
  the route when it exits. It uses the `tailnet.editor-port` preference unless
  `--tailnet-port` overrides it, requires a signed-in Tailscale, and refuses a
  port another service already uses. `--tailnet-port` without `--tailnet` is
  rejected.
- `--service-url` prints the always-on editor service's tokenized URL only when
  the service is enabled, its LaunchAgent is loaded, the local health check
  passes, its route is published, and a tailnet address exists. It starts and
  repairs nothing, and fails on any stopped, half-published, or stale state.
  With `--template NAME`, the URL opens that saved template. The URL is a
  credential; nothing else prints it.
- On an HTTPS tailnet page, a successful load remembers the access key in that
  browser. Another browser or device needs a fresh URL from
  `notesctl template editor --service-url`.
- The editor's Image URL rich-link mapping can turn HTTP(S) links with common
  image extensions into `![alt](url)`, and can use an immediately following
  all-italic paragraph as the alt text. Other rich links and italic text stay
  unchanged.

The schema, all 39 rules, image and caption behavior, galleries, assets, the
editor's interface, security, request limits, and API, warnings, and the
maintainer harness are in [Markdown templates](markdown-templates.md).

## Setup

```bash
notesctl doctor --json
notesctl capabilities --json
notesctl onboard
notesctl permissions full-disk-access
notesctl permissions status --json
notesctl permissions restart-host --json
notesctl config list --json
notesctl config set tailnet.auto-serve true --json
notesctl config unset tailnet.editor-port --json
notesctl config status --json
notesctl mcp install
notesctl mcp status --json
```

### `doctor`

`notesctl doctor` checks setup without reading note contents. The exit code
and top-level `status` cover only the database schema. For example, the
schema can be valid even when the Capability Host is offline.

| Report | Terminal | JSON | MCP tool |
| --- | --- | --- | --- |
| Summary | `notesctl doctor` | `notesctl doctor --json` | `notesctl_doctor` with no arguments |
| Full | `notesctl doctor --verbose` | `notesctl doctor --verbose --json` | `notesctl_doctor` with `{"verbose":true}` |

The summary shows whether reads work (`capabilityHost.ready`), whether
setup is complete (`capabilityHost.fullReady`), and one repair hint
(`capabilityHost.hint`) if needed. Under `capabilityHost.permissions`,
`fullDiskAccess`, `automation`, and `speechRecognition` are true for a grant,
false for no grant, and null when the host can't check. For example, Notes
must be running to check Automation.

The full JSON report (`--verbose --json`) includes raw permission states and
the following details.

- The expected contract is Capability Host protocol 5, public protocol 2 with
  all 11 bridge actions, and private protocol 21 with all 29 private actions.
  When one is stale, rerun `./install.sh` from the NotesCTL folder.
- `helpers.bridge` and `helpers.private` each have `ready` and a `protocol`
  object with `ok`, `reachable`, `compatible`, `version`, `expected`,
  `supportedActions`, and an optional `error`. Bridge readiness means the full
  public handshake passed. Private readiness also needs the live capability
  probe to pass. `supportedActionsScope: "protocol"` means `supportedActions`
  lists the helper's protocol vocabulary, not current-OS feature availability.
- `capabilityHost.ready` needs the host's private socket, protocol 5, and a
  readable, valid Notes schema. `capabilityHost.fullReady` also needs the
  private helper, the bridge, Full Disk Access, Notes Automation, and Speech
  Recognition.
- `store.directReadable` reports the caller's own access to the store.
  `store.viaCapabilityHost` reports whether this one probe went through the
  host; each protected command routes on its own.
- When the host answers but its `permissions.fullDiskAccess` is not
  `authorized`, `capabilityHost.hint` gives the steps to add the host and says
  to run `notesctl permissions restart-host`. The verbose text report prints
  `Capability Host Full Disk Access: <value>` with the hint. If access still
  reads as denied, turn NotesCTL Capability Host off and on in Full Disk
  Access first.
- When access works, `permissions.fullDiskAccessScope` (and
  `capabilityHost.fullDiskAccessScope` in the summary) is `folders` for a
  macOS 27.3 Choose Folders grant and `full` for Full Disk Access. The summary
  prints it as `Notes data: Choose Folders (Notes folder)` or
  `Notes data: Full Disk Access`. If Notes' app folder is missing, the method
  can't be told: the field is left out and the summary prints `Notes data: yes`. See
  [Access to Apple Notes' data](install.md#access-to-apple-notes-data).
- `linkService.available` reports the Link Service that opens `notesctl://`
  links. `capabilityHost.commandScope.partialCommands.paper` reports local
  SVG analysis separately from hosted Paper reads and authoring.
- `helperBuild` appears only when the installed PaperKit build report passes
  validation; `helpers.paperkitDecode` and `helpers.paperkitCreate` each carry
  `build.reason` and `hint`. A null `helperBuild` means no validated report
  exists, not a known cause: rerun `./install.sh`.
- `preferences` lists every preference's effective value.
  `templateEditorService` reports `available`, `active`, `origin`,
  `httpsPort`, `loopbackPort`, `published`, `localEditorReady`, `tailscale`,
  and `launchAgent`. `resilientLinks` reports the paragraph-link services.

### Feature matrix

`capabilities --json` and `doctor --verbose --json` both report `runtimeOS` and a
`features` object with nine features: `coreDeepWrites`, `paragraphLinks`,
`paperRasterRead`, `nativeTags`, `smartFolders`, `sectionLinkChips`,
`paperVectorDecode`, `paperSVGAnalysis`, and `paperAuthoring`.

Each feature reports `available`, `osSupported`, `minimumMacOSVersion`,
`requiredHelpers`, `missingHelpers`, `requiredActions`, `missingActions`, and
`reason`. `reason` is `null` when the feature is available; otherwise it is the
first machine code that applies: `unsupported_platform`, `unknown_os_version`,
`requires_macos_27`, `helper_not_installed`, `unsupported_helper_action`,
`private_context_unavailable`, or `private_api_unavailable`.

Decide with the feature's `available` value, never with an action name or a
helper file alone. `nativeTags` and `smartFolders` need their live private
selector and entity probes on both Tahoe and Golden Gate; the protocol action
list is not such a probe. Missing Golden Gate-only helpers do not fail the
Tahoe core. Verbose hosted doctor output repeats the matrix under
`capabilityHost.privateCapabilities.features`.

`capabilities` probes the private helper inside the Capability Host, checks the
private contract before it opens the protected Notes context, and exits
non-zero when deep writes are unavailable on the route the caller will use.

### Permissions

- `permissions full-disk-access` and `onboard` open the native setup window.
  Add the Capability Host app to Full Disk Access (on macOS 27.3 and later,
  Choose Folders with only the Notes folder is enough) and allow its Notes
  Automation and Speech Recognition prompts; `onboard` then offers to connect
  your AI apps. Hermes, Codex, Claude, Python, and other local agents
  need no grants of their own.
- `permissions status` is a read-only check.
- `permissions restart-host` restarts the Capability Host's LaunchAgent and
  reports its fresh permissions. macOS applies a Full Disk Access change only
  to a newly started host, so run it after you grant or change access. Plain
  output prints
  `Capability Host restarted: fullDiskAccess=…, automation=…, speechRecognition=…`.
  JSON returns `status`, `restarted`, the three permission values, and
  `fullDiskAccessScope` when access works, or
  `status: "error"` with `error`. It runs in the calling process and exits
  non-zero on failure. The setup window's **Check Again** button runs it before re-checking.

### Preferences

- `config list`, `config get`, and `config status` only read. `config status`
  reports both tailnet services and never prints a token.
- `config set` and `config unset` write
  `~/Library/Application Support/NotesCTL/preferences.json` (mode `0600`). A
  `tailnet.*` preference is then applied, even when its value did not change,
  so setting it again retries. Other preferences never start or stop a
  service. When another NotesCTL installation runs the editor, such as the
  installed copy while a checkout uses its own paths, turning the preference
  off leaves that editor, its route, and its marker alone and reports
  `applied.editor.status: "unchanged"`. An unknown name fails with `unknown_preference` and a bad value
  with `invalid_preference`, before anything is written.
- Applying means starting or stopping the background services and their
  Tailscale Serve routes. The exit code stays 0 even when that step fails, so
  read `applied.status` in the JSON result and confirm with `config status`.

| Preference | Default | Effect |
| --- | --- | --- |
| `tailnet.auto-serve` | `false` | Runs the template editor as a LaunchAgent on `127.0.0.1:9393`, publishes it through Tailscale Serve on `tailnet.editor-port`, and starts the paragraph-link resolver when its own prerequisites are met. Funnel is never used. Turning it off stops the editor and removes its route, but leaves the resolver to `paragraph-link setup` and `paragraph-link disable`. |
| `tailnet.editor-port` | `9392` | Tailnet HTTPS port for the editor. Changing it withdraws the old route before publishing the new one, and makes a new editor token. Port 443 is refused, because other tailnet apps share it, and so is the port of the [MCP endpoint](mcp.md#another-port). |
| `mcp.run-writes` | `false` | Lets `notesctl_run` execute write commands, within the limits in [Local MCP](mcp.md#notesctl_run). Dedicated write tools keep their own preview-then-apply contracts. |
| `mcp.rich-links` | `false` | Lets MCP tools write rich link cards, which make this Mac download the page. Off, link blocks from AI apps are plain links. |
| `mcp.widget` | `full` | How AI apps show each MCP tool result. `compact` shows one line and keeps the full widget for previews; `off` shows no widget. Tools return the same results either way. Restart the AI app after a change. See [Local MCP](mcp.md#shrink-or-hide-the-widget). |
| `mcp.installed-clients` | | Records the AI apps NotesCTL last connected as an MCP server. |
| `mcp.attach-roots` | `~/Desktop`, `~/Documents`, `~/Downloads` | Folders whose files the MCP attachment tools may read by path (`mac_path`). Takes a JSON array or a comma-separated list. See [Local MCP](mcp.md#attachments). |

### Local MCP server

MCP (Model Context Protocol) is the standard that AI apps such as Claude Code,
Claude Desktop, Codex, Grok Build, and Antigravity use to call local tools. `notesctl mcp`
connects NotesCTL to those apps and runs the server they talk to. It runs in
the caller's own process, never through the Capability Host. With no action,
`notesctl mcp` shows `status`. Its nine actions:

| Action | What it does |
| --- | --- |
| `serve [--client ID] [--verbose] [--isolate] [--http]` | Runs the MCP server on stdin and stdout. Apps launch it themselves. |
| `probe [--json] [--isolate]` | Runs `initialize`, `tools/list`, and one `notesctl_folders` call in-process and reports timing. |
| `tools [--json]` | Prints the tool catalog. |
| `install [CLIENT ...] [--client NAME] [--all \| --detected] [--yes] [--dry-run] [--json] [--path FILE --root-key KEY] [--write-config] [--restart-claude] [--port N] [--https-port PORT]` | Connects Claude Code, Claude Desktop, Codex, Grok Build, Antigravity, or another known client. |
| `uninstall [CLIENT ...] [--client NAME] [--all \| --detected] [--yes] [--dry-run] [--json]` | Removes the server from client configs. `remove` does the same. |
| `token [--rotate] [--json]` | Prints the Tailscale endpoint's token, or replaces it and restarts the endpoint. |
| `status [--json]` | Shows which apps have NotesCTL configured, flags a launcher path that no longer matches the installed `notesctl`, and says when NotesCTL is turned off in Antigravity. |
| `doctor [--fix] [--dry-run] [--json]` | Handshakes every configured server; `--fix` rewrites stale launcher paths. |
| `config [--for CLIENT] [--format json\|toml] [--copy] [--json]` | Prints a config snippet for `vscode`, `zed`, `windsurf`, `gemini`, `lmstudio`, `xcode`, `opencode`, `cline`, `grok`, or a `generic` stdio client. `gemini` is Gemini CLI, not the [Gemini app for Mac](mcp.md#gemini-app-for-mac). `--for tailscale` prints the commands and token for your other devices. |

- `serve`, run by hand in a terminal, prints a banner on stderr (that it is
  waiting, how to connect an app, how to paste a request), then traces each
  request (`request 1 ping`, `done 1 ping: ok in 0.001s`) and reports when
  stdin closes. Ctrl-C stops it with exit code 130. `--verbose` or
  `NOTESCTL_MCP_DEBUG=1` prints the same trace into an app's server log. Tools
  run in-process unless `--isolate` gives each call its own subprocess.
  `--http` serves Streamable HTTP on loopback from `mcp-http.json`; the
  Tailscale LaunchAgent uses it. `--json` is accepted and ignored.
- `install` and `uninstall` take app names by position or with `--client`, which
  can repeat: `install codex` and `install --client codex` are the same.
- `install` adds the Claude Code plugin with `claude plugin` (or, for a
  NotesCTL installed in a custom location, a plain server with
  `claude mcp add`), uses `codex mcp add` when that CLI exists, and opens the
  install link of Grok Build (previously Cursor). `--write-config` edits
  `~/.cursor/mcp.json`, the file Grok Build reads, instead of opening that
  link. `--restart-claude` quits and reopens Claude Desktop.
  `--path FILE --root-key KEY` merges a snippet into any other config file.
- `install tailscale` serves the tools to your other devices over Tailscale:
  a token, a LaunchAgent on loopback port `--port` (default 7363), and a Serve
  mount at `/notesctl`. `uninstall tailscale` stops that and keeps the token.
  `--https-port` is the port your other devices use, from 1 to 65535. Without
  it, NotesCTL keeps the port in use, or 443 the first time.
- `install codex-plugin` adds the NotesCTL workspace plugin to the ChatGPT app
  for Mac and removes a plain `codex` entry that runs the same `notesctl`.
  `uninstall codex-plugin` removes it. `status --json` reports it under
  `codexPlugin`. See [NotesCTL in ChatGPT](codex-plugin.md).

Every config uses the absolute path of the installed `notesctl` launcher,
because GUI apps start servers with a minimal `PATH`. The server exposes 37
`notesctl_*` tools, including the `notesctl_run` escape hatch. See
[Local MCP server](mcp.md) for the protocol, the tool contract, the
preview-then-apply rule, and the widget. `notesctl config set mcp.widget compact`
shrinks that widget to one line, and `off` hides it.

### Tab completion

`notesctl completion [zsh|bash|fish]` prints a script for that shell, or for
zsh when you name none. It completes commands, flags and their choices, folder
names, note IDs, templates, preferences, the values of `mcp.widget`, and the
apps `mcp` knows.

| Shell | How to turn it on |
| --- | --- |
| zsh | Add `source <(notesctl completion zsh)` to `~/.zshrc`, after the line that runs `compinit`. If there is none, add `autoload -Uz compinit && compinit` first. |
| bash | Add `eval "$(notesctl completion bash)"` to `~/.bash_profile`. It works with the bash 3.2 in macOS. |
| fish | Run `notesctl completion fish > ~/.config/fish/completions/notesctl.fish`. |

Then open a new Terminal window. The script also covers the short names that
belong to NotesCTL. On each Tab it asks the installed `notesctl`, so you don't
load it again after an update. Note IDs come with the note's title in zsh and
fish. They cover the 50 most recent notes.

Completion only reads. When NotesCTL can't answer, for example because it has no
access to Notes, Tab offers nothing and prints no error. `--json` returns
`status`, `shell`, and `script`.

## Native automation commands

These commands are documented in full in
[Native automation workflows](automation-workflows.md):

| Command | What it does |
| --- | --- |
| `selection` | Reads the notes selected in Notes.app |
| `default-location` | Reads Notes' default account and folder |
| `reveal` | Shows an exact note, folder, account, or attachment in Notes.app |
| `sync-status` | Reads local cloud counters without starting a sync. `--note` and `--receipt` report [one note or one write](#sync-status-for-one-note) |
| `notesctl fetch-attachment NOTE_UUID ATTACHMENT_IDENTIFIER` | Returns one attachment's original bytes, size-limited, as base64 with a SHA-256 hash |
| `batch` | Plans and applies native moves and deletes for up to 100 notes, each with its own outcome |

### Sync status for one note

`sync-status` alone counts what waits for upload in the whole library, as
[Native automation workflows](automation-workflows.md#search-coverage-and-sync-observations)
describes. With `--note` or `--receipt`, it reports whether one note, or one
guarded deep write, has reached iCloud as far as this Mac can see.

```bash
notesctl sync-status --note <NOTE_UUID> --json
notesctl sync-status --receipt <syncReceipt> --json
notesctl sync-status --receipt <syncReceipt> --wait 20 --json
```

| Option | Meaning |
| --- | --- |
| `--note NOTE` | One note, by numeric ID or UUID, including a note in Recently Deleted |
| `--receipt RECEIPT` | One write, by the `syncReceipt` it returned |
| `--wait SECONDS` | Keep checking for up to 30 seconds while the state is `pending`. Needs `--note` or `--receipt` |

**Receipts.** `compose` (append and prepend), `edit`, and `--private`
`import-markdown --append-to`, `move`, and `delete` add `syncReceipt` to their
result when they run with `--if-revision` and save a change. Text output
prints it under the status line. The receipt is an opaque string. It holds the
note's UUID, the local version after the write, a digest of the server
revision before the write, and a digest of the note's content after it.
NotesCTL stores nothing, so keep the string if you want to check later, and
check it on the Mac that made the write.

A result has no `syncReceipt` when the write changed nothing, ran with
`--unguarded`, or was part of a `batch`, or when NotesCTL couldn't read the
sync fields or decode the note. A missing receipt never fails the write. For
those writes, and for one-step writes such as `check` or `add-tag`, use
`--note`.

**States.** Every report has one `state`, a machine-readable `reason`, and a
`message` for people.

| `state` | Meaning |
| --- | --- |
| `saved_locally` | The note is saved on this Mac and will not be uploaded, because its account, such as On My Mac, does not sync with iCloud |
| `pending` | The change is saved on this Mac and waits for Notes.app to upload it |
| `upload_observed` | This Mac recorded that iCloud has the note, or the write in the receipt |
| `unknown` | This Mac can't tell. `reason` says why |

`upload_observed` comes from what Notes stored on this Mac. It does not mean
that another device, or another person in a shared note, has the change. To
know that, read the note on that device.

| `reason` | `state` | When |
| --- | --- | --- |
| `local_account` | `saved_locally` | The note's account is not an iCloud account |
| `awaiting_upload` | `pending` | The uploaded version is below `targetVersion` |
| `awaiting_attachments` | `pending` | The note is uploaded, but an attachment, its file, a table, or a tag in it is not |
| `no_pending_changes` | `upload_observed` | `--note`: nothing waits for upload and this Mac holds a server record that iCloud knows |
| `server_revision_changed` | `upload_observed` | `--receipt`: the uploaded version reached the receipt's, iCloud knows the record, the server revision differs from the one before the write, and the content still matches |
| `unsupported_schema` | `unknown` | This Notes database lacks a sync field NotesCTL reads |
| `unreadable_store` | `unknown` | Reading the sync fields failed |
| `no_cloud_state` | `unknown` | The note has no readable account or counters |
| `download_incomplete` | `unknown` | Notes.app has not finished downloading the note |
| `not_known_to_server` | `unknown` | Nothing waits for upload, but no server record shows that iCloud has the note |
| `unreadable_server_record` | `unknown` | The stored server record has an unexpected format |
| `note_not_found` | `unknown` | `--receipt`: the note is gone from this Mac |
| `version_went_back` | `unknown` | `--receipt`: the local version is below the receipt's, as with a receipt from another Mac |
| `content_unreadable` | `unknown` | `--receipt`: the note is locked or its content can't be decoded |
| `content_changed` | `unknown` | `--receipt`: the content or folder changed after the write |
| `server_revision_unchanged` | `unknown` | `--receipt`: the counters say uploaded, but the server revision is the one from before the write |

**Later edits.** `content_changed` covers any later change to the note, your
own next write included. If you write twice to one note, check the newer
receipt. The content digest covers the folder, the text and its formatting,
checklist states, links, tags, which attachments the note holds, and table
cells. It leaves out paragraph IDs, dates, the pin, and the bytes inside
images, files, and drawings. A counter that moves without a content change is
not a conflict.

**Shared notes.** `shared` says whether the note is shared, on its own or
through its folder. `shareDirty` is a separate flag Notes sets on a shared
note's sharing details. Notes doesn't use it to decide whether to upload the
content, and it can stay set for months, so it doesn't change `state`. When it
is set, `warnings` says so. While Notes.app is open, a deep write to a shared
note reports `pushState: "stranded"`, so its receipt can stay `pending` until
Notes.app restarts.

**Waiting.** `--wait` checks twice a second and returns as soon as the state
is anything but `pending`. If the state is still `pending` at the end,
`timedOut` is `true` and the command still exits 0. An upload usually takes 5
to 15 seconds while Notes.app is open. The wait only reads. It never opens or
restarts Notes.app, so a change made while Notes.app is closed stays
`pending`. The Capability Host runs one command at a time, and other NotesCTL
commands wait until this one ends, even if you stop the command that is
waiting. To wait longer than 30 seconds, call again.

**Fields.**

```json
{
  "status": "ok",
  "scope": "receipt",
  "identifier": "6F7D3BE8-10B0-4855-A0D0-B229B503E44E",
  "state": "upload_observed",
  "reason": "server_revision_changed",
  "message": "This Mac recorded that iCloud accepted this version, and the note's content is unchanged since the write.",
  "localVersion": 5,
  "uploadedVersion": 5,
  "targetVersion": 5,
  "serverRevisionDigest": "sha256:9730eed8ae0a0a7b28357c30f17551aa0b0c12365b02537d51dd15679801a03b",
  "pendingAttachments": 0,
  "shared": false,
  "shareDirty": false,
  "serverRevisionBeforeDigest": "sha256:0158173b53c817baf66518125e5dfe17997fb3b0b62058fa39e24cd150b5fb59",
  "contentDigest": "sha256:0c112bd2733379af8a01acfe66e8025f22da6aedeef747d097145c214385bca9",
  "contentMatches": true,
  "warnings": [],
  "waitedSeconds": 6.5,
  "timedOut": false
}
```

- `scope` is `note` or `receipt`.
- `localVersion` and `uploadedVersion` are the note's counters on this Mac.
  Both are 0 for a note that came from another device and was never changed
  here. `targetVersion` is the receipt's version, or `localVersion` for
  `--note`.
- `serverRevisionDigest` is a SHA-256 digest of the revision iCloud gave the
  record, or `null` when this Mac has no record that iCloud knows.
- `pendingAttachments` counts the note's attachments and inline items, such
  as tags, that wait for upload.
- Only `--receipt` returns `serverRevisionBeforeDigest` (`null` if the note
  had never been uploaded), `contentDigest`, and `contentMatches`.
- A field NotesCTL couldn't read is `null`.

The report and the receipt hold digests only, never note text or the stored
server record. Every state exits 0. A `--note` that matches no note fails with
`notes_store_error`, and a malformed receipt with `invalid_request`.

## Write (public, via notesctl-bridge)

Public writes drive Notes.app through AppleScript in the compiled
`notesctl-bridge` helper. In a normal install, the Capability Host holds the
Notes Automation grant and shows any first-use prompt; direct mode uses the
calling process's grant. See the [bridge contract](bridge-contract.md) for
every action.

```bash
notesctl create --title "Draft" --body "Body" --folder "Projects" --json
notesctl append --id "<automation-id>" --text "More" --dry-run --json
notesctl append --id "<automation-id>" --text "More" --if-revision "<revisionBefore>" --json
notesctl prepend --id "<automation-id>" --text "Top line" --dry-run --json
notesctl import-markdown --file notes.md --title "Imported" --folder "Projects" --json
notesctl import-markdown --file notes.md --append-to "<automation-id>" --dry-run --json
notesctl move "<automation-id>" --folder "Archive" --dry-run --json
notesctl delete "<automation-id>" --dry-run --json
notesctl mkfolder "Projects" --account "iCloud" --json
```

Apply `prepend`, `import-markdown --append-to`, `move`, and `delete` like
`append`: repeat the command with `--if-revision "<revisionBefore>"` in place
of `--dry-run`.

Public commands name notes by their Automation ID: the opaque AppleScript `id`
that `create` returns as `automationId`, not the Notes UUID. `move`, `delete`,
`append --id`, `prepend --id`, and `import-markdown --append-to` take it.

#### What public append refuses

`append`, `prepend`, and public `import-markdown --append-to` or
`--append-title` make Notes.app rebuild the whole note from simplified HTML.
Before the dry run and before the write, `--unguarded` included, NotesCTL reads
the stored note and stops with `unsupported_note` if it holds:

- checklists, tags, mentions, note links, dividers, or attachments (tables,
  images, files, link cards, drawings);
- native Title, Heading, Subheading, or monospaced text, block quotes,
  highlights, superscript, or subscript;
- nested lists, numbered lists that don't start at 1, or aligned paragraphs;
- a line break inside a paragraph next to formatted text, a list item that ends
  in formatted text, or special spaces and invisible characters;
- a semicolon right after a quote, `&`, `<`, or `>`, as in `"hi";`;
- anything NotesCTL can't read or doesn't recognize.

The message names what it found and prints the `compose --mode append` or
`prepend` command that keeps it. The note is not changed. Plain paragraphs,
bold, italic, underline, strikethrough, colors, web links, and simple lists
survive. Every paragraph gets a new identity, so section and paragraph links
into the note stop working. If Notes.app still holds unsaved changes to the
note, the command returns `revision_conflict`; wait a few seconds and plan
again.

#### Rules for each command

- **Review.** `append`, `prepend`, `import-markdown --append-to` or
  `--append-title`, `move`, and `delete` run with `--dry-run` first, then again
  with `--if-revision <revisionBefore>`. A reviewed write needs the exact
  Automation ID, so title targeting (`--title`, `--append-title`) requires
  `--unguarded`, which skips the check and prints a warning. Plain output
  prints `revisionBefore` under the plan.
- **`create`** takes a title, body, optional folder name, and timeout. It sets
  no tags, pins, attachments, tables, checklists, locks, rich formatting, or
  smart-folder membership. `--folder` is a case-sensitive name that must match
  exactly one folder across all accounts; no match or several returns
  `invalid_request` and creates nothing. Without `--folder`, Notes uses the
  default account's default folder. Public `import-markdown` creation and
  unguarded `move` use the same folder rule. Blank lines, tabs, and repeated or
  leading spaces in `--body` are kept; one final newline is dropped.
- **`append`** targets `--id` or `--title` (the first note with that title).
  It is public-only and rejects `--private`; use `compose --mode append` for a
  structured private append.
- **`prepend`** inserts text below the title, targeting `--id` or the first
  `--title` match. It is public-only and rejects `--private`; use
  `compose --mode prepend` for a structured private prepend. The bridge escapes
  the text once and adds it as its own paragraph after the title block. Prefer
  `--id` when titles repeat.
- **`delete`** is recoverable. The bridge moves the note into the
  `Recently Deleted` folder of the note's own account, and refuses when that
  account has no such folder or several. It does not use AppleScript's
  `delete` command, which on macOS 27 Golden Gate can report success without
  moving the note.
- **`mkfolder --parent`** is not available publicly; the error points you to
  `--private`.
- **Timeouts.** Every public write takes `--timeout` (1–120 seconds, default
  12). On `create`, `import-markdown`, `move`, `delete`, and `mkfolder`, which
  also have a private route, the same flag applies with `--private`, where the
  default is 30 seconds; the public default stays 12 seconds. A timeout is
  indeterminate: look for the intended change before you retry so a completed
  write is not duplicated.

### `import-markdown`

- Reads exactly one source: `--file`, `--text`, or piped stdin, under the
  [input file rules](#files-and-the-capability-host). The normalized
  private-helper request has its own 8 MiB cap. Input errors use
  `code: "invalid_request"`.
- Create always makes a new note; it never updates a note with the same title.
  Without `--title`, the note is titled `Imported note`.
  Both routes drop the first line only when it is exactly `# <title>`
  (case- and whitespace-sensitive), because the title is created separately.
  Append keeps the whole Markdown, including a leading heading.
- Every blank line in the Markdown becomes a blank line in the note, and create
  puts one under the title. The exception is a blank line inside a list, which
  would restart its numbering. As in CommonMark, another marker (`*` after `-`,
  `1)` after `1.`) starts another list, so a blank line there stays.
- The whole file becomes one note. `---` and template separators in a folder
  export are never treated as note boundaries.
- **Public route.** Markdown becomes a small HTML subset (headings, bold,
  italic, strikethrough, inline code, links, nested bulleted and numbered
  lists, tables, checklist rows, block quotes, and paragraphs) sent through
  `create_note_html` or `append_html`. A fenced code block stays literal: its
  lines are escaped into one `<pre>` and never read as headings, lists, or
  emphasis. An image (`![alt](url)`) becomes a link labeled with its alt text,
  because Notes should not fetch remote images. Task items become ordinary
  list rows with visible `☐` and `☑` characters; AppleScript cannot create
  native checklist state. Public append takes an Automation ID
  (`--append-to`) or the first title match (`--append-title`).
- **Private route** (`--private`). NotesShared writes native rich text, and
  task items become native checklist paragraphs with their checked state.
  Create returns `status: "created"`, `created: true`, and the new Notes UUID.
  Append requires `--private --append-to <note-uuid>` (no title lookup) and
  returns `status: "updated"`, `created: false`. Heading levels mirror Markdown
  export: `#` in the body becomes Title style, `##` becomes Heading, and `###`
  through `######` become Subheading. On macOS 27 `---` becomes a
  divider; on macOS 26, whose Notes has none, it is a line of `⸻`. A numbered
  list keeps its first number. `<u>`, `<sup>`, `<sub>`, `<mark>`, and `==text==` become
  formatting; a highlight is purple, because the marks have no color. `==`
  opens before a word and closes after one, so `a == b` stays text, and so does
  code such as `a==1&&b==2`. To keep other marks as text, write `\=\=` or `\<u>`.
  Appended content starts in its own paragraph. `--append-title` is public-only
  and rejected with `--private`.
- **What Notes can't hold.** `warnings` in the result names it: images (each
  becomes its description, as a link when the address allows it), table column
  alignment, and, on the public route, native checklists, highlights,
  superscript, subscript, and a list's first number. `--private` also
  leaves out empty rows at the end of a table, without a warning.

#### Line breaks

A Markdown hard break inside a paragraph, two or more spaces or a backslash at
the end of a line, becomes a line break inside the same paragraph in Notes.
That is the break Shift-Return makes, stored as U+2028. `show --markdown` and
Markdown export write it as a hard break, so it survives export and import.

`--line-breaks` chooses what a plain single newline inside a paragraph becomes:

| Value | Result in Notes |
| --- | --- |
| `space` | The lines join with a space, as in CommonMark |
| `soft` | A line break inside the same paragraph, like a hard break |
| `paragraph` | Each line starts a new paragraph, with no blank line between them |

```bash
notesctl --private import-markdown --file poem.md --title "Poem" --line-breaks soft --json
```

Without `--line-breaks`, the two routes differ. `--private` uses `space`, and
the public route uses `paragraph`. Pass the flag to get the same result on both.

- Hard breaks work the same with every value, `paragraph` included.
- The flag applies when you create a note and when you append with
  `--append-to` or `--append-title`.
- Block quotes follow the same rules as paragraphs. Blank lines between
  paragraphs stay as they are.
- Code blocks and tables don't change. Inside a list item, a plain newline
  always joins the lines with a space. A hard break there stays inside the
  item. On the public route, only the two-space form does that, and the next
  line must be indented.
- An escaped backslash (`\\`) at the end of a line is text. A hard break on the
  last line of a paragraph is not a break, so a backslash there stays as text.
- `--private` drops a line break inside the text of a link.
- Export doesn't escape Markdown typed in a note. A line after a break that
  starts like a list item, heading, or quote, such as `- milk`, comes back as
  that. Two breaks in a row come back as two paragraphs.
- Notes.app keeps these line breaks on the public route. If one sits right
  before or after formatted text, such as a bold word or a link, a later
  public append to that note is [refused](#what-public-append-refuses). Use
  `--private import-markdown --append-to` or `compose --mode append` then.

### Sync commands

`sync-nudge` prompts ordinary sync by creating and deleting a throwaway note.
It uses the bridge's `create_note` and `delete_note` and has no action of its
own.

1. It creates a note titled `sync-nudge <32-hex>` in the default folder. A
   create response without an Automation ID is refused, because the cleanup
   could not be targeted.
2. It waits `--wait` seconds, then always attempts the public delete.
3. It polls the read path for that exact title in Recently Deleted; only that
   sighting sets `cleanup.trashVerified: true`.
4. If exactly one active note with that title remains and the private helper
   is ready, it calls private `delete_note` with that note's UUID, which makes
   the same recoverable trash move. Several title matches fail without a
   private call. It never purges a note permanently.

```json
{
  "status": "nudged",
  "created": "<automation-id>",
  "cleanup": {
    "state": "trashed",
    "trashVerified": true,
    "trashMethod": "public",
    "identifier": "<note-uuid>",
    "privateFallbackAttempted": false
  },
  "warnings": []
}
```

`cleanup.state` is `trashed`, `active`, `not_found`, `ambiguous`, or
`unverified`. `trashMethod` is `public` or `privateFallback` when
`trashVerified` is true, otherwise `null`. `identifier` is the Notes UUID when
the read path found one. Every state other than `trashed`, and every helper or
Automation error, adds a warning. The nudge verifies neither upload nor
download.

`sync-push` starts Notes.app's launch-time full-sync sweep instead, without
creating a note. It quits Notes.app normally if it is running and relaunches
it (or just launches it), so run it only with the user's permission.

- Success returns `status: "scheduled"`, `sweepStarted: true`,
  `uploadVerified: false`, `notesWasRunning`, `notesRestarted`, and `warnings`.
  It proves the sweep started, not that anything uploaded; check the change on
  another device.
- `--verify-folder IDENTIFIER` (repeatable; identifiers from `folders --json`)
  checks that Notes.app adopts a helper-written folder after the relaunch.
  Each identifier is looked up before Notes.app is touched; an unknown or
  inactive one returns `invalid_request` and exits 1 without quitting Notes.
  After the relaunch, the command asks Notes.app every 0.5 seconds, up to
  `--timeout`, for a folder with that exact name in that account (and under its
  parent, by name, for a nested folder). JSON adds `folderVerification`, one
  `{identifier, name, account, parent, saved: true, adoptedByNotes, parentVerified: null|bool, uploadVerified: false}`
  per folder. If any folder is not adopted in time, `status` is
  `"verification_failed"`, `warnings` names it, and the command exits 1.

Every deep write that saves a change returns `pushState`, except
`paragraph-link`, which can save a paragraph's UUID. `"queued"` means
Notes.app was open and was asked to upload the change now, or was closed and
uploads it at its next launch. `"stranded"` means Notes.app was open and was not
asked, as with folder changes and shared or locked notes: the change waits until
Notes.app changes the same note or folder, or restarts. Use `sync-push` only
with explicit permission to relaunch Notes. `"unknown"` means nothing was saved.
No value proves an upload. To check one write afterwards, pass its
`syncReceipt` to [`sync-status --receipt`](#sync-status-for-one-note). See
[Sync scheduling](private-helper.md#sync-scheduling).

## Deep write (via notesctl-private; most commands require --private)

Deep writes go through the compiled `notesctl-private` helper, which calls
Apple's private `NotesShared.framework` directly. Each session starts with a
protocol-version-21 handshake, and the helper runs only its fixed list of 29
actions. A deep write reaches the Capability Host in one request. The helper
needs access to Notes' data (Full Disk Access, or on macOS 27.3 a Choose
Folders grant for the Notes folder) to open the Notes database. In a normal
install it runs inside the Capability Host, so the calling agent needs no
grant; direct mode needs that access on the caller. Check the route with
`notesctl capabilities`. The [private helper contract](private-helper.md)
documents every action.

On the deep path, commands name notes by Notes UUID, never by Automation ID.
Folder selectors accept an exact stable identifier or display name, and
account selectors an identifier or display name; `rename` takes only a UUID.
Destinations must be ordinary folders: a smart folder is a saved search, and is
refused for private create and move, compose create, `mkfolder --parent`, and
`smart-folder create --parent`.

```bash
notesctl --private pin <note-uuid> --if-folder-identifier <folder-identifier> --json
notesctl --private create --title "Draft" --body "Body" --folder <folder-identifier> --json
notesctl --private move <note-uuid> --folder <folder-identifier> --dry-run --json
notesctl --private move <note-uuid> --folder <folder-identifier> --if-revision <revisionBefore> --json
notesctl --private delete <note-uuid> --dry-run --json
notesctl --private mkfolder "Subproject" --parent <folder-identifier> --json
notesctl --private rename <folder-uuid> "New name" --json
notesctl --private checklist <note-uuid> "First" "Second" --json
notesctl --private check <note-uuid> --index 0 --json
notesctl --private link "https://example.com" --id <note-uuid> --json
notesctl --private attach --file report.pdf --id <note-uuid> --json
notesctl --private add-table <note-uuid> --rows '[["Name","Score"],["Alice","95"]]' --json
notesctl --private add-tag <note-uuid> Coding --json
notesctl --private highlight <note-uuid> Mint --match "ship it" --json
notesctl --private edit <note-uuid> --old "Draft" --new "Published" --dry-run --json
notesctl compose --file review.json --json
notesctl compose --mode append --id <note-uuid> --blocks '[{"type":"body","text":"Result"}]' --dry-run --json
notesctl paragraph-link create "Exact note title" "Unique paragraph text" --json
notesctl --private smart-folder create "Coding" \
  --query-json '{"entity":"note","type":{"and":[{"tag":"Coding"}]}}' --json
```

Most deep writes accept `--scope-guard`, and those to one existing note also
accept `--if-folder-identifier`; use one or the other. `batch`, `rmfolder`,
`smart-folder delete`, and `paragraph-link` accept neither. Both are described
under [Global flags](#global-flags).

### Notes and folders

- `pin` and `unpin` require `--private` and a note UUID.
- `batch move` and `batch delete` plan and apply up to 100 notes, each with
  its own revision and result. See
  [Native automation workflows](automation-workflows.md).
- `--private move` works only inside the note's own account and, like
  `--private delete`, refuses a shared note. A shared folder cannot be the
  destination. Make those changes in Notes.app.
- Folder and note sync metadata: NotesCTL writes a CloudKit timestamp next to
  each change so the change survives sync. The response reports whether that
  worked: `stamped` means the timestamp was written; `unverified` means this
  NotesShared build lacks the setter, and you should make the change in
  Notes.app instead. `stamped` covers only the local write, and `pushState`
  says separately how it will upload; neither proves upload. A guarded
  move's `syncReceipt` lets [`sync-status`](#sync-status-for-one-note) check later.

| Command | Durability field | Stamped value |
| --- | --- | --- |
| `--private move` | `folderDurability` | `ICNote.folderModificationDate` |
| `--private mkfolder --parent` | `parentDurability` | `ICFolder.parentModificationDate` |
| `--private rename` | `titleDurability` | `ICFolder.dateForLastTitleModification` |

- `--private mkfolder` refuses a name a folder already has in the same place
  (the same parent, or the top level of the account) with `conflict`, so a
  retried create never makes a second folder with that name.
- `--private mkfolder` and `--private rename` also return `pushScheduled`,
  `pushState`, `notesAppRunning`, and `warnings`. A running Notes.app does not
  show a helper-created or renamed folder until it relaunches, even though the
  write succeeded; `warnings` then says so and names `sync-push` (which
  relaunches Notes.app, only with permission) or a manual quit and reopen.
  Plain output prints each warning as `warning: <text>` on stderr.

### Checklists

- `checklist` adds items to a note. `--checked` marks them done. `--replace`
  first removes every existing checklist item and puts the new list where the
  first one was, keeping other text in place; it refuses when an item it would
  remove holds a tag, mention, link card, or attachment.
- `check` and `uncheck` toggle one item. `--index N` counts from 0 over every
  checklist item in the note in document order, empty items included; the MCP
  tools `notesctl_check` and `notesctl_uncheck` use the same numbering.
  `--match TEXT` picks the item whose whole text equals TEXT, ignoring case;
  otherwise exactly one item must contain TEXT, and several candidates fail
  with `ambiguous_paragraph`. `--expect-text TEXT` (with `--index`) refuses
  with `conflict` when the item at that position no longer has that text, so
  a list that changed since you read it never gets the wrong item checked.
  An item with a line break in it (Shift-Return in Notes) is one item, and its
  text holds a newline.
  The result includes `persistedDone`, the state read back from the saved
  note.

### Links, attachments, tables, highlights

- `link` adds a URL to a note (`--id`) or a new note (`--title`, optional
  `--folder`). `--mode rich` (default) adds a link-preview card: this Mac
  downloads the page after the note is saved. Rich links to IP addresses,
  `localhost`, one-word names, and `.local`, `.localhost`, `.internal`,
  `.home.arpa`, and `.ts.net` names are refused; use `hyperlink` for those.
  URLs may use only `http`, `https`, `mailto`, `tel`, `message`, Notes,
  Reminders (`x-apple-reminderkit`), and `notesctl` addresses. Markdown and
  HTML links with another scheme are written as plain text: `label (url)`. `raw` writes
  the URL as clickable body text, and `hyperlink` writes `--text` linked to the
  URL; both add no card and need `--id`. `--after-match "Exact paragraph"`
  puts the link at the end of one exact visible paragraph; no match or several
  fail. A paragraph's exact `blocks[].text` from `show --json` works, with each
  link chip's title and `#tag` as shown.
- `link --mode note --to <other-note-uuid> --id <note-uuid>` links to another
  note instead of a URL. It inserts the link Notes makes with "Use Note Title
  as Name": an inline link attachment (UTI
  `com.apple.notes.inlinetextattachment.link`) to
  `applenotes://showNote?identifier=<UUID>`, the address Notes itself builds
  for a note.
  - Notes shows the linked note's current title, so the link follows a rename.
    `links` reports it as `kind: note`.
  - The link goes at the end of the note, or at the end of one paragraph with
    `--after-match`. To put it inside a sentence, use a
    [`noteLink` run in `compose`](#compose).
  - The linked note must exist and be out of Recently Deleted. It is only
    read, so `--scope-guard` and `--if-folder-identifier` cover the note that
    gets the link, not the linked one.
- `attach` adds exactly one source to a note (`--id`, a UUID) or a new note
  (`--title`, optional `--folder`): a readable, non-symlink file (`--file`) or
  the current pasteboard (`--from-pasteboard`, optional `--filename`).
  `--uti UTI` sets the attachment type (at most 512 UTF-8 bytes) and overrides
  pasteboard metadata. The caller opens the file, or copies the pasteboard
  with `notesctl-pasteboard`, under the
  [input file rules](#files-and-the-capability-host). `--title` always creates
  a new note and never matches an existing one. The pasteboard's filename
  travels but its type (such as
  `public.file-url` for a Finder copy) does not; the helper derives the UTI
  from the staged file. The helper places one attachment glyph, saves, and then
  verifies ownership, glyph count, UTI, filename, size, SHA-256, and stored
  media in a fresh read, reporting those fields. Notes drops some characters
  from attachment names, such as `"`, `:`, `?`, `%`, and a leading dot; the
  result's `filename` is the name Notes kept. A failure after the save
  returns `committed: true` and `indeterminate: true`; inspect the note and do
  not retry blindly.
- `add-table` inserts a native table. `--rows '[["A","B"],["1","2"]]'` fills it
  through Notes' own table API; omit `--rows` for an empty table.
- `highlight <uuid> <Purple|Pink|Orange|Mint|Blue>` applies a native highlight
  (the `TTEmphasis` attribute, values 1–5). `--match TEXT` highlights the first
  case-insensitive match; without it, the whole note text, title included, is
  highlighted.

### Tags

`add-tag` and `remove-tag` write native hashtags.

- Identity is Apple's own: tags are deduplicated by the account's exact
  `ICHashtag.standardizedContent`. Inputs such as `#foo-bar`, `#foo.bar`,
  `#résumé`, `#Straße`, and emoji reach Apple's standardizer intact, and its
  result (such as `RÉSUMÉ` or `STRASSE`) is the tag. NotesCTL does no lossy
  punctuation or Unicode cleanup.
- Limits: at most 128 unique tags per call, and each name, after any leading
  `#`, at most 1,024 UTF-16 code units with no C0/C1 control characters.
  Other Unicode, including emoji ZWJ sequences, stays intact.
- Before saving, the helper proves each tag pill maps one-to-one to a tag in
  the note's account.
- `add-tag` keeps the requested spelling, or the account's existing spelling,
  and uses Apple's hashtag factory for each missing pill, appended at the end.
  It repairs one exact lowercase-ASCII token shape in place (see the
  [private helper contract](private-helper.md#actions)); broad case-folding and
  lossy aliases are rejected. An exact retry changes nothing and does not save.
- The `add-tag` receipt, read fresh after the save, reports `changed`,
  `added`, `repaired`, `alreadyPresent`, `placement: "end"`, `persisted`,
  `persistedTags`, `tagOccurrences`, `duplicateTags`, `placementVerified`,
  `tokenIdentifiers`, `tokenIdentifiersVerified`, and
  `nativeTagQueryVerified`. Require both verification booleans, an empty
  `duplicateTags`, and one occurrence per requested tag. `placementVerified`
  means every requested pill sits in a trailing run of only tag pills and
  whitespace.
- `remove-tag` uses the same identity, removes canonical tokens and that
  lowercase-ASCII shape, and reports `removed`, `alreadyAbsent`, `removedOccurrences`,
  `tagOccurrences`, `removalVerified`, and `nativeTagQueryExcluded`. It deletes
  only the matching pills and keeps surrounding spaces and text. An absent tag
  returns `status: "ok"`, `changed: false`, and no save. The tag's row in the
  account's Tags browser can remain.
- A verification failure after the save is committed and indeterminate;
  inspect before you retry.

### Section links and paragraph links

- `link-section <source-uuid> --to <target-uuid> --heading "Heading"` inserts
  a real section-link chip on macOS 27 Golden Gate when
  `sectionLinkChips.available` is true. It links only to a paragraph UUID
  stored in the note: a heading that has none, which is common in notes last
  edited before iOS 18, gets one saved first (a `TTStyle` paragraph
  attribute). It then inserts
  an inline link attachment (UTI `com.apple.notes.inlinetextattachment.link`)
  to `applenotes://showNote?identifier=…&paragraphID=…`.
  - `--to` defaults to the source note (a self-link).
  - `--heading` picks the Heading or Subheading whose text equals it (ignoring
    case), else the one containing it, and refuses several candidates. Without
    it, the target's first Heading or Subheading is used, never the title.
    `--paragraph-id UUID` targets an existing paragraph instead; use at most
    one of the two.
  - The chip goes at the end, or after the title and any leading section-link
    chips with `--position below-title`. `--clear-existing-section-links`
    first removes the source's section-link chips, keeping ordinary note-link
    chips (same UTI, no valid `paragraphID`).
  - Direct paragraph URLs and UUID healing are separate and work on macOS 26
    Tahoe.
- `paragraph-link create NOTE PARAGRAPH_SNIPPET` returns a link to one
  paragraph. The link uses the paragraph UUID stored in the note; a paragraph
  that has none gets one saved first. `NOTE` is a numeric ID, UUID, or exact title
  (`--folder` disambiguates titles). The snippet, or `--contains`, is a
  normalized substring match that fails on several matches unless
  `--occurrence N` is given; `--match` requires the whole paragraph. Missing or
  ambiguous notes and paragraphs exit 1 with a correction, or a structured
  error under `--json`.
  - `--link-type apple` (default) returns a direct `applenotes://` link with no
    setup and no healing anchor.
  - `--resilient` (same as `--link-type resilient`) creates a healing anchor
    and returns a private Tailscale HTTPS link; `--label TEXT` labels the
    anchor. First use opens a setup app before anything changes; `--no-onboard`
    fails instead.
  - JSON includes `linkType`, `selectedUrl`, `appleUrl`, `resilientUrl`, and
    `localUrl` as they apply.
- Paragraph-link `create`, `heal`, `resolve`, and `open` pick the private route
  on their own. The ordinary client handles setup, services, the anchor
  registry, and opening URLs; the Capability Host gets only the exact Notes
  lookup and paragraph UUID work.
- `status` reports Tailscale, Capability Host permissions and readiness, the
  Link Service, its LaunchAgent, loopback, and HTTPS readiness. `setup` opens
  onboarding; `setup --enable --no-ui` is the non-interactive path once
  prerequisites are ready. `disable` removes the Tailscale Serve route while it
  still points at the resolver, stops the resolver, and deletes resilient-link
  settings, but keeps anchors.
- `heal` and `resolve` check a saved UUID, then recover from text, neighboring
  paragraphs, and position before assigning a new one. The UUID is merged into
  the paragraph's existing formatting, so links (including
  `x-apple-reminderkit://` links) and highlights survive. A low-confidence or
  ambiguous match fails. `open` resolves the same way and opens Notes. `list`,
  `show`, and `delete` touch only the local anchor registry; deleting an anchor
  never changes the note.
- The resilient URL never changes. The resolver's request limits and its
  `server_busy` and `paragraph_heal_in_progress` answers are in
  [Paragraph links](paragraph-links.md).
- `url-handler` checks the on-demand **NotesCTL Link Service**, which handles
  `notesctl://paragraph/<UUID>` URLs and runs the loopback resolver. The Link
  Service has no Full Disk Access, Automation, Speech Recognition, Reminders,
  or Safari access. It runs without a shell, discards command output, keeps a
  small content-free log, and hands only the exact paragraph transaction to the
  Capability Host, which listens on its own current-user Unix socket and never
  uses the resolver or its Tailscale route. `notesctl onboard` sets up and
  checks the host and these services. See [Paragraph links](paragraph-links.md)
  for the resolver and Link Service.

### Compose

`compose` builds one ordered document through NotesShared in `create`,
`append`, or `prepend` mode and picks the private route on its own. Start from
the [validated compose example](../examples/compose.json).

- Input is a full JSON document (`--file` or stdin) or a bare block array
  (`--blocks`). Flags override document keys. Full documents reject unknown
  top-level keys. A typed field that is present cannot be `null`, even when a
  flag would override it, so a misspelled or ambiguous guard fails before
  anything changes.
- File and stdin input follows the
  [input file rules](#files-and-the-capability-host), and so do attachment
  block files, which may use absolute or relative paths. The helper request
  has its own 8 MiB cap. Input errors use `code: "invalid_request"`.
- A document needs a non-empty block array. The mode is `create` (the default
  when it is left out), `append`, or `prepend`; a blank or non-string mode is
  an error.
- Create needs exactly one title: a non-empty top-level `title` or one
  non-empty `title` block, which must be first. Create rejects a target
  identifier. Append and prepend need a Notes UUID and reject title blocks and
  the create-only `title`, `folder`, and `account` fields.
- Text blocks take `text` or non-empty `runs`, not both. List and checklist
  blocks take `text` or non-empty `items`; rich list content goes in each
  item's `runs`. An item may give `runs` alone; one with both `text` and
  `runs` must have matching text.
  Checklist state comes from a boolean `checked` array matching `items` or
  from per-item booleans, not both. Attachment blocks take `file` or
  `pasteboard`, not both, and `linkMode` and its alias `mode` must agree.
- Block types: `title`, `heading`, `subheading`, `body`/`paragraph`,
  `bulleted`, `dashed`, `numbered`, `checklist`, `quote`, `code`/`monospaced`,
  `divider`, `link`, `attachment`, and `table`. Runs support bold, italic,
  underline, strikethrough, named highlights, `#RRGGBB` color, links, and
  `superscript` (`1` raises text, `-1` lowers it); the other formatting flags
  must be JSON booleans. A list item takes `indent` (`0` to `16`) for a nested
  row, and a `numbered` block takes `start` for its first number. A divider is Notes' native divider
  line; only when that private factory is missing does NotesCTL use a blank
  line and warn.
- `compose` writes exactly the blocks you give it, and Notes adds no space
  between them. For a blank line, add `{"type": "body", "text": ""}`.
- A run of `{"noteLink": "<note-uuid>"}` is a link to another note, placed
  where the run sits in the paragraph: the same link as
  [`link --mode note`](#links-attachments-tables-highlights). Notes shows the
  linked note's current title, so the run takes no `text` and no formatting.
  Every linked note is checked before anything is written. It works in
  create, append, and prepend, but not with `--preserve-attachments` or in
  `edit`, which add no attachments.

```json
{"type": "body", "runs": ["See ", {"noteLink": "<note-uuid>"}, " for the plan."]}
```

Guarded compose is covered under [Guarded writes](#guarded-writes).

### Paper authoring

Paper authoring needs macOS 27 Golden Gate and `paperAuthoring.available:
true`. Tahoe can analyze SVG and read Paper through the raster fallback, but
cannot author. Creation needs the target note's UUID; reads also take a
numeric ID.

- `paper --analyze-svg FILE` is local and changes nothing. Check its
  `analysisDigest`, `classification`, and `requiredLosses`. A lossy
  `--from-svg` write needs that exact digest in `--if-svg-analysis` and one
  `--allow-svg-loss` for every reported loss class. Analysis receipts report
  command-wide `geometryWork`, `dashWork`, and `scanWork` against limits of
  100,000, 100,000, and 5,000,000. The write re-analyzes the file and sends
  only the normalized drawing to the helper.
- An SVG is always normalized to editable `com.apple.ink.monoline` strokes.
  Solid fills become overlapping strokes and need `paint-approximation`. The
  result is editable, not pixel-exact: for an exact picture, render the SVG to
  PNG and `attach` it, which adds an image, not a drawing.
- A `safe` analysis writes without loss approval. A `lossy` one needs the
  digest and every loss class. An `unsupported` one writes only when
  `importable` is true and every loss, including `drop-content`, is approved.
  `importable: false` never writes.
- `--drawing-json` skips SVG analysis. Both inputs follow the
  [input file rules](#files-and-the-capability-host); the helper request has
  its own 8 MiB cap.
- Drawing specs accept `strokes` and eight shapes: `rectangle`,
  `roundedRectangle`, `ellipse`, `line`, `star`, `regularPolygon`,
  `chatBubble`, and `arrowShape`, all with finite radian rotation. Line markers
  are `none` or `arrow`. Fields that do not belong to a shape fail before
  authoring. Shapes are always saved as visible strokes, never native shapes.
  Strokes take full ink identifiers such as `com.apple.ink.pen`, colors as
  `{red,green,blue,alpha}`, and per-stroke opacity and width.
- A successful save receipt is not proof of pixel fidelity or sync. See
  [SVG to Paper](svg-to-paper.md) and the
  [private helper contract](private-helper.md#add_paper).

### Smart folders and folder removal

- `smart-folder create` makes a smart folder from `--query-json` (see the
  [schema](#smart-folder-query-json-schema)) in at most one destination:
  `--account` (identifier or name) or `--parent` (stable folder identifier or
  name); with neither, the default account applies. The helper resolves tag
  names to the account's exact `ICHashtag.standardizedContent` and folder and
  participant identifiers in that account, rejects missing or ambiguous
  values, validates the query with NotesShared, and stores the canonical query
  NotesShared regenerates.
  - An exact destination, title, and canonical query is idempotent. A new
    folder returns `status: "created"`, `changed: true`, `existing: false`; an
    exact retry returns `status: "ok"`, `changed: false`, `existing: true`, and
    does not save.
  - Both receipts, read fresh, report `title`, `requestedQueryJSON`, the
    canonical `queryJSON`, `queryNormalized`, `outerDeletedWrapperAdded`
    (whether the helper added NotesShared's outer deleted-state wrapper),
    `resolvedTags` (each with `requested`, `standardizedContent`,
    `displayText`, and the tag `identifier`), `filterCount`,
    `nativeQueryValidated`, `nativeMinimumSupportedVersion` (NotesShared's
    numeric requirement for the query; do not hard-code it),
    `accountIdentifier`, `folderType: 2`, `persisted: true`,
    `titleDurability`, and `durabilityVerified`. A nested folder adds
    `parentIdentifier` and `parentDurability`.
  - `durabilityVerified` is true only when a fresh read sees the title stamp
    and, when nested, the parent stamp. A new folder that fails this is a
    committed, indeterminate error; an existing folder can report false with
    no change.
  - A same-title folder with another query in the same destination, or
    duplicate same-title folders there, returns `conflict` before any change.
    Same-title folders elsewhere in the account do not matter.
  - `--repair-existing --if-current-query-json '<exact current object>'`
    updates one existing smart folder in place. A changed query, or a target
    that no longer exists, returns `revision_conflict` with no change. Success
    reports `status: "updated"`, `repaired: true`, and `previousQueryJSON`.
- `smart-folder delete` removes one exact, empty smart folder through a
  required plan and apply. Copy `identifier`, `name` (`--if-title`),
  `smartQuery` as compact JSON (`--if-current-query-json`),
  `accountIdentifier`, and `parentIdentifier` from a fresh
  `smart-folders --json` row; pass `--if-root` for a null parent, otherwise
  `--if-parent-identifier`. The dry run returns `revisionBefore`; apply
  repeats every guard and adds `--if-revision`. Ordinary folders, folders with
  child folders, and folders holding notes are refused. Success reports
  `status: "deleted"`, `committed: true`, `persisted: true`,
  `tombstoneVerified: true`, `pushScheduled`, and `pushState`. See
  [`delete_smart_folder`](private-helper.md#delete_smart_folder).
- `rmfolder` removes one exact, empty ordinary folder through the same plan
  and apply, and needs `--private`. Copy `identifier`, `name` (`--if-title`),
  `accountIdentifier` (`--if-account-identifier`), and `parentIdentifier`
  (`--if-parent-identifier`, or `--if-root` when it is null) from a fresh
  `folders --json` row; the numeric `accountId` and `parentId` never match, and
  there is no title-only targeting. Plan with
  `notesctl --private rmfolder <folder-identifier> --if-title "Old Folder" --if-account-identifier <account-identifier> --if-root --dry-run --json`,
  then apply the same guards with `--if-revision <revisionBefore>` in place of
  `--dry-run`.
  - Refused with `invalid_request` and no override: Recently Deleted, smart
    folders (use `smart-folder delete`), any `folderType` other than `0`, the
    default Notes folder and other system folders, shared folders, and folders
    NotesShared says cannot be deleted. A changed title, account, or parent, or
    an already deleted target, returns `revision_conflict`. A folder with child
    folders or notes returns `unsafe_folder`.
  - Apply tombstones the folder in the store, so it does not come back after
    Notes.app relaunches, and returns `status: "deleted"`,
    `tombstoneVerified: true` from a fresh read, `pushScheduled`, `pushState`,
    `notesAppRunning`, and `warnings`. While Notes.app runs, `warnings` notes
    that the app may keep showing the folder until it relaunches. See
    [`delete_folder`](private-helper.md#delete_folder) for both responses.

### Guarded writes

A guarded write is a compare-and-swap in two steps: the dry run returns a
revision token, and the apply goes ahead only if the note still matches it.
The [private helper conventions](private-helper.md#conventions) define the
shared rules. An apply that saves a change to one note returns `syncReceipt`,
which [`sync-status --receipt`](#sync-status-for-one-note) checks.

Three rules apply to every guarded delete, compose, and edit:

- **Active and folder-backed.** The target (and a delete's guard note) must be
  active and in a folder. A deleted, trashed, or folderless note fails with
  `unsupported_note`; a missing folder reports `Cannot modify an inactive note
  with no folder`. Unguarded private delete and compose append/prepend skip
  this check, although unguarded compose still refuses a locked, view-only,
  or cloud-incomplete note. Every `edit` request runs it.
- **Attachment-free.** The revision does not fingerprint attachment payload
  bytes, so the target must hold no image, file, link card, table, or drawing:
  such a relationship or glyph, or an inability to check for one, returns
  `unsupported_note`. Inline tags, mentions, note links, and dividers are
  covered by the revision (identifier, UTI, alt text, token content) and
  allowed. Delete and compose each name one exception below for notes with
  attachments; `edit` has none. Create, unguarded writes, and a standalone
  `--require-non-system-paper` skip this check.
- **Quick Notes.** `--require-non-system-paper` refuses a target that is a
  Quick Note. Repeat it in both phases for automation, and omit it when a
  Quick Note is the intended target.

**Private delete.** `--private delete` moves the note to Recently Deleted
(recoverable for 30 days) and updates its CloudKit timestamp and change count
so the move can sync. Deleting again is safe: a stale permanent-purge flag
outside Recently Deleted is cleared, the trash move completes, and the result
reports `repairedPurgeFlag: true`. Check `syncDurability` and `pushState`, then
verify on another device. [`sync-status --receipt`](#sync-status-for-one-note)
works for a note in Recently Deleted.

- To guard it, plan the UUID with `--dry-run`, require a non-empty
  `revisionBefore`, and pass it to `--if-revision`. The helper recomputes the
  revision `edit` uses just before the trash move; a mismatch returns
  `revision_conflict` and changes nothing.
- The source, and any second guard note, must be attachment-free.
  `--preserve-attachments` (private, with a dry run or revision) is the
  exception: it uses a separate relocation revision that fingerprints and
  verifies supported attachment payloads.
- A private delete with `--unguarded` skips the revision check. Public delete
  has its own review and rejects the private-only guard flags.

**Second-note guards.** `--guard-note` adds a distinct destination note to the
delete check: it must stay active, editable, and outside Quick Notes, and its
`guardRevisionBefore` must match. It fingerprints state; it does not validate
copied payload semantics. To copy a note and then delete the source, take plan
A, read and verify source and target, take plan B, require both revision pairs
to match plan A, then apply plan B with `--if-revision` and
`--if-guard-revision`. A single plan after the read leaves a gap between read
and plan. Partial, empty, and same-note guards fail before any change.

**Compose append and prepend.**

- The plan stages no attachment or text and returns the target revision; it
  does not prove every block can be created. Apply with the identical blocks.
- Create rejects every guard field except `scopeGuard`, even `false`.
- Once the attachment-free check passes, incoming ordinary blocks may add
  attachments.
- `--preserve-attachments` is the text-only exception for a note that already
  has attachments. Plan with it, then apply the identical blocks with the
  flag, `--if-revision`, and
  `--if-attachment-snapshot-digest <attachmentSnapshotDigest>`. The helper
  freezes and optimistically locks the whole attachment snapshot and re-checks
  the body, relationships, table data, payload metadata, and readable asset
  bytes after the save. Paper drawings are fingerprinted by their bundle bytes
  (`paperDigest`): a drawing changed between plan and apply returns
  `attachment_conflict` (plan again), and a bundle not on disk fails with
  `unsupported_note`. Incoming divider, rich-card, file, and table blocks are
  refused. A post-save verification failure is committed and indeterminate.
- `--insert-before-heading TEXT` works only in that attachment-preserving
  append. Both phases repeat the exact heading, its one-based occurrence
  (`--insert-before-occurrence N`), and the total number of matching headings
  (`--insert-before-expected-count N`). It finds one exact body Heading,
  inserts the whole composed unit before it without replacing anything, and
  returns `placementVerified: true`; the receipt also has `revisionAfter`.
- Every compose commits the body and new attachment glyphs before any
  rich-link preview starts network work. On guarded compose that save is
  conflict-aware, so a conflict returns `revision_conflict` before the fetch. Preview metadata is
  saved afterward through a second, conflict-aware best-effort save. A failed
  fetch leaves a functional bare link and currently adds no warning. If the
  second save fails, the body stays committed and the successful
  `status: "updated"` response lists `rich link preview could not be persisted
  after the note save` in `warnings`. Guarded apply echoes
  `revisionBefore` and does not return
  `revisionAfter`.

### Generalized in-place editing

`notesctl --private edit NOTE_UUID` changes selected ranges of a note's native
text in one atomic request. It never takes an Automation ID and never runs
without `--private`. Start with the [validated edit example](../examples/edit.json),
run it with `--dry-run`, and pass `revisionBefore` back through
`--if-revision` for the real change.

A guarded edit follows the three [guarded-write rules](#guarded-writes).
Guarded attachment-selector edits are unavailable: such a selector always
targets an attachment glyph, so the dry run fails with `unsupported_note` and
returns no `revisionBefore`. Callers must not silently
retry without the guard; an unguarded attachment-selector edit is an explicit
choice of the weaker boundary.

The shorthand form uses `--old OLD --new NEW`:

```bash
notesctl --private edit <note-uuid> \
  --old "Draft" --new "Final" \
  --scope body --expected-count 1 --dry-run --json

notesctl --private edit <note-uuid> \
  --old "Draft" --new "Final" \
  --scope body --expected-count 1 --if-revision <revisionBefore> --json
```

- `--scope` is `body` (default), `title`, or `all`. When the text isn't in
  that scope but is in the other, the `selector_conflict` message says where
  it is and which scope to use.
- `--expected-count N` makes any other number of matches an error.
- `--match` is `substring` (default) or `equals`. With `substring`, every
  non-overlapping occurrence in every in-scope paragraph counts, so
  `--old Photos` also matches the word inside prose. With `equals`, only a
  paragraph whose whole text is `Photos` matches, and `--expected-count`
  counts paragraphs.
- `--occurrence N` edits only the Nth match in document order.
  `--expected-count` must still equal the total number of matches, and
  `--occurrence` may not exceed it. This is the only way to edit one of two
  identical paragraphs.
- `--dry-run` resolves and validates natively without changing the note. Its
  non-empty `revisionBefore` goes back through `--if-revision TOKEN`. A missing
  or empty token means the dry run could not set up a safe compare-and-swap.
- Matching is exact, literal, and case-sensitive, with no regex or `--all`. A
  match cannot cross a paragraph break, newline, or attachment glyph. A line
  break inside a paragraph (Shift-Return in Notes) reads as a newline; write it
  as U+2028 in `--old` and `--new` (`$'\u2028'` in zsh).

The conditional write must replay the identical note UUID, selectors,
operations, replacements, occurrences, and expected counts from the dry run;
only `dryRun` becomes false and `ifRevision` gets the returned token. Changing
the batch throws away the dry run's proof.

The examples from here on show the plan. Apply each one by replacing
`--dry-run` with `--if-revision <revisionBefore>`.

```bash
# Rename a line that is only "Photos" without touching nearby prose.
notesctl --private edit <note-uuid> \
  --old "Photos" --new "Photos library" --match equals \
  --dry-run --require-non-system-paper --json

# Delete the second of two identical rows.
notesctl --private edit <note-uuid> \
  --old "Duplicate row" --new "" \
  --match equals --expected-count 2 --occurrence 2 \
  --dry-run --require-non-system-paper --json
```

The insert shorthand adds blocks right after an anchor paragraph and leaves
the anchor alone. It needs one anchor (`--insert-after TEXT` or
`--insert-after-style STYLE`) and one block source (`--blocks JSON` or
`--blocks-file PATH`):

```bash
# Insert after the paragraph whose entire text is "Screenshots".
notesctl --private edit <note-uuid> \
  --insert-after "Screenshots" \
  --blocks '[{"type":"body","text":"Shot list"}]' \
  --dry-run --require-non-system-paper --json

# Insert after the 2nd subheading, whatever it contains.
notesctl --private edit <note-uuid> \
  --insert-after-style subheading --occurrence 2 --expected-count 3 \
  --blocks-file blocks.json --dry-run --require-non-system-paper --json
```

- `--insert-after TEXT` always matches a whole paragraph (`match: equals`);
  a substring anchor could land after the wrong paragraph, so `--match` is
  rejected for inserts.
- `--insert-after-style` picks the anchor by style and position alone. It is
  the only way to reach a heading whose visible text is an inline chip: such a
  paragraph decodes as empty, so no literal can name it, and the blank
  selector refuses any paragraph with an attachment glyph.
- `--expected-count` is still the number of paragraphs the selector matches in
  the whole note, and `--occurrence` picks which one to anchor to.
- Blocks use the compose block schema and cannot include a `title` block. The
  anchor keeps its own style, even when it is the note's last paragraph.

For several operations, provide a schema-version-1 document with `--file` or
stdin, or pass just the operations array with `--operations`. Operations use
`"op": "replace"` (the default) or `"op": "insert_after"`; an insert may also
use the positional `styled` selector, which a replace cannot:

```json
{
  "schemaVersion": 1,
  "operations": [
    {
      "op": "insert_after",
      "selector": {"kind": "styled", "style": "subheading", "occurrence": 2},
      "replacement": {"blocks": [{"type": "body", "text": "Shot list"}]},
      "expectedCount": 3
    }
  ]
}
```

A replace batch has the same shape:

```json
{
  "schemaVersion": 1,
  "ifRevision": "<revisionBefore>",
  "dryRun": false,
  "operations": [
    {
      "id": "status",
      "op": "replace",
      "selector": {"kind": "text", "text": "Draft", "scope": "body"},
      "replacement": {"runs": [{"text": "Final", "bold": true}]},
      "expectedCount": 1
    }
  ]
}
```

Each operation has an optional unique `id`, one `selector`, one `replacement`,
and `expectedCount` (default `1`). Over MCP, `notesctl_preview_edit` shows
these fields in its input schema; see [Edit operations](mcp.md#edit-operations).

| Selector | Fields | Notes |
| --- | --- | --- |
| Text | `kind: "text"`, `text`, optional `scope`, `match`, `occurrence` | `match` and `occurrence` are the JSON forms of `--match` and `--occurrence`; omitting `match` is exactly `"substring"` |
| Blank | `kind: "blank"`, required `style`, optional `occurrence` | JSON only; see below |
| Styled | `kind: "styled"`, required `style`, optional `occurrence` | Only anchors an `insert_after` |
| Attachment | `kind: "attachment"`, exact `identifier` from `show` or `attachments`, optional `expectedUti` | Always `expectedCount: 1`; never anchors an insert |

`"occurrence": 2` with `"expectedCount": 2` means "two matches must exist;
edit the second". It never means "one match must exist".

A **blank selector** reaches a paragraph with no text, which no text selector
can name, because `text` must be non-empty.

```json
{
  "op": "replace",
  "selector": {"kind": "blank", "style": "heading", "occurrence": 2},
  "replacement": {"blocks": []},
  "expectedCount": 3
}
```

- `style` is required: `heading`, `subheading`, `checklist`, `bulleted`,
  `dashed`, or `numbered`. There is no "every blank paragraph" form. `body` and
  `title` are not addressable, because blank body paragraphs are ordinary
  spacing. Any other value is refused with the list of allowed styles.
- A paragraph is blank only when its text is empty after trimming whitespace
  and it holds no attachment glyph, so an image-only row is never blank. A
  styled row that still has text, such as a filled-in checklist item, never
  matches.
- `expectedCount` must equal every blank paragraph of that style in the note,
  and `occurrence` picks the Nth in document order, as with text selectors.
- As a replace, the replacement must be `{"blocks": []}`: a blank selector
  deletes the row and cannot write into it. As an `insert_after` anchor it
  takes an ordinary non-empty `blocks` replacement. A blank paragraph at the
  very end of a note has no line break to remove and cannot be addressed.

A replacement supplies exactly one of:

- `text`: plain text; empty text deletes the match. It keeps the matched
  range's formatting only when that formatting is uniform.
- `runs`: explicit, non-empty inline runs with compose's run attributes,
  except `noteLink`. Use them (or blocks) for a match with mixed formatting.
- `blocks`: compose blocks; required for attachment selectors. An empty array
  deletes the selected text block or attachment. Pasteboard attachments are
  not supported, and attachment paths must be readable regular files, not
  symlinks. With a text selector, the match must be exactly one whole
  paragraph.

More replacement rules:

- `text`, each run's `text`, and all block text must stay inside one
  paragraph: carriage returns, line feeds, and a literal `U+FFFC` attachment
  glyph are rejected. Blocks follow every compose rule (one title, non-empty
  lists and checklists, `text` or `runs` but not both, exact boolean checklist
  state).
- Title text cannot become empty. Blocks may replace the title only when the
  selector matches the whole title paragraph and the replacement is exactly one
  non-empty title block. A body match cannot introduce a title block.
- Attachment selectors reach active top-level block attachments only, never
  inline tokens or chips. A non-empty block replacement needs the attachment
  glyph to be the paragraph's only content; an empty array may delete a
  supported block attachment. After the save, the helper checks the new file
  attachment's bytes, UTI, filename, and media.
- Exported JSON and Markdown are not edit formats.

Choose exactly one input: shorthand, `--file`, `--operations`, or stdin.
Files and stdin may hold the full document or a bare operations array and
follow the [input file rules](#files-and-the-capability-host). The helper
request has its own 8 MiB cap, and a batch holds at most 256 operations. Input
errors use `code: "invalid_request"`.

All operations resolve against one snapshot of the note. Overlaps, count
mismatches, a stale `ifRevision`, invalid operations, or an unsafe note reject
the whole request. A real edit saves once and verifies the saved result.
Locked, deleted, and cloud-incomplete notes are refused, and so is a shared
note you can only view. A timeout is
indeterminate: inspect the note with `show` and in Notes.app, and never retry
blindly.

### Identifier acceptance matrix

Identifiers are not interchangeable. Copy them from JSON output and pass each
one only where it belongs.

| Domain | Accepted by | Source and cautions |
| --- | --- | --- |
| Numeric NotesCTL note ID | `show`, `open`, `table`, `drawing`, Paper reads, `transcribe`, `export --note`, `links --note-id`, `attachments --note-id`, `fetch-attachment`, `reveal`, paragraph-link creation | `id` from read JSON. A local database key. |
| Notes UUID | The same reads; every existing-note deep write; `edit`; Paper creation; compose append/prepend; private import append; paragraph-link creation | `identifier` from read JSON. The normal private-helper target. |
| Notes Automation ID | Public `append`, `prepend`, `move`, `delete`, and `import-markdown --append-to`; `reveal` | `automationId` from public `create`, `import-markdown` (a new note), and `selection`. Opaque; never substitute a Notes UUID. |
| Exact note title | Public append, prepend, and import title options; `paragraph-link create` | Public title targeting takes Notes.app's first match. Paragraph-link creation needs a unique active title and can use `--folder`. Prefer identifiers. |
| Numeric folder ID, folder name, or stable folder identifier | Read filters for notes, recent, search, export, and links; paragraph-link `--folder` | `id`/`name` from `folders --json`. Names can repeat. |
| Stable folder identifier or display name | Private create, import-markdown, move, mkfolder, link, attach, and smart-folder create; compose create | `identifier`/`name` from `folders --json`. Usually a UUID, but Apple values such as `DefaultFolder-CloudKit` occur; prefer the identifier. `rename` takes only a UUID. Smart-folder delete, `rmfolder`, and `batch move` take only the exact identifier. |
| Account UUID or display name | Private account selectors and account-wide link reads | `identifier`/`name` from `accounts --json`. Prefer the UUID when names repeat. `rmfolder --if-account-identifier` takes only the exact identifier. |
| Attachment UUID | `fetch-attachment`, `reveal --kind attachment`, edit attachment selectors, helper attachment actions | `identifier` from `show` or `attachments`, copied exactly. Not the numeric `attachmentId`. |
| Paragraph UUID | `link-section --paragraph-id` and Apple Notes paragraph URLs | From paragraph listing and link creation. Notes may replace it after edits. |
| Local anchor UUID or URL | Paragraph-link `show`, `heal`, `resolve`, `open`, and `delete` | Anchor ID from resilient creation or `list`, optionally as `notesctl://paragraph/<uuid>`. Apple-mode links have no anchor. |

### Smart-folder query JSON schema

`smart-folder create --query-json` takes NotesShared query JSON. The top level
is:

```text
{"entity":"note","type":{"and":[{"deleted":false},{"<op>":[<clauses>]}]}}
```

You may leave out the outer wrapper; the helper adds it and then has
NotesShared regenerate the final canonical JSON. `deleted:false` excludes
Recently Deleted, and `deleted:true` is NotesShared's
`includeRecentlyDeleted` form. The inner `<op>` is `and` for **All** or `or`
for **Any**. Apple has no global None mode; exclusions belong to a specific tag
or folder filter.

| Filter | Clauses |
| --- | --- |
| Checklists | `{"checklist":true}`, `{"checklistInProgress":true}`, `{"checklistCompleted":true}`, `{"checklist":false}` |
| Attachments | `{"attachment":true}` for Any, `false` for None, or `{"attachmentSection":N}`: 1 Photo&Video, 2 Drawing, 3 Map, 4 Website, 5 Audio, 6 Document, 7 Scan |
| Pinned, Quick Notes, Locked | `pinned`, `systemPaper`, `passwordProtected`: `true` to include, `false` to exclude |
| Tags | An existing display name such as `{"tag":"Coding"}`; the helper stores the account's exact standardized content (for example `CODING`), never the name or a tag UUID. Exclude with `{"not":{"tag":"Research"}}`. Use `and` for all selected tags or `or` for any. Any Tag is `{"and":[{"tagged":true},{"deleted":false}]}`; No Tags is `tagged:false`. |
| Folders | Exact stable identifiers from `folders --json`: `{"or":[{"folder":"<identifier>"}]}` to include, `{"not":{"or":[...]}}` to exclude. Folder names are not accepted. |
| Dates | `creationDateRelativeRange` or `modificationDateRelativeRange` with `type` 0 Today, 1 Yesterday, 2 Last 7 Days, 3 Last 30 Days, 4 Last 3 Months, or 5 Last 12 Months. Custom: `{"type":6,"customAmount":N,"customUnit":U}` with positive `N` and unit 0 hours, 1 days, 2 weeks, 3 months, or 4 years. Absolute `creationDateRange` / `modificationDateRange` take finite, ordered `fromDate` and `toDate` in Cocoa seconds (Unix seconds minus 978307200). |
| Sharing | `shared:true` for Anyone, `shared:false` for None; specific people as an inner `and` or `or` of `{"sharedParticipant":"<ICNoteParticipant.userID>"}` |
| Mentions | `mentionParticipant:"<current-user-id>"` for Me, `mention:true` for Anyone, `mention:false` for None, or an inner `and`/`or` of exact `mentionParticipant` user IDs |

Locked content is encrypted, so NotesShared rejects Locked Include combined
with Tags, Shared, Mentions, Quick Notes, Checklists, or Attachments. Locked
Include works with Created, Edited, Folders, and Pinned; Locked Exclude works
with everything. Missing, cross-account, ambiguous, unresolved, empty,
unknown, overly complex, and incompatible filters fail before anything is
saved. Use the receipt's `queryJSON`, not what you submitted, for retries and
repairs. The [validated smart-folder example](../examples/smart-folder.json)
is a complete All-mode query; pass it compactly with
`--query-json "$(jq -c . examples/smart-folder.json)"`.

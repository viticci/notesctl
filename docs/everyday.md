# Everyday commands

These are the commands you will use most: read, search, export, and write
notes. The [command reference](commands.md) lists every flag and output field,
and `notesctl help <command>` prints one command's flags and examples. If a
command reports a permission problem, run `notesctl doctor` and follow its
hint. Use `notesctl doctor --verbose` for the full report. See
[Permissions](permissions.md).

## Browse and read

```bash
notesctl folders --tree            # folder hierarchy with note counts
notesctl recent --limit 20         # most recently modified notes
notesctl notes --folder "Work"     # notes in a folder
notesctl show <id-or-uuid>         # one note, fully decoded
notesctl show <id-or-uuid> --markdown
notesctl pinned
notesctl quick-notes
notesctl trash                     # Recently Deleted
notesctl locked                    # metadata only; locked bodies cannot be decoded
notesctl open <id-or-uuid> --launch  # open the note in Notes.app
```

`show` returns one note: its text, structured blocks, links, tags, checklist
counts, and attachment metadata. List commands such as `notes` and `recent`
return a JSON array.

To read only what changed, run `notes --changed-after start` (or `recent`),
then pass the last row's `changeCursor` to the next call. Pages run oldest
first, and an empty page means you are caught up. `--since` also accepts an
ISO date or a `modifiedCheckpoint`, but it cannot page through notes that share
a timestamp. See [Commands → Read](commands.md#read).

## Search

```bash
notesctl search "wwdc keynote"
notesctl search --query 'folder:"Work" AND (tag:release OR pinned) AND NOT locked'
notesctl search -q 'has:image AND words:>250' --word-counts
notesctl search -q 'checklist:open AND modified:>=2026-07-01' --all
```

A plain search term matches any part of a note's title or body. `--query`
(`-q`) adds a small query language:

- Fields: `title`, `body`, `text` (title or body), `folder`, `account`, and `tag`.
- Facets: `has:link`, `has:attachment`, `has:checklist`, `has:drawing`, and
  one per attachment kind: `image`, `video`, `audio`, `pdf`, `url`, `scan`,
  `map`, and `table`.
- `checklist:open` or `checklist:done`, and the `pinned`, `locked`, `shared`,
  and `quicknote` flags.
- Date and word-count comparisons, quoted phrases, `AND`, `OR`, `NOT`, and
  parentheses.

`has:video` includes iPhone videos. `has:image` includes GIF, TIFF, HEIF,
WebP, and BMP files, and `has:audio` includes MP3. `has:drawing` matches
classic and Paper drawings, not Paper scans or PDFs.

Both modes return up to 25 matches (`--limit`) from the 5,000 most recently
modified notes, after any folder filter. `--scan-limit` sets another bound,
and `--all` raises it to 10,000. Add `--report` for coverage counts and
warnings. The full grammar is in [Commands → Read](commands.md#read).

## Attachments, tables, and drawings

```bash
notesctl attachments --note-id <id-or-uuid> --json
notesctl attachments --note-id <id-or-uuid> --first-image --json
notesctl attachments --note-id <id-or-uuid> --export-dir ./out --json
notesctl table <id-or-uuid> --json      # decode native tables
notesctl drawing <id-or-uuid> --svg     # classic PencilKit drawings
notesctl paper <id-or-uuid> --svg       # modern PaperKit drawings
notesctl paper <id-or-uuid> --png drawing.png
notesctl paper --analyze-svg drawing.svg --json
```

`table`, `drawing`, and `paper` return items in the order they appear in the
note. Each attachment row separates `assetPaths` (the attachment's own files)
from `previewPath` (the thumbnail Notes rendered). A preview never proves that
the original file downloaded. `--first-image` rules are in
[Commands → Read](commands.md#read).

Drawing support depends on the macOS version. On macOS 26 Tahoe you get
classic drawings, the raster image stored with each Paper drawing, and local
SVG analysis. Reading Paper drawings as vectors and writing new ones need
macOS 27 Golden Gate. Check `capabilities.features.paperVectorDecode.available`
before you depend on vector output. [SVG to Paper](svg-to-paper.md) covers the
details.

## Export

```bash
notesctl export --folder "Notes" --export-format markdown
notesctl export --folder "Notes" --export-format html --output notes.html
notesctl export --folder "Notes" --export-format html --no-embed-assets --output notes.html
notesctl export --note <id-or-uuid> --template standard-markdown --output note.md --json
```

Without `--export-format` or a template, the export is JSON. An export is a
readable copy, not a backup. Markdown keeps a note's text, lists, tables, and
most formatting when you import it again with `--private`; add `--no-header` to
leave out the ID, folder, and date lines. Attachments, text color, and highlight
colors don't come back. A folder
export is one document: `import-markdown` never splits it back into separate
notes.

HTML keeps decoded tables, attachments and link cards in body order, and
drawings. Drawings become SVG when possible, with the Notes preview as a
fallback. By default each asset up to 10 MiB is embedded, so the result is one
self-contained file. `--no-embed-assets` needs `--output` and copies assets into
a `<output-stem>.assets` folder next to it; `--assets-dir` picks another
folder. Missing or oversized assets show a visible "unavailable" marker. The
[safety model](safety.md#side-effects-of-read-commands) covers how exports
handle existing files and failures.

Markdown exports can use a template, a JSON file that maps each kind of Notes
content to the Markdown your site expects. Templates are data only and cannot
run code. `notesctl template editor` opens a visual editor in your browser.
See [Markdown templates](markdown-templates.md).

## Create and write notes

Public writes ask Notes.app to make the change through Automation (Apple's
scripting interface for apps). No private APIs are involved.

```bash
notesctl create --title "Draft" --body "Hello" --json
notesctl create --title "Draft" --body "Hello" --folder "Projects" --json
notesctl import-markdown --file note.md --title "Imported" --folder "Projects" --json
notesctl mkfolder "Projects" --json
```

Without `--folder`, the note goes to the default folder of the default
account. A folder name is case-sensitive and must match exactly one folder
across all accounts. If it matches none or several, the command writes
nothing. Use `--private` with an exact folder identifier from `folders --json`
instead.

Changing an existing note takes two steps. The first command plans the change
and returns a `revisionBefore` token. The second applies that exact plan and
refuses if the note changed in between. These commands take the Automation ID
that `create` returns (`automationId`), not a Notes UUID:

```bash
notesctl append --id <automation-id> --text "More text" --dry-run --json
notesctl append --id <automation-id> --text "More text" --if-revision <revisionBefore> --json
notesctl prepend --id <automation-id> --text "Top line" --dry-run --json
notesctl prepend --id <automation-id> --text "Top line" --if-revision <revisionBefore> --json
notesctl move <automation-id> --folder "Archive" --dry-run --json
notesctl move <automation-id> --folder "Archive" --if-revision <revisionBefore> --json
notesctl delete <automation-id> --dry-run --json
notesctl delete <automation-id> --if-revision <revisionBefore> --json
```

**`append`, `prepend`, and `import-markdown --append-to` only work on simple
notes.** Notes.app adds text by rebuilding the whole note from simplified HTML.
That turns checklists into bullets, loses their ticks, and drops tags, note
links, dividers, highlights, and native headings. So NotesCTL reads the stored
note first. If the note holds anything the rebuild would lose, or anything
NotesCTL can't read, both the dry run and the write stop with
`unsupported_note`, name what they found, and leave the note as it was. Use
`compose --mode append` for those notes; the error prints the command.

For headings, checklists, tables, attachments, and native formatting, use
`compose` and the other deep writes. A deep write goes through Apple's own
Notes frameworks by way of NotesCTL's private helper instead of Notes.app
automation, and takes Notes UUIDs. Deleting an empty folder is a deep write
too. See [Deep writes](deep-writes.md).

### Import Markdown

`import-markdown` reads `--file`, `--text`, or stdin. It either creates a new
note or appends to an existing one:

- Create always makes a fresh note, even if one with that title exists. If the
  Markdown starts with exactly `# <title>` (same case and spacing), create
  drops that line, because the title is added separately.
- Append keeps the complete source. It follows the same two-step review as
  the writes above. Public append takes an Automation ID with `--append-to`,
  or the first title match with `--append-title` plus `--unguarded`. Private
  append takes the exact note UUID.
- Every blank line stays, except inside a list, where it would restart the
  numbering. Create also puts one under the title. Another marker (`*` after
  `-`, `1)` after `1.`) starts another list.
- A Markdown hard break (two spaces or a backslash at the end of a line)
  becomes a line break inside the paragraph, like Shift-Return in Notes. For
  plain single newlines, `--line-breaks space` joins the lines, `soft` keeps
  each break inside the paragraph, and `paragraph` starts a new paragraph for
  each line. Without the flag, private import uses `space` and public import
  uses `paragraph`. See [Line breaks](commands.md#line-breaks).
- Private import reads `<u>`, `<sup>`, `<sub>`, `<mark>`, and `==highlight==`, the
  marks that export writes, and keeps a numbered list's first number. Notes.app can
  keep only the underline, so public import leaves the rest out and says so in
  `warnings`.
- Fenced code blocks stay literal. Public import turns each one into a single
  preformatted block and never reads its lines as headings, lists, or
  emphasis. An image (`![alt](url)`) becomes a link labeled with its alt
  text, so Notes never fetches it.
- Public import turns task items into ordinary list rows that start with `☐`
  or `☑`. Use `--private` when they must become real Notes checklists.
- Both routes keep nested lists and tables. If something can't be kept, such as
  an image or a table's column alignment, the result says so in `warnings`.
- Private import maps `#` to the Notes Title style, `##` to Heading, and `###`
  and deeper to Subheading, the reverse of `export`.

```bash
notesctl --private import-markdown --file note.md --title "Imported" --folder <folder-identifier> --json
notesctl --private import-markdown --file poem.md --title "Poem" --line-breaks soft --json
notesctl --private import-markdown --file update.md --append-to <note-uuid> --dry-run --json
notesctl --private import-markdown --file update.md --append-to <note-uuid> --if-revision <revisionBefore> --json
```

Private create returns `status: "created"`, `created: true`, and the new UUID.
Private append returns `status: "updated"` and `created: false`.

### Timeouts and formatting

Public writes time out after 12 seconds by default; `--timeout` accepts 1 to
120. With `--private`, the default is 30 seconds. A timeout means the outcome
is unknown: inspect the note before you retry.

A public append or prepend also gives every paragraph a new identity, so
[section and paragraph links](paragraph-links.md) into that note stop working.
Deep writes keep them. See
[Commands → Write](commands.md#write-public-via-notesctl-bridge) and the
[safety model](safety.md).

## Sync

```bash
notesctl sync-status --note <id>  # has this Mac uploaded the note?
notesctl sync-nudge --json        # create and delete a throwaway note to wake sync
notesctl sync-push --json         # start Notes.app's launch-time sync
```

`sync-status --note` only reads. After a reviewed deep write, pass the
`syncReceipt` it printed to `sync-status --receipt <syncReceipt> --wait 20` to
wait for that change to upload. [Sync status for one note](commands.md#sync-status-for-one-note)
explains the answers.

`sync-push` quits and relaunches Notes.app. Agents should ask you before they
run it.
`sync-push --verify-folder <identifier>` also confirms that Notes.app picked
up a folder made with `--private mkfolder`. Neither command proves upload or
download; check the change on another device.

## Transcription

```bash
notesctl transcribe <id-or-uuid> --locale en-US --json   # offline, on-device
notesctl transcribe <id-or-uuid> --stored --json          # Notes' own transcript
```

Offline transcription runs on the Mac through `notesctl-transcribe` and needs
Speech Recognition permission. `--stored` reads the transcript Notes already
made, through the private helper. See the
[transcription helper contract](transcribe-helper.md).

## Which identifier goes where

A note has three identifiers, and they are not interchangeable. Copy them from
JSON output.

| Identifier | JSON field | Used by |
| --- | --- | --- |
| NotesCTL numeric ID | `id` | Read commands such as `show` and `export --note` |
| Notes UUID | `identifier` | The same read commands, and every deep write |
| Automation ID | `automationId`, from `create`, `import-markdown` (a new note), or `selection` | Public `append`, `prepend`, `move`, `delete`, and `import-markdown --append-to` |

The [identifier acceptance matrix](commands.md#identifier-acceptance-matrix)
covers folders, accounts, attachments, and paragraphs.

## JSON output for scripts

Add `--json` to any command. Validation and execution errors exit 1 with
`{"status":"error","code":"...","message":"..."}`. Diagnostic, status, and
aggregate commands can instead exit 1 with command-specific JSON; read their
documented `status`, `available`, and `code` fields. Usage errors exit 2.

A result too large to send back fails with `broker_output_too_large`. Ask for
less with `--limit`, `--folder`, or one note, or write to a file with
`--output` if the command has it.

Ignore keys you do not recognize, and treat `null` as unknown, never as zero
or empty. JSON you pass in may not use `NaN`, `Infinity`, or `-Infinity`, and
structured `compose` documents reject unknown top-level keys. The full contract
is in [Commands → JSON contract](commands.md#json-contract).

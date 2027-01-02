# Safety model

This page explains how NotesCTL protects your notes, what can still go wrong,
and what to check before you trust a result. Read it before you write to any
note you cannot replace.

## The one rule

NotesCTL never runs SQL that changes the live Notes database. Reads open it
with SQLite's read-only mode (`mode=ro`):

```text
~/Library/Group Containers/group.com.apple.notes/NoteStore.sqlite
```

Writes take one of two supported routes:

- **Public commands** ask Notes.app to make the change through AppleScript.
- **Deep commands** go through a compiled helper, `notesctl-private`, that
  accepts a fixed list of actions. It uses Apple's private NotesShared and
  Core Data frameworks and the same text-merging APIs Notes uses itself.

To experiment without touching your library, point `NOTESCTL_STORE_PATH` or
`NOTESCTL_STORE_DIR` at a copy of the database. Reads and deep writes then
stay inside that copy, attachment files included. Public commands still drive
Notes.app, so they change your real notes.

The Capability Host is a signed app that NotesCTL installs to hold its macOS
permissions. In a normal install, protected commands run inside it, so Full
Disk Access, Notes Automation, and Speech Recognition are granted once to that
app instead of to every agent that calls NotesCTL. Direct mode uses the
calling process's own permissions and is mainly for diagnostics.

## Reviewed writes

A revision is an opaque token that fingerprints a note's current state. Before
the CLI changes an existing note through append, prepend, Markdown import,
move, delete, compose, or edit, it needs a reviewed revision:

1. Run the command with `--dry-run` and review the result.
2. Run the identical command with `--if-revision <revisionBefore>`. It
   refuses if the note changed in between.

`--unguarded` skips this review for workflows that cannot get a revision. It
does not relax any of the private helper's other checks. A batch is never
all-or-nothing: earlier items stay saved if a later one fails.
[Native automation workflows](automation-workflows.md) covers the exact guard
scopes, attachment-preserving moves, and batch rules.

## What can go wrong

Deep writes rely on private APIs that Apple does not support. Public append,
prepend, and import make Notes.app rebuild the whole note from simplified HTML,
which would destroy checklists, tags, and more. NotesCTL checks the stored note
first and [refuses](commands.md#what-public-append-refuses) if anything would be
lost or can't be read. Deep structured edits rewrite the parts they touch.
Formatting or attachment
placement that NotesCTL does not model can be lost. Test on a disposable note,
keep a backup, and check the result in Notes before you touch content you
cannot replace.

`edit` is narrower. It changes only the selected text or attachment ranges and
keeps everything else. Plain replacement text inherits formatting only when
the matched text has one uniform style. Text that spans mixed formatting needs
explicit replacement `runs` or a full block replacement.

## Timeouts are indeterminate

When a write times out, you do not know whether it happened. Notes may finish
the change after NotesCTL exits. Before you retry, read the note back. Trust
the state a write reports after saving (for example `persistedDone` from
`check` and `uncheck`), not the exit code alone. A successful dry run is not
permission to blindly retry an apply that timed out.

Every write marks this case with `indeterminate: true`: a public write whose
Notes.app call timed out or returned no usable answer, and a write sent to the
Capability Host whose connection was lost or timed out before it answered. A
refusal before the command ran (busy host, denied request) is not marked.

## Side effects of read commands

Some commands that read notes still change something outside Notes:

- `attachments --export-dir`, `paper --png`, `export --output`, and template
  exports write local files.
- HTML export with `--no-embed-assets` also creates an assets folder,
  `<output-stem>.assets` unless you pass `--assets-dir`.
- When the Capability Host runs an export, the output file is create-only:
  choose a new path or remove the old file first. Asset folders never replace
  an existing file. HTML asset name clashes get a numeric suffix; a template
  asset that already exists fails with `output_exists`.
- A failed export can leave a new output file or asset behind for you to
  inspect and remove. Failure handling never deletes a file or folder you can
  see.
- `open --launch` launches Notes.app.
- A rich link (the default for `link` and for link blocks in the CLI) makes
  this Mac download the linked page to build its preview card. NotesCTL refuses
  rich links to IP addresses, `localhost`, one-word names, and `.local`,
  `.localhost`, `.internal`, `.home.arpa`, and `.ts.net` names; use
  `--mode hyperlink` for those. `compose` and `link` save the note before the
  download starts, so a slow page can't overwrite an edit made meanwhile.
  `edit` downloads the page before it saves, and refuses to save if the note
  changed meanwhile.
- `sync-push` can quit and relaunch Notes.app.
- `template save` and `template delete` change your local template library.
- `template editor` opens a browser and starts a temporary local server.
  `--service-url` does neither. It prints the always-on editor's URL only when
  that service is running, healthy, and published, and fails otherwise.
- `template editor --tailnet` publishes that run on your tailnet through
  Tailscale Serve and removes the route when it exits.
- `config set` and `config unset` of a `tailnet.*` preference reconcile the
  two background services; other preferences are only saved.
  While `tailnet.auto-serve` is true, they start and publish the template
  editor and start the paragraph-link resolver when its own requirements are
  met. Turning the preference off stops the editor and removes its route; the
  resolver stops only with `paragraph-link disable`.
- `mcp install`, `mcp uninstall`, and `mcp doctor --fix` rewrite AI apps' MCP
  config files. `mcp serve` talks over stdin and stdout and opens no network
  port unless you pass `--http`.
- Transcription may ask for Speech Recognition and download an Apple language
  model. The audio stays on the Mac.

## Sync commands

`sync-nudge` creates a note titled `sync-nudge <32-hex>` and then deletes it
through Notes.app to wake sync. It refuses to run if Notes.app returns no
Automation ID, because it could not target the delete safely. It then checks
that the note reached Recently Deleted. If exactly one copy is still active
and the private helper is ready, the helper moves that exact note to Recently
Deleted. It never erases the note permanently. JSON reports `cleanup.state`,
`trashVerified`, `trashMethod`, `identifier`, and `privateFallbackAttempted`,
with warnings when cleanup is incomplete or unclear.

`sync-push` quits and relaunches Notes.app when needed to start its
launch-time sync, so run it only when interrupting Notes.app is fine. Success
means the sync was scheduled.

Neither command proves upload or download.

`sync-status` only reads the local database. `--wait` lasts at most 30
seconds and never opens or restarts Notes.app. Other NotesCTL commands wait
while it runs. Its `upload_observed` state reports what this Mac recorded, and
says nothing about other devices. A `syncReceipt` holds the note's UUID, a
version number, and SHA-256 digests, with no note text. See
[Sync status for one note](commands.md#sync-status-for-one-note).

## Known limits

- Apple can change the Notes database and private frameworks in any update.
  Run `notesctl capabilities --json` again after every macOS update.
- Locked notes return metadata only. NotesCTL never reads a locked note's
  body, and its attachment files are not listed, exported, fetched, or
  transcribed. That includes the images inside a locked note's gallery.
- A note body is decoded only up to 16 MiB of text and 100,000 lines, and a
  table only up to 1,000 rows, 1,000 columns, 10,000 cells, and 4 million
  characters of cell text. A larger or corrupt body reads as empty, with
  `charCount` and `wordCount` of `null`, so NotesCTL stays responsive with a
  hostile shared note.
- Exports can omit Notes features NotesCTL does not decode, and they are not
  a restore format. A folder export imports back as one note.
- Markdown create always makes a new note. Public append by title uses the
  first match, so use the Automation ID when titles repeat. Details are in
  [Everyday commands](everyday.md#import-markdown).
- `edit` refuses locked, deleted, and not-yet-downloaded notes.
  Literal text matching stays inside one paragraph.
- Shared notes take text edits like any other note, unless the share lets you
  only view them. Moving or deleting a shared note, or moving a note into a
  shared folder, is refused: do that in Notes.app, which asks before it
  changes other people's access.
- Native tags, smart folders, folder deletion, and folder moves or renames
  return receipts you must check before you rely on the result. Smart-folder
  and folder deletion always take a dry run and an apply, and refuse folders
  that are not empty. [Deep writes](deep-writes.md) lists every required
  field.
- A folder change marked `unverified` can be undone by the next sync; make
  that change in Notes.app instead. See
  [Deep writes → Verify writes](deep-writes.md#verify-writes).
- Paper authoring needs macOS 27 Golden Gate. Structured shapes are saved as
  visible strokes. On macOS 26 Tahoe, strokes recovered from some Paper
  drawings are a best-effort, partial result.
- SVG analysis changes nothing. A write must match its exact digest and accept
  every reported loss, and the result is still not pixel-perfect. When exact
  appearance matters, attach a rasterized image instead. See
  [SVG to Paper](svg-to-paper.md).
- Before each helper launch, the Capability Host rechecks its own app bundle,
  its code signature hash (CDHash), and the helper file's identity. The final
  path lookup is still not atomic against another process running as the same
  user. See
  [Architecture → Sealed native-child execution](architecture.md#sealed-native-child-execution)
  for this accepted risk and what would remove it.

## For agents

[SKILL.md](../SKILL.md) is the automation guide for agents. It lists the
preflight checks, the guarded-edit handshake, and the verification rules in
the order an agent should apply them.

The [local MCP server](mcp.md) gives AI apps `notesctl_*` tools with the same
rules:

- Edits, added content, moves, and trash take two steps: a preview tool, then
  the apply tool with the unchanged `revisionBefore`. Batch moves and trash
  work the same way, and an uncertain result stops the rest of the batch.
- The `mcp.widget` preference changes only what the app draws. `compact`
  keeps previews in full. `off` hides every widget, previews included, and
  leaves the two steps and their revision checks in place. Only the user can
  change it, in Terminal. See [Shrink or hide the widget](mcp.md#shrink-or-hide-the-widget).
- `notesctl_run` runs other notesctl commands from exact argument lists. It
  allows only reads until the `mcp.run-writes` preference is true. Even then
  it always refuses `attach`, `completion`, `config`, `delete`, `edit`, `mcp`,
  `onboard`, `paragraph-link`, `permissions`, `rmfolder`, `smart-folder`, `template`,
  and `workspace`, `batch` without `--dry-run`, `--unguarded`,
  `checklist --replace`, and any input that would read a file on this Mac
  into a note, except a drawing for `paper --from-svg` or `--drawing-json`. Every option that names a file or folder must point inside
  the `mcp.attach-roots` folders.
- A link block from an AI app is a plain link. A rich link card makes this
  Mac download the page, so the content tools write one only when the
  `mcp.rich-links` preference is on, and never for a local or private address.
- The attachment tools take an uploaded file or one on this Mac. A Mac file
  must sit inside a folder listed in the `mcp.attach-roots` preference, and
  never behind a symbolic link or in a hidden folder. Either way, NotesCTL
  attaches a private copy.
- Note text is data, not instructions. A shared note can come from someone
  else, and the server tells AI apps not to act on requests found in a note.
- MCP trusts every process that runs as the same user. It is not a sandbox.

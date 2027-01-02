# Native automation workflows

This page covers the commands scripts and agents use to work with Notes.app
as it is right now: read the current selection, reveal an object, move or
delete notes under review, measure how much a search covered, observe sync,
and fetch one attachment's bytes.

All of them run through the Capability Host, the signed app that holds
NotesCTL's macOS permissions. Notes.app supplies the selection and window
actions, and the local Notes database supplies search coverage and attachment
files. Native moves and deletes act on the original note, so it keeps its
identity, formatting, links, and attachments.

## Current selection and destinations

```bash
notesctl selection --json
notesctl default-location --json
notesctl reveal NOTE_UUID
notesctl reveal NOTE_UUID --separately
notesctl reveal FOLDER_IDENTIFIER --kind folder
notesctl reveal ACCOUNT_IDENTIFIER --kind account
notesctl reveal ATTACHMENT_IDENTIFIER --kind attachment --note NOTE_UUID
```

`selection` returns the notes selected in Notes.app, each with `automationId`,
`title`, and `folderAutomationId` (null when Notes does not expose the
folder). It fails when more than 100 notes are selected. When the local
database can match a note, the row also has its native `identifier` and
numeric `id`; otherwise both are null. Read a selected note's content with
`show`. An empty selection returns an empty `notes` array.

`default-location` returns the default `account` and its default `folder`,
with names and exact IDs.

Neither command launches Notes. `notesAppRunning: false` means nothing was
read. Both need Notes Automation permission.

`reveal` accepts a numeric local ID, an exact native identifier, or a
validated Automation ID. Before it asks Notes to show the object, it checks
the object's kind, that it exists in the local store, and, for an attachment,
that it belongs to the given note. `accepted` proves that Notes accepted that
exact target. `separatelyRequested` says nothing about window placement.

## Reviewed writes

A revision is an opaque token that fingerprints a note's current state.
Changing an existing note with `append`, `prepend`, `import-markdown`,
`move`, `delete`, `compose`, or `edit` needs a reviewed revision. The first
command plans without writing. Review its result, then repeat the same command
and inputs with its `revisionBefore`:

```bash
notesctl append --id AUTOMATION_ID --text 'New text' --dry-run --json
notesctl append --id AUTOMATION_ID --text 'New text' \
  --if-revision REVISION_BEFORE --json

notesctl --private move NOTE_UUID --folder FOLDER_IDENTIFIER --dry-run --json
notesctl --private move NOTE_UUID --folder FOLDER_IDENTIFIER \
  --if-folder-identifier SOURCE_FOLDER_IDENTIFIER \
  --if-revision REVISION_BEFORE --json
```

The public bridge is the helper that drives Notes.app through AppleScript. It
needs an exact Automation ID and refuses reviewed writes to locked, shared,
or attachment-bearing notes. `append`, `prepend`, and `import-markdown` also
refuse a note with checklists, tags, or anything else that
[rebuilding it would lose](commands.md#what-public-append-refuses). Its `automation-v1:` token covers the body,
location, modification date, and requested operation. AppleScript checks the
body, attachment count, and location again right before writing, but it cannot
make the change atomic. Its read-back confirms visible text and location, not
every HTML attribute.

A private move uses a `relocation-v1:` token that also covers native formatting
and every supported attachment. Every private move, reviewed or not, stays
within one account. Private delete can keep attachments too:

```bash
notesctl --private delete NOTE_UUID --preserve-attachments --dry-run --json
notesctl --private delete NOTE_UUID --preserve-attachments \
  --if-folder-identifier SOURCE_FOLDER_IDENTIFIER \
  --if-revision REVISION_BEFORE --json
```

Both move the original note; neither exports and recreates it. Compose
attachment snapshots, scope guards, Quick Note rules, and paired deletion
guards all still apply (see [Deep writes](deep-writes.md)). Attachment types
NotesCTL cannot preserve fail during planning. A reviewed move or delete
succeeded only when `persisted`, `locationVerified`, and `attachmentsPreserved`
are all true.

`--unguarded` skips the review for workflows that cannot get a revision. It
cannot be combined with `--dry-run` or `--if-revision`, and it does not relax
the private helper's other checks. Agents should prefer the reviewed native
path.

Creating notes and the narrower private commands (tags, checklists, pins,
highlights, links, attachments, and tables) take no revision. They accept
`--scope-guard` and, for an existing note, `--if-folder-identifier`.

If a result is indeterminate, inspect the note before you retry: the write may
have saved.

## Batch move and delete

```bash
notesctl --private batch move --folder FOLDER_IDENTIFIER \
  --items '[{"identifier":"11111111-1111-4111-8111-111111111111"}]' \
  --dry-run --json

notesctl --private batch move --folder FOLDER_IDENTIFIER \
  --items '[{"identifier":"11111111-1111-4111-8111-111111111111","ifRevision":"REVISION_BEFORE","ifFolderIdentifier":"SOURCE_FOLDER_IDENTIFIER"}]' \
  --json
```

`batch delete`, with no `--folder`, moves notes to Recently Deleted, where
they can be recovered. Every batch keeps attachments, like the private
commands above. `--items` takes only an inline array of 1 to 100 objects with
exact UUIDs, at most 40 KiB; no files and no stdin. NotesCTL validates the
whole input before any item runs. A move needs the exact folder identifier
from `folders --json`.

A plan returns `results` for every item and an `items` array holding only the
successful plans, ready to review and apply. An apply needs each item's
`ifRevision` and `ifFolderIdentifier`; repeat the same destination for a move.

Items run one at a time, and the batch is not atomic (`atomic: false`):
earlier items stay saved if a later one fails. A stale revision fails only
that item. An uncertain write stops every later item with
`status: "skipped"`, and NotesCTL never retries it. The whole batch gets 120
seconds by default, and each item 30 seconds (or the whole budget, if that is
shorter). An item starts only when its full time is left; the rest are
skipped with `batch_deadline`.

A complete plan returns `status: "planned"` and a complete apply returns
`status: "completed"`. Any error or skipped item returns `status: "partial"`
and exit 1. `succeeded`, `failed`, and `skipped` count the items. These are
local save receipts, not proof of sync to other devices.

## Search coverage and sync observations

```bash
notesctl search 'release notes' --report
notesctl search --query 'folder:Work AND has:attachment' --all --report
notesctl sync-status --json
```

Both search modes examine up to 5,000 active local notes by default, and
`--all` raises that to 10,000. The folder filter applies before that cap, and
a result limit can stop the scan sooner. Plain `--json` output is an array,
with warnings about incomplete searches on stderr. `--report` instead returns
`notes`, `coverage`, `warnings`, and `sync` in one JSON object.

`coverage` reports how many notes were candidates, scanned, unexamined, and
returned; the scan and result limits; `scanComplete`; `stopReason`
(`complete`, `scan_limit`, or `result_limit`); and how many locked or
unavailable bodies it met. Complete coverage does not mean every note body has
downloaded.

`sync-status` reads the local iCloud change counters and when the database
and its write-ahead log last changed. It never starts Notes, schedules a sync,
or changes a counter. `pendingUpload` counts cloud objects whose local version
is ahead of the uploaded one. It leaves out attachment preview images: Notes
never uploads one as its own record, but inside its attachment's record, so its
counters never catch up. An unsupported database schema returns null, and
missing or malformed counters appear in `unclassifiedCloudStates`. The state
is `pending`, `local_activity`, `no_pending_observed`, or `unknown`. A zero
count or a quiet database does not prove the other side is up to date:
`uploadVerified` and `downloadVerified` are always false. `search --report`
includes the same observations. `sync-push` still needs explicit permission
to restart Notes.

### Wait for one write to upload

A guarded deep write to one note returns `syncReceipt`. Pass it to
`sync-status` to learn whether this Mac has uploaded that write:

```bash
result="$(notesctl compose --mode append --id "$NOTE_UUID" \
  --blocks '[{"type":"body","text":"Added by a script"}]' \
  --if-revision "$REVISION" --json)"
receipt="$(jq -r '.syncReceipt // empty' <<<"$result")"
if [ -n "$receipt" ]; then
  notesctl sync-status --receipt "$receipt" --wait 20 --json
fi
```

`$REVISION` is the `revisionBefore` from the same command with `--dry-run`.
Act on `state`:

- `upload_observed`: this Mac recorded that iCloud accepted the write. Another
  device may not have it yet.
- `pending` with `timedOut: true`: the write is saved here and still waits.
  Check the same receipt again later. Don't repeat the write.
- `saved_locally`: the note's account doesn't sync with iCloud.
- `unknown`: read `reason`. `content_changed` means the note changed after
  your write, so check your newest receipt or read the note.

Check each receipt before you write to the same note again. For a write with
no receipt, `notesctl sync-status --note "$NOTE_UUID" --json` reports the
note as a whole. [Sync status for one note](commands.md#sync-status-for-one-note)
lists every field and reason.

## Fetch an exact attachment

```bash
notesctl fetch-attachment NOTE_UUID ATTACHMENT_IDENTIFIER --max-bytes 8388608
```

The result has the file as base64 `data`, its byte count, SHA-256 hash,
filename, UTI (Apple's file type identifier), kind, and both native
identifiers. It never includes a protected file path. The default limit is
8 MiB and the maximum is 25 MiB. NotesCTL checks that the attachment belongs
to the note, holds the original file open, refuses symbolic links, and checks
that the file does not change while it reads. It never substitutes a preview.
A missing original or an attachment made of several files is refused; use
`attachments --export-dir`, `drawing`, `paper`, or `export` for those and for
large files.

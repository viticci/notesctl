# Research notes

This page records how NotesCTL compares with other Apple Notes tools, and what
the project learned about Apple's private Notes frameworks and database.
Maintainers use it when they decide what to build and how.

## Other Apple Notes tools

This comparison is a snapshot from 2026-07-07, based on each project's
repository or package page. Recheck a project before you cite it.

| Tool | Approach | Strength | Limit |
| --- | --- | --- | --- |
| `xwmx/notes-app-cli` | AppleScript CLI | Create, list, view, update, delete, and export | Depends on Notes.app scripting; its README warns about formatting and attachment loss when editing |
| `RhetTbull/macnotesapp` | Python wrapper around Notes.app scripting | Add, read, edit, delete, move, and folder operations | Goes through Notes.app, so reads are not direct |
| `antoniorodr/memo` | Python CLI for Notes and Reminders | Keyboard-driven CLI covering both apps; documents how it handles images while editing | AppleScript-based; documented limits on image placement |
| `angelespejo/apple-notes-cli` | AppleScript shell tooling | Simple commands for app, folder, and note operations | Small, with little documentation of the data model |
| `RhetTbull/apple-notes-parser` | SQLite parser, library, and CLI | Reads the database directly for export, search, tags, and attachments | Read-only |
| `dogsheep/apple-notes-to-sqlite` | Export to SQLite | Archive workflow with normalized note and folder tables | One-way export |
| `threeplanetssoftware/apple_cloud_notes_parser` | Forensic Ruby parser | Deep parsing of the store and backups, attachment extraction | Built for forensics, not daily use |
| `KrauseFx/notes-exporter` | Export and migration | Historical migration context | Uses an old database export path; not a read/write CLI |

Sources:

- https://github.com/xwmx/notes-app-cli
- https://pypi.org/project/macnotesapp/
- https://github.com/antoniorodr/memo
- https://antoniorodr.github.io/memo/
- https://github.com/angelespejo/apple-notes-cli
- https://github.com/RhetTbull/apple-notes-parser
- https://github.com/dogsheep/apple-notes-to-sqlite
- https://github.com/threeplanetssoftware/apple_cloud_notes_parser
- https://github.com/KrauseFx/notes-exporter

NotesCTL differs in combining direct reads with two write paths. It reads the
local Notes database and returns JSON. Ordinary writes go through Notes.app
with AppleScript, using the public bridge `notesctl-bridge` (see
[bridge-contract.md](bridge-contract.md)). Structured writes (compose,
in-place edits, native attachments, folders, tags, tables, links, smart
folders, transcripts, and Paper drawings) go through the private helper
`notesctl-private` (see [private-helper.md](private-helper.md)).

## Private framework discovery

Apple Notes is built on the private
`/System/Library/PrivateFrameworks/NotesShared.framework`, the Notes
counterpart of ReminderKit for Reminders. It exposes a Core Data model of
`IC*` classes with write methods. The helper uses these:

- `ICNoteContext` and `ICPersistentContainer`: the managed-object context,
  per-account stores, and `saveImmediately`.
- `ICNote`: `+newEmptyNoteInFolder:`, `+newNoteWithoutIdentifierInFolder:`,
  `+deleteNote:`, `setIsPinned:`, `changePinStatusIfPossible`, `setFolder:`,
  `markForDeletion`, `addAttachmentWithUTI:data:filename:...`,
  `addTableAttachment`, and `addURLAttachmentWithURL:`.
- `ICFolder`: `+newFolderInParentFolder:`, `+newFolderInAccount:`,
  `setSmartFolderQueryJSON:`, `setTitle:`, and `setFolderType:`.
- `ICAccount`, `ICAttachment` and its typed models, `ICHashtag`, and `ICTable`.

The integration code is `notesctl-private.m`, documented in
[private-helper.md](private-helper.md). Class and method dumps are not kept in
the repository because they are specific to one OS build.

Notes has no public framework like EventKit, so the only public write path is
AppleScript to Notes.app. Everything richer goes through NotesShared.

## Local database

The live store is:

```text
~/Library/Group Containers/group.com.apple.notes/NoteStore.sqlite
```

Most objects live in one Core Data table, `ZICCLOUDSYNCINGOBJECT`, with an
entity column (`Z_ENT`) that says what each row is. Note bodies live in
`ZICNOTEDATA.ZDATA` as gzip-compressed, protobuf-like data. Smart folders are
folder rows with `ZFOLDERTYPE=2` and a `ZSMARTFOLDERQUERYJSON` query.

### Sync fields

`sync-status --note` and `--receipt` read these fields, checked on macOS 27:

- `ZCLOUDSTATE` points to a `ZICCLOUDSTATE` row. `ZCURRENTLOCALVERSION` above
  `ZLATESTVERSIONSYNCEDTOCLOUD` means a change waits for upload. A note that
  arrived from another device has both at 0. `ZINCLOUD` says iCloud has it.
- `ZSERVERRECORDDATA` is a keyed archive of the CloudKit record's system
  fields. NotesCTL reads `ETag` and `KnownToServer` from its top level. Other
  fields in the archive differ between copies of the same revision, so only
  the ETag identifies a revision.
- `ZACCOUNTTYPE` 1 is an iCloud account. Notes in a local account also carry
  counters, which never catch up.
- `ZISSHAREDIRTY` is set on the root of a share when it is edited or moved.
  Notes' own upload check ignores it, and it was still set on shared notes
  last changed days or years earlier.

## Deep-write findings

Rich writes need the private helper; AppleScript alone cannot reach them.
`notesctl-private` is an Objective-C helper that loads `NotesShared.framework`
at runtime and accepts requests behind a protocol-version-21 handshake and a
fixed list of 29 actions. Deep writes need Full Disk Access in the process
that hosts the Core Data context. The Capability Host, the signed app that
holds NotesCTL's macOS permissions, runs that process, so switching agent
apps needs no new grant. `notesctl capabilities` checks the context on a given
Mac. Recheck after every macOS update.

Production writes use Notes' own text-merging objects (a CRDT, the data type
Notes uses to merge edits across devices) and managed objects. Python never
rewrites a note body.

SVG-to-Paper keeps raw SVG out of native code. A Python analyzer parses and
converts the SVG in the calling process on Tahoe and Golden Gate, without
opening Notes or calling a helper. A Golden Gate write analyzes the file
again, checks the digest and the accepted losses, and sends only the bounded
converted drawing to `notesctl-private`, which runs the sealed
`notesctl-paperkit-create` executable. See [SVG to Paper](svg-to-paper.md).

Notes' App Intents metadata lists **Replace Selected Text** and **Update
Note** actions. The metadata alone does not show a stable way to target one
note UUID, apply a batch against one snapshot, reject overlapping edits, or
compare against a revision token. NotesCTL therefore uses its private
`edit_note` action for in-place edits, which provides exact UUIDs, dry runs,
atomic batches, and verification.

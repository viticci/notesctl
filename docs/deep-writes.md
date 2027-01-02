# Deep writes

A deep write is a change that Notes.app automation cannot make: structured
documents, in-place edits, native tags, checklists, tables, attachments,
highlights, section links, and PaperKit drawings. Deep writes go through the
compiled `notesctl-private` helper. It loads Apple's private
`NotesShared.framework` and uses the same native APIs Notes uses. It never
runs SQL against the live store.

Installed commands run the helper inside the Capability Host, the signed app
that holds NotesCTL's macOS permissions, so Full Disk Access is granted once
for every local agent.

Read the [safety model](safety.md) before you write to anything you care
about. Every command and flag is in
[Commands → Deep write](commands.md#deep-write-via-notesctl-private-most-commands-require---private),
and the helper's request format is in the
[private helper reference](private-helper.md).

## Before you start

Apple does not support these private APIs, and any macOS update can break
them. Check before every deep-write session:

```bash
notesctl capabilities --json    # must report available: true
```

On macOS 26 Tahoe, core deep writes work once that live check passes, and
native tags and smart folders work when their own checks pass. Native
section-link chips and Paper authoring need macOS 27 Golden Gate and their
helpers.

In a script, read `capabilities.features` and require the `available` value of
the feature you need: `coreDeepWrites`, `nativeTags`, `smartFolders`,
`sectionLinkChips`, or `paperAuthoring`. `supportedActions` lists what the
helper protocol knows, not whether the private APIs work on the current OS.
[Install → Compatibility](install.md#compatibility) has the whole feature
list.

Most deep writes need the global `--private` flag and take Notes UUIDs, not
the Automation IDs that public writes use. `compose`, paragraph-link commands,
and `transcribe --stored` pick the helper automatically. A destination must be
an ordinary folder: the helper refuses a smart folder before it creates or
moves a note, composes a new note, or creates a folder or smart folder under
`--parent`.

## Examples

```bash
notesctl --private pin <note-uuid> --json
notesctl --private create --title "Draft" --body "Hello" --folder <folder-identifier> --json
notesctl --private move <note-uuid> --folder <folder-identifier> --dry-run --json
notesctl --private move <note-uuid> --folder <folder-identifier> --if-folder-identifier <folderIdentifier> --if-revision <revisionBefore> --json
notesctl --private mkfolder "Subfolder" --parent <folder-identifier> --json
notesctl --private rename <folder-uuid> "New name" --json
notesctl --private checklist <note-uuid> "One" "Two" --json
notesctl --private check <note-uuid> --match "One" --json
notesctl --private add-tag <note-uuid> Coding --json
notesctl --private highlight <note-uuid> Mint --match "deadline" --json
notesctl --private link https://example.com --id <note-uuid> --json
notesctl --private attach --file ./report.pdf --id <note-uuid> --json
notesctl --private add-table <note-uuid> --rows '[["A","B"],["1","2"]]' --json
notesctl --private link-section <note-uuid> --heading "Overview" --json   # macOS 27 Golden Gate
notesctl paper --analyze-svg drawing.svg --json                           # Tahoe and Golden Gate
notesctl --private paper <note-uuid> --from-svg drawing.svg \
  --if-svg-analysis <analysisDigest> --json                              # macOS 27 Golden Gate
notesctl --private smart-folder create "Coding" \
  --query-json '{"entity":"note","type":{"and":[{"tag":"Coding"}]}}' --json
notesctl --private smart-folder delete <folder-identifier> --dry-run \
  --if-title "Old Smart Folder" --if-current-query-json '<smartQuery>' \
  --if-account-identifier <account-identifier> --if-root --json
notesctl --private rmfolder <folder-identifier> --dry-run \
  --if-title "Old Folder" --if-account-identifier <account-identifier> --if-root --json
```

Tags become real Notes tag pills (`ICHashtag`), tables are native Notes
tables, attachments get a verified inline glyph, and highlights use Notes' own
highlight attribute.

### Checklists

`check` and `uncheck` pick one item. `--match` compares item text without
regard to case; an exact match wins over a partial one, and a match that fits
several items fails. `--index` is the item's 0-based position among all
checklist items in the note, in document order, empty items included. Read
`persistedDone` in the result to confirm the saved state.

### Drawings from SVG

`paper --analyze-svg` checks an SVG file and changes nothing. It works on
Tahoe and Golden Gate, opens no Notes store, and calls no helper. On Golden
Gate, `paper --from-svg` analyzes the file again and writes it as a native
Paper drawing, bound to the digest from your analysis. `--drawing-json`
writes a drawing that is already structured. `paperAuthoring.available` gates
both. See [SVG to Paper](svg-to-paper.md).

### Note links

`link --mode note --to <other-note-uuid> --id <note-uuid>` adds a link to
another note: the link Notes makes with "Use Note Title as Name". Notes shows
the linked note's current title, so the link follows a rename, and `links`
reports it as `kind: note`. The link goes at the end of the note, or at the
end of one paragraph with `--after-match`. To put one inside a sentence, use
a `{"noteLink": "<note-uuid>"}` run in `compose`.

### Section links

On macOS 27 Golden Gate, when `sectionLinkChips.available` is true,
`link-section` inserts a native in-note link to a heading. It links only to a
paragraph ID that is stored in the target note. A heading with no stored ID,
which is common in notes last edited before iOS 18, gets one saved first, so
the command can also change the target note. For links to any paragraph that
survive edits, see [paragraph links](paragraph-links.md).

### Tags

`add-tag` adds only the missing tags, as pills at the end of the note, so a
retry is safe. `remove-tag` deletes only the matching pills and keeps the
spaces and text around them. The tag can still appear in the Tags browser, and
removing an absent tag changes nothing. Tag names reach Apple's own tag cleanup
unchanged, so punctuation, emoji, and other Unicode stay intact. A tag is one
word: a name with a space is refused. One call accepts up to 128 tags.

After an add, require `persisted`, `placementVerified`,
`tokenIdentifiersVerified: true`, `nativeTagQueryVerified: true`, one entry in
`tagOccurrences` per requested tag, and an empty `duplicateTags`. After a
remove, require `removalVerified: true` and `nativeTagQueryExcluded: true`. A
check that fails after the save is committed and indeterminate: inspect before
you retry.

### Smart folders

`smart-folder create` takes an agent-friendly query, resolves tags, folders,
and people inside the destination account, and asks NotesShared to produce the
exact query Notes stores. Missing, ambiguous, cross-account, or invalid
filters fail before anything is saved. The query format is in
[Commands → Smart-folder query JSON](commands.md#smart-folder-query-json-schema).

Repeating the same destination, title, and query returns the existing folder
without saving. If a folder with that title already exists in the destination
with a different query, or is not a smart folder, the command fails before any
change. To repair an existing folder's query, pass `--repair-existing` and its
exact current query (`smartQuery` in `smart-folders --json`) in
`--if-current-query-json`.

For a new folder, require `nativeQueryValidated: true`, `persisted: true`,
`titleDurability: "stamped"`, and `durabilityVerified: true`, and compare
`queryJSON`, `resolvedTags`, and `accountIdentifier` with what you asked for.
A folder under `--parent` also needs `parentDurability: "stamped"`. An
existing folder can report `durabilityVerified: false`, so inspect it before
you rely on it.

### Deleting folders

`smart-folder delete` and `rmfolder` each delete one exact, empty folder: a
smart folder or an ordinary one. Both take a dry run, then an apply. Copy the
folder's `identifier`, title, `accountIdentifier`, and `parentIdentifier` from
a fresh `smart-folders --json` or `folders --json`; the dry run binds them
(and, for a smart folder, its query) into `revisionBefore`, and the apply
repeats every guard.

Both refuse folders that hold notes or subfolders. `rmfolder` also refuses
Recently Deleted, smart, system, default, and shared folders, with no
override. It marks the folder deleted in the store so it does not come back
after Notes.app relaunches.

Both require `status: "deleted"`, `committed: true`, `persisted: true`, and
`tombstoneVerified: true`. `pushScheduled` and `pushState` say whether the
change uploads at Notes.app's next launch (`queued`) or still needs
`sync-push` or a relaunch (`stranded`). A check that fails after the save is
committed and indeterminate.

## Structured compose

`compose` writes one ordered document in create, append, or prepend mode. A
document can hold headings, body text with formatting runs and links to
other notes, lists, checklists, quotes, code, dividers, links, attachments,
and tables:

```bash
echo '{"mode":"create","title":"Review","blocks":[
  {"type":"heading","text":"Highlights"},
  {"type":"checklist","items":["Draft","Publish"]}
]}' | notesctl compose --json
```

Input can come from `--file`, `--blocks`, or stdin. Start from the
[validated compose example](../examples/compose.json). Block types, run
attributes, and validation rules are in
[Commands → Deep write](commands.md#deep-write-via-notesctl-private-most-commands-require---private).

## In-place editing

`edit` changes selected text or attachment ranges inside an existing note in
one atomic request and keeps everything else:

```bash
notesctl --private edit <note-uuid> --old "Draft" --new "Published" \
  --scope body --expected-count 1 --dry-run --json
```

Matching is literal, exact, case-sensitive, and stays inside one paragraph.
There is no regex. The default scope, `body`, leaves out the title; when the
text is only there, the error names the scope to use. `edit` refuses locked, deleted, and not-yet-downloaded
notes, and shared notes you can only view. Batches of several operations,
inserting after an anchor paragraph, and blank, styled, and attachment
selectors are in
[Commands → Generalized in-place editing](commands.md#generalized-in-place-editing).
Start batch documents from the [validated edit example](../examples/edit.json).

## The dry-run and revision handshake

Every guarded change (`edit`, `compose` append and prepend, `import-markdown`
into an existing note, private `move` and `delete`, `rmfolder`, and
`smart-folder delete`) takes two steps:

1. Run the exact operation with `--dry-run`. It resolves everything without
   changing the note and returns a non-empty `revisionBefore` token.
2. Run the identical operation with `--if-revision <revisionBefore>`. If the
   note changed in between, the helper returns `revision_conflict` and nothing
   changes.

A missing or empty `revisionBefore` means the dry run failed. Never build a
different request between the two steps. An apply that times out is
indeterminate: inspect the note before you retry.

An apply that saves a change to one note also returns `syncReceipt`. See
[Verify writes](#verify-writes).

## Folder and scope guards

Private changes to an existing note accept
`--if-folder-identifier <expected-current-folder-identifier>`. Copy that exact
value from `folders --json`. Folder identifiers are not always UUIDs; values
such as `DefaultFolder-CloudKit` exist. Right before the change, the helper
compares the note's current folder. A note that was moved, deleted, trashed,
or has no folder returns `revision_conflict` without a change. Note
identifiers are always UUIDs.

Use `--scope-guard '<JSON-object>'` when the operation also involves a
destination folder, a folder that may move, more than one note, or a folder
tree the write must stay out of. The object has:

- `notes`: entries with `identifier` and `expectedFolderIdentifier`;
- `folders`: an array of folder identifiers;
- `forbiddenFolderIdentifiers`: an array of folder identifiers.

It must cover every note and folder the action touches. The helper walks the
live folder tree and returns `scope_conflict` before any change when a
destination or current folder sits under a forbidden folder. Every folder
value must be an exact identifier from `folders --json`; display names and
default destinations are rejected. See
[the private helper contract](private-helper.md#native-scope-guard) for the
full rules.

Some operations add more guards:

- **Copy, then delete the source.** `--guard-note` fingerprints a second note's
  `guardRevisionBefore` in the same delete transaction. It fingerprints state;
  it does not prove the copy means the same thing as the source. So wrap your
  own checks between two identical plans: take plan A, read and verify both
  notes, take plan B, require both revision pairs to equal plan A, then apply:

```bash
notesctl --private delete <source-uuid> \
  --if-revision <revisionBefore> --guard-note <target-uuid> \
  --if-guard-revision <guardRevisionBefore> --json
```

- **Quick Notes.** `--require-non-system-paper` refuses a target that is, or
  becomes, a Quick Note. Pass it in both steps when automation writes to a
  destination. Leave it off when a Quick Note is the intended target.
- **Notes with attachments.** Guarded compose and edit need a target with no
  payload attachments (images, files, link cards, tables, drawings). Inline
  tags, mentions, note links, and dividers are fingerprinted and allowed.
  `--preserve-attachments` is the explicit text-only exception, with its own
  `attachmentSnapshotDigest` handshake.

These contracts are in
[Commands → Deep write](commands.md#deep-write-via-notesctl-private-most-commands-require---private).

## Verify writes

After any change, read it back with `show --json`, `search`, or the field the
command reads back after saving (for example `persistedDone` from `check` and
`uncheck`).

`--private mkfolder --parent`, `--private move`, and `--private rename` return
durability fields: `parentDurability`, `folderDurability`, and
`titleDurability`. `stamped` means the local sync timestamp was written.
`unverified` means the next sync can undo the change, so make it in Notes.app
instead. `pushState` says whether Notes.app will upload the change, now or at
its next launch (`queued`), or still needs `sync-push` or a relaunch
(`stranded`). None of these prove upload.

To check whether this Mac uploaded a guarded write, pass the `syncReceipt`
from its result to `sync-status`:

```bash
notesctl sync-status --receipt <syncReceipt> --wait 20 --json
```

`upload_observed` means this Mac recorded that iCloud accepted the write and
the note hasn't changed since. `pending` means it still waits. `unknown` with
the reason `content_changed` means the note changed after the write. Only
reading the note on another device proves that device has it.
[Sync status for one note](commands.md#sync-status-for-one-note) has every state
and reason.

Folder writes (`mkfolder`, `rename`, `rmfolder`) also return
`notesAppRunning` and a `warnings` array. A running Notes.app does not show
these folder changes until it relaunches, so a success can still be missing
from the sidebar. Text mode prints each warning on stderr. With permission to
quit and relaunch Notes.app, `sync-push --verify-folder <identifier>` confirms
that Notes.app picked up a new folder. It still does not prove upload.

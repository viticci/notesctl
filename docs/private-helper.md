# notesctl-private helper contract

`notesctl-private` is the Objective-C helper that makes NotesCTL's **deep
writes**. A deep write changes the Notes database through Apple's private
`NotesShared.framework` and its Core Data model (`ICNote`, `ICFolder`,
`ICAccount`) instead of scripting Notes.app. The Python client
(`notesctl/private.py`) starts the helper once per request, writes one JSON
object to its stdin, and reads one JSON object from its stdout. You do not run
the helper by hand: `notesctl --private …` commands and a few automatic routes
run it for you.

`NotesShared.framework` is unsupported private API. Its classes, selectors, and
data model can change in any macOS update. Probe `notesctl capabilities --json`
before a write session, test on a disposable note, and verify results through
the read path and, when sync matters, on another device.

NotesCTL is tested on macOS Tahoe 26.2 and macOS Golden Gate 27.0.
`add_section_link` and `add_paper` need macOS 27 and return `unsupported_os` on
macOS 26. The other actions run on both, subject to the live
[`capabilities`](#capabilities) probe.

Protocol version: **21** (29 actions). Python's copy of the contract is
`notesctl/protocol_contract.py`, and tests check that it, the helper, and this
page agree. To change the protocol, follow
[Changing a protocol](../CONTRIBUTING.md#changing-a-protocol).

## How a request runs

| Rule | Detail |
| --- | --- |
| Input | All of stdin, at most **8 MiB**. Larger input returns `input_too_large`. |
| Output | Exactly one JSON object on stdout. |
| Exit | 0 on success, 1 on any error. |
| Errors | `{"status":"error","code":"<code>","message":"<text>"}`, sometimes with more fields. |
| Dispatch | A fixed allowlist of actions. No shell, and no selector named by input is ever called. |

The helper handles each request in this order:

1. `protocol_version` answers at once. It loads nothing.
2. An `action` outside the allowlist returns `unknown_action`.
3. `add_paper` and `add_section_link` are refused on macOS 26
   (`unsupported_os`), before anything is opened.
4. `capabilities` runs its probe and exits.
5. If the request targets an alternate database, the helper validates it and
   installs the [copy-store boundary](#which-database-it-opens).
6. The helper opens the Notes database (`context_unavailable` on failure).
7. The [scope guard](#native-scope-guard) is checked, if the request has one.
8. The action's handler runs.

**How Python checks the helper.** Before a deep write, the client sends
`protocol_version` once per process and requires the exact version and a
sorted, duplicate-free `supportedActions` list that contains all 29 actions. In
a normal install, the write runs inside the Capability Host, the signed app
that holds NotesCTL's macOS permissions. The client's `run` request to the host
carries its own contract (`version` and `requiredActions`). The host refuses
the run with `private_protocol_mismatch` unless that contract equals its own,
then checks the helper's handshake before it writes. A deep write is one
request to the host, with no separate status request first.

`notesctl doctor --verbose --json` reports the probe under `helpers.private`: `ready`
plus `protocol.ok`, `reachable`, `compatible`, `version`, `expected`,
`supportedActions`, and an optional `error`. `ready` needs both a compatible
handshake and a passing live `capabilities` probe.

## Which database it opens

`ICNoteContext` does not build its Core Data stack in a process with no user
interface, so the helper builds its own. It loads NotesShared at runtime with
`dlopen`, loads the framework's `NoteData.mom` model, and attaches the store
with `ICPersistentContainer.standardStoreOptions` (or equivalent migration,
persistent-history, and remote-change options when that selector is missing).
It then fetches the real `ICNote`, `ICFolder`, and `ICAccount` objects by
`identifier`, applies one allowed change, and saves. Notes.app picks up the
change through Core Data persistent history. That does not prove an upload;
see [Sync scheduling](#sync-scheduling).

The helper opens, in order of preference:

1. `NOTESCTL_PRIVATE_STORE`, when set.
2. `NOTESCTL_STORE_PATH`, when set to a file other than the live Notes
   database.
3. The live `NoteStore.sqlite` under
   `~/Library/Group Containers/group.com.apple.notes/`.

The first two are an **alternate database**. When the CLI reads an alternate
database (`NOTESCTL_STORE_PATH` or `NOTESCTL_STORE_DIR`), `private.py` hands
the helper the same file as `NOTESCTL_PRIVATE_STORE`, so a deep write never
lands in a different library than the one the reads came from.

**Copy-store boundary.** Every action on an alternate database runs inside it:

- The path must name an existing file. A `NOTESCTL_PRIVATE_STORE` that
  resolves to the live Notes database, including through a symlink or hard
  link, is refused (`invalid_request`).
- The helper records the file's identity and rechecks it around Core Data open
  and save (`store_changed` on a mismatch).
- Before any handler runs, every NotesShared account media location (files,
  Paper bundles, fallback images) is redirected under the `Accounts/` folder
  next to the database. If a redirect cannot be installed, the request fails
  with `copy_store_redirection_unavailable`.
- Attachment verification rejects any asset path outside that folder.

The boundary prevents accidental writes to live media. It is not a sandbox
against another process of yours changing files at the same time, so keep a
copied database in a private folder.

**Full Disk Access.** Opening the live database needs Full Disk Access, or on
macOS 27.3 a Choose Folders grant for the Notes folder. The Capability Host
has it in a normal install. Direct mode, where the CLI runs
without the host, needs it on the calling process. A missing store, a model
that fails to load, or a denied open returns `context_unavailable`.

## Error codes

| Code | When |
| --- | --- |
| `input_too_large` | Stdin exceeds 8 MiB |
| `invalid_json` | Stdin is empty or not a JSON object |
| `unknown_action` | `action` is not on the allowlist |
| `unsupported_os` | `add_paper` or `add_section_link` on macOS 26 |
| `invalid_request` | A field is missing or invalid, or the object is not found |
| `context_unavailable` | The Notes database could not be opened |
| `not_implemented` | The private API an action needs is missing on this OS (for example, `ICHashtag` selectors for tag actions) |
| `unsupported_folder` | A smart folder, a deleted folder, Recently Deleted, or a shared folder you can only view was given as a destination |
| `ambiguous_folder` | A folder name matches more than one active folder in scope |
| `ambiguous_paragraph` | A checklist `match`, link `afterMatch`, or section `heading` fits more than one paragraph |
| `unsupported_note` | The note is deleted, trashed, folderless, locked, or shared view-only; a guarded write targets an attachment-bearing note; a move or delete targets a shared note, or a move targets a shared folder; or the request would remove tags, mentions, or attachments it cannot keep |
| `cloud_incomplete` | The note's content has not finished downloading from iCloud |
| `revision_conflict` | A guarded note is missing, deleted, trashed, folderless, moved, or changed before the save |
| `scope_conflict` | A scope guard does not cover a referenced object, cannot resolve a guarded folder, reaches a forbidden folder, or sees a guarded folder change before the save |
| `save_failed` | Core Data refused the save; nothing was written |
| `verification_failed` | A fresh read after the save did not match (see [Conventions](#conventions)) |
| `store_changed` | An alternate database changed identity around Core Data open or save |
| `internal_error` | Unexpected NotesShared failure or Objective-C exception |

Actions list their own extra codes.

## Conventions

These rules apply wherever an action refers to them.

**Guarded plan and apply.** A guarded action accepts `dryRun: true`, which
returns `status: "planned"`, `dryRun: true`, and a non-empty `revisionBefore`
without changing anything, and `ifRevision`, which applies only if the
recomputed revision still equals that token. A mismatch returns
`revision_conflict` before any change. For a note, the revision covers its
native text and formatting, its current folder, and its locked, shared,
trashed, and Quick Note (`isSystemPaper`) state. Plan and apply both refuse a
locked, trashed, folderless, or cloud-incomplete note. The guarded
actions are `move_note`, `delete_note`, `compose_note` append/prepend,
`edit_note`, `append_rich`, existing-note `set_rich_body`, `delete_folder`, and
`delete_smart_folder`. Other changes have no plan step.

**Notes a body writer accepts.** Every action that changes an existing note's
body refuses a deleted, trashed, folderless, or locked note (`unsupported_note`;
a missing folder reports `Cannot modify an inactive note with no folder`) and a
cloud-incomplete note (`cloud_incomplete`). Two unguarded forms check less:
`delete_note` refuses only a shared note, and `compose_note` append/prepend
refuses only a locked, view-only, or cloud-incomplete note.

**Shared notes.** A note shared through iCloud, on its own or through its
folder, takes the same text changes as any other note, guarded or not.
Notes.app syncs them to the other people. A new note can go into a shared
folder too. Three limits:

- A note the share lets you only view refuses every body write with
  `unsupported_note` and `Cannot modify a shared note you can only view`.
  iCloud would reject the change and leave this Mac's copy out of step. For
  the same reason a view-only shared folder is never a destination for a new
  note, a new folder, or a move (`unsupported_folder`).
- `move_note` and `delete_note`, guarded or not, refuse any shared note with
  `unsupported_note` and `Cannot move or delete a shared note; do that in
  Notes`. Moving one changes who can see it, and deleting one removes it for
  everyone or leaves the share, depending on who owns it.
- `move_note` refuses a shared destination folder with `unsupported_note` and
  `Cannot move a note into a shared folder; do that in Notes`, because the
  move would show the note to the folder's other people.

Notes shows who wrote each part of a shared note. Every body write to a shared
note records the helper's writer ID (a new one on each run) under the iCloud
user of the note's account, the way Notes.app records its own, so the text
reads as that user's. Text in table cells is not covered. Each run adds about
200 bytes to the note for good; after 500 recorded writers a note takes no
more, and later text has no author.

**Attachment-free guard.** A revision fingerprints where each attachment glyph
sits, but not the attachment's bytes. So a guarded `delete_note`, compose
append/prepend, `edit_note`, or rich Markdown write requires a note with no
image, file, link card, table, or drawing. Otherwise it returns
`unsupported_note` with `Revision-guarded workflows require attachment-free
notes because attachment payload bytes are not fingerprinted`, or with `Cannot
verify that the guarded note is attachment-free` when the note's attachment
relationships cannot be read. Inline text attachments (native tags, mentions,
note links, dividers) are allowed: the revision fingerprints each one's
identifier, type, alt text, and token content, and each glyph's record must
exist. Unguarded requests skip this check. `preserveAttachments` (delete,
compose) and guarded `move_note` use a full attachment snapshot instead.

**Post-save failures.** Many actions reopen the note in a fresh context after
their single save and compare it with what they meant to write. A mismatch
returns `verification_failed` with `committed: true` and
`indeterminate: true`, usually with `identifier` and `revisionBefore`: the save
happened, but the result is unproven. Inspect the note before any retry. The
Python client marks a timeout, or an unreadable reply to a request that could
have written, as indeterminate too.

**New-note targets.** `add_url_attachment`, `add_attachment`, `add_paper`, and
`set_rich_body` take either `identifier` (change that exact existing note) or
`title` (always create a new note; never look up or overwrite a same-title
note), with optional `folder` and `account` for the new note. A new note
returns `status: "created"`, `created: true`, `persisted: true`, and the
`folderIdentifier` and `accountIdentifier` a fresh read found it in. An
existing note returns `status: "updated"` and `created: false`.

**Folder and account resolution.** Every `folder`, `parent`, and `account`
field resolves the same way:

- An exact identifier match comes first, including non-UUID values such as
  `DefaultFolder-CloudKit`. A UUID-shaped value is identifier-only and never
  falls back to a name.
- Otherwise, an exact name match that skips deleted folders and Recently
  Deleted. It must be unique within `account` when given, or across all
  accounts. Several matches return `ambiguous_folder`; name the account or pass
  the identifier.
- With no `folder`: the default folder of `account`, or of Notes' default
  account, then that account's folder named `Notes`, then its first ordinary
  folder.
- A smart folder, a deleted folder, or Recently Deleted is never a destination
  (`unsupported_folder`).

**Durability fields.** Some Notes fields sync by last writer wins, keyed on a
timestamp that Apple's own setter does not update. Without the timestamp, the
first server echo reverts the change. The helper stamps it and reports the
result in `folderDurability` (`move_note`), `syncDurability` (`delete_note`),
`parentDurability` (`create_folder`, nested smart folders), or
`titleDurability` (`rename_folder`, smart folders). `"stamped"` means the
timestamp was written; it does not prove a sync round trip. `"unverified"`
means this NotesShared build lacks the setter, the change is local only and may
not survive sync, and you should make it in Notes.app instead.

**Unknown fields.** `delete_note`, `delete_folder`, `create_smart_folder`,
`delete_smart_folder`, `compose_note`, and `edit_note` reject a request field
they do not know (`invalid_request`). The other actions ignore unknown fields.

## Sync scheduling

Every action that saves a change returns `pushScheduled` and `pushState`. They
say how the change will reach iCloud. They never confirm an upload;
`notesctl sync-status` reports what is still waiting.

| `pushState` | `pushScheduled` | Meaning |
| --- | --- | --- |
| `"queued"` | `true` | Notes.app was open and was asked to upload the change now, which usually takes 5 to 15 seconds. Or it was closed, and uploads the change at its next launch. |
| `"stranded"` | `false` | Notes.app was open and was not asked. The change is saved, and uploads when Notes.app itself changes the same note or folder, or restarts. |
| `"unknown"` | `false` | Nothing was saved, so there is nothing to upload. |

A change is `"stranded"` when it is a folder's own, when the note is shared or
locked, when macOS is older than 27, or when NotesCTL has no Automation
permission for Notes.app. `notesctl sync-push` uploads it, but only run that
with permission to quit and relaunch Notes.app.

**Why Notes.app has to be asked.** The helper marks each change for upload, and
an open Notes.app takes it in right away. But the part of Notes.app that uploads
keeps its own copy of every note it has uploaded, and refreshes that copy only
when Notes.app saves the note itself. For a note changed by the helper it still
sees the old version, logs that it "already pushed the latest version", and
skips it. New notes are not affected.

So just before and just after it saves, the helper sends Notes.app one Apple
event for each changed note: `set name of note id X to name of note id X`. That
makes Notes.app save the note with no change to its text, title, folder, or
modification date. It does not wait for an answer, open Notes.app, bring it
forward, or change its selection. If Notes.app is busy at that exact moment, the
note can still wait for its next change. Shared and locked notes are left out,
because the effect of the event on them is unchecked.

The helper cannot upload by itself. The upload needs Notes.app's private
CloudKit entitlements, and every CloudKit operation from an unentitled process
fails.

**Sync receipts.** `syncReceipt` is not a helper field. The CLI adds it to the
result of `compose_note`, `edit_note`, `append_rich`, `move_note`, and
`delete_note` when the request carried `ifRevision` and the result has
`pushState` `"queued"` or `"stranded"`. It reads the note's sync fields from
the database before and after the helper runs. If either read fails, or the
note's local version did not rise, the result comes back without a receipt.
See [Sync status for one note](commands.md#sync-status-for-one-note).

## Native scope guard

Any private change can carry one optional scope precondition. The helper
checks it in the same Core Data context just before the action runs and adds
every checked note, folder, and folder ancestor to a conflict-aware save. A
failed guard changes nothing.

For an action with exactly one existing-note target, use `ifFolderIdentifier`
(CLI: `--if-folder-identifier <IDENTIFIER>`):

```json
{
  "action": "set_pinned",
  "identifier": "<note-uuid>",
  "pinned": true,
  "ifFolderIdentifier": "<expected-current-folder-identifier>"
}
```

A missing, deleted, trashed, folderless, or moved target returns
`revision_conflict`.

When an action touches several notes, a destination or current folder, or must
stay out of certain folders, use `scopeGuard` (CLI:
`--scope-guard '<JSON-object>'`):

```json
{
  "action": "move_note",
  "identifier": "<source-note-uuid>",
  "folder": "<destination-folder-identifier>",
  "scopeGuard": {
    "notes": [
      {
        "identifier": "<source-note-uuid>",
        "expectedFolderIdentifier": "<source-current-folder-identifier>"
      }
    ],
    "folders": ["<destination-folder-identifier>"],
    "forbiddenFolderIdentifiers": ["<folder-identifier-to-avoid>"]
  }
}
```

- `notes`, `folders`, and `forbiddenFolderIdentifiers` must be arrays, and at
  least one note or folder must be guarded. No other field is allowed.
- `notes` must cover every existing note the action references. Note
  identifiers must be UUIDs and unique.
- `folders` must cover every folder the action names directly: a move
  destination, a new note's folder, a new folder's parent, or a renamed folder.
  Values are exact stable identifiers from `folders --json`, including Apple
  identifiers such as `DefaultFolder-CloudKit`.
- The helper walks the current ancestry of those folders and of each guarded
  note's folder. A forbidden identifier in any ancestry, or an uncovered note
  or destination, returns `scope_conflict`. So does a guarded folder that
  changes before the save.
- A guarded action's `folder`, `parent`, or other destination field must be an
  exact identifier too. Display names and omitted defaults are rejected,
  because resolving them twice could pick different folders.

`scopeGuard` and `ifFolderIdentifier` are mutually exclusive. `delete_folder`
and `delete_smart_folder` accept neither; their own guards cover the folder.

## Actions

| Action | Purpose |
| --- | --- |
| `protocol_version` | Handshake; loads nothing |
| `capabilities` | Live probe of the private context, tags, and smart folders |
| `create_note` | Create a plain-text note |
| `set_pinned` | Pin or unpin |
| `move_note` | Move a note within its account |
| `delete_note` | Move a note to Recently Deleted |
| `create_folder` | Create a folder |
| `rename_folder` | Rename a folder |
| `delete_folder` | Delete an empty ordinary folder |
| `create_smart_folder` | Create or repair a smart folder |
| `delete_smart_folder` | Delete an empty smart folder |
| `add_tags`, `remove_tags` | Add or remove native hashtags |
| `highlight_text` | Apply a native highlight |
| `add_link` | Insert a link as body text |
| `add_url_attachment` | Add a rich link card |
| `add_attachment` | Attach a file or pasteboard item |
| `add_table` | Insert a native table |
| `add_checklist` | Append or replace checklist items |
| `set_checklist_item` | Check or uncheck one item |
| `set_rich_body`, `append_rich` | Write Markdown as native rich text |
| `compose_note` | Build a note from ordered blocks |
| `edit_note` | Edit selected ranges in place |
| `add_paper` | Create a Paper or classic drawing |
| `add_section_link` | Insert a section-link chip |
| `list_paragraphs` | List visible paragraphs with UUIDs |
| `set_paragraph_uuid` | Give one paragraph a UUID |
| `get_transcript` | Read a stored audio transcript |
| `dump_attributes` | Debug dump of text attributes |

`notesctl batch` runs these actions one note at a time, each with its own
transaction and outcome; see [Native automation workflows](automation-workflows.md).

### `protocol_version`

Handshake only. It does **not** load NotesShared or open the Notes database.

```json
{ "action": "protocol_version" }
```

**Success response** (exit 0)

```json
{
  "status": "ok",
  "protocolVersion": 21,
  "supportedActionsScope": "protocol",
  "supportedActions": [
    "add_attachment",
    "add_checklist",
    "add_link",
    "add_paper",
    "add_section_link",
    "add_table",
    "add_tags",
    "add_url_attachment",
    "append_rich",
    "capabilities",
    "compose_note",
    "create_folder",
    "create_note",
    "create_smart_folder",
    "delete_folder",
    "delete_note",
    "delete_smart_folder",
    "dump_attributes",
    "edit_note",
    "get_transcript",
    "highlight_text",
    "list_paragraphs",
    "move_note",
    "remove_tags",
    "rename_folder",
    "set_checklist_item",
    "set_paragraph_uuid",
    "set_pinned",
    "set_rich_body"
  ]
}
```

`supportedActions` is the complete, sorted allowlist.
`supportedActionsScope: "protocol"` means this helper version understands each
entry. It says nothing about whether the current OS can run it; the feature
matrix below answers that.

### `capabilities`

A live probe of whether deep writes work on the caller's actual route
(normally inside the Capability Host). Takes only `action`.

```json
{
  "status": "ok",
  "frameworkLoaded": true,
  "contextInitialized": true,
  "nativeTags": {"available": true, "reason": null},
  "smartFolders": {"available": true, "reason": null},
  "bootstrapPath": "NSManagedObjectContext(NoteData.mom @ /Users/example/Library/Group Containers/group.com.apple.notes/NoteStore.sqlite)",
  "error": null
}
```

`bootstrapPath` names the database the helper opened. It and `error` are
`null` when they do not apply. `nativeTags` and `smartFolders` are live
private-API probes: a failed probe reports `available: false` and a `reason`
naming the missing context, selector, entity, or field, and the matching
actions then return `not_implemented`.

The CLI adds `available`, `runtimeOS`, and the nine-feature `features` matrix
(`coreDeepWrites`, `paragraphLinks`, `paperRasterRead`, `nativeTags`,
`smartFolders`, `sectionLinkChips`, `paperVectorDecode`, `paperSVGAnalysis`,
`paperAuthoring`), with the fields and reason codes described in
[Commands](commands.md#feature-matrix). Require the feature you need to report
`available: true`. That proves the helper can start now, not that a given
change is correct: use the read-back fields and a follow-up `show` or `search`.

### `create_note`

| Field | Required | Meaning |
| --- | --- | --- |
| `title` | yes | Note title |
| `body` | no | Plain text (default `""`) |
| `folder` | no | Folder identifier or display name |
| `account` | no | Account identifier or display name (such as `iCloud` or `On My Mac`) |

Creates the note with `+[ICNote newNoteWithoutIdentifierInFolder:]` (falling
back to `+newEmptyNoteInFolder:`), writes the text, applies the Title paragraph
style, and saves. See [folder and account resolution](#conventions).

```json
{ "status": "created", "identifier": "<note-identifier>" }
```

### `set_pinned`

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | yes | Note identifier |
| `pinned` | yes | JSON boolean |

Saves only when the state changes. A fresh read must show the requested state,
or the action returns `verification_failed`.

```json
{ "status": "updated", "changed": true, "pinned": true }
```

When the note already had that state, `status` is `"ok"` and `changed` is
false.

### `move_note`

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | yes | Note identifier |
| `folder` | yes | Destination folder identifier or display name |
| `dryRun` | no | Plan only |
| `ifRevision` | no | Apply only against this plan |

The destination must be in the note's own account. Notes moves a note between
accounts by copying it, so a move across accounts returns `unsupported_note`;
move the note in Notes.app instead.

```json
{
  "status": "updated",
  "identifier": "<note-uuid>",
  "folderDurability": "stamped",
  "persisted": true,
  "folderIdentifier": "<destination-folder-identifier>",
  "accountIdentifier": "<account-identifier>"
}
```

`persisted`, `folderIdentifier`, and `accountIdentifier` come from a fresh
read.

**Guarded move.** With `dryRun` or `ifRevision`, the plan uses a relocation
revision (`relocation-v1:`) that fingerprints the note's text, account, every
attachment record, and each payload that is on this Mac, and binds the
destination. A table, file, or drawing that iCloud has not downloaded yet does
not block a move or trash, because neither rewrites it; if it downloads before
the apply, the revision changes. A note whose attachment records cannot be read
returns `unsupported_note`. The plan
returns `status: "planned"`, `dryRun: true`, `identifier`, `revisionBefore`,
`folderIdentifier`, `destinationFolderIdentifier`, and `wouldMove`. Apply locks
the note and its attachments, moves, and checks a fresh read: success adds
`revisionBefore`, `committed: true`, `locationVerified: true`,
`attachmentsPreserved: true`, and `attachmentSnapshotDigest`. Applying a plan
whose destination is the current folder returns `status: "ok"`,
`changed: false`, and `committed: false`.

### `delete_note`

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | yes | Note identifier |
| `dryRun` | no | Plan only |
| `ifRevision` | no | Apply only against this plan |
| `preserveAttachments` | no | Use the relocation revision; requires `dryRun` or `ifRevision` |
| `guardIdentifier` | no | A different note whose state also gates the delete |
| `ifGuardRevision` | apply with a guard | The guard note's `guardRevisionBefore` from the plan |

A delete is a trash move, as in Notes.app: the note goes to its account's
Recently Deleted folder and stays recoverable for 30 days. The helper stamps
`folderModificationDate`, which is both the sync timestamp (`syncDurability`)
and the start of the 30-day clock.

Deleting again repairs a stale permanent-purge flag found outside Recently
Deleted: the helper clears the flag, performs the trash move, and reports
`"repairedPurgeFlag": true`. A note already in Recently Deleted that Notes has
marked for purge is left alone so its clock does not restart; the helper
reports `"trashed": true`, `"changed": false`, and `"repairedPurgeFlag": false`.

**Guarded delete.** `dryRun` returns `status: "planned"`, `dryRun: true`,
`identifier`, `folderIdentifier`, `wouldTrash`, and `revisionBefore`, and
changes nothing. The revision is the one `edit_note` uses. Without
`preserveAttachments`, the note must pass the
[attachment-free guard](#conventions). With `preserveAttachments: true`, the
relocation revision from `move_note` is used instead, and the receipt adds
`committed`, `persisted`, `locationVerified`, and `attachmentsPreserved`.

**Second-note guard.** `guardIdentifier` fingerprints a second note's native
state, for a caller that copied the source into it and now deletes the source.
It does not validate payloads and cannot tell whether the second note contains
the source. A safe caller takes guarded plan A, reads and verifies both notes,
takes guarded plan B, requires both revision pairs to match, then applies plan
B; a single plan after the read leaves a race. Apply requires non-empty
`ifRevision`, `guardIdentifier`, and `ifGuardRevision`. At plan and apply, the
guard note must be active, editable, cloud-complete, attachment-free, and not a
Quick Note. The plan and receipt add `guardIdentifier` and
`guardRevisionBefore`.

```json
{
  "status": "deleted",
  "trashed": true,
  "syncDurability": "stamped",
  "repairedPurgeFlag": false,
  "pushScheduled": true,
  "pushState": "queued",
  "revisionBefore": "sha256:<digest>",
  "guardIdentifier": "<target-uuid>",
  "guardRevisionBefore": "sha256:<digest>"
}
```

`revisionBefore` appears only on a guarded delete. `trashed: false` means the
note did not reach Recently Deleted, so the deletion will not reach other
devices.

### `create_folder`

| Field | Required | Meaning |
| --- | --- | --- |
| `title` | yes | New folder title |
| `parent` | no | Parent folder identifier or name |
| `account` | no | Account identifier or name for a top-level folder |

```json
{
  "status": "created",
  "identifier": "<folder-identifier>",
  "parentDurability": "stamped",
  "pushScheduled": false,
  "pushState": "stranded",
  "notesAppRunning": true,
  "warnings": [
    "Folder saved, but a running Notes.app does not show helper-created folders until it relaunches. Run `notesctl sync-push` (quits and relaunches Notes.app, only with permission) or quit and reopen Notes.app to make it visible."
  ]
}
```

`parentDurability` appears only when `parent` was given. A running Notes.app
never loaded the new folder, so its sidebar does not change until the next
launch. In that case `warnings` holds the one message above and `pushState` is
`"stranded"`. With Notes.app closed, `warnings` is `[]` and `pushState` is
`"queued"`.

A title that an active folder already has in the same place (the same parent,
or the top level of the same account) fails with `conflict` and creates
nothing, so a retried create never makes a second folder with that name.

### `rename_folder`

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | yes | Folder identifier |
| `title` | yes | New title |

Returns `status: "updated"`, `titleDurability`, `pushScheduled`, `pushState`,
`notesAppRunning`, and `warnings`. As with `create_folder`, `warnings` holds
one message while Notes.app is running, because the app may not show the new
title until it relaunches, and is `[]` otherwise.

### `delete_folder`

Deletes one exact, empty, ordinary folder. There is no unguarded mode. Copy the
guards from one fresh `folders --json` row: `identifier`, `name` (`ifTitle`),
`accountIdentifier` (`ifAccountIdentifier`), and `parentIdentifier`
(`ifParentIdentifier`, `null` at the top of an account). Never use the numeric
`accountId` or `parentId`.

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | yes | Exact stable folder identifier |
| `ifTitle` | yes | Exact current title |
| `ifAccountIdentifier` | yes | Exact current account identifier |
| `ifParentIdentifier` | yes | Exact current parent identifier, or `null` |
| `dryRun` | yes | `true` plans; `false` applies |
| `ifRevision` | apply only | `revisionBefore` from the matching plan; rejected on a plan |

Refusals:

- `invalid_request`, with no override: Recently Deleted, a smart folder (use
  [`delete_smart_folder`](#delete_smart_folder)), any `folderType` other than
  `0`, a system or default folder (a `DefaultFolder-` identifier,
  `isSystemFolder`, or the account's default Notes folder), a shared folder,
  and any folder NotesShared says cannot be deleted.
- `revision_conflict`: a changed title, account, or parent, or a target that
  is already deleted or missing at apply.
- `unsafe_folder`: the folder has active child folders or notes. Move or
  delete the contents first.

**Dry-run response**

```json
{
  "status": "planned",
  "dryRun": true,
  "committed": false,
  "wouldDelete": true,
  "identifier": "<folder-identifier>",
  "title": "Old Folder",
  "accountIdentifier": "<account-identifier>",
  "parentIdentifier": null,
  "folderType": 0,
  "childFolderCount": 0,
  "physicalNoteCount": 0,
  "revisionBefore": "<opaque sha256>",
  "notesAppRunning": true
}
```

Apply sends the identical fields with `"dryRun": false` and
`"ifRevision": "<revisionBefore>"`. It returns the same identity fields with
`status: "deleted"`, `changed: true`, `dryRun: false`, `committed: true`,
`persisted: true`, `tombstoneVerified: true`, `pushScheduled`, `pushState`,
`notesAppRunning`, and `warnings` (one message while Notes.app is running,
`[]` otherwise).

Apply calls `ICFolder -markForDeletion` and saves once. `tombstoneVerified`
comes from a fresh read: the row still exists, is marked for deletion, keeps
its identity and location, and gained no content. This store-level tombstone
is what the sync engine honors. Deleting a helper-created folder through
Notes.app scripting changes only the app's in-memory model, and the folder
comes back after a relaunch.

### `create_smart_folder`

| Field | Required | Meaning |
| --- | --- | --- |
| `title` | yes | Folder title |
| `queryJSON` | yes | Smart-folder query as a JSON string ([schema](commands.md#smart-folder-query-json-schema)) |
| `account` | no | Account identifier or name; the default account when omitted |
| `parent` | no | Parent folder identifier or name |
| `repairExisting` | no | Replace one exact same-title smart folder's query; needs `ifCurrentQueryJSON` |
| `ifCurrentQueryJSON` | no | Exact current query, as the compare-and-swap guard; needs `repairExisting: true` |

Give at most one of `account` (top-level smart folder) or `parent`, and both
repair fields or neither.

Before it creates anything, the helper resolves the destination, resolves tag
display names to that account's exact `ICHashtag.standardizedContent`, checks
that folder and participant identifiers belong to the same account, validates
the query against NotesShared's filter model, and has NotesShared regenerate
the canonical query. Only then does it set the title, folder type 2, and the
durability fields.

- An exact destination, title, and canonical query match returns the existing
  folder without saving: `status: "ok"`, `changed: false`, `existing: true`.
- A same-title folder with another query in that destination, or duplicate
  same-title folders there, returns `conflict` before any change. Same-title
  folders elsewhere in the account are unrelated.
- A guarded repair keeps the same folder row and returns `status: "updated"`,
  `changed: true`, `existing: true`, `repaired: true`, and the replaced query
  in `previousQueryJSON`. If the current query differs from
  `ifCurrentQueryJSON`, or the target no longer exists, it returns
  `revision_conflict` without saving. Take the guard from `smartQuery` in a
  fresh `smart-folders --json` read, not from your original request.

**New-folder response**

```json
{
  "status": "created",
  "identifier": "<folder-uuid>",
  "changed": true,
  "existing": false,
  "repaired": false,
  "title": "Coding",
  "requestedQueryJSON": "{\"entity\":\"note\",\"type\":{\"and\":[{\"tag\":\"Coding\"}]}}",
  "queryJSON": "{\"entity\":\"note\",\"type\":{\"and\":[{\"deleted\":false},{\"tag\":\"CODING\"}]}}",
  "queryNormalized": true,
  "outerDeletedWrapperAdded": true,
  "resolvedTags": [{
    "requested": "Coding",
    "standardizedContent": "CODING",
    "displayText": "<tag-display-text>",
    "identifier": "<tag-uuid>"
  }],
  "filterCount": 1,
  "nativeQueryValidated": true,
  "nativeMinimumSupportedVersion": 7,
  "accountIdentifier": "<account-uuid>",
  "folderType": 2,
  "persisted": true,
  "titleDurability": "stamped",
  "durabilityVerified": true
}
```

A nested folder also returns `parentIdentifier` and `parentDurability`.
`durabilityVerified` is true only when a fresh read sees the title stamp and,
for a nested folder, the parent stamp. An existing folder can report false
without any change. A new folder that cannot prove its stamps returns a
post-save failure instead of this receipt. Check the canonical query, resolved
values, account, type, and durability fields; a zero exit alone is not
verification.

### `delete_smart_folder`

Deletes one exact, empty smart folder. There is no unguarded mode. Copy the
stable identifier, title, canonical query object, account identifier, and
parent identifier from one fresh `smart-folders --json` row.

```json
{
  "action": "delete_smart_folder",
  "identifier": "<folder-identifier>",
  "ifTitle": "Old Smart Folder",
  "ifCurrentQueryJSON": {"entity":"note","type":{"and":[{"tag":"OLD-TAG-ID"}]}},
  "ifAccountIdentifier": "<account-identifier>",
  "ifParentIdentifier": null,
  "dryRun": true
}
```

Every field is required. `ifParentIdentifier` is `null` for a top-level smart
folder. The query guard is exact canonical JSON equality and does not need the
query to resolve, so an invalid smart folder can still be removed when its
stored JSON is known exactly.

The helper refuses a folder that is not an active `folderType: 2` folder. A
folder with direct child folders or notes returns `unsafe_folder`.

The plan has the fields of a [`delete_folder`](#delete_folder) plan, with
`folderType: 2` and the canonical `queryJSON`, and without `notesAppRunning`.

Apply sends the identical fields with `"dryRun": false` and
`"ifRevision": "<revisionBefore>"`. Success returns `status: "deleted"`,
`changed: true`, `committed: true`, `persisted: true`, and
`tombstoneVerified: true` from a fresh read, plus `pushScheduled` and
`pushState`.

### `add_tags` / `remove_tags`

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | yes | Note identifier |
| `tags` | yes | Tag names, with or without a leading `#` |

Both actions use Apple's native hashtag standardizer as the only identity.

- **Identity.** Leading `#` characters are stripped, and tags are
  deduplicated by exact `standardizedContent` in first-seen order. A tag that
  already exists in the account keeps its `displayText`; a new tag keeps the
  requested spelling. Apple's factory creates a visible pill such as `#résumé`
  whose `tokenContentIdentifier` is the exact native value, such as `RÉSUMÉ`.
  NotesCTL does no punctuation or Unicode cleanup, so `foobar` and `foo-bar`
  are different tags.
- **Limits.** At most 128 unique tags per request. After leading `#` removal,
  each name is at most 1,024 UTF-16 code units with no spaces, line breaks, or
  C0 or C1 control characters, and the standardizer must return a non-empty
  tag.
- **Inventory.** Before any save, each pill in the note must map to exactly
  one backing tag in the note's account. Cross-account, duplicate, or orphaned
  inventory fails without a change.
- **Add.** Only missing pills are added, each as a new `U+FFFC` glyph at the
  **end** of the note. One token shape is repaired in place: a pill whose alt
  text is `#` plus lowercase ASCII letters, digits, or underscores, whose token
  is that same lowercase text, and whose display the standardizer maps to the
  requested tag. Only its `tokenContentIdentifier` changes. Broad case-folding
  is not evidence for a repair. Existing duplicates are left alone and
  reported.
- **Remove.** Accepts a canonical token or the lowercase-ASCII shape above. It
  removes every matching pill glyph and its record without reordering the
  rest, and keeps adjacent spaces and text. An absent tag returns
  `status: "ok"`, `changed: false`, and `removed: []`, with no save. The tag's
  row in the account's Tags browser can remain.

**`add_tags` response**

```json
{
  "status": "updated",
  "identifier": "<uuid>",
  "tags": ["coding", "research"],
  "changed": true,
  "added": ["coding"],
  "repaired": ["research"],
  "alreadyPresent": ["research"],
  "placement": "end",
  "persisted": true,
  "persistedTags": ["coding", "research"],
  "tagOccurrences": {"coding": 1, "research": 1},
  "duplicateTags": [],
  "placementVerified": true,
  "tokenIdentifiers": {"coding": "CODING", "research": "RESEARCH"},
  "tokenIdentifiersVerified": true,
  "nativeTagQueryVerified": true
}
```

The verification fields come from a fresh read, which also checks membership
in Apple's account-scoped tag query. Require `persisted: true`,
`placementVerified: true`, `tokenIdentifiersVerified: true`,
`nativeTagQueryVerified: true`, an empty `duplicateTags`, and one occurrence
per requested tag. An exact retry returns `changed: false`, empty `added` and
`repaired`, and every tag in `alreadyPresent`, without saving.

`remove_tags` reports `tags`, `tokenIdentifiers`, `changed`, `removed`,
`alreadyAbsent`, `removedOccurrences`, `tagOccurrences`,
`placement: "preserved"`, `reordered: false`, `persisted: true`,
`removalVerified: true`, and `nativeTagQueryExcluded: true`. `removed` names
only tags that existed, and occurrence counts include duplicates.

### `highlight_text`

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | yes | Note identifier |
| `color` | yes | `Purple`, `Pink`, `Orange`, `Mint`, or `Blue` |
| `match` | no | Case-insensitive text to highlight (the first match); without it, the whole note text, title included |

Sets the `TTEmphasis` attribute (1–5, in the order above) over the range. A
note with no text, or a `match` that is not found, returns `invalid_request`.

```json
{ "status": "updated", "identifier": "<uuid>", "highlight": "Mint", "match": "ship it" }
```

### `add_link`

Inserts a clickable URL as body text, with no preview card, or a link to
another note. It backs `link --mode raw|hyperlink|note`; the default `rich`
mode uses [`add_url_attachment`](#add_url_attachment).

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | yes | Note identifier |
| `url` | for `raw` and `hyperlink` | URL to link. Only `http`, `https`, `mailto`, `tel`, `applenotes`, `notes`, `mobilenotes`, `notesctl`, `message`, and `x-apple-reminderkit` URLs are accepted; anything else is `invalid_request` |
| `linkMode` | no | `"raw"` (default; the URL is the text), `"hyperlink"` (`text` is the text), or `"note"` (a link to the `target` note) |
| `text` | for `hyperlink` | Display text |
| `target` | for `note` | UUID of the note to link to; it must exist and be out of the trash |
| `afterMatch` | no | Exact visible paragraph text; the link goes at that paragraph's end |

Without `afterMatch`, the link goes at the end of the note. With it, the
inserted text takes the paragraph's style. A paragraph matches with its
attachment glyphs removed, or as `show` displays it: each tag or mention as its
text, a section chip as its heading, and a note chip as its target's current
title. No matching paragraph returns `paragraph_not_found`, and several return
`ambiguous_paragraph`.

```json
{ "status": "updated", "identifier": "<uuid>", "linkMode": "hyperlink", "url": "https://example.com/docs", "text": "Documentation", "placement": "end", "afterMatch": null }
```

`placement` is `"end"` or `"afterMatch"`.

**Note links.** `linkMode: "note"` takes `target` and refuses `url` and
`text`. It creates an inline link attachment (UTI
`com.apple.notes.inlinetextattachment.link`) on the note, with the token
`applenotes://showNote?identifier=<TARGET-UUID>`, which is what
`+[ICAppURLUtilities appURLForNote:]` returns, and inserts its glyph. Notes
draws the chip from the target's current title, so the stored `altText` is
only the title at write time. Only the source note is written, so it is the
one note a scope guard must cover.

```json
{ "status": "updated", "identifier": "<uuid>", "linkMode": "note", "target": "<TARGET-UUID>", "title": "Target title", "token": "applenotes://showNote?identifier=<TARGET-UUID>", "placement": "end", "afterMatch": null }
```

### `add_url_attachment`

Adds a rich link card and fetches a LinkPresentation preview. The note is saved
first; the preview is fetched afterward and stored in a second save that fails
on a conflict instead of overwriting, so a slow page can't erase an edit made
meanwhile. All preview fetches in one helper call share a 40-second budget; a
slow or unreachable site leaves a bare link. Rich URLs to IP addresses in any
form, `localhost`, one-word names, hosts with percent escapes, and `.local`,
`.localhost`, `.internal`, `.home.arpa`, and `.ts.net` names are refused with
`invalid_request` before any request is made. Redirects are not checked:
LinkPresentation follows them internally.

| Field | Required | Meaning |
| --- | --- | --- |
| `url` | yes | An `http` or `https` URL with a public host name |
| `identifier`, `title`, `folder`, `account` | see [New-note targets](#conventions) | Target note |

The response has `status`, `created`, and `identifier`, plus the new-note
fields when a note was created, and `warnings` when the preview could not be
saved (`rich link preview could not be persisted after the note save`).

### `add_attachment`

Attaches one file or pasteboard item to a note.

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier`, `title`, `folder`, `account` | see [New-note targets](#conventions) | Target note |
| `filePath` | one source | Absolute path to a local file |
| `fromPasteboard` | one source | `true` reads the general pasteboard |
| `filename` | no | Attachment filename: one path component, at most 255 UTF-8 bytes. Notes drops some characters, such as `"` and `:`; the response has the stored name |
| `uti` | no | Attachment type for pasteboard data (a file's type comes from the file) |

Give exactly one of `filePath` or `fromPasteboard: true`. Stdin carries only
the request, never attachment bytes.

**How the file gets in.** In direct mode, the helper opens an absolute path
itself or reads the pasteboard. In a normal install, the unprivileged caller
opens the file (without following symlinks), or freezes the pasteboard with
`notesctl-pasteboard`, and rewrites the request to a `/dev/fd` path backed by
an inherited descriptor. The Capability Host rejects raw pasteboard requests
and never sees the caller's original path.

The helper never hands a caller-controlled path to NotesShared:

- A `/dev/fd/<n>` source must have `<n>` listed in
  `NOTESCTL_PRIVATE_CAPABILITY_FDS`; the helper duplicates it and proves it is
  a seekable regular file. A direct path is opened without following symlinks,
  and its device and inode are rechecked.
- The helper copies the bytes into a private `0700` staging directory (file
  mode `0600`), computing size and SHA-256 as it goes, and passes the staged
  bytes to NotesShared's data-backed attachment factory.
- It inserts exactly one `U+FFFC` glyph for the attachment on its own line. An
  attachment with no glyph is saved but never shown.
- Before its one save, it proves the attachment belongs to the note and
  removes the staging directory. Any failure there rolls back and removes
  inserted media, so no note, attachment row, or staging directory is left. If
  that cleanup cannot be proved, the result is `materialization_failed`.
- After the save, a fresh read checks ownership, placement, glyph count, UTI,
  filename, byte size, SHA-256, and stored media. The stored media must be a
  readable file outside the staging directory whose bytes match the staged
  digest.

```json
{
  "status": "created",
  "created": true,
  "identifier": "<note-uuid>",
  "persisted": true,
  "folderIdentifier": "<exact-folder-identifier>",
  "accountIdentifier": "<exact-account-identifier>",
  "attachmentIdentifier": "<attachment-uuid>",
  "typeUTI": "com.adobe.pdf",
  "filename": "report.pdf",
  "fileSize": 12345,
  "sha256": "<hex-digest>",
  "glyphCount": 1,
  "assetPaths": ["/path/to/persisted/report.pdf"]
}
```

`assetPaths` appears when the native model exposes paths.

### `add_table`

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | yes | Note identifier |
| `rows` | no | Non-empty array of row arrays; short rows are padded with `""`, numbers become strings, `null` becomes `""` |

A table has at most 1,000 rows, 1,000 columns, and 10,000 cells. Omitting
`rows` inserts Notes' default empty table.

The helper sizes the grid and fills each cell through the native table API. It
first calls `ICTable +registerWithICCRCoder`, which Notes.app does at startup;
without it, the saved table renders empty.

```json
{ "status": "updated", "identifier": "<uuid>", "attachmentIdentifier": "<uuid>", "rowCount": 3, "columnCount": 2, "cellsWritten": true }
```

`rowCount`, `columnCount`, and `cellsWritten` appear only when `rows` was
given. If cells cannot be written, `cellsWritten` is false and `warnings`
explains why.

### `add_checklist`

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | yes | Note identifier |
| `items` | yes | Item labels, one line each (no line breaks or `U+FFFC`) |
| `checked` | no | Per-item done state; same length as `items` |
| `mode` | no | `"append"` (default) or `"replace"` |

Each item is one paragraph with checklist style 103 and its own `ICTTTodo`.
Append adds the list at the end of the note. Replace removes every existing
checklist item and puts the new list where the first removed item was; it
refuses with `unsupported_note` when an item it would remove holds a tag,
mention, link card, or attachment.

```json
{ "status": "updated" }
```

### `set_checklist_item`

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | yes | Note identifier |
| `index` | one of | 0-based position among all checklist items in document order, empty items included |
| `match` | one of | Item text, trimmed and compared without case |
| `expectText` | no | With `index`, the item's whole text as `show` reads it; another text fails with `conflict` |
| `done` | yes | New done state |

`match` prefers the one item whose whole text equals it; otherwise exactly one
item must contain it, and several return `ambiguous_paragraph`. The toggle
keeps the item's indent, quote level, paragraph UUID, and todo UUID.

In `expectText` and `match`, a line break inside an item (Shift-Return) is a
newline. In `expectText`, any text can stand for a tag, mention, or link.
NotesCTL sends `expectText` with every `index`, so the helper never changes a
row other than the one `show` numbered.

```json
{ "status": "updated", "index": 0, "done": true, "persistedDone": true }
```

`persistedDone` is read back from the saved note and is the authoritative
result; `done` is what was requested.

### `set_rich_body` / `append_rich`

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | `append_rich`; else one of | Exact existing note |
| `title` | `set_rich_body` only; one of | Title for a new note (see [New-note targets](#conventions)) |
| `folder`, `account` | no | New-note destination |
| `markdown` | yes | Markdown source |
| `mode` | no | `"append"`, `"prepend"`, or `"replace"`; `set_rich_body` defaults to replace, `append_rich` to append |
| `lineBreaks` | no | `"space"` (default), `"soft"`, or `"paragraph"`: what a plain newline inside a paragraph becomes |
| `dryRun`, `ifRevision` | no | Guarded plan and apply for an existing note |

The helper parses Markdown with Foundation and maps it to Notes styles: `#` →
Title (0), `##` → Heading (1), `###`–`######` → Subheading (2), code blocks →
Monospaced (4), bulleted (100), numbered (102) with its first number, checklist
(103), block quotes, tables, and `---` → a native divider (macOS 27), plus bold, italic,
strikethrough, and links. It also reads the marks Markdown export writes: `<u>`,
`<sup>`, `<sub>`, `<mark>`, and `==highlight==` (purple, because the mark has no color).
This is the inverse of Markdown export. A body `#` keeps the Title style but still sits
below the note's real title.

- A new note already has its title as the first paragraph, so the title form
  always appends. The CLI's Markdown import drops one exact leading
  `# <title>` line so the title is not repeated.
- A hard break inside a paragraph, quote, or list item becomes U+2028, the
  line break Shift-Return makes. `lineBreaks` covers plain newlines in
  paragraphs and quotes: `"space"` joins the lines, `"soft"` stores U+2028,
  and `"paragraph"` starts a new paragraph with the same style. Inside a list
  item a plain newline is always a space. Code blocks, tables, and headings
  don't change. Another value returns `invalid_request`.
- Imported text never runs into the title or an existing paragraph: the helper
  closes the neighboring paragraph with a line break that carries its style.
- **Guarded writes** on an existing note use the
  [guarded plan and apply](#conventions) and the attachment-free guard. The
  plan returns `status: "planned"`, `dryRun: true`, `identifier`,
  `revisionBefore`, and `folderIdentifier`. A guarded `replace` also refuses a
  body with any inline token (tag, mention, note link, divider), because
  replacing the whole body would drop the glyphs while their records live on.
  Success adds `revisionBefore`, `persisted: true`, and fresh-read
  verification of the body and attachments. Creation rejects both guard
  fields.

The response has `status`, `created`, and `identifier`, plus the new-note
fields when a note was created.

### `compose_note`

Builds a note from an **ordered** list of typed blocks in one save. Text
blocks become native paragraphs, and each `link`, `attachment`, or `table`
block adds a `U+FFFC` glyph at its position, so text and attachments
interleave in order. The `compose` command picks this helper on its own; no
global `--private` is needed.

| Field | Required | Meaning |
| --- | --- | --- |
| `mode` | no | `"create"` (default), `"append"`, or `"prepend"` |
| `identifier` | append/prepend | Target note UUID |
| `title` | no | New note title (create), in Title style |
| `folder`, `account` | no | Destination (create) |
| `blocks` | yes | Non-empty ordered array of blocks |
| `dryRun`, `ifRevision` | append/prepend only | Guarded plan and apply |
| `preserveAttachments` | append/prepend only | Text-only compose on a note that has attachments |
| `ifAttachmentSnapshotDigest` | attachment-preserving apply only | The plan's `attachmentSnapshotDigest` |
| `insertBefore` | attachment-preserving append only | Insert before one exact body Heading |
| `requireNonSystemPaper` | append/prepend only | Refuse a Quick Note before staging or changing anything |

- `create` makes a new note, then applies the blocks in order.
- `append` adds the blocks at the end of the note.
- `prepend` adds them right after the title line (at index 0 for a note with
  no title), above the existing body, in block order.

The CLI normalizes the request before launch, following the input rules in
[Commands](commands.md#compose). Create rejects every guard and policy field by
presence, even `false`.

**Block types.** Text blocks:

| Type | Style | Content |
| --- | --- | --- |
| `title` | Title (0) in create; Heading (1) elsewhere | `{text}` or `{runs:[Run]}` |
| `heading` | Heading (1) | `{text}` or `{runs:[Run]}` |
| `subheading` | Subheading (2) | `{text}` or `{runs:[Run]}` |
| `body` / `paragraph` | Body (3) | `{text}` or `{runs:[Run]}` |
| `quote` | Body (3) with `blockQuoteLevel=1` | `{text}` or `{runs}` |
| `code` / `monospaced` | Monospaced (4) | `{text}` or `{runs}` |
| `bulleted` | Bulleted (100) | `{items:[Item]}` or `{text}` |
| `dashed` | Dashed (101) | `{items}` or `{text}` |
| `numbered` | Numbered (102) | `{items, start?}` or `{text, start?}`. `start` is the first number, from 1 |
| `checklist` | Checklist (103) with an `ICTTTodo` per item | `{items:[{text,checked?}\|str], checked?:[bool]}` |
| `divider` | none | Notes' native divider line (a `com.apple.notes.inlinetextattachment.dividerline` inline attachment). Where NotesShared has no divider factory, as on macOS 26, a blank line and a warning. |

Attachment blocks:

| Type | Fields | Behavior |
| --- | --- | --- |
| `link` | `{url, linkMode?:"rich"\|"raw"\|"hyperlink", text?}` | `rich` (default) adds a link card; `raw` inserts the URL as linked body text; `hyperlink` needs `text` |
| `attachment` | `{file, filename?}` or `{pasteboard:true, filename?, uti?}` | File or pasteboard attachment |
| `table` | `{rows:[[cell,…],…]}` | Native table filled like `add_table`; the CLI requires `rows`, and `rows:[]` asks for an empty table |

`Item` is a string or `{text, runs?, indent?}`, with `indent` from 0 to 16.
`Run` is `{text, bold?, italic?, underline?, strikethrough?, superscript?,
highlight?, color?, link?}`. `superscript` is `1` (raised) or `-1` (lowered),
`color` is `"#RRGGBB"`, and `highlight` is one of `Purple`, `Pink`, `Orange`,
`Mint`, or `Blue`.

A run of `{noteLink: "<UUID>"}` is a note-link chip at that place in the
paragraph: the attachment [`add_link`](#add_link) makes in `note` mode. It
takes no `text` or formatting. Every target is resolved before the note is
created or changed; a missing or trashed one returns `invalid_request`.
`preserveAttachments` and `edit_note` refuse the run, because they add no
attachments.

**Files.** Every file block goes through the same descriptor allowlist,
regular-file proof, private staging, and SHA-256 checks as
[`add_attachment`](#add_attachment). Compose creates every block before its
single save. If a later block or the staging cleanup fails,
`materialization_failed` rolls back and removes inserted media, so a failed
create leaves no note or attachment row. After the save, a fresh read proves
each file attachment; a failure there is a post-save failure.

**Guarded append and prepend.** `dryRun` returns `status: "planned"`,
`dryRun: true`, `revisionBefore`, and `blocksPlanned` before any attachment is
created. It proves the target's state, not that every block can be created.
Apply the identical blocks with `ifRevision`; a stale revision returns
`revision_conflict` before any change. The target must pass the
[attachment-free guard](#conventions). That guard covers only the target:
incoming blocks may add link, file, or table attachments.

`requireNonSystemPaper: true` refuses a Quick Note, applies even without a
revision, and is echoed as `requiredNonSystemPaper: true`. Send it in both
phases. Without it, guarded compose works on Quick Notes.

Every compose, guarded or not, saves the body and new attachments before it
fetches link previews; on guarded apply a Core Data conflict in that save
returns `revision_conflict`. A failed fetch leaves a working bare link. If the
fetched preview cannot be saved, the committed body stays and `warnings` gains
`rich link preview could not be persisted after the note save`. Guarded apply
returns `status: "updated"`, `identifier`, `blocksApplied`, `warnings`, and
`revisionBefore`.

**Attachment-preserving compose.** `preserveAttachments: true` is the one
exception to the attachment-free guard. It works only for append/prepend and
accepts only text, list, checklist, raw-link, and hyperlink blocks; divider,
link-card, file, and table blocks, and `noteLink` runs, are refused.

- The plan returns `revisionBefore` and `attachmentSnapshotDigest`. Apply must
  repeat the identical blocks and policy fields and send both `ifRevision` and
  `ifAttachmentSnapshotDigest`.
- The snapshot covers every attachment relationship, identifier, table data,
  payload metadata, and readable asset bytes. An attachment that cannot be
  verified fails the request. Apply locks every preserved attachment and
  returns `attachment_conflict` if the snapshot moved since the plan.
- A `com.apple.paper` drawing lives in a bundle
  (`Paper/Bundles/<identifier>.bundle`), not one media file. Its fingerprint is
  one SHA-256 over the bundle's files in sorted path order, skipping SQLite
  `-shm` files. A drawing edited between plan and apply, or a write-ahead-log
  checkpoint, changes the digest; plan again. A bundle that is not on disk
  fails with `unsupported_note: Attachment <id> has no readable Paper bundle
  bytes`.
- `insertBefore`, only in attachment-preserving append, has the complete shape
  `{"kind":"text","text":"Summary","scope":"body","match":"equals","occurrence":1,"expectedCount":1,"expectedStyle":"heading"}`.
  Every field is required. `occurrence` picks one match, and `expectedCount`
  must equal the exact number of equal body Headings; a mismatch returns
  `selector_conflict`. The new content goes before the matched paragraph, and
  both responses echo `insertBefore` and `placementVerified: true`.
- Success adds `revisionAfter`, `attributedDigest`,
  `attachmentSnapshotDigest`, `preservedAttachmentCount`, and
  `attachmentsPreserved: true`, all from a fresh read.

**Response**

```json
{
  "status": "created",
  "identifier": "<uuid>",
  "blocksApplied": 5,
  "fileAttachmentsVerified": 1,
  "warnings": []
}
```

`status` is `"created"` for create and `"updated"` for append/prepend.
`blocksApplied` counts blocks that produced content, and
`fileAttachmentsVerified` counts file blocks whose stored media passed the
fresh check. A block with an unknown type is skipped with a warning. The action
fails with `invalid_request` when `blocks` is empty or missing, when no block
applied, or when a request field or a block's link is invalid.

### `edit_note`

Edits selected ranges of one existing note in place, for
`notesctl --private edit NOTE_UUID`. Python turns shorthand and batch input
into one request. The helper resolves every operation against one snapshot of
the note, then returns a dry run or applies one save and checks the result.
Selector, replacement, and input rules are in
[Commands](commands.md#generalized-in-place-editing); this section adds what
the helper enforces.

```json
{
  "action": "edit_note",
  "identifier": "<note-uuid>",
  "schemaVersion": 1,
  "ifRevision": "<optional-revision-token>",
  "dryRun": false,
  "requireNonSystemPaper": true,
  "operations": [
    {
      "id": "status",
      "op": "replace",
      "selector": {"kind": "text", "text": "Draft", "scope": "body"},
      "replacement": {"text": "Published"},
      "expectedCount": 1
    }
  ]
}
```

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | yes | Existing note UUID |
| `schemaVersion` | yes | Always `1` |
| `operations` | yes | Non-empty array, at most 256 |
| `ifRevision` | no | Apply only against this `revisionBefore` |
| `dryRun` | no | Resolve and validate without changing anything |
| `requireNonSystemPaper` | no | Refuse a Quick Note in either phase |

**Selectors.** The four kinds are text, blank, styled, and attachment;
[Commands](commands.md#generalized-in-place-editing) documents their fields.
The helper enforces these rules:

- A text match is literal and case-sensitive and never crosses a paragraph
  break or attachment glyph.
- A blank selector matches an in-body paragraph that is empty after trimming
  and holds no attachment glyph. It is delete-only: any replacement other than
  `{"blocks": []}` is `incompatible_selection`. The deleted range includes the
  paragraph's line break. A blank paragraph at the very end of a note has no
  line break and never matches.
- A styled selector is only an `insert_after` anchor; any other use is
  `incompatible_selection`. It reaches a paragraph that text cannot, such as a
  heading whose only content is an inline chip, and its `expectedCount` counts
  every paragraph of that style.
- An attachment selector always has `expectedCount: 1` and never anchors an
  insert.

**Counting.** `expectedCount` is the number of places the selector matches in
the whole note. `occurrence` (1-based) only picks one of them and never relaxes
the count. A note that gained a match since the plan fails with
`selector_conflict` instead of editing a different paragraph, and an
`occurrence` greater than `expectedCount` is `invalid_request`. When a text
selector matches nothing in its scope and something outside it, the message
adds where the text is and which scope to use.

**`insert_after`** adds whole paragraphs right after the anchor and changes
nothing in it. The anchor may be a text, blank, or styled selector. The
replacement must be a non-empty `blocks` array with no `title` block. The
anchor keeps its style, including when it is the note's last paragraph, and
list rows stay intact: inserting between two checklist rows adds rows inside
that list. Two inserts at the same point in one request are
`overlapping_operations`.

**Safety**

- Every request, guarded or not, refuses a deleted, trashed, folderless,
  locked, view-only shared, or cloud-incomplete note.
- A guarded request (`dryRun` or `ifRevision`) must pass the
  [attachment-free guard](#conventions).
- No replace may span an inline token glyph (`protected_attachment`), so an
  edit never orphans a tag, mention, or link record.
- A guarded attachment-selector edit is unavailable: the dry run fails with
  `unsupported_note` and returns no `revisionBefore`. An unguarded one is an
  explicit choice of the weaker boundary; never retry without the guard
  silently.
- Overlapping operations, count mismatches, invalid attachment IDs, and a
  stale `ifRevision` all fail before any change.
- The CLI caps edit files and stdin at 1 MiB. A timeout is indeterminate:
  inspect the note, never retry blindly.

**Dry-run response**

```json
{
  "status": "planned",
  "dryRun": true,
  "schemaVersion": 1,
  "identifier": "<note-uuid>",
  "revisionBefore": "sha256:<digest>",
  "operationCount": 1,
  "matchedCount": 1,
  "plannedAttachmentCreations": 0,
  "plannedAttachmentRemovals": 0,
  "wouldChange": true,
  "operations": [
    {
      "index": 0,
      "op": "replace",
      "selectorKind": "text",
      "expectedCount": 1,
      "matchedCount": 1,
      "replacementKind": "text",
      "plannedAttachmentCreations": 0,
      "plannedAttachmentRemovals": 0
    }
  ]
}
```

Summaries stay in request order. A text summary echoes `match` and
`occurrence` only when the request named them. With `occurrence`, the
summary's `expectedCount` is the number of matches verified and `matchedCount`
is `1`.

A real edit returns the same planning fields with `status: "updated"`,
`dryRun: false`, `changed: true`, `revisionAfter`, `attributedDigest`,
`createdAttachmentCount`, `removedAttachmentCount`,
`createdAttachmentIdentifiers`, and `removedAttachmentIdentifiers`. A verified
no-op returns `status: "ok"`, `outcome: "unchanged"`, `changed: false`, and
the unchanged revision as `revisionAfter`.

Edit error codes include `revision_conflict`, `selector_conflict`,
`overlapping_operations`, `incompatible_selection`,
`incompatible_attributes`, `unsupported_note`, `unsupported_attachment`,
`unsupported_block`, `protected_attachment`, `title_invariant`,
`cloud_incomplete`, `materialization_failed`, `attachment_conflict`,
`attachment_cleanup_failed`, `save_failed`, `verification_failed`, and
`edit_failed`.

### `add_paper`

Creates a Paper or classic drawing attachment from one bounded, normalized
`drawing` object. The helper rejects a raw `svg` field. SVG parsing,
flattening, and loss classification belong to the Python analyzer in the
caller's process; see [SVG to Paper](svg-to-paper.md).

Paper authoring requires macOS 27, an initialized private context, and the
`notesctl-paperkit-create` executable; `paperAuthoring.available: true`
confirms all of that.

| Field | Required | Meaning |
| --- | --- | --- |
| `drawing` | yes | `{strokes:[…], shapes:[…]}` normalized drawing. Either key may be left out; one that is present must be an array, or the request fails with `invalid_request` |
| `identifier`, `title`, `folder`, `account` | see [New-note targets](#conventions) | Target note |

The helper builds a `PKDrawing` and saves it as a real attachment, never by
overwriting the note body:

- **Preferred:** `ICPaperAttachmentCreationHelper` creates a `com.apple.paper`
  attachment with an on-disk `Paper/Bundles/<uuid>.bundle`.
- **Fallback:** when that produces no attachment, an inline drawing
  attachment (`com.apple.drawing.2`).

**Limits.** `notesctl-paperkit-create`, which the helper runs as a child
process, accepts at most 8 MiB of JSON, 4,096 strokes, 1,000 shapes, 100,000
points, and 512 vertices per polygon or star. It caps previews at 8,192 pixels
per side and 16,777,216 pixels, the `PKDrawing` at 8 MiB, and the PNG at
16 MiB. It runs with a 15-second timeout, 32 MiB of stdout, and 64 KiB of
stderr. The helper validates the whole child response before it resolves the
destination note, so a child failure cannot start a note change. Child
failures use `paperkit_timeout`, `paperkit_output_too_large`,
`paperkit_output_invalid`, `paperkit_render_failed`, or
`paperkit_helper_failed`. A drawing with shapes returns
`paperkit_helper_unavailable` when the child cannot run, because only the
child converts shapes to strokes.

```json
{
  "status": "created",
  "created": true,
  "identifier": "<note-uuid>",
  "persisted": true,
  "folderIdentifier": "<exact-folder-identifier>",
  "accountIdentifier": "<exact-account-identifier>",
  "attachmentIdentifier": "<attachment-uuid>",
  "typeUTI": "com.apple.paper",
  "format": "paper",
  "bundlePath": "/path/to/Paper/Bundles/<uuid>.bundle",
  "strokeCount": 1,
  "shapeCount": 1,
  "shapePersistence": "stroke-fallback"
}
```

`format` is `"paper"` or `"drawing.2"`, and `bundlePath` appears only for
`com.apple.paper`.

**Drawing spec.** Inks are pen, pencil, marker, monoline, fountain pen,
watercolor, crayon, and reed, named by full identifiers such as
`com.apple.ink.pen`. Colors are `{red,green,blue,alpha}`, and points are
`{x,y}` with optional per-point width or opacity. Shapes have `shape`, an
`[x,y,width,height]` `frame`, optional fill and stroke colors, line width,
opacity, `rotation` in radians around the center, and shape-specific fields.
Non-line frames need positive width and height; a line frame may have one
zero dimension but not both.

| Shape | Allowed shape-specific fields | Rejected fields |
| --- | --- | --- |
| `rectangle`, `roundedRectangle` | `cornerRadius`, at most half the shorter side | `sides`, `starPoints`, `innerRadius`, line endpoints/markers |
| `ellipse` | none | `cornerRadius`, `sides`, `starPoints`, `innerRadius`, line endpoints/markers |
| `line` | optional `lineStart` and `lineEnd` together as distinct finite points; `startLineMarker` / `endLineMarker` as `none` or `arrow` | `fillColor`, `cornerRadius`, `sides`, `starPoints`, `innerRadius` |
| `star` | `starPoints` from 3 through 512; `innerRadius` from 0 through 1 | `cornerRadius`, `sides`, line endpoints/markers |
| `regularPolygon` | `sides` from 3 through 512 | `cornerRadius`, `starPoints`, `innerRadius`, line endpoints/markers |
| `chatBubble`, `arrowShape` | none | `cornerRadius`, `sides`, `starPoints`, `innerRadius`, line endpoints/markers |

Every accepted shape becomes `com.apple.ink.monoline` strokes; native shape
objects are never saved. A response with shapes reports `shapeCount` and
`shapePersistence: "stroke-fallback"`, and those strokes count against the
stroke and point limits.

The response is a native save receipt. It proves the accepted drawing reached
the save, not pixel fidelity, iCloud upload, or rendering on other devices.

### `add_section_link`

Creates an in-note section link, like Notes' "Copy Link to Section": an inline
link attachment (UTI `com.apple.notes.inlinetextattachment.link`) whose URL is
`applenotes://showNote?identifier=<TARGET-UUID>&paragraphID=<PARA-UUID>`.
Requires macOS 27 with `sectionLinkChips.available: true`.

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | yes | Source note, where the chip goes |
| `target` | no | Target note; defaults to the source (a self-link) |
| `heading` | no | Heading or Subheading whose text equals this (ignoring case), else the one containing it; several return `ambiguous_paragraph`, blank text returns `invalid_request`. `null` or omitted picks the target's first Heading or Subheading; the title is never a section. |
| `paragraphId` | no | Existing paragraph UUID to link to |
| `position` | no | `end` (default) or `belowTitle` (after the title and any leading section-link chips) |
| `clearExistingSectionLinks` | no | Remove the source's current section-link chips first |

**Stored paragraph UUIDs.** A link works only if the target paragraph's UUID
is saved in the note. NotesShared gives a paragraph style a random UUID on
every load when the note stores none, which is common in notes last edited
before iOS 18. So the helper treats a UUID as real only when a second,
independent load of the note reports it too. When the target heading has no
stored UUID, the helper writes a new one into the target note in the same save
and reports `uuidMinted: true`. That write changes the target note, which must
then pass the same checks as the source.

Clearing checks each link token's URL and removes it only when it carries a
valid `paragraphID`; ordinary note-link chips share the UTI and are kept.

```json
{
  "status": "updated",
  "identifier": "<source-uuid>",
  "target": "<TARGET-UUID>",
  "section": "Overview",
  "paragraphId": "<PARA-UUID>",
  "token": "applenotes://showNote?identifier=<TARGET-UUID>&paragraphID=<PARA-UUID>",
  "uuidMinted": false
}
```

A target with no text, a heading or `paragraphId` that is not found, or a
`position` other than `end`/`belowTitle` returns `invalid_request`.

### `list_paragraphs`

Read-only. Takes `identifier` and returns the note's non-empty visible
paragraphs. The indexes hold only for that response, for immediate use with
`set_paragraph_uuid`.

```json
{
  "status": "ok",
  "identifier": "<note-uuid>",
  "paragraphs": [
    { "index": 0, "text": "Title", "style": 0, "paragraphId": "<uuid>" },
    { "index": 1, "text": "Body line", "style": 3 }
  ]
}
```

`paragraphId` appears only for a [stored UUID](#add_section_link); a paragraph
whose UUID exists only in memory has none. Several body paragraphs can share
one UUID, so check the whole response before treating a UUID as unique.

### `set_paragraph_uuid`

Gives one paragraph a UUID without changing its visible style, saves, and
reads the UUID back. Inline links, highlights, emphasis, and attachments in the
paragraph survive.

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | yes | Note UUID |
| `paragraphIndex` | yes | Non-negative index from `list_paragraphs` |
| `expectedText` | yes | That paragraph's visible text, which guards against changes since the listing |
| `paragraphId` | no | UUID to assign; a random one when omitted |

```json
{
  "status": "updated",
  "identifier": "<NOTE-UUID>",
  "paragraphIndex": 3,
  "paragraphId": "<PARA-UUID>",
  "previousParagraphId": null,
  "text": "Unique paragraph text",
  "style": 3,
  "changed": true
}
```

`previousParagraphId` is the paragraph's earlier stored UUID, or `null`. When
the paragraph already stores the requested UUID, `status` is `"ok"` and
`changed` is false. A UUID that exists only in memory does not count as
stored, so the helper saves it. Changed text returns `paragraph_changed`, a
vanished index returns `invalid_request`, and a UUID that does not read back
returns `verification_failed` with `committed: true`.

### `get_transcript`

Read-only. Returns the transcript Notes already made for an audio attachment.

| Field | Required | Meaning |
| --- | --- | --- |
| `noteIdentifier` | one of | Note UUID; uses its first audio attachment |
| `attachmentIdentifier` | one of | Attachment UUID |

```json
{ "status": "ok", "transcript": "...", "needsTranscription": false }
```

When Notes has not transcribed it yet, `transcript` is `null`,
`needsTranscription` is true, and `message` is `Transcript is not available
yet`.

### `dump_attributes`

A read-only debug action with no CLI command. It lists the attribute runs of a
note's text, each with its range, a text snippet of up to 80 characters, and a
JSON-safe attribute map.

| Field | Required | Meaning |
| --- | --- | --- |
| `identifier` | yes | Note identifier |
| `match` | no | Case-insensitive text that limits the dump to its first match; whole note by default |

```json
{ "status": "ok", "identifier": "<uuid>", "runs": [ { "location": 0, "length": 5, "text": "Hello", "attributes": { "TTStyle": "…" } } ] }
```

## Build and test

`./install.sh --from-source` is the canonical build. The equivalent manual build links
public frameworks only:

```bash
NATIVE_ARCH=$(uname -m)
COMMON_MACOS_TARGET="$NATIVE_ARCH-apple-macosx26.0"

clang -target "$COMMON_MACOS_TARGET" -fobjc-arc -O \
  -framework Foundation -framework AppKit -framework CoreData \
  -framework LinkPresentation -framework PencilKit -framework PaperKit \
  -framework Security \
  -sectcreate __TEXT __info_plist notesctl-pencilkit-Info.plist \
  -o notesctl-private notesctl-private.m
```

- Do not link `NotesShared` directly. macOS lets only allowed clients link it,
  and `-framework NotesShared` fails with `not an allowed client`. The helper
  loads it at runtime and resolves every `IC*` class with
  `NSClassFromString`.
- The direct-mode copy lives at
  `~/Library/Application Support/NotesCTL/Client/notesctl-private` (override with
  `NOTESCTL_PRIVATE_PATH`). The Capability Host carries its own copy under
  `Contents/Resources/CapabilityRuntime/bin`, and hosted runs use only that
  path. The host verifies its bundle before each launch, and the helper
  repeats that check before it starts `notesctl-paperkit-create`; see
  [sealed native-child execution](architecture.md#sealed-native-child-execution).
- The optional PaperKit helpers build separately; see
  [Install → PaperKit helpers and Xcode](install.md#paperkit-helpers-and-xcode).

**Tests.** Python unit tests mock the helper. The native regression suite,
`tests/test_private_integration_regressions.py`, runs a helper you built
against a brand-new database that NotesShared creates in a temporary folder,
seeded by `tests/native_fixture_helper.m`. It needs no Full Disk Access, never
opens your Notes library, and runs in CI. It skips without
`NOTESCTL_PRIVATE_TEST_HELPER`; see
[CONTRIBUTING.md](../CONTRIBUTING.md#native-helpers-and-the-capability-host).

The helper has test-only failure switches, the `NOTESCTL_PRIVATE_TEST_*` and
`NOTESCTL_EDIT_TEST_*` environment variables. They act only on an alternate
database, never on your Notes library.

To check an installed build against real Notes behavior, on every macOS
release you target:

```bash
notesctl doctor --verbose --json
notesctl capabilities --json
```

`scripts/live_smoke.py` and `scripts/live_template_smoke.py` are manual
maintainer checks, not part of CI, and their write modes change your real
Notes library. `live_smoke.py` bypasses the Capability Host, so it needs a
process with Full Disk Access. `scripts/installed_smoke.py` tests the installed
hosted route and changes nothing.

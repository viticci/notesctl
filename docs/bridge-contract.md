# notesctl-bridge contract

`notesctl-bridge` is the Swift helper that makes NotesCTL's **public** writes.
It drives Notes.app through AppleScript (`NSAppleScript`), the same scripting
interface a person's own scripts use. For each write, the Python client
(`notesctl/bridge.py`) starts the bridge, writes one JSON request to its stdin,
and reads one JSON response from its stdout. You do not run the bridge by
hand.

`append_note`, `prepend_note`, and `append_html` replace the note's whole body
with Notes.app's own simplified HTML plus the new text. That HTML has no
checklists, tags, note links, dividers, highlights, or native heading styles.
The Python client reads the stored note first and calls these actions only when
nothing would be lost. See
[what public append refuses](commands.md#what-public-append-refuses).

## Handshake

Protocol version: **2** (11 actions). Before a public write, the Python client
sends `protocol_version` once per process. It refuses to continue unless the
version matches and `supportedActions` is a sorted, duplicate-free list that
contains every action the client needs. Reinstall with `./install.sh` if the
check fails.

`notesctl doctor --verbose --json` reports this probe under `helpers.bridge`: `ready`
plus `protocol.ok`, `reachable`, `compatible`, `version`, `expected`,
`supportedActions`, and an optional `error`. `ready` is true only when the
whole handshake passes. `supportedActions` is the protocol's vocabulary, not
proof that an action works on the current OS; doctor says so with
`helpers.bridge.protocol.supportedActionsScope: "protocol"`.

Plain `create` is the one write that can run without the bridge: in direct
mode with no compiled bridge installed, it falls back to an inline `osascript`
script. Every other public write requires the bridge.

## Transport

| Rule | Detail |
| --- | --- |
| Input | All of stdin, at most **1 MiB**. Larger input returns `input_too_large`. |
| Output | Exactly one JSON object on stdout, with sorted keys. |
| Exit | 0 on success, 1 on any error. |
| Errors | `{"status":"error","code":"<code>","message":"<text>"}`, plus extra fields for reviewed writes (below). |
| Scripts | Fixed AppleScript templates only. No shell, no `osascript -e`, and no script text taken from input. |
| Escaping | Inputs become AppleScript string literals. Quotes and backslashes are escaped; every other character, control characters included, passes through unchanged. |
| Timeout | Set by the Python caller: 12 seconds by default, 1–120 accepted. The bridge has no timer of its own. |

Every request is one object: `{"action": "<name>", ...action fields}`.

A bridge timeout is indeterminate, because Notes.app may still finish the
Apple event. Inspect Notes before retrying any write.

## Error codes

| Code | When |
| --- | --- |
| `input_too_large` | Stdin exceeds 1 MiB, or a reviewed note's body does |
| `invalid_json` | Stdin is empty or not valid JSON |
| `unknown_action` | `action` is not a known action |
| `invalid_request` | A field is missing or invalid, an ID is not the exact scripting ID a reviewed write or reveal needs, or a folder name matches no folder or several |
| `unsupported_note` | A reviewed write targets a password-protected, shared, or attachment-bearing note, or the note's account has no single `Recently Deleted` folder |
| `revision_conflict` | The note, its folder, or the requested change no longer matches the plan |
| `verification_failed` | A write committed but its readback did not match, or `reveal_object` returned a different object |
| `not_authorized` | Automation permission was denied (AppleScript error -1743 or "Not authorized") |
| `applescript_error` | Any other Notes.app scripting failure |
| `internal_error` | Unexpected bridge failure |

For `not_authorized`, the Python client adds a hint to the message: run
`notesctl onboard` to grant Notes Automation to the Capability Host, the signed
app that holds NotesCTL's macOS permissions. Direct mode, where the CLI runs
without the Capability Host, needs the grant on the calling process instead.

## Actions

| Action | Purpose |
| --- | --- |
| `protocol_version` | Handshake; does not contact Notes.app |
| `selection` | Read the notes selected in Notes.app |
| `default_location` | Read Notes' default account and folder |
| `reveal_object` | Show a note, folder, account, or attachment in Notes.app |
| `create_note` | Create a note from plain text |
| `create_note_html` | Create a note from an HTML fragment |
| `append_note` | Append plain text |
| `prepend_note` | Insert plain text below the title |
| `append_html` | Append an HTML fragment |
| `move_note` | Move a note to another folder |
| `delete_note` | Move a note to Recently Deleted |
| `create_folder` | Create a folder |

`notesctl sync-nudge` adds no action of its own: it combines `create_note` and
`delete_note`. See [Commands](commands.md#sync-commands).

### `protocol_version`

```json
{ "action": "protocol_version" }
```

```json
{
  "status": "ok",
  "protocolVersion": 2,
  "supportedActions": [
    "append_html",
    "append_note",
    "create_folder",
    "create_note",
    "create_note_html",
    "default_location",
    "delete_note",
    "move_note",
    "prepend_note",
    "reveal_object",
    "selection"
  ]
}
```

### `selection` and `default_location`

Both take only `action`. Neither launches Notes. When Notes.app is closed, both
return `status: "ok"` with `notesAppRunning: false`.

`selection` returns `notes`, one `{automationId, title, folderAutomationId}`
per selected note. `folderAutomationId` is `null` for a note with no folder.
More than 100 selected notes fails with `applescript_error`.

`default_location` returns `account` and `folder`, each
`{automationId, name}`.

### `reveal_object`

| Field | Required | Meaning |
| --- | --- | --- |
| `kind` | yes | `note`, `folder`, `account`, or `attachment` |
| `id` | yes | Exact scripting ID for that kind (`x-coredata://<store-uuid>/ICNote/p<n>` and so on) |
| `noteId` | attachments only | Exact scripting ID of the attachment's note; rejected for other kinds |
| `separately` | no | `true` asks Notes for a separate window |

Success returns `status: "ok"`, `kind`, `automationId`, `separatelyRequested`,
and `accepted: true`. The bridge confirms that Notes returned the same object;
it does not confirm window placement. The CLI resolves IDs against the local
store and checks attachment ownership before it calls this action.

### `create_note`

| Field | Required | Meaning |
| --- | --- | --- |
| `title` | yes | Becomes the body's leading `<h1>` |
| `body` | no | Plain text (default `""`) |
| `folder` | no | Folder name |
| `account` | no | Account name, such as `iCloud` or `On My Mac` |

The bridge HTML-escapes the title and body. Each line of the body becomes one
`<div>`, blank lines included, and tabs and repeated or leading spaces are
marked so Notes keeps them. One final newline is dropped. The title lives only in
that `<h1>`: the bridge does not set the AppleScript `name` property, because
setting both makes Notes show the title twice.

Destination:

1. `folder` and `account`: the one folder in that account with exactly that
   name (case-sensitive).
2. `folder` only: the one folder with exactly that name across all accounts.
3. `account` only: Notes' default location in that account.
4. Neither: Notes' default location.

A folder name that matches no folder or several returns `invalid_request`
before any note is created.

```json
{ "status": "created", "noteId": "<applescript-note-id>" }
```

`noteId` is the new note's AppleScript `id`, an opaque string. The CLI reports
it as `automationId`, and the other note actions accept it as `id`.

### `create_note_html`

Takes the same fields as `create_note`, with a required `html` fragment in
place of `body`. The body becomes the escaped title in `<h1>` followed by
`html`, with tabs and repeated spaces marked as in `create_note`. The bridge
checks only that `html` is a string; it does not parse, evaluate, or clean the
markup. Destination rules and the response match
`create_note`.

The CLI builds `html` from Markdown; see
[Commands](commands.md#import-markdown). Checklist items in that HTML are
ordinary list rows with `☐` and `☑` characters, because Notes scripting cannot
create native checklist state. A line break inside a paragraph is a U+2028
character in the text of its `<p>` or `<blockquote>`.

### `append_note`, `prepend_note`, and `append_html`

| Field | Required | Meaning |
| --- | --- | --- |
| `text` | `append_note`, `prepend_note` | Plain text, turned into HTML as `create_note` does |
| `html` | `append_html` | HTML fragment |
| `id` | yes | The note's exact scripting ID |
| `checkedModified` | yes | The note's modification date (seconds since 2001) when the client checked its stored body |

- These actions replace the whole body, so they always run as
  [reviewed writes](#reviewed-writes). Without `ifRevision` or `dryRun: true`
  they fail.
- If Notes.app's own modification date for the note differs from
  `checkedModified` by a second or more, Notes holds changes the client never
  checked. The action returns `revision_conflict` and changes nothing.
- `append_note` and `append_html` add their content to the end of the HTML
  body.
- `prepend_note` inserts the text right after the first
  top-level `<h1>`, `<div>`, or `<p>` block, so the title stays first. With no
  such block, the text goes at the start of the body.

Success is `{ "status": "updated" }`.

### `move_note`

| Field | Required | Meaning |
| --- | --- | --- |
| `id` | yes | The note's AppleScript `id` |
| `folder` | yes | An exact folder scripting ID (`x-coredata://<store-uuid>/ICFolder/p<n>`), or a name that matches exactly one folder across all accounts (case-sensitive) |

A name with no match or several matches returns `invalid_request`. Success is
`{ "status": "updated" }`.

### `delete_note`

Takes `id` (required). The bridge finds the note's own account and moves the
note into that account's one folder named `Recently Deleted`, where it stays
recoverable under Notes' normal retention. If the account has no such folder or
several, it returns `unsupported_note`. It does not use AppleScript's standard
`delete` command, which on macOS 27 can report success without moving the
note.

Success is `{ "status": "deleted" }`.

### `create_folder`

Takes `name` (required) and `account` (optional; Notes' default account when
omitted). Success is `{ "status": "created" }`.

## Reviewed writes

Two fields make `append_note`, `prepend_note`, `append_html`, `move_note`, and
`delete_note` a two-step write:

- `dryRun: true` plans the change and returns a revision token. Nothing
  changes.
- `ifRevision: "<token>"` applies the change only if the note still matches
  that token.

Without either field, `move_note` and `delete_note` run unreviewed as described
above, and the other three fail. The CLI requires review by default. With
`--unguarded` it plans and applies a text change in one command; see
[Native automation workflows](automation-workflows.md).

A reviewed request must name the note by its exact scripting ID
(`x-coredata://<store-uuid>/ICNote/p<n>`) and must not include `title`.
Password-protected, shared, and attachment-bearing notes are refused.

Dry-run response:

```json
{
  "status": "planned",
  "dryRun": true,
  "automationId": "<note-id>",
  "revisionBefore": "automation-v1:<sha256>",
  "folderAutomationId": "<folder-id>",
  "guardScope": "automation-body-location-and-intent"
}
```

A move plan also returns `destinationAutomationId`.

The `automation-v1:` token covers the action, note ID, HTML body, source
folder, modification date, attachment count, input text or HTML, and move
destination. Apply recomputes it, checks the same state again inside the write
script, writes, and reads the note back. Success returns the plan fields plus
`status` (`updated`, or `deleted` for a delete), `committed: true`,
`locationVerified: true`, `verifiedVisibleText`, and the final
`folderAutomationId`. `verifiedVisibleText` is true for text changes and
compares visible text only, not every HTML attribute.

This is not a Core Data transaction, so failures fall into three groups:

- A stale plan returns `revision_conflict` and changes nothing.
  `unsupported_note` and `not_authorized` are also plain errors, without
  `indeterminate`.
- Another script error during apply returns its code with `automationId` and
  `indeterminate: true`.
- A readback that does not match returns `verification_failed` with
  `committed: true` and `indeterminate: true`.

## What AppleScript writes cannot do

- **Notes.app must respond.** Each action blocks while Notes.app handles the
  event. Large folder lists or slow iCloud sync can run into the timeout.
- **HTML only.** AppleScript sees a note's `body` as simplified HTML.
  Attachments, drawings, tables, checklists, tags, note links, dividers,
  highlights, and native heading styles do not survive a round trip.
- **Append rebuilds the note.** It writes that HTML back with the new text
  added, which is why the client refuses notes that would lose something.
- **One note per call.** There is no bulk action and no lookup beyond `id`.
- **No smart folders.** These templates cannot create smart folders or move
  notes into them.
- **Locked notes** may fail or be unreadable, depending on Notes.app state.
- **Checklists are visual only.** Checkbox characters in list rows are not
  native checklist state; use private Markdown import for that.

## Build and install

`install.sh --from-source` builds the bridge. The equivalent manual build:

```bash
NATIVE_ARCH=$(uname -m)
COMMON_MACOS_TARGET="$NATIVE_ARCH-apple-macosx26.0"

swiftc -target "$COMMON_MACOS_TARGET" -O \
  -framework Foundation -o notesctl-bridge notesctl-bridge.swift
```

The direct-mode copy is installed at
`~/Library/Application Support/NotesCTL/Client/notesctl-bridge` (override with
`NOTESCTL_BRIDGE_PATH`). The Capability Host carries its own copy at
`Contents/Resources/CapabilityRuntime/bin/notesctl-bridge`, and hosted runs
accept only that path. The host verifies its bundle before each launch; see
[sealed native-child execution](architecture.md#sealed-native-child-execution).

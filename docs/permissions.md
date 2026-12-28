# Permissions and health checks

NotesCTL reads data that macOS protects, so it needs permissions. You grant
them once, to one app: **NotesCTL Capability Host**, at
`~/Applications/NotesCTL Capability Host.app`. Terminal, scripts, and AI apps
then reach your notes through it and need no permissions of their own.

## Set up permissions

```bash
notesctl onboard                        # permissions, then AI apps
notesctl permissions full-disk-access   # permissions only
```

Both commands open the NotesCTL setup window. The downloaded installer opens
the same window when it finishes.

1. **Full Disk Access** lets NotesCTL read your notes. macOS never asks for
   it, so you add the app yourself: drag the **NotesCTL Capability Host** tile
   into the Full Disk Access list, or click **Open Full Disk Access**, then
   the **Full Disk Access** row if Settings stops at Privacy & Security, and
   add it there. On macOS 27.3 and later you can click **Choose Folders**, then
   **+** in the app's sheet, and give it only the Notes folder; see
   [Access to Apple Notes' data](install.md#access-to-apple-notes-data).
2. **Automation for Notes** lets NotesCTL ask Notes to create and change
   notes. Click **Allow…** and approve the macOS prompt.
3. **Speech Recognition** (optional) transcribes recordings in your notes, on
   your Mac.

Each row shows **Needed**, **Allowed**, or **Denied**, and the window checks
again every two seconds while it's in front. macOS asks for Automation and
Speech Recognition only once, so a denied row offers **Open Settings**
instead. **Continue** unlocks once Full Disk Access is allowed. `onboard` then
shows **AI Apps**, which connects the AI apps it finds (see the
[MCP server](mcp.md) and [the ChatGPT plugin](codex-plugin.md)), and **Done**.

macOS applies a new Full Disk Access grant only to a freshly started
Capability Host. When you come back to the window while access is still
needed, or click **Check Again**, the window restarts the host first. If
access is still off after that, it asks you to turn the switch off and on
again.

Every check and request in the window goes through the Capability Host, so
macOS attributes each prompt to it. The window never reads your notes. If the
setup window isn't installed, NotesCTL opens Privacy & Security in System
Settings (on macOS 27.3, click **Full Disk Access** from there) and copies the host's path to the clipboard; run `notesctl onboard`
again after reinstalling for the other two permissions.

## What needs which permission

| Feature | Permission |
| --- | --- |
| Reads, search, export, deep writes, stored transcripts, paragraph links | Full Disk Access, or Choose Folders with the Notes folder |
| Public writes (`create`, `append`, `move`, `delete`, and so on) | Automation for Notes |
| Uploading a deep write right away while Notes is open ([Sync scheduling](private-helper.md#sync-scheduling)) | Automation for Notes |
| `selection`, `default-location`, `reveal` | Automation for Notes; `reveal` also needs access to Notes' data |
| Offline transcription | Speech Recognition |
| `paper --analyze-svg`, the MCP server, the Link Service | None |

All three belong to NotesCTL Capability Host. The only exception is direct
mode (see [Routing](#routing)), where the process running `notesctl` needs
them itself.

### Attaching files by path

An AI app can attach a file by naming its path on your Mac. NotesCTL opens
that file in its own process, not in the Capability Host. When the app reaches
NotesCTL through [its background service](mcp.md), or lets it run on its own,
macOS asks whether **python3.13**, NotesCTL's private Python, can access files
in your Desktop, Documents, or Downloads folder: once for each folder, the
first time you attach something.

macOS remembers the answer for that Python's place on disk. NotesCTL 1.2.0
moved it, so after upgrading from an earlier version macOS may ask once more
for each folder. Click **Allow**.

While the question is on screen, NotesCTL waits up to 15 seconds. Then the
request fails with a message that says macOS is asking, and no note is created
or changed, even if you click **Allow** later. Answer, then try again. You can
change an answer in System Settings → Privacy & Security → Files & Folders.

### What not to add

Don't add Terminal, Python, Claude, Codex, Grok Build, Antigravity, Hermes, or
any other agent app to Full Disk Access. They don't need it: the Capability Host accepts
requests from any process running as your macOS user, and changing your agent
or your Python doesn't change the host's signed identity.

## Restart the host

```bash
notesctl permissions restart-host --json
```

This restarts the Capability Host's LaunchAgent,
`net.macstories.notesctl.read-broker`, waits up to 10 seconds for the new host
to answer, and prints its permissions. Run it after you grant or change Full
Disk Access. It exits 0 only on success:

```json
{"status": "ok", "restarted": true, "fullDiskAccess": "authorized", "automation": "authorized", "speechRecognition": "authorized"}
```

On failure it returns `"status": "error"` with an `error` message. It runs
only in your own process; the host refuses it.

- `notesctl permissions status --json` reads the current state and changes
  nothing.
- `notesctl permissions automation` and
  `notesctl permissions speech-recognition` ask for one permission directly.

## If Full Disk Access reads as denied

After an update, System Settings can show **NotesCTL Capability Host** as on
while macOS no longer applies the grant to the updated app. `notesctl doctor`
then shows `Notes data: no access` and a repair hint. A restart alone
can't fix this.

1. Open System Settings → Privacy & Security → Full Disk Access.
2. Turn **NotesCTL Capability Host** off and on again. If that doesn't help,
   select it, remove it with the minus button, and add the app again.
3. Run `notesctl permissions restart-host`.

The same applies after you
[switch between the download and your own build](install.md#switching-between-the-download-and-your-own-build),
because the old entry belongs to the old signature.

## Health checks

`notesctl doctor` shows whether reads work, whether setup is complete, and
one next step if needed. `Notes data` shows how the host reaches your notes:
`Choose Folders (Notes folder)`, `Full Disk Access`, `no access`, or
`unknown`. The other permissions show `yes`, `no`, or `unknown`.
If Notes Automation is unknown, open Notes and check again. Use
`notesctl doctor --verbose` for the full text report.

Add `--json` to either command for scripts.

```bash
notesctl doctor --json
notesctl capabilities --json
notesctl mcp status --json
```

- `capabilityHost.ready` means the host answers on its private socket with
  protocol 5 and can read the Notes database. Reads need it.
- `capabilityHost.fullReady` also needs the private helper, the public bridge,
  and all three permissions.
- `capabilityHost.permissions` shows each grant as true, false, or null if
  unknown. `capabilityHost.hint` gives one next step when setup is incomplete.
- Use `notesctl doctor --verbose --json` for raw permission states,
  `capabilityHost.commandScope` (commands the host accepts), and
  `helperBuild` ([PaperKit build details](install.md#paperkit-helpers-and-xcode)).
  The full report also shows whether the caller can read the database
  (`store.directReadable`) and whether doctor used the host for its store
  check (`store.viaCapabilityHost`). Each command routes on its own.
- A top-level `status: "ok"` proves only that the database schema is
  supported.
- `capabilities` runs inside the host and reports which features work right
  now; see [Compatibility](install.md#compatibility).
- `mcp status` and `mcp doctor` check your AI apps' connections, not
  permissions.

The installed stack uses Capability Host protocol 5, public protocol 2 with
all 11 bridge actions, and private protocol 21 with all 29 private actions. A
checkout that was pulled but not reinstalled can pair a new CLI with an old
helper. The handshake fails closed and `doctor --verbose --json` shows why. Run
`./install.sh --from-source` again.

Deep writes use private Apple APIs that can change in any macOS update. Run
`doctor` and `capabilities` again after every macOS update.

## Routing

Protected commands go through the Capability Host on their own whenever its
socket exists. Without it, they run in the calling process, which is called
direct mode and needs the permissions itself.

- `NOTESCTL_CAPABILITY_HOST=force` requires the host and fails with a clear
  error instead of running directly.
- `NOTESCTL_CAPABILITY_HOST=direct` turns routing off, for diagnostics.
- `NOTESCTL_STORE_PATH` or `NOTESCTL_STORE_DIR`, which point NotesCTL at a
  copied database, always bypass the host. Reads and deep writes then stay
  inside that copy, attachment files included. Public writes still go to
  Notes.app and your real notes.

`completion`, `config`, `doctor`, `help`, `mcp`, `onboard`, `permissions`, `template`,
`url-handler`, and `paper --analyze-svg` always run in the calling process. So
does `paragraph-link`, which sends only its work in Notes to the host.
[Commands → Setup](commands.md#setup) lists every setup command.

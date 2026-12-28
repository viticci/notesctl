# Install NotesCTL

There are two ways to install NotesCTL. Most people should download the
installer. Build it yourself if you have an Intel Mac, want to change the code,
or prefer to compile what you run.

Both routes install the same things, all in your home folder:

- the `notesctl` command, in `~/.local/bin`;
- its library, helpers, and private Python, in
  `~/Library/Application Support/NotesCTL/Client`;
- **NotesCTL Capability Host**, the signed app that holds NotesCTL's macOS
  permissions, in `~/Applications`;
- a background service that starts the Capability Host when you log in. macOS
  calls these per-user services LaunchAgents.

## Requirements

- macOS 26 Tahoe or macOS 27 Golden Gate, with Apple Notes set up. NotesCTL is
  tested on Tahoe 26.2 and Golden Gate 27.0.
- The download needs a Mac with Apple silicon. Intel Macs build from source.
- Building from source needs Apple's Command Line Tools and an internet
  connection, because the first build downloads its own copy of Python.
- The two helpers that use PaperKit (Apple's framework for Paper drawings) also
  need Xcode 27 when you build from source. The installer finds it on its own.
  The download already includes them.

## Download the installer

1. Download `NotesCTL-arm64.dmg` from
   [Releases](https://github.com/viticci/notesctl/releases).
2. Open it and double-click **Install NotesCTL**, the only item on the disk
   image.
3. Terminal opens and asks whether to add `notesctl` to your shell's `PATH`,
   so you can type its name directly. Press Return to accept, or `n` to skip it.
   The installer shows its progress and stops if any verification fails.
4. A setup window opens with three steps: **Permissions**, **AI Apps**, and
   **Done**. Grant access to NotesCTL Capability Host, then connect the apps
   you use. See [Permissions](permissions.md), [the ChatGPT plugin](codex-plugin.md),
   and the [MCP server](mcp.md).

You don't need to type commands, install Xcode, or provide Python. The
installer never asks for an administrator password, but System Settings may
when you turn on Full Disk Access.

The installer is signed with NotesCTL's Developer ID and notarized by Apple.
It verifies itself and every app and helper before it installs them;
[SECURITY.md](../SECURITY.md#the-download) lists each check. If something
fails, the installer shows the error, and the full log is in
`~/Library/Logs/NotesCTL/installer.log`.

To update, download the new disk image and run the installer again. With a clone
of the repository you can do the same from Terminal: `./install.sh` downloads the
latest release, checks its signature, and installs it. See
[Upgrade and reinstall](#upgrade-and-reinstall) for what an update keeps.

To [check setup](permissions.md#health-checks), run `notesctl doctor` for
readiness and permissions or `notesctl doctor --verbose` for the full report.
Add `--json` to either command for scripts.

## Build it yourself

Install Apple's Command Line Tools with `xcode-select --install`, and wait for
that installer to finish. Then run:

```bash
git clone https://github.com/viticci/notesctl.git
cd notesctl
./install.sh --from-source --add-to-path
~/.local/bin/notesctl onboard
```

Open a new Terminal window to use plain `notesctl`.

`./install.sh --from-source` builds everything in a temporary folder, then installs the
result the same way the downloaded installer does. The first build downloads a
pinned Python from the python-build-standalone project, checks its SHA-256
checksum, and caches it in `~/Library/Caches/NotesCTL`. `notesctl onboard` then
opens the setup window for permissions and AI apps.

| Option | What it does |
| --- | --- |
| `--add-to-path` | Adds `~/.local/bin` to `PATH` in your login shell's profile: `~/.zprofile` for zsh (or `.zprofile` in `$ZDOTDIR`, if you set that), the first of `~/.bash_profile`, `~/.bash_login`, and `~/.profile` that exists for bash, or a fish `conf.d` file. |
| `--from-source` | Builds the checkout. Without it, `./install.sh` downloads and installs the latest release. |
| `--dry-run` | Downloads or builds, verifies, and stages everything, then stops before it installs. |
| `--migrate-signing` | Accepts a Capability Host signed by a different identity. See [below](#switching-between-the-download-and-your-own-build). |
| `--prebuilt APP` | Installs an `Install NotesCTL.app` you already have. |
| `--allow-local-build` | With `--prebuilt`, accepts an installer signed with your own certificate instead of NotesCTL's notarized one. |

### Stable signing identity

macOS ties each permission to the app's code signature. A build signed ad hoc
(with no certificate) gets a new signature every time, so macOS stops applying
Full Disk Access after each rebuild, even though the switch in System Settings
still looks on.

To avoid that, `./install.sh --from-source` signs with a free local certificate called
**NotesCTL Signing**. It creates the certificate once, in its own keychain in
`~/Library/Application Support/NotesCTL Signing`, and doesn't need an Apple
account. The password for that keychain is stored in your login keychain as an
item called "NotesCTL Signing" that trusts no app, so each build asks once
for permission to read it: click **Allow**, not **Always Allow**, or any
program on your Mac could read the password and sign code that macOS would
treat as the Capability Host. The signing keychain is locked again after every
build. Every later build reuses the certificate, so your
permissions survive rebuilds.

Keep that folder; the uninstaller leaves it in place. Without it, the next
build can't reproduce the same signature, and you grant the permissions again.

The installer picks an identity in this order: `NOTESCTL_CODESIGN_IDENTITY`
if you set it, then the identity it remembered from the last build (in
`~/Library/Application Support/NotesCTL/Client/.notesctl-url-handler-signing-identity`), then the local
certificate.

```bash
NOTESCTL_CODESIGN_IDENTITY="Apple Development: Your Name (TEAMID)" ./install.sh --from-source   # your certificate
NOTESCTL_CODESIGN_IDENTITY=- ./install.sh --from-source                                         # ad hoc
```

If signing fails, for example because a certificate expired, the installer
prints the error and stops before it replaces anything. An ad-hoc build needs
the [Full Disk Access fix](permissions.md#if-full-disk-access-reads-as-denied)
after every rebuild; the installer prints a reminder.

### Switching between the download and your own build

The download and your build are signed by different identities, so macOS
treats their Capability Hosts as different apps. When the installer finds a
Capability Host signed by another identity, it stops before it changes
anything: `./install.sh` exits with status 3, and the Terminal installer asks
before it continues. To switch anyway:

```bash
./install.sh --migrate-signing                 # to the download
./install.sh --from-source --migrate-signing   # to your own build
notesctl onboard
```

Then grant the permissions again. If Full Disk Access still reads as denied,
the entry in the list belongs to the old signature: select **NotesCTL
Capability Host**, remove it with the minus button, and add the app again. A
host signed ad hoc has no identity to keep, so replacing it never asks.

### Custom locations

The downloaded installer always uses your home folder. A source build can use
other folders:

| Variable | Default |
| --- | --- |
| `PREFIX` | Your home folder |
| `NOTESCTL_BIN_DIR` | `$PREFIX/.local/bin` |
| `NOTESCTL_LIB_DIR` | `$PREFIX/Library/Application Support/NotesCTL/Client` |
| `NOTESCTL_APP_DIR` | `$PREFIX/Applications` |
| `NOTESCTL_LAUNCH_AGENT_DIR` | `$PREFIX/Library/LaunchAgents` |

An upgrade without these variables finds the last install and keeps its folders.
If you set `PREFIX` or `NOTESCTL_LAUNCH_AGENT_DIR` and that `notesctl` isn't on
your `PATH`, set the same values again. The installed uninstaller knows its own
folders; run `./uninstall.sh` from a checkout with the same values. A build for another `PREFIX` records
that prefix's paths inside its signed apps, so it works only there. macOS loads
your LaunchAgents at login from `~/Library/LaunchAgents`, so a different
`PREFIX` is mainly useful for testing. Install and uninstall stop or restart a
background service only when it was loaded from that prefix's own LaunchAgent
file, so a test install never touches your real services. The Claude Code and ChatGPT plugins
look for the command in `~/.local/bin`, then `~/bin`, then `PATH`.

### Python

The installer brings its own Python. Homebrew, Python.org, and your shell's
`python3` don't matter, and NotesCTL never changes them. The command uses a
private copy in `~/Library/Application Support/NotesCTL/Client/runtime`, and each signed app carries
its own. They update only when you install a new NotesCTL.

`NOTESCTL_CAPABILITY_PYTHON` makes a source build use a Python 3.13 or newer
that you name instead. Leave it unset: the installer accepts only a Python
whose whole path is owned by root, has no extended ACLs, and is writable by no
group except `wheel`, which rules out Homebrew and the standard Python.org
installer. If the check fails, the install stops.

### PaperKit helpers and Xcode

The Command Line Tools build the core helpers. The two PaperKit helpers, which
decode and create Paper drawings on macOS 27 Golden Gate, need newer APIs. The
installer tests the active developer tools, then looks through your installed
Xcode apps, and uses a compatible Xcode for those two builds only (through
`DEVELOPER_DIR`). It never changes your `xcode-select` setting. It skips an
Xcode whose app doesn't pass Apple's signature check as a whole, so a copy
with any file changed or added is never run. The check takes about ten
seconds for each Xcode it tries, so Xcodes without the macOS 27 SDK are
skipped first.

Each helper builds and tests itself separately. On Tahoe the self-tests are
skipped, which isn't a failure. A helper that doesn't build is left out, and
only its feature turns off. `notesctl doctor --verbose --json` explains what happened
under `helperBuild`.

## Access to Apple Notes' data

NotesCTL reads your notes from one folder, `~/Library/Group Containers/group.com.apple.notes`,
which holds the Notes database and its attachments. macOS protects that folder
and never asks for it, so you give access to **NotesCTL Capability Host**
yourself, once, in System Settings. The setup window opens the right place.
There are two ways, and every NotesCTL command and tool works with either.

### Choose Folders (macOS 27.3 and later)

This grants NotesCTL Capability Host the Notes folder and nothing else. Mail,
Safari, and other protected data on your Mac stay closed to it. In each
screenshot, the red numbers mark what to click or check, in order; the step's
text uses the same numbers.

1. Open System Settings → Privacy & Security and click **Full Disk Access**.
   `notesctl permissions full-disk-access` opens the setup window. Its
   **Open Full Disk Access** button opens Privacy & Security with the Full
   Disk Access row in view; click the row.

   <img src="images/access/01-privacy-security.png" width="508" alt="Privacy & Security, with the Full Disk Access row marked">

2. If **NotesCTL Capability Host** is already in the list, select it and
   click **−** first, entering your password if asked. macOS won't add an app
   that's already listed: it's grayed out in the next step.
3. Click the **+** under the Full Disk Access list (1); it adds an app. Enter
   your password if asked. Press Command-Shift-G, type `~/Applications`, and
   press Return. Select **NotesCTL Capability Host** (2) and click **Add** (3).

   <img src="images/access/02-add-host.png" width="740" alt="The app picker over the Full Disk Access list, with the + button, NotesCTL Capability Host, and Add marked">

4. macOS asks whether to choose folders instead of Full Disk Access. Click
   **Choose Folders**.

   <img src="images/access/03-choose-folders.png" width="541" alt="The dialog Choose Folders for NotesCTL Capability Host.app to Access Instead of Full Disk Access, with Choose Folders marked">

5. System Settings switches to **Files & Folders** and opens a sheet for
   NotesCTL Capability Host that says "No Protected Folders". Click the **+**
   inside this sheet; it adds a folder.

   <img src="images/access/04-add-folder.png" width="461" alt="The NotesCTL Capability Host sheet with No Protected Folders, with its + button marked">

6. Press Command-Shift-G, type
   `~/Library/Group Containers/group.com.apple.notes`, and press Return. (The
   setup window's **Copy Notes Folder Path** button copies the path.) With
   **group.com.apple.notes** selected (1), click **Continue** (2). If the
   button says **Add** and the folder is grayed out, you clicked the **+**
   under the Full Disk Access list instead: click Cancel and use the one inside
   the sheet.

   <img src="images/access/05-pick-notes-folder.png" width="880" alt="The folder picker with group.com.apple.notes selected and Continue marked">

7. macOS asks whether to let the app bypass system protections for this
   folder. Click **Allow**, and enter your password if asked.

   <img src="images/access/06-allow.png" width="260" alt="The alert Allow NotesCTL Capability Host.app to bypass system protections for this folder, with Allow marked">

8. Check that the sheet lists **group.com.apple.notes** with its switch on
   (1), and leave the switch on. Click **Done** (2).

   <img src="images/access/07-done.png" width="461" alt="The sheet listing group.com.apple.notes under Access to Protected Folders, with Done marked">

9. Run `notesctl permissions restart-host`. The setup window does this when
   you click **Check Again**.

Files & Folders now lists NotesCTL Capability Host with "1 protected folder".
To change it later, click the ⓘ next to it.

### Full Disk Access (any macOS)

This lets NotesCTL Capability Host read every protected file on your Mac. On
macOS 27.3 and later, macOS calls it **Bypass System Protections**. Before
27.3, it's the only option.

1. Open System Settings → Privacy & Security → **Full Disk Access**.
2. If **NotesCTL Capability Host** is already in the list, select it and
   click **−** first: macOS grays out an app that's already listed. Then
   click the **+** under the list, enter your password if asked, press
   Command-Shift-G, type `~/Applications`, and press Return. Select
   **NotesCTL Capability Host** and click **Add**. You can also drag the app's
   tile from the setup window into the list.
3. On macOS 27.3 and later, click **Bypass System Protections**. Earlier
   versions turn the switch on right away; skip to step 5.

   <img src="images/access/08-bypass.png" width="541" alt="The Choose Folders dialog, with Bypass System Protections marked">

4. macOS lists three things the app will be able to do. Click **OK** next to
   each one: the last two are marked 1 and 2 here, and you scroll up for the
   first. **Turn On Full Disk Access** stays dimmed until you have. Then click
   it (3), and enter your password.

   <img src="images/access/09-bypass-ok.png" width="539" alt="The warning Your Mac will not be able to protect your data from NotesCTL Capability Host.app, with the OK buttons and Turn On Full Disk Access marked">

5. If macOS asks to quit and reopen the app, click **Quit Now**.
6. Run `notesctl permissions restart-host`.

### Check access with doctor

`notesctl doctor` shows how the host reaches your notes:

| Line | Meaning |
| --- | --- |
| `Notes data: Choose Folders (Notes folder)` | Choose Folders, with the Notes folder |
| `Notes data: Full Disk Access` | Full Disk Access (Bypass System Protections) |
| `Notes data: yes` | Access works, but Notes' app folder is missing, so the method can't be told |
| `Notes data: no access` | Neither; `doctor` adds a hint with the steps above |

NotesCTL needs only the one folder, so there's no partial case. In JSON,
`notesctl permissions status --json` reports `"fullDiskAccess": "authorized"`
for both, plus `"fullDiskAccessScope"`: `"folders"` or `"full"` (left out when
the method can't be told). To tell them apart, the host checks whether it can
also open Notes' own app folder, `~/Library/Containers/com.apple.Notes`, which
NotesCTL never reads. Full Disk Access reaches it; a Choose Folders grant for
the Notes folder doesn't.

### Switch between the two

From Choose Folders to Full Disk Access:

1. After Choose Folders, NotesCTL Capability Host isn't in the Full Disk
   Access list. Click the **+** under the list and add it, as in
   [Full Disk Access](#full-disk-access-any-macos) step 2.
2. Click **Bypass System Protections**, **OK** next to each item, then **Turn
   On Full Disk Access**, and enter your password. Click **Quit Now** if
   asked.
3. Run `notesctl permissions restart-host`.

From Full Disk Access to Choose Folders:

1. In Full Disk Access, select **NotesCTL Capability Host** and click **−**.
   macOS won't add an app that's already in the list, so it has to go first.
2. Follow [Choose Folders](#choose-folders-macos-273-and-later) from step 3.
3. Run `notesctl permissions restart-host`.

## What gets installed

| Path | What it is |
| --- | --- |
| `~/.local/bin/notesctl` | The command. `notes` and `nctl` are short names for it. If one of those names already belongs to something else, the installer leaves it alone and says so. |
| `~/Library/Application Support/NotesCTL/Client` | NotesCTL's own files: the Python package, the private Python, the helpers (`notesctl-bridge` for public writes, `notesctl-private` for deep writes, `notesctl-transcribe`, and the drawing helpers), **NotesCTL Setup** (the setup window), **NotesCTL Editor** (the template editor's service), and `uninstall.sh`. |
| `~/Applications/NotesCTL Capability Host.app` | Holds the permissions and runs protected commands. |
| `~/Applications/NotesCTL Link Service.app` | Opens `notesctl://` paragraph links. It has no permissions. |
| `~/Applications/NotesCTL Resilient Links.app` | Setup for [self-healing paragraph links](paragraph-links.md). |
| `~/Library/LaunchAgents/net.macstories.notesctl.*.plist` | `read-broker` runs the Capability Host. `resolver` and `editor` stay off until you turn on resilient links or the [template editor's tailnet service](markdown-templates.md#tailnet-service). |

Settings, saved templates, the paragraph-link registry, and the host's socket
live next to that folder, in `~/Library/Application Support/NotesCTL`. `notesctl config` manages
the settings; see [Commands → Preferences](commands.md#preferences).

The installer verifies every signature before it replaces anything. Then it
stops the running services and swaps the new files in. If a step fails, or you
press Control-C, it restores the previous files, services, and settings and
says so. If `~/.local/bin/notesctl` is some other program, the installer stops
before it changes anything. If an earlier install
left files ending in `.notesctl-transaction-backup`, the next install lists
them and stops until you delete or restore them.

## Compatibility

| Feature | Needs |
| --- | --- |
| Reading and searching | macOS 26 Tahoe or later and Full Disk Access, or on macOS 27.3 and later a Choose Folders grant for the Notes folder |
| Public writes | Notes.app, `notesctl-bridge`, and Automation for Notes |
| Deep writes, native tags, smart folders, paragraph links | `notesctl-private` and a passing live probe; private Apple APIs can change in any macOS update |
| Offline transcription | macOS 26 Tahoe or later, `notesctl-transcribe`, and Speech Recognition; the first use of a language can download an Apple speech model |
| Classic drawings, Paper drawings as images, SVG analysis | macOS 26 Tahoe or later |
| Section-link chips, PaperKit vector decoding, Paper authoring | macOS 27 Golden Gate and their helpers |
| Template editor and resilient links on other devices | Tailscale |

`notesctl capabilities --json` and `notesctl doctor --verbose --json` report what works on
your Mac right now. Decide from them, not from the macOS version or the
installed files. Both report `runtimeOS` (`name`, `version`, and
`majorVersion`) and a `features` object with nine entries: `coreDeepWrites`,
`paragraphLinks`, `paperRasterRead`, `nativeTags`, `smartFolders`,
`sectionLinkChips`, `paperVectorDecode`, `paperSVGAnalysis`, and
`paperAuthoring`.

For each feature, use `available`. When it is false, `reason` says why:
`unsupported_platform`, `unknown_os_version`, `requires_macos_27`,
`helper_not_installed`, `unsupported_helper_action`,
`private_context_unavailable`, or `private_api_unavailable`. The other fields
(`osSupported`, `minimumMacOSVersion`, `requiredHelpers`, `missingHelpers`,
`requiredActions`, and `missingActions`) give the details.

`nativeTags` and `smartFolders` work on Tahoe and Golden Gate, but only after
the private helper's live probe finds Apple's exact selectors and entities;
otherwise they report `private_api_unavailable`. A helper's `supportedActions`
list says which requests its protocol understands, not what the current OS can
run. What NotesCTL can read from Paper drawings on each OS is in
[SVG to Paper](svg-to-paper.md).

## Upgrade and reinstall

With the download, run the new installer, or run `./install.sh` from a checkout.
It installs the latest release, whichever version the checkout holds.

If you built NotesCTL yourself, keep building it. The release has a different
signature, so `./install.sh` alone stops and changes nothing. See
[Switching](#switching-between-the-download-and-your-own-build).

```bash
git pull
./install.sh                 # the latest release
./install.sh --from-source   # or your own build
notesctl --version
notesctl doctor --verbose --json
notesctl capabilities --json
```

A `git pull` alone isn't enough. The CLI and the `notesctl-private` helper
share a protocol version (currently 21), and a new CLI refuses to talk to an
old helper; `doctor --verbose --json` reports the mismatch. The installer replaces both.

An update keeps your preferences, saved searches, connected apps, and signing
identity. It also:

- Restarts the Tailscale endpoint for your other devices, if you set one up. If
  it doesn't answer, run `notesctl mcp install tailscale` again.
- Refreshes the ChatGPT and Claude Code plugins if they are enabled. Disabled
  plugins stay disabled. Start a new conversation to load the update. If a
  plugin can't be refreshed, the installer prints a retry command, and
  NotesCTL itself still works.

If `doctor` shows `Notes data: no access` after an update, macOS may be
showing the switch as on without applying it to the updated host. Turn
**NotesCTL Capability Host** off and on again in System Settings, then run
`notesctl permissions restart-host`. See
[Permissions](permissions.md#if-full-disk-access-reads-as-denied).

### Upgrading from a version before 1.2.0

Earlier versions kept their helpers next to your commands in `~/.local/bin`,
and their library in `~/.local/share/notesctl`. The upgrade moves both into
`~/Library/Application Support/NotesCTL/Client`. You don't have to do anything:

- `~/.local/bin/notesctl` and the short names keep working, `notectl` and
  `applenotes` included, so scripts and AI apps need no changes. A folder you
  chose for the command stays the one you chose.
- The permissions, settings, templates, and connected apps stay as they are.
- macOS may ask once more, for each folder, whether `python3.13` can open files
  on your Desktop, in Documents, or in Downloads. See
  [Permissions](permissions.md#attaching-files-by-path).
- An AI app that was open during the upgrade may need a restart before its
  NotesCTL tools work again.
- The uninstaller moved too. `~/.local/share/notesctl` goes away unless you put
  files of your own there; the installer says what it left.

### Going back to an earlier version

1. If you build from source, copy the record of how your build is signed to
   where the earlier version looks for it. Without it, the build can be signed
   by another identity, and macOS asks for the permissions again.

   ```bash
   cp ~/"Library/Application Support/NotesCTL/Client/.notesctl-url-handler-signing-identity" ~/.local/bin/
   ```

2. Run the earlier version's installer, or its `./install.sh`. (Add `--from-source`
   if its `--help` lists that option; without it, you get the latest release.) It puts its files
   back in `~/.local/bin` and `~/.local/share/notesctl`. An earlier version
   doesn't remember folders you chose, so build it from source and name them
   again, for example `NOTESCTL_BIN_DIR="$HOME/bin" ./install.sh`. In step 1,
   copy the record to that commands folder. Then check that the command you use
   shows the earlier version: `notesctl --version`.
3. If the folder in step 4 has an `alias-backups` folder, move that folder to
   `~/.local/share/notesctl`. It holds commands that an earlier NotesCTL set
   aside, and the uninstaller puts them back from there.
4. Remove the folder that only 1.2.0 and later use:

   ```bash
   rm -r ~/"Library/Application Support/NotesCTL/Client"
   ```

Your settings, permissions, and AI app connections stay. You can upgrade again
at any time.

AI apps store the full path of the `notesctl` command. If `notesctl mcp status`
reports a stale path, run `notesctl mcp doctor --fix`.

## Uninstall

Run `notesctl onboard` and choose **Uninstall NotesCTL…** from the setup app
menu, or run:

```bash
~/"Library/Application Support/NotesCTL/Client/uninstall.sh"
```

Before 1.2.0 the uninstaller was `~/.local/share/notesctl/uninstall.sh`.

The uninstaller:

1. Stops the Capability Host and NotesCTL's other background services. If one
   doesn't stop within 10 seconds, it removes nothing. It also removes nothing
   if you set up the Tailscale endpoint and Tailscale doesn't answer; open
   Tailscale and run the uninstaller again.
2. Disconnects the AI apps whose configuration points at this install,
   including the ChatGPT and Claude Code plugins when they're served from the
   Capability Host being removed.
3. Withdraws the Tailscale Serve routes that still point at NotesCTL's resolver
   or template editor, and no others.
4. Removes the apps, the command and its helpers, the private Python, the
   LaunchAgents, your preferences, the template editor token, the Tailscale
   endpoint's settings and token, the resilient-link settings, and the ChatGPT
   workspace's settings and its log of recent changes. It restores any command
   that an earlier version set aside for a short name.
5. Removes the line that `--add-to-path` added to your shell profile, if
   nothing else is left in `~/.local/bin`. If other commands are still there,
   the line stays so that Terminal keeps finding them, and the uninstaller says
   which file it's in.

If you added NotesCTL to the [Gemini app for Mac](mcp.md#gemini-app-for-mac),
remove it there too. The uninstaller can't. If you turned on
[Tab completion](commands.md#tab-completion), delete its line from your shell
profile, or the file you saved for fish.

It keeps your notes, saved Markdown templates, the paragraph-link registry, the
ChatGPT workspace's saved searches, and the `NotesCTL Signing` folder. The
installer log (`~/Library/Logs/NotesCTL`) and the Python download from source
builds (`~/Library/Caches/NotesCTL`) also stay. It doesn't revoke macOS permissions: to remove
**NotesCTL Capability Host** from Full Disk Access, select it in System
Settings and click the minus button. Browsers on other devices can still hold
a copy of the template editor token; see
[SECURITY.md](../SECURITY.md#template-editor).

From a checkout, `./uninstall.sh` does the same. Use the same `PREFIX` and
folder variables you installed with.

## Agent skill

[SKILL.md](../SKILL.md) teaches an AI agent to use NotesCTL from a shell. The
Claude Code and ChatGPT plugins bring their own, shorter Notes skill. To load
the full one from a checkout, link the agent's skills folder to the checkout,
so a `git pull` updates it:

```bash
ln -s /path/to/notesctl ~/.agents/skills/notesctl
ln -s /path/to/notesctl ~/.codex/skills/notesctl
ln -s /path/to/notesctl ~/.claude/skills/notesctl
ln -s /path/to/notesctl ~/.hermes/skills/apple/notesctl
```

Create only the links your agents use, and look at an existing destination
before you replace it. The installer doesn't create these links.

To work on NotesCTL without installing it, or to check an installed build
from a checkout, see [CONTRIBUTING.md](../CONTRIBUTING.md).
